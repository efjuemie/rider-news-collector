import os
from pathlib import Path

if os.name == "nt":
    import ctypes
    import msvcrt
else:
    import fcntl


def is_pid_alive(pid: int) -> bool:
    """Diagnostic only. The OS lock determines ownership even after PID reuse."""
    if not 0 < pid <= 0x7fffffff:
        return False
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SingleInstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self.file = None
        self.stale_pid: int | None = None

    def __enter__(self):
        if self.file is not None:
            raise RuntimeError("Lock already held")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file = self.path.open("a+b")
        try:
            file.seek(0)
            try:
                if os.name == "nt":
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("Collector already running") from exc
            old = file.read(16).strip()
            pid = int(old) if old.isdigit() else None
            self.stale_pid = pid if pid and not is_pid_alive(pid) else None
            file.truncate(0)
            file.write(str(os.getpid()).encode())
            file.flush()
        except BaseException:
            file.close()
            raise
        self.file = file
        return self

    def __exit__(self, *args):
        # Keep the inode in place. Closing the handle releases the OS lock.
        with self.file as file:
            file.truncate(0)
        self.file = None
