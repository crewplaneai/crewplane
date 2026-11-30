from __future__ import annotations

import ctypes
import os
import socket
from dataclasses import dataclass
from sys import platform

from crewplane.core.platform import is_native_windows


def _require_process_inspection() -> None:
    if is_native_windows():
        raise RuntimeError("Stale process inspection is unsupported on native Windows.")


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    hostname: str
    start_identity: str | None


class ProcessInspector:
    def current(self) -> ProcessIdentity:
        return self.identity_for(os.getpid())

    def identity_for(self, pid: int) -> ProcessIdentity:
        return ProcessIdentity(
            pid=pid,
            hostname=socket.gethostname(),
            start_identity=process_start_identity(pid),
        )

    def is_live(self, identity: ProcessIdentity) -> bool:
        _require_process_inspection()
        if identity.hostname != socket.gethostname():
            raise RuntimeError("Cannot verify a process on a different host.")
        if not _pid_exists(identity.pid):
            return False
        current_start = process_start_identity(identity.pid)
        if current_start is None or identity.start_identity is None:
            raise RuntimeError("Cannot safely verify process start identity.")
        return current_start == identity.start_identity

    def is_process_group_live(self, process_group_id: int) -> bool:
        _require_process_inspection()
        if process_group_id <= 0:
            raise RuntimeError("Cannot verify an invalid process group.")
        if not hasattr(os, "killpg"):
            raise RuntimeError("Cannot verify process groups on this platform.")
        try:
            os.killpg(process_group_id, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OverflowError as exc:
            raise RuntimeError("Cannot verify an out-of-range process group.") from exc
        return True


def process_start_identity(pid: int) -> str | None:
    if is_native_windows():
        return None
    if platform == "darwin":
        return _macos_process_start_identity(pid)
    stat_path = f"/proc/{pid}/stat"
    try:
        with open(stat_path, encoding="utf-8") as handle:
            stat_content = handle.read()
    except OSError:
        return None
    command_end = stat_content.rfind(")")
    if command_end < 0:
        return None
    fields_after_command = stat_content[command_end + 1 :].split()
    start_time_index = 22 - 3
    if len(fields_after_command) <= start_time_index:
        return None
    return fields_after_command[start_time_index]


class _ProcBsdInfo(ctypes.Structure):
    # Darwin's <sys/proc_info.h> places the start timestamp after 120 bytes.
    _fields_ = [
        ("unused_fields", ctypes.c_byte * 120),
        ("start_seconds", ctypes.c_uint64),
        ("start_microseconds", ctypes.c_uint64),
    ]


_PROC_PIDTBSDINFO = 3


def _macos_process_start_identity(pid: int) -> str | None:
    if pid <= 0 or ctypes.c_int(pid).value != pid:
        return None
    try:
        proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    except OSError:
        return None
    proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    proc_pidinfo.restype = ctypes.c_int
    info = _ProcBsdInfo()
    size = ctypes.sizeof(info)
    if proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), size) != size:
        return None
    return f"{info.start_seconds}.{info.start_microseconds:06d}"


def _pid_exists(pid: int) -> bool:
    _require_process_inspection()
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OverflowError as exc:
        raise RuntimeError("Cannot verify an out-of-range process ID.") from exc
    return True
