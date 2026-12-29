# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Capture a saved result once into private scratch and import only those bytes."""

from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from itertools import product
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import BinaryIO

from .glb import GlbSummary, inspect_glb_steps
from .manifest import (
    MANIFEST_BYTES_MAX,
    MANIFEST_FILENAME,
    PART_SET_FEATURE,
    RP_0_1_FEATURE,
    WHOLE_MESH_FEATURE,
    Artifact,
    ImportIssue,
    IssueKind,
    Part,
    PartSet,
    decode_manifest,
)
from .obj import ObjSummary, Vector, scan_steps

ArtifactSummary = ObjSummary | GlbSummary

CHUNK_BYTES = 262_144

_SINGLE_MAX = 3.4028234663852886e38

# Private folders whose removal was blocked, for example by a virus scanner.
_unremoved: set[Path] = set()


def remove_scratch(*folders: Path) -> None:
    """Delete private folders, including earlier ones whose removal was blocked.

    A blocked removal never replaces the outcome being reported. It is retried by the next call.
    """
    _unremoved.update(folders)
    for folder in tuple(_unremoved):
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            pass
        except OSError:
            continue
        _unremoved.discard(folder)


class VerifiedBundle:
    """The checked manifest and private copies of exactly the files it requires."""

    def __init__(
        self,
        part_set: PartSet,
        scratch: Path,
        paths: dict[str, Path],
        summaries: dict[str, ArtifactSummary],
        locks: ExitStack,
        warnings: tuple[str, ...] = (),
    ):
        self.part_set = part_set
        self.warnings = warnings
        self._scratch = scratch
        self._paths = paths
        self._summaries: dict[str, ArtifactSummary] = summaries
        self._locks = locks

    def artifact_path(self, part: Part) -> Path:
        return self._paths[part.artifact.artifact_id]

    def artifact_summary(self, part: Part) -> ArtifactSummary:
        return self._summaries[part.artifact.artifact_id]

    def obj_path(self, part: Part) -> Path:
        if part.artifact.format != "obj":
            raise ImportIssue(
                IssueKind.UNSUPPORTED,
                "import",
                part.artifact.filename,
                f"{part.artifact.filename} is not an OBJ mesh and cannot use the OBJ importer.",
            )
        return self._paths[part.artifact.artifact_id]

    def obj_summary(self, part: Part) -> ObjSummary:
        summary = self._summaries[part.artifact.artifact_id]
        if not isinstance(summary, ObjSummary):
            raise ImportIssue(
                IssueKind.UNSUPPORTED,
                "import",
                part.artifact.filename,
                f"{part.artifact.filename} is not an OBJ mesh.",
            )
        return summary

    def weighted_vertices(self, part: Part) -> Iterator[tuple[int, Vector]]:
        """Yield the corrected positions of homogeneous vertices, read again from the snapshot."""
        if self.obj_summary(part).weighted_count:
            allow_zero_area = self.part_set.profile == PART_SET_FEATURE
            with _using_scratch():
                geometry = _drain(
                    scan_steps(self.obj_path(part), part.artifact.filename, allow_zero_area=allow_zero_area)
                )
            yield from geometry.weighted_vertices()

    def close(self) -> None:
        """Delete the private copies. Further calls do nothing."""
        try:
            self._locks.close()
        finally:
            remove_scratch(self._scratch)

    def __enter__(self) -> "VerifiedBundle":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _source_issue(kind: IssueKind, name: str, message: str) -> ImportIssue:
    return ImportIssue(kind, "files", name, message)


def _redirected(name: str) -> ImportIssue:
    return _source_issue(
        IssueKind.UNSAFE, name, f"{name} is a link or is not a regular file. Use a plain copy of the saved result."
    )


