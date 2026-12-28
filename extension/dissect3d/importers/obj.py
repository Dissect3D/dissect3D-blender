# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check OBJ geometry independently before Blender's importer reads the same file.

Only syntax that Blender 5.0 reads the same way is accepted. The digests describe the
mesh the importer must produce: face-used vertices in source order, then oriented faces.
"""

from array import array
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from itertools import compress
import math
from pathlib import Path
import re
import struct

from .manifest import ImportIssue, IssueKind

LINE_BYTES_MAX = 65_536
VERTICES_MAX = 2_500_000
FACES_MAX = 5_000_000

STRICT_BYTES_MAX = 1_048_576
STRICT_VERTICES_MIN = 4
STRICT_VERTICES_MAX = 10_000
STRICT_FACES_MIN = 4
STRICT_FACES_MAX = 20_000
STRICT_LINES_MAX = 40_000
STRICT_LINE_BYTES_MAX = 4_096
STRICT_COORDINATE_MAX = 1_000_000.0

_TOKEN_BYTES_MAX = 64
_INDEX_BYTES_MAX = 16
_YIELD_BYTES = 16_384
_BATCH = 4_096
_NUMBER = re.compile(rb"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INDEX = re.compile(rb"[+-]?[0-9]+")
_POSITIVE_INDEX = re.compile(rb"[0-9]+")
_DOUBLE_BITS = struct.Struct("=3Q")
_DOUBLES = struct.Struct("=3d")
_SINGLES = struct.Struct("=3f")
# Bit patterns of the negative doubles that round to a single-precision zero.
_NEGATIVE_ZERO = 1 << 63
_NEGATIVE_VANISHING = struct.unpack("=Q", struct.pack("=d", -(2**-150)))[0]

Vector = tuple[float, float, float]


@dataclass(frozen=True)
class ObjSummary:
    """The mesh that a faithful import of one OBJ produces."""

    vertex_count: int
    face_count: int
    corner_count: int
    weighted_count: int
    topology_sha256: str
    raw_sha256: str
    positions_sha256: str
    bounds: tuple[Vector, Vector]
    zero_area_face_count: int = 0


def positions_digest(coordinates: array) -> str:
    """Hash single-precision XYZ triples in vertex order."""
    return sha256(coordinates).hexdigest()


def topology_digest(sizes: array, corners: array) -> str:
    """Hash face sizes and oriented vertex indices, both as 32-bit integers."""
    return sha256(sha256(sizes).digest() + sha256(corners).digest()).hexdigest()


@dataclass(frozen=True)
class ObjGeometry:
    """A summary plus the working data needed to correct homogeneous vertices."""

    summary: ObjSummary
    _weighted: array
    _positions: bytearray

    def weighted_vertices(self) -> Iterator[tuple[int, Vector]]:
        """Yield each imported vertex index whose position must be divided by W."""
        for index in self._weighted:
            yield index, _SINGLES.unpack_from(self._positions, index * _SINGLES.size)


def _has_area(a: Vector, b: Vector, c: Vector) -> bool:
    u = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    v = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    cross = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
    return all(map(math.isfinite, cross)) and any(cross)


class _Scanner:
    def __init__(self, name: str, *, allow_zero_area: bool = False, strict_single_mesh: bool = False):
        self.name = name
        self.allow_zero_area = allow_zero_area and not strict_single_mesh
        self.strict_single_mesh = strict_single_mesh
        self.max_line_bytes = STRICT_LINE_BYTES_MAX if strict_single_mesh else LINE_BYTES_MAX
        self.max_vertices = STRICT_VERTICES_MAX if strict_single_mesh else VERTICES_MAX
        self.max_faces = STRICT_FACES_MAX if strict_single_mesh else FACES_MAX
        self.line_number = 0
        self.total_bytes = 0
        self.uv_count = 0
        self.normal_count = 0
        self.points = array("d")
        self.raw = bytearray()
        self.positions = bytearray()
        self.weighted = array("i")
        self.sizes = array("i")
        self.corners = array("i")
        self.used = bytearray()
        self.seen_faces: set[int] = set()
        self.has_stored_area = False
        self.zero_area_face_count = 0

    def issue(self, kind: IssueKind, message: str) -> ImportIssue:
        place = f"{self.name}, line {self.line_number}" if self.line_number else self.name
        return ImportIssue(kind, "mesh", self.name, f"{place}: {message}.")

    def damaged(self, message: str) -> ImportIssue:
        return self.issue(IssueKind.DAMAGED, message)

    def unsupported(self, message: str) -> ImportIssue:
        return self.issue(IssueKind.UNSUPPORTED, message)

    def read_line(self, line: bytes) -> None:
        self.total_bytes += len(line)
        if self.strict_single_mesh:
            if self.total_bytes > STRICT_BYTES_MAX:
                raise self.unsupported(f"the mesh exceeds {STRICT_BYTES_MAX} bytes")
            if self.line_number > STRICT_LINES_MAX:
                raise self.unsupported(f"the mesh has more than {STRICT_LINES_MAX} lines")
        if len(line) > self.max_line_bytes:
            raise self.unsupported("the line is too long")
        if line.rstrip().endswith(b"\\"):
            raise self.unsupported("continued lines are not supported")
        if b"\0" in line:
            raise self.damaged("the line is not text")
        if not line.isascii():
            try:
                line.decode("utf-8")
            except UnicodeDecodeError as error:
                raise self.damaged("the line is not valid UTF-8 text") from error
        words = line.split()
        if not words or words[0].startswith(b"#"):
            return
        match words[0]:
            case b"v":
                self.add_vertex(self.values(words))
            case b"f":
                self.add_face(self.values(words))
            case b"vt":
                if self.strict_single_mesh:
                    raise self.unsupported("texture coordinates are not supported in single-mesh copy")
                self.uv_count = self.count(self.uv_count, self.max_vertices, "texture coordinates")
                self.check_attribute(self.values(words), 1)
            case b"vn":
                if self.strict_single_mesh:
                    raise self.unsupported("normals are not supported in single-mesh copy")
                self.normal_count = self.count(self.normal_count, self.max_vertices, "normals")
                self.check_attribute(self.values(words), 3)
            case b"o" | b"g" | b"s":
                if self.strict_single_mesh:
                    raise self.unsupported("the line uses an unsupported OBJ feature")
            case b"mtllib" | b"usemtl" | b"maplib" | b"usemap":
                raise self.unsupported("materials and textures are not supported")
            case _:
                raise self.unsupported("the line uses an unsupported OBJ feature")

    def values(self, words: list[bytes]) -> list[bytes]:
        """Drop the directive and a trailing comment. Blender misreads a comment joined to a value."""
        for index, word in enumerate(words):
            if word.startswith(b"#"):
                return words[1:index]
            if b"#" in word:
                raise self.damaged("a comment is joined to a value")
        return words[1:]

    def count(self, current: int, maximum: int, label: str) -> int:
        if current >= maximum:
            raise self.unsupported(f"the mesh has more than {maximum} {label}")
        return current + 1

    def numbers(self, words: list[bytes]) -> list[float]:
        for word in words:
            if len(word) > _TOKEN_BYTES_MAX or not _NUMBER.fullmatch(word):
                raise self.damaged("a number is malformed")
        values = [float(word) for word in words]
        if not all(map(math.isfinite, values)):
            raise self.damaged("a number is out of range")
        return values

    def stored(self, values: list[float]) -> bytes:
        if not all(map(math.isfinite, values)):
            raise self.damaged("a coordinate is too large for Blender")
        try:
            return _SINGLES.pack(*values)
        except OverflowError as error:
            raise self.damaged("a coordinate is too large for Blender") from error

    def check_attribute(self, words: list[bytes], minimum: int) -> None:
        if not minimum <= len(words) <= 3:
            raise self.damaged("a coordinate has the wrong number of values")
        self.stored((self.numbers(words) + [0.0, 0.0])[:3])

    def add_vertex(self, words: list[bytes]) -> None:
        self.count(len(self.used), self.max_vertices, "vertices")
        if self.strict_single_mesh:
            if len(words) != 3:
                raise self.damaged("a vertex has the wrong number of values")
            numbers = self.numbers(words)
            if any(abs(value) > STRICT_COORDINATE_MAX for value in numbers):
                raise self.damaged("a coordinate exceeds the single-mesh limit")
            point = numbers
            raw = positions = self.stored(_round_once(words, point))
            self.points.extend(point)
            self.raw += raw
            self.positions += positions
            self.used.append(0)
            return
        if len(words) == 7:
            raise self.unsupported("a vertex combines a weight with a color")
        if len(words) not in (3, 4, 6):
            raise self.damaged("a vertex has the wrong number of values")
        numbers = self.numbers(words)
        point = numbers[:3]
        raw = positions = self.stored(_round_once(words, point))
        if len(numbers) == 4 and numbers[3] != 1:
            if numbers[3] == 0:
                raise self.damaged("a vertex has zero weight")
            point = [value / numbers[3] for value in point]
            positions = self.stored(point)
            self.weighted.append(len(self.used))
        self.points.extend(point)
        self.raw += raw
        self.positions += positions
        self.used.append(0)

    def resolve(self, word: bytes, available: int) -> int:
        if self.strict_single_mesh:
            if len(word) > _TOKEN_BYTES_MAX or not _POSITIVE_INDEX.fullmatch(word):
                raise self.damaged("a face index is malformed")
            index = int(word) - 1
            if not 0 <= index < available:
                raise self.damaged("a face refers to data that does not exist")
            return index
        if len(word) > _INDEX_BYTES_MAX or not _INDEX.fullmatch(word):
            raise self.damaged("a face index is malformed")
        index = int(word)
        index = index + available if index < 0 else index - 1
        if not 0 <= index < available:
            raise self.damaged("a face refers to data that does not exist")
        return index

    def add_face(self, words: list[bytes]) -> None:
        self.count(len(self.sizes), self.max_faces, "faces")
        if self.strict_single_mesh and len(words) != 3:
            raise self.damaged("a face must be a triangle")
        face = []
        for word in words:
            if self.strict_single_mesh:
                if b"/" in word:
                    raise self.damaged("a face index is malformed")
                face.append(self.resolve(word, len(self.used)))
                continue
            vertex, *attributes = word.split(b"/")
            face.append(self.resolve(vertex, len(self.used)))
            if attributes:
                if len(attributes) > 2:
                    raise self.damaged("a face index is malformed")
                if attributes[0] or len(attributes) == 1:
                    self.resolve(attributes[0], self.uv_count)
                if len(attributes) == 2:
                    self.resolve(attributes[1], self.normal_count)
        if len(face) < 3 or len(set(face)) != len(face):
            raise self.damaged("a face needs at least three different vertices")
        # Blender removes a face that repeats an earlier vertex set, whatever its orientation.
        identity = hash(tuple(sorted(face)))
        if identity in self.seen_faces:
            raise self.unsupported("a face is repeated, which Blender cannot keep")
        self.seen_faces.add(identity)

        points = [tuple(self.points[index * 3 : index * 3 + 3]) for index in face]
        if not any(_has_area(points[0], b, c) for b, c in zip(points[1:], points[2:], strict=False)):
            if not self.allow_zero_area:
                raise self.damaged("a face has no area")
            self.zero_area_face_count += 1
        if not self.has_stored_area:
            points = [_SINGLES.unpack_from(self.positions, index * _SINGLES.size) for index in face]
            self.has_stored_area = any(_has_area(points[0], b, c) for b, c in zip(points[1:], points[2:], strict=False))
        for index in face:
            self.used[index] = 1
        self.sizes.append(len(face))
        self.corners.extend(face)

    def finish(self) -> Generator[None, None, ObjGeometry]:
        """Drop unused vertices and renumber the rest in place, as Blender's importer does."""
        self.line_number = 0
        if self.strict_single_mesh and (len(self.used) < STRICT_VERTICES_MIN or len(self.sizes) < STRICT_FACES_MIN):
            raise self.damaged("the mesh has fewer than four vertices or four faces")
        if not self.sizes:
            raise self.damaged("the mesh has no faces")
        if not self.has_stored_area:
            raise self.damaged("the mesh has no usable triangle for Blender to represent")
        self.seen_faces.clear()
        size = _SINGLES.size
        ranks = array("i", bytes(4 * len(self.used)))
        weighted = array("i")
        is_weighted = bytearray(len(self.used))
        for index in self.weighted:
            is_weighted[index] = 1
        low, high = [math.inf] * 3, [-math.inf] * 3
        count = 0
        for start in range(0, len(self.used), _BATCH):
            chosen = range(start, min(start + _BATCH, len(self.used)))
            chosen = list(compress(chosen, self.used[start : start + _BATCH]))
            for index in chosen:
                ranks[index] = count
                if is_weighted[index]:
                    weighted.append(count)
                if index != count:
                    self.raw[count * size : count * size + size] = self.raw[index * size : index * size + size]
                    self.positions[count * size : count * size + size] = self.positions[
                        index * size : index * size + size
                    ]
                count += 1
            if chosen:
                batch = array("f", bytes(self.positions[(count - len(chosen)) * size : count * size]))
                for axis in range(3):
                    low[axis] = min(low[axis], min(batch[axis::3]))
                    high[axis] = max(high[axis], max(batch[axis::3]))
            yield
        del self.raw[count * size :], self.positions[count * size :]
        for start in range(0, len(self.corners), _BATCH):
            batch = self.corners[start : start + _BATCH]
            self.corners[start : start + _BATCH] = array("i", map(ranks.__getitem__, batch))
            yield
        summary = ObjSummary(
            vertex_count=count,
            face_count=len(self.sizes),
            corner_count=len(self.corners),
            weighted_count=len(weighted),
            topology_sha256=topology_digest(self.sizes, self.corners),
            raw_sha256=sha256(self.raw).hexdigest(),
            positions_sha256=sha256(self.positions).hexdigest(),
            bounds=(tuple(low), tuple(high)),
            zero_area_face_count=self.zero_area_face_count,
        )
        return ObjGeometry(summary, weighted, self.positions)


