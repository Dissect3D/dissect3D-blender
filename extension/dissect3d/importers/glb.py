# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python GLB 2.0 preflight for the ``embedded-position-triangles-glb-v1`` profile."""

from collections.abc import Generator
from dataclasses import dataclass
import json
import math
from pathlib import Path
import struct
from typing import Any

from .manifest import ImportIssue, IssueKind, check_json_depth, decode_strict_json

GLB_BYTES_MAX = 1_048_576
_HEADER_SIZE = 12
_CHUNK_HEADER_SIZE = 8
_GLB_MIN_BYTES = _HEADER_SIZE + _CHUNK_HEADER_SIZE + 4 + _CHUNK_HEADER_SIZE
_GLB_MAGIC = b"glTF"
_GLB_VERSION = 2
_CHUNK_JSON = b"JSON"
_CHUNK_BIN = b"BIN\x00"
_COMPONENT_FLOAT32 = 5126
_VERTEX_BYTES = 12
_BATCH_TRIANGLES = 1_024
_VEC3 = struct.Struct("<3f")
_F32 = struct.Struct("<f")

Vector = tuple[float, float, float]


@dataclass(frozen=True)
class GlbSummary:
    """Verified geometry summary for one ``embedded-position-triangles-glb-v1`` mesh."""

    vertex_count: int
    triangle_count: int
    bounds: tuple[Vector, Vector]


def _damaged(name: str, message: str) -> ImportIssue:
    return ImportIssue(IssueKind.DAMAGED, "mesh", name, f"{name}: {message}.")


def _unsupported(name: str, message: str) -> ImportIssue:
    return ImportIssue(IssueKind.UNSUPPORTED, "mesh", name, f"{name}: {message}.")