@contextmanager
def _reading(name: str) -> Iterator[None]:
    """Translate source access errors without exposing the artist's folder names."""
    try:
        yield
    except (FileNotFoundError, NotADirectoryError) as error:
        raise _source_issue(IssueKind.MISSING, name, f"{name} is missing from the saved result.") from error
    except OSError as error:
        raise _source_issue(
            IssueKind.DAMAGED, name, f"{name} cannot be read. Check its permissions and close programs using it."
        ) from error


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _GENERIC_READ = 0x80000000
    _FILE_LIST_DIRECTORY = 0x1
    _SHARE_READ, _SHARE_WRITE = 0x1, 0x2
    _OPEN_EXISTING = 3
    # Open a link itself instead of its target, and allow directories so they can be identified.
    _OPEN_FLAGS = 0x00200000 | 0x02000000
    _FILE_TYPE_DISK = 1
    _DRIVE_UNKNOWN, _DRIVE_NO_ROOT, _DRIVE_REMOTE = 0, 1, 4
    _INVALID_HANDLE = wintypes.HANDLE(-1).value

    class _FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation_time", wintypes.FILETIME),
            ("access_time", wintypes.FILETIME),
            ("write_time", wintypes.FILETIME),
            ("volume_serial", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("link_count", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.GetFileType.argtypes = (wintypes.HANDLE,)
    _kernel32.GetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.POINTER(_FileInformation))
    _kernel32.GetFinalPathNameByHandleW.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    _kernel32.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)

    def _drive_type(root: str) -> int:
        return _kernel32.GetDriveTypeW(root)

    def _open_handle(path: str, access: int, share: int) -> int:
        handle = _kernel32.CreateFileW(path, access, share, None, _OPEN_EXISTING, _OPEN_FLAGS, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def _information(handle: int) -> _FileInformation:
        information = _FileInformation()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(information)):
            raise ctypes.WinError(ctypes.get_last_error())
        return information

    def _final_path(handle: int) -> str:
        buffer = ctypes.create_unicode_buffer(32_768)
        if not _kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.value

    class _SourceDirectory:
        """A held local directory whose plain child files can be read without following links."""

        def __init__(self, directory: Path, *, share_write: bool = True):
            remote = _source_issue(
                IssueKind.UNSUPPORTED, MANIFEST_FILENAME, "Open the saved result from a folder on a local drive."
            )
            if directory.drive.startswith("\\\\") or not directory.drive:
                raise remote
            if _drive_type(directory.anchor) in (_DRIVE_UNKNOWN, _DRIVE_NO_ROOT, _DRIVE_REMOTE):
                raise remote
            with _reading(MANIFEST_FILENAME):
                # Not sharing deletion keeps this folder in place while its files are captured.
                share = _SHARE_READ | (_SHARE_WRITE if share_write else 0)
                self._handle = _open_handle(str(directory), _FILE_LIST_DIRECTORY, share)
            try:
                with _reading(MANIFEST_FILENAME):
                    information = _information(self._handle)
                    self._path = _final_path(self._handle)
                if information.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise _redirected("The selected folder")
                if not information.attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                    raise _redirected("The selected folder")
                if self._path.upper().startswith("\\\\?\\UNC\\"):
                    raise remote
                self._volume = information.volume_serial
            except BaseException:
                self.close()
                raise

        def open(self, name: str) -> BinaryIO:
            """Open one child for reading while denying concurrent writes and replacement."""
            path = f"{self._path.rstrip(chr(92))}\\{name}"
            handle = _open_handle(path, _GENERIC_READ, _SHARE_READ)
            try:
                information = _information(handle)
                if (
                    information.attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY)
                    or information.link_count != 1
                    or information.volume_serial != self._volume
                    or _kernel32.GetFileType(handle) != _FILE_TYPE_DISK
                    or _final_path(handle).casefold() != path.casefold()
                    or _final_path(self._handle) != self._path
                ):
                    raise _redirected(name)
                descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
            except BaseException:
                _kernel32.CloseHandle(handle)
                raise
            return os.fdopen(descriptor, "rb", buffering=0)

        def close(self) -> None:
            _kernel32.CloseHandle(self._handle)

else:
    import errno

    class _SourceDirectory:
        """A held local directory whose plain child files can be read without following links."""

        def __init__(self, directory: Path):
            with _reading(MANIFEST_FILENAME):
                try:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
                    self._descriptor = os.open(directory, flags)
                except OSError as error:
                    if directory.is_symlink():
                        raise _redirected("The selected folder") from error
                    raise

        def open(self, name: str) -> BinaryIO:
            """Open one child for reading without following a link or waiting on a special file."""
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            try:
                descriptor = os.open(name, flags, dir_fd=self._descriptor)
            except OSError as error:
                # ENXIO is a socket, which can never be a saved file.
                if error.errno in (errno.ELOOP, errno.ENXIO):
                    raise _redirected(name) from error
                raise
            try:
                status = os.fstat(descriptor)
                if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                    raise _redirected(name)
            except BaseException:
                os.close(descriptor)
                raise
            return os.fdopen(descriptor, "rb", buffering=0)

        def close(self) -> None:
            os.close(self._descriptor)


