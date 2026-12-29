# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exchange requests with one helper process without blocking Blender's main thread."""

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

try:
    import bpy
    from bpy.app.handlers import persistent
except ImportError:  # Allow pure-Python unit tests without Blender
    bpy = None  # type: ignore[assignment]

    def persistent(fn):  # type: ignore[no-redef]
        return fn


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _PIPE_NOWAIT = 0x00000001
    _ERROR_BROKEN_PIPE = 109
    _ERROR_NO_DATA = 232
    _ERROR_PIPE_NOT_CONNECTED = 233
    _ERROR_IO_PENDING = 997

    _KERNEL32.SetNamedPipeHandleState.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _KERNEL32.SetNamedPipeHandleState.restype = wintypes.BOOL

    _KERNEL32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _KERNEL32.PeekNamedPipe.restype = wintypes.BOOL

    _KERNEL32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _KERNEL32.ReadFile.restype = wintypes.BOOL

    _KERNEL32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _KERNEL32.WriteFile.restype = wintypes.BOOL


_HELPER_PATH = Path(__file__).resolve().parents[1] / "core" / "helper.py"
MAX_FRAME_BYTES = 262_144
MAX_READ_BUFFER_BYTES = 1_048_576
MAX_PENDING_REQUESTS = 16
_ACTIVE_TICK_INTERVAL = 0.02
_IDLE_TICK_INTERVAL = 0.10


class BridgeError(RuntimeError):
    """Raised when a bridge request cannot be queued or serialized."""


@dataclass
class _PendingRequest:
    """A queued request and the connection and scene generations it belongs to."""

    req_id: int
    op: str
    params: dict[str, Any]
    generation: int
    scene_generation: int
    scene_bound: bool
    coalesce: bool


def _configure_nonblocking(stream: Any) -> None:
    """Put a pipe stream into nonblocking mode."""
    if sys.platform == "win32":
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
        mode = wintypes.DWORD(_PIPE_NOWAIT)
        if not _KERNEL32.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
            raise OSError(ctypes.get_last_error(), "SetNamedPipeHandleState failed")
    else:
        os.set_blocking(stream.fileno(), False)


def _write_nonblocking(stream: Any, data: bytes) -> tuple[int, bool]:
    """Write as many bytes as possible without blocking. Returns (bytes_written, broken)."""
    if not data:
        return (0, False)
    if sys.platform == "win32":
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
        chunk = data[:65_536]
        written = wintypes.DWORD(0)
        ok = _KERNEL32.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None)
        if not ok:
            err = ctypes.get_last_error()
            if err in (_ERROR_NO_DATA, _ERROR_IO_PENDING):
                return (0, False)
            return (0, True)
        return (written.value, False)
    try:
        count = os.write(stream.fileno(), data[:65_536])
        return (count, False)
    except BlockingIOError:
        return (0, False)
    except OSError:
        return (0, True)


def _read_nonblocking(stream: Any) -> tuple[bytes, bool]:
    """Read available bytes without blocking. Returns (bytes_read, eof)."""
    if sys.platform == "win32":
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
        avail = wintypes.DWORD(0)
        ok = _KERNEL32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None)
        if not ok:
            err = ctypes.get_last_error()
            if err in (_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED):
                return (b"", True)
            if err == _ERROR_NO_DATA:
                return (b"", False)
            return (b"", True)
        if avail.value == 0:
            return (b"", False)
        to_read = min(avail.value, 65_536)
        buf = ctypes.create_string_buffer(to_read)
        read_bytes = wintypes.DWORD(0)
        ok = _KERNEL32.ReadFile(handle, buf, to_read, ctypes.byref(read_bytes), None)
        if not ok:
            err = ctypes.get_last_error()
            if err in (_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED):
                return (b"", True)
            if err == _ERROR_NO_DATA:
                return (b"", False)
            return (b"", True)
        return (buf.raw[: read_bytes.value], False)
    try:
        chunk = os.read(stream.fileno(), 65_536)
        if not chunk:
            return (b"", True)
        return (chunk, False)
    except BlockingIOError:
        return (b"", False)
    except OSError:
        return (b"", True)


@dataclass(eq=False)
class _Listener:
    on_response: Callable[[int, str, bool, dict[str, Any]], None] | None = None
    on_disconnect: Callable[[str | None], None] | None = None
    on_load_pre: Callable[[], None] | None = None
    on_tick: Callable[[], None] | None = None


