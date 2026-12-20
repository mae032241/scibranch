"""Independent cleanup checks for local POSIX test processes."""
import os
from pathlib import Path
import sys
import time


def pid_present(pid):
    """Permission errors do not prove absence."""
    assert type(pid) is int and pid > 1
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def assert_reaped(pid):
    """Only for a subprocess launched directly by the test process."""
    assert type(pid) is int and pid > 1
    try:
        state = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        assert not pid_present(pid), f'PID {pid} still exists'
    else:
        raise AssertionError(f'Child {pid} was not reaped: {state}')


def live(pid):
    """An orphan can remain a zombie until the system reaps it."""
    assert type(pid) is int and pid > 1
    if sys.platform == 'darwin':
        import psutil
        try:
            return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
        except psutil.NoSuchProcess:
            return False
    try:
        stat = Path(f'/proc/{pid}/stat').read_bytes()
    except FileNotFoundError:
        return pid_present(pid)
    return stat.rsplit(b') ', 1)[1].split()[0] != b'Z'


def assert_stopped(*pids):
    deadline = time.monotonic() + 1
    while remaining := [pid for pid in pids if live(pid)]:
        assert time.monotonic() < deadline, f'Processes still alive: {remaining}'
        time.sleep(.02)