@contextmanager
def _held_directory(directory: Path) -> Iterator[_SourceDirectory]:
    source = _SourceDirectory(directory)
    try:
        yield source
    finally:
        source.close()


def _read_manifest(source: _SourceDirectory) -> bytes:
    with _reading(MANIFEST_FILENAME), source.open(MANIFEST_FILENAME) as stream:
        raw = b""
        while chunk := stream.read(MANIFEST_BYTES_MAX + 1 - len(raw)):
            raw += chunk
        return raw


@contextmanager
def _using_scratch() -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise _scratch_issue(
            "The temporary copy of this result cannot be used. Check free disk space, then open the result again."
        ) from error


def _scratch_issue(message: str) -> ImportIssue:
    return ImportIssue(IssueKind.UNSUPPORTED, "scratch", "temporary files", message)


def _hold_scratch_directory(locks: ExitStack, path: Path) -> _SourceDirectory:
    try:
        directory = _SourceDirectory(path, share_write=False)
    except ImportIssue as error:
        raise _scratch_issue("The temporary result folder cannot be secured. Open the saved result again.") from error
    locks.callback(directory.close)
    return directory


def _verify_scratch_steps(locks: ExitStack, artifact: Artifact, path: Path) -> Generator[None, None, None]:
    name = artifact.filename
    # Hold the directory entry and a read-only share on the file through Blender's later path-based open.
    try:
        with _reading(name):
            directory = _hold_scratch_directory(locks, path.parent)
            stream = locks.enter_context(directory.open(path.name))
            digest = sha256()
            remaining = artifact.byte_length
            while chunk := stream.read(min(CHUNK_BYTES, remaining + 1)):
                digest.update(chunk)
                remaining -= len(chunk)
                if remaining < 0:
                    break
                yield
    except ImportIssue as error:
        raise ImportIssue(
            error.kind, "scratch", name, f"The temporary copy of {name} cannot be used. Open the saved result again."
        ) from error
    if remaining or digest.hexdigest() != artifact.sha256:
        raise ImportIssue(
            IssueKind.DAMAGED, "scratch", name, f"The temporary copy of {name} changed. Open the saved result again."
        )