def _round_once(words: list[bytes], values: list[float]) -> list[float]:
    """Make the stored value match Blender, which rounds decimal text directly to single precision.

    A double that lies exactly between two singles can round differently, so nudge it towards the
    original text. A negative value that vanishes becomes positive zero, unlike a written negative zero.
    shortcut: subnormal singles have other midpoints, extend this if such coordinates matter.
    """
    bits = _DOUBLE_BITS.unpack(_DOUBLES.pack(*values))
    rounded = list(values)
    for index, item in enumerate(bits):
        if _NEGATIVE_ZERO <= item <= _NEGATIVE_VANISHING:
            if Decimal(words[index].decode("ascii")):
                rounded[index] = 0.0
        elif item & 0x1FFFFFFF == 0x10000000:
            exact, parsed = Decimal(words[index].decode("ascii")), Decimal(values[index])
            if exact != parsed:
                rounded[index] = math.nextafter(values[index], math.inf if exact > parsed else -math.inf)
    return rounded


def scan_steps(
    path: Path, name: str, *, allow_zero_area: bool = False, strict_single_mesh: bool = False
) -> Generator[None, None, ObjGeometry]:
    """Scan one private OBJ in short steps, reporting problems against its declared name."""
    scanner = _Scanner(name, allow_zero_area=allow_zero_area, strict_single_mesh=strict_single_mesh)
    limit = scanner.max_line_bytes + 1
    with open(path, "rb") as stream:
        pending = 0
        while line := stream.readline(limit):
            scanner.line_number += 1
            scanner.read_line(line)
            pending += len(line)
            if pending >= _YIELD_BYTES:
                pending = 0
                yield
    return (yield from scanner.finish())
