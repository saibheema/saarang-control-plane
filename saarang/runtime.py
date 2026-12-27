"""Host adapters. Container paths and commands belong to the Linux images."""
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

if os.name == "nt":
    import ctypes
    import msvcrt
else:
    import fcntl


def lock_exclusive(file):
    if os.name != "nt":
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    file.seek(0)
    try:
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as error:
        if error.errno in (13, 36):
            raise BlockingIOError("Journal already locked") from error
        raise


def windows_boot_id():
    # SystemTimeOfDayInformation starts with the boot FILETIME. It is shared
    # by all processes and survives wall clock adjustments.
    values = (ctypes.c_int64 * 6)()
    if ctypes.WinDLL("ntdll").NtQuerySystemInformation(3, ctypes.byref(values), ctypes.sizeof(values), None):
        raise OSError("Cannot determine Windows boot identity")
    return "windows-" + str(values[0])


def windows_elapsed():
    ticks = ctypes.WinDLL("kernel32").GetTickCount64
    ticks.restype = ctypes.c_uint64
    return ticks() / 1000


def executable(name):
    binary = shutil.which(name)
    if not binary and sys.platform == "darwin":
        binary = shutil.which(name, path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    return binary


def environment(*extras):
    keys = ("HOME", "PATH", "LANG", "TMPDIR", *extras)
    if os.name == "nt":
        keys += ("SystemRoot", "USERPROFILE", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "PATHEXT")
    return {key: os.environ[key] for key in keys if key in os.environ}


@contextmanager
def inherit(fd):
    """Pass only the specified lock or parent-lifetime pipe to a child."""
    if os.name != "nt":
        yield str(fd), {"pass_fds": () if fd is None else (fd,)}
        return
    if fd is None:
        yield None, {}
        return
    copy = os.dup(fd)
    try:
        handle = msvcrt.get_osfhandle(copy)
        os.set_handle_inheritable(handle, True)
        info = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
        yield str(handle), {"startupinfo": info, "close_fds": True}
    finally:
        os.close(copy)


def pipe_fd(value):
    if os.name == "nt":
        return msvcrt.open_osfhandle(int(value), os.O_RDONLY | os.O_BINARY)
    return int(value)


def readable(file, timeout):
    if os.name != "nt":
        import select
        return bool(select.select([file], [], [], timeout)[0])
    available = ctypes.c_ulong()
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(file.fileno()))
    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not peek(handle, None, 0, None, ctypes.byref(available), None):
            if ctypes.get_last_error() == 109:  # EOF
                return True
            raise ctypes.WinError(ctypes.get_last_error())
        if available.value:
            return True
        time.sleep(0.01)
    return False


def terminate(process):
    if os.name == "nt":
        process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