def _capture_steps(source: _SourceDirectory, artifact: Artifact, target: Path) -> Generator[None, None, None]:
    """Copy one artifact while checking that the copied bytes are the declared ones."""
    name = artifact.filename
    digest = sha256()
    remaining = artifact.byte_length
    with _reading(name):
        stream = source.open(name)
    with stream:
        with _reading(name):
            actual = os.fstat(stream.fileno()).st_size
        if actual != artifact.byte_length:
            raise _source_issue(
                IssueKind.DAMAGED, name, f"{name} is damaged. It has {actual} bytes instead of {remaining}."
            )
        with _using_scratch():
            target.parent.mkdir()
            output = open(target, "xb")
        # A failed flush on close is a failed write.
        with _using_scratch(), output:
            while remaining:
                with _reading(name):
                    chunk = stream.read(min(CHUNK_BYTES, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                output.write(chunk)
                remaining -= len(chunk)
                yield
    if remaining or digest.hexdigest() != artifact.sha256:
        raise _source_issue(IssueKind.DAMAGED, name, f"{name} is damaged. Its content does not match the saved result.")


def _check_placement(part: Part, summary: ArtifactSummary) -> None:
    """Require the transform and every placed vertex to fit Blender's single precision."""
    matrix = part.world_transform
    # An affine map reaches its extremes at the corners of the bounding box.
    corners = product(*zip(*summary.bounds, strict=True))
    placed = (
        matrix[row] * x + matrix[4 + row] * y + matrix[8 + row] * z + matrix[12 + row]
        for x, y, z in corners
        for row in range(3)
    )
    if not all(abs(value) <= _SINGLE_MAX for value in (*matrix, *placed)):
        raise ImportIssue(
            IssueKind.UNSUPPORTED,
            "placement",
            part.component_id,
            f"Part {part.component_id} is placed outside the range that Blender can store.",
        )


def _preflight_artifact_steps(profile: str, artifact: Artifact, path: Path) -> Generator[None, None, ArtifactSummary]:
    key = (profile, artifact.format)
    if key == (PART_SET_FEATURE, "obj"):
        geometry = yield from scan_steps(path, artifact.filename, allow_zero_area=True)
        return geometry.summary
    if key == (RP_0_1_FEATURE, "obj"):
        geometry = yield from scan_steps(path, artifact.filename, strict_single_mesh=True)
        return geometry.summary
    if key == (WHOLE_MESH_FEATURE, "glb"):
        return (yield from inspect_glb_steps(path, artifact.filename))
    raise ImportIssue(
        IssueKind.UNSUPPORTED,
        "mesh",
        artifact.filename,
        f"Unsupported format {artifact.format} for profile {profile}.",
    )


def _merge_warnings(part_set: PartSet, summaries: dict[str, ArtifactSummary]) -> tuple[str, ...]:
    warnings = list(part_set.warnings)
    seen = set(warnings)
    for part in part_set.parts:
        summary = summaries[part.artifact.artifact_id]
        if isinstance(summary, ObjSummary) and summary.zero_area_face_count:
            entry = f"zero_area_faces_preserved ({part.component_id})"
            if entry not in seen:
                seen.add(entry)
                warnings.append(entry)
    return tuple(warnings)


def inspect_bundle_steps(manifest_path: Path) -> Generator[None, None, VerifiedBundle]:
    """Capture and verify a result in short steps before returning its private copies.

    Closing the iterator before completion releases its files and handles. On success,
    the returned bundle owns them until it is closed.
    """
    if manifest_path.name != MANIFEST_FILENAME:
        raise _source_issue(
            IssueKind.UNSUPPORTED, MANIFEST_FILENAME, f"Select the {MANIFEST_FILENAME} file of a saved result."
        )
    remove_scratch()
    with _using_scratch():
        parent = Path(tempfile.gettempdir()).resolve(strict=True) if os.name == "nt" else None
        scratch = Path(tempfile.mkdtemp(prefix="dissect3d-", dir=parent))
    try:
        with ExitStack() as locks:
            # Keep the scratch directory open on Windows to enforce its sharing restrictions.
            if os.name == "nt":
                _hold_scratch_directory(locks, scratch)
            with _held_directory(manifest_path.absolute().parent) as source:
                part_set = decode_manifest(_read_manifest(source))
                yield
                # Several parts may refer to one artifact; capture and scan it only once.
                artifacts = {part.artifact.artifact_id: part.artifact for part in part_set.parts}
                with _using_scratch():
                    free = shutil.disk_usage(scratch).free
                if sum(artifact.byte_length for artifact in artifacts.values()) > free:
                    raise _scratch_issue("There is not enough free disk space to check this result.")
                paths = {}
                for index, (artifact_id, artifact) in enumerate(artifacts.items()):
                    path = paths[artifact_id] = scratch / str(index) / f"part.{artifact.format}"
                    yield from _capture_steps(source, artifact, path)
            summaries: dict[str, ArtifactSummary] = {}
            for artifact_id, artifact in artifacts.items():
                path = paths[artifact_id]
                if os.name == "nt":
                    yield from _verify_scratch_steps(locks, artifact, path)
                with _using_scratch():
                    summaries[artifact_id] = yield from _preflight_artifact_steps(part_set.profile, artifact, path)
            for part in part_set.parts:
                _check_placement(part, summaries[part.artifact.artifact_id])
            warnings = _merge_warnings(part_set, summaries)
            return VerifiedBundle(part_set, scratch, paths, summaries, locks.pop_all(), warnings=warnings)
    except BaseException:
        remove_scratch(scratch)
        raise


def _drain(steps: Generator):
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


def inspect_bundle(manifest_path: Path) -> VerifiedBundle:
    """Verify a saved result without yielding."""
    return _drain(inspect_bundle_steps(manifest_path))