def _exact_keys(value: Any, expected: set[str], name: str, section: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _damaged(name, f"{section} must be a JSON object")
    extra = value.keys() - expected
    missing = expected - value.keys()
    if extra:
        raise _unsupported(name, f"{section} contains unsupported fields")
    if missing:
        raise _damaged(name, f"{section} is missing required fields")
    return value


def _single(value: Any, name: str, section: str) -> Any:
    if not isinstance(value, list) or len(value) != 1:
        raise _unsupported(name, f"{section} must contain exactly one entry")
    return value[0]


def _exact_int(value: Any, name: str, field: str) -> int:
    if type(value) is not int or value < 0:
        raise _damaged(name, f"{field} must be a non-negative integer")
    return value


def _parse_bound(value: Any, name: str, field: str) -> Vector:
    if not isinstance(value, list) or len(value) != 3:
        raise _damaged(name, f"{field} must contain three coordinates")
    coords: list[float] = []
    for item in value:
        if type(item) not in (int, float) or not math.isfinite(item):
            raise _damaged(name, f"{field} must contain finite numbers")
        try:
            single = _F32.unpack(_F32.pack(float(item)))[0]
        except OverflowError as error:
            raise _damaged(name, f"{field} exceeds single-precision range") from error
        if not math.isfinite(single):
            raise _damaged(name, f"{field} exceeds single-precision range")
        coords.append(single)
    return (coords[0], coords[1], coords[2])


def _has_area(a: Vector, b: Vector, c: Vector) -> bool:
    u = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    v = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    cross = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
    return all(map(math.isfinite, cross)) and any(cross)


def _validate_json_root(root: Any, name: str) -> tuple[int, int, Vector, Vector]:
    """Validate ``embedded-position-triangles-glb-v1`` JSON and return (count, byte_length, min, max)."""
    obj = _exact_keys(
        root,
        {"asset", "scene", "scenes", "nodes", "meshes", "accessors", "bufferViews", "buffers"},
        name,
        "glTF root",
    )
    asset = _exact_keys(obj["asset"], {"version"}, name, "asset")
    if asset["version"] != "2.0":
        raise _unsupported(name, "asset.version must be 2.0")
    if _exact_int(obj["scene"], name, "scene") != 0:
        raise _unsupported(name, "scene must be 0")

    scene = _exact_keys(_single(obj["scenes"], name, "scenes"), {"nodes"}, name, "scenes[0]")
    scene_node = _single(scene["nodes"], name, "scenes[0].nodes")
    if _exact_int(scene_node, name, "scenes[0].nodes[0]") != 0:
        raise _unsupported(name, "scenes[0].nodes[0] must be 0")

    node = _exact_keys(_single(obj["nodes"], name, "nodes"), {"mesh"}, name, "nodes[0]")
    if _exact_int(node["mesh"], name, "nodes[0].mesh") != 0:
        raise _unsupported(name, "nodes[0].mesh must be 0")

    mesh = _exact_keys(_single(obj["meshes"], name, "meshes"), {"primitives"}, name, "meshes[0]")
    primitive = _exact_keys(
        _single(mesh["primitives"], name, "meshes[0].primitives"), {"attributes"}, name, "primitive"
    )
    attributes = _exact_keys(primitive["attributes"], {"POSITION"}, name, "primitive.attributes")
    if _exact_int(attributes["POSITION"], name, "primitive.attributes.POSITION") != 0:
        raise _unsupported(name, "primitive.attributes.POSITION must be 0")

    accessor = _exact_keys(
        _single(obj["accessors"], name, "accessors"),
        {"bufferView", "componentType", "count", "type", "min", "max"},
        name,
        "accessors[0]",
    )
    if _exact_int(accessor["bufferView"], name, "accessors[0].bufferView") != 0:
        raise _unsupported(name, "accessors[0].bufferView must be 0")
    if _exact_int(accessor["componentType"], name, "accessors[0].componentType") != _COMPONENT_FLOAT32:
        raise _unsupported(name, "accessors[0].componentType must be FLOAT (5126)")
    if accessor["type"] != "VEC3":
        raise _unsupported(name, "accessors[0].type must be VEC3")
    count = _exact_int(accessor["count"], name, "accessors[0].count")
    if count < 3 or count % 3 != 0:
        raise _damaged(name, "accessors[0].count must be a non-zero multiple of 3")

    view = _exact_keys(
        _single(obj["bufferViews"], name, "bufferViews"), {"buffer", "byteLength"}, name, "bufferViews[0]"
    )
    if _exact_int(view["buffer"], name, "bufferViews[0].buffer") != 0:
        raise _unsupported(name, "bufferViews[0].buffer must be 0")
    view_length = _exact_int(view["byteLength"], name, "bufferViews[0].byteLength")

    buffer = _exact_keys(_single(obj["buffers"], name, "buffers"), {"byteLength"}, name, "buffers[0]")
    buffer_length = _exact_int(buffer["byteLength"], name, "buffers[0].byteLength")

    if count * _VERTEX_BYTES != view_length or view_length != buffer_length:
        raise _damaged(name, "buffer and accessor byte lengths do not match")

    declared_min = _parse_bound(accessor["min"], name, "accessors[0].min")
    declared_max = _parse_bound(accessor["max"], name, "accessors[0].max")
    return count, buffer_length, declared_min, declared_max


def inspect_glb_steps(path: Path, name: str) -> Generator[None, None, GlbSummary]:
    """Validate one private GLB file incrementally against ``embedded-position-triangles-glb-v1``."""
    data = path.read_bytes()
    length = len(data)
    if not _GLB_MIN_BYTES <= length <= GLB_BYTES_MAX:
        raise _damaged(name, "GLB length is outside supported bounds")

    magic, version, declared_total = struct.unpack_from("<4sII", data, 0)
    if magic != _GLB_MAGIC or version != _GLB_VERSION or declared_total != length:
        raise _damaged(name, "invalid GLB 2.0 header")

    json_size, json_type = struct.unpack_from("<I4s", data, _HEADER_SIZE)
    if json_type != _CHUNK_JSON or json_size < 4 or json_size % 4 != 0 or 28 + json_size > length:
        raise _damaged(name, "invalid GLB JSON chunk header")

    json_start = _HEADER_SIZE + _CHUNK_HEADER_SIZE
    json_raw = data[json_start : json_start + json_size]
    try:
        text = json_raw.decode("utf-8")
        check_json_depth(text)
        root = decode_strict_json(text)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
        raise _damaged(name, "GLB JSON chunk is not valid unambiguous JSON") from error

    count, declared_bin, declared_min, declared_max = _validate_json_root(root, name)
    yield

    bin_header_offset = json_start + json_size
    bin_size, bin_type = struct.unpack_from("<I4s", data, bin_header_offset)
    bin_start = bin_header_offset + _CHUNK_HEADER_SIZE
    if (
        bin_type != _CHUNK_BIN
        or bin_size % 4 != 0
        or bin_start + bin_size != length
        or declared_bin > bin_size
        or bin_size - declared_bin > 3
    ):
        raise _damaged(name, "invalid GLB BIN chunk header or length")

    low = [math.inf, math.inf, math.inf]
    high = [-math.inf, -math.inf, -math.inf]
    triangle_count = count // 3
    offset = bin_start
    for tri in range(triangle_count):
        a = _VEC3.unpack_from(data, offset)
        b = _VEC3.unpack_from(data, offset + _VERTEX_BYTES)
        c = _VEC3.unpack_from(data, offset + 2 * _VERTEX_BYTES)
        offset += 3 * _VERTEX_BYTES
        for point in (a, b, c):
            if not all(map(math.isfinite, point)):
                raise _damaged(name, "vertex position is not finite")
            for axis in range(3):
                if point[axis] < low[axis]:
                    low[axis] = point[axis]
                if point[axis] > high[axis]:
                    high[axis] = point[axis]
        if not _has_area(a, b, c):
            raise _damaged(name, "mesh contains a degenerate triangle")
        if (tri + 1) % _BATCH_TRIANGLES == 0:
            yield

    actual_min = (low[0], low[1], low[2])
    actual_max = (high[0], high[1], high[2])
    if actual_min != declared_min or actual_max != declared_max:
        raise _damaged(name, "declared accessor min/max bounds do not match vertex positions")

    return GlbSummary(vertex_count=count, triangle_count=triangle_count, bounds=(actual_min, actual_max))
