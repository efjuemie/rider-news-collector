import os
import subprocess
import sys

import pytest

from newscollector.lock import SingleInstanceLock


def test_lock(tmp_path):
    path = tmp_path / "pid"
    path.write_text("99999999")
    with SingleInstanceLock(path):
        with pytest.raises(RuntimeError):
            with SingleInstanceLock(path):
                pass
        proc = subprocess.run([sys.executable, "-c",
            "from newscollector.lock import SingleInstanceLock; from pathlib import Path; "
            "import sys; SingleInstanceLock(Path(sys.argv[1])).__enter__()", str(path)], capture_output=True)
        assert proc.returncode and b"Collector already running" in proc.stderr
    with SingleInstanceLock(path):
        pass
    assert path.read_bytes() == b""


def test_reused_pid_without_os_lock(tmp_path):
    path = tmp_path / "pid"
    path.write_text(str(os.getpid()))
    with SingleInstanceLock(path):
        assert path.exists()


def test_pid_liveness(tmp_path):
    from newscollector.lock import is_pid_alive
    assert is_pid_alive(os.getpid())
    assert not is_pid_alive(0)
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    assert not is_pid_alive(child.pid)
    path = tmp_path / "pid"
    path.write_text(str(child.pid))
    with SingleInstanceLock(path) as lock:
        assert lock.stale_pid == child.pid
    path.write_text(str(os.getpid()))
    with SingleInstanceLock(path) as lock:
        assert lock.stale_pid is None