class Bridge:
    """Manages one isolated helper child process over nonblocking pipes."""

    def __init__(
        self,
        *,
        on_response: Callable[[int, str, bool, dict[str, Any]], None] | None = None,
        on_disconnect: Callable[[str | None], None] | None = None,
        command_factory: Callable[[], list[str]] | None = None,
        env_factory: Callable[[], dict[str, str] | None] | None = None,
    ) -> None:
        self._on_response = on_response
        self._on_disconnect = on_disconnect
        self._listeners: list[_Listener] = []
        # Blender identifies a timer by the exact callable object, even for bound methods.
        self._timer_callback = self._run_timer
        self._command_factory = command_factory
        self._env_factory = env_factory
        self._proc: subprocess.Popen[bytes] | None = None
        self._generation = 0
        self._scene_generation = 0
        self._next_id = 1
        self._active: _PendingRequest | None = None
        self._queue: deque[_PendingRequest] = deque()
        self._write_buf = bytearray()
        self._read_buf = bytearray()

    @property
    def is_connected(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def has_pending(self) -> bool:
        return self._active is not None or bool(self._queue)

    @property
    def generation(self) -> int:
        return self._generation

    def set_callbacks(
        self,
        *,
        on_response: Callable[[int, str, bool, dict[str, Any]], None] | None = None,
        on_disconnect: Callable[[str | None], None] | None = None,
    ) -> None:
        self._on_response = on_response
        self._on_disconnect = on_disconnect

    def add_listener(
        self,
        *,
        on_response: Callable[[int, str, bool, dict[str, Any]], None] | None = None,
        on_disconnect: Callable[[str | None], None] | None = None,
        on_load_pre: Callable[[], None] | None = None,
        on_tick: Callable[[], None] | None = None,
    ) -> _Listener:
        entry = _Listener(on_response, on_disconnect, on_load_pre, on_tick)
        self._listeners.append(entry)
        return entry

    def remove_listener(self, entry: object) -> None:
        if entry in self._listeners:
            self._listeners.remove(entry)  # type: ignore[arg-type]

    def _emit_response(self, req_id: int, op: str, ok: bool, payload: dict[str, Any]) -> None:
        if self._on_response is not None:
            self._on_response(req_id, op, ok, payload)
        for listener in list(self._listeners):
            if listener.on_response is not None:
                listener.on_response(req_id, op, ok, payload)

    def _emit_disconnect(self, reason: str | None) -> None:
        if self._on_disconnect is not None:
            self._on_disconnect(reason)
        for listener in list(self._listeners):
            if listener.on_disconnect is not None:
                listener.on_disconnect(reason)

    def on_load_pre(self) -> None:
        """Invalidate scene-bound replies across .blend file loads without stopping the helper."""
        self._scene_generation += 1
        for listener in list(self._listeners):
            if listener.on_load_pre is not None:
                listener.on_load_pre()

    def _default_command(self) -> list[str]:
        return [sys.executable, "-I", "-B", str(_HELPER_PATH)]

    def _ensure_process(self) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                return
            self._handle_eof("Helper process exited")
            raise BridgeError("Helper process exited. Reconnect before continuing.")
        cmd = self._command_factory() if self._command_factory is not None else self._default_command()
        env = self._env_factory() if self._env_factory is not None else None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            shell=False,
            creationflags=creationflags,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            _configure_nonblocking(proc.stdin)
            _configure_nonblocking(proc.stdout)
        except OSError:
            proc.stdin.close()
            proc.stdout.close()
            raise
        self._proc = proc
        self._ensure_timer()

    @property
    def _timer_registered(self) -> bool:
        return bpy is not None and bpy.app.timers.is_registered(self._timer_callback)

    def _ensure_timer(self) -> None:
        if bpy is not None and not self._timer_registered:
            bpy.app.timers.register(self._timer_callback, first_interval=_ACTIVE_TICK_INTERVAL, persistent=True)

    def _stop_timer(self) -> None:
        if self._timer_registered:
            bpy.app.timers.unregister(self._timer_callback)

    def _run_timer(self) -> float | None:
        interval = self.tick()
        if interval is not None:
            for listener in list(self._listeners):
                if listener.on_tick is not None:
                    listener.on_tick()
        return interval

    def request(self, op: str, **params: Any) -> int:
        """Queue an allowlisted helper request and return its request id."""
        coalesce = bool(params.pop("coalesce", False))
        scene_bound = bool(params.pop("scene_bound", False))

        if coalesce:
            for existing in self._queue:
                if existing.coalesce and existing.op == op and existing.generation == self._generation:
                    existing.params = dict(params)
                    existing.scene_generation = self._scene_generation
                    return existing.req_id

        if len(self._queue) >= MAX_PENDING_REQUESTS:
            raise BridgeError("Too many pending helper requests")

        self._ensure_process()
        req_id = self._next_id
        self._next_id += 1
        req = _PendingRequest(
            req_id=req_id,
            op=op,
            params=dict(params),
            generation=self._generation,
            scene_generation=self._scene_generation,
            scene_bound=scene_bound,
            coalesce=coalesce,
        )
        self._queue.append(req)
        self._pump_next_request()
        return req_id

    def _pump_next_request(self) -> None:
        if self._active is not None or not self._queue or self._proc is None:
            return
        req = self._queue.popleft()
        encoded = (
            json.dumps(
                {"id": req.req_id, "op": req.op, "params": req.params},
                separators=(",", ":"),
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        if len(encoded) > MAX_FRAME_BYTES:
            self._emit_response(
                req.req_id,
                req.op,
                False,
                {"category": "invalid_request", "message": "Request exceeds frame limit"},
            )
            return
        self._active = req
        self._write_buf.extend(encoded)

    def _flush_write(self) -> bool:
        """Attempt nonblocking write of buffered outgoing bytes. Returns True if pipe broke."""
        if self._proc is None or self._proc.stdin is None:
            return True
        while self._write_buf:
            written, broken = _write_nonblocking(self._proc.stdin, bytes(self._write_buf))
            if broken:
                return True
            if written == 0:
                break
            del self._write_buf[:written]
        return False

    def _handle_line(self, raw_line: bytes) -> None:
        stripped = raw_line.strip()
        if not stripped:
            return
        try:
            frame = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(frame, dict):
            return

        req_id = frame.get("id")
        active = self._active
        if active is None or req_id != active.req_id:
            return
        self._active = None
        if active.generation != self._generation:
            return
        if active.scene_bound and active.scene_generation != self._scene_generation:
            return

        ok = bool(frame.get("ok"))
        payload = frame.get("data") if ok else frame.get("error")
        if not isinstance(payload, dict):
            payload = {"category": "protocol_error", "message": "Malformed helper response"}
            ok = False
        self._emit_response(active.req_id, active.op, ok, payload)

    def _handle_eof(self, reason: str | None) -> None:
        self._generation += 1
        self._stop_timer()
        proc = self._proc
        self._proc = None
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        self._active = None
        self._queue.clear()
        self._write_buf.clear()
        self._read_buf.clear()
        if proc is not None:
            self._emit_disconnect(reason)

    def tick(self) -> float | None:
        """Drain helper pipes nonblockingly. Returns next timer interval or None to stop."""
        proc = self._proc
        if proc is None:
            return None

        self._pump_next_request()
        if self._flush_write():
            self._handle_eof("Helper pipe closed during write")
            return None

        assert proc.stdout is not None
        eof = False
        while True:
            chunk, hit_eof = _read_nonblocking(proc.stdout)
            if chunk:
                if len(self._read_buf) + len(chunk) > MAX_READ_BUFFER_BYTES:
                    self._handle_eof("Helper response exceeded buffer limit")
                    return None
                self._read_buf.extend(chunk)
            if hit_eof:
                eof = True
                break
            if not chunk:
                break

        while True:
            nl = self._read_buf.find(b"\n")
            if nl < 0:
                break
            line = bytes(self._read_buf[: nl + 1])
            del self._read_buf[: nl + 1]
            self._handle_line(line)
            if self._proc is None:
                return None
            self._pump_next_request()
            if self._flush_write():
                self._handle_eof("Helper pipe closed during write")
                return None

        if eof or proc.poll() is not None:
            self._handle_eof("Helper process exited")
            return None

        return _ACTIVE_TICK_INTERVAL if (self._active is not None or self._write_buf) else _IDLE_TICK_INTERVAL

    def close(self) -> None:
        """Invalidate session, stop timer, close stdin/stdout, and notify listeners without blocking."""
        self._handle_eof(None)


bridge = Bridge()


@persistent
def _on_load_pre(*_: object) -> None:
    bridge.on_load_pre()


def register() -> None:
    if bpy is not None and _on_load_pre not in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.append(_on_load_pre)


def unregister() -> None:
    bridge.close()
    if bpy is not None and _on_load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load_pre)
