"""Darwin peer identity. This does not provide Linux subreaper ownership."""
import errno
import os

import psutil


def snapshot(pid: int) -> dict:
    if pid <= 0:
        raise ValueError("Expected a positive PID")
    try:
        process = psutil.Process(pid)
        start = process.create_time()
        pgid, sid = os.getpgid(pid), os.getsid(pid)
        parent, status = process.ppid(), process.status()
        # A new object avoids psutil's cached birth time after PID reuse.
        if psutil.Process(pid).create_time() != start:
            raise ProcessLookupError(errno.ESRCH, "Process exited or PID reused", pid)
    except psutil.NoSuchProcess as error:
        raise ProcessLookupError(errno.ESRCH, "Process exited or PID reused", pid) from error
    except psutil.Error as error:
        raise OSError(f"Cannot establish process identity for {pid}") from error
    state = {psutil.STATUS_ZOMBIE: 'Z', psutil.STATUS_DEAD: 'X',
             psutil.STATUS_RUNNING: 'R', psutil.STATUS_SLEEPING: 'S',
             psutil.STATUS_IDLE: 'I', psutil.STATUS_STOPPED: 'T'}.get(status)
    if not state:
        raise ValueError(f"Unknown Darwin process state: {status}")
    return dict(pid=pid, start_ticks=round(start * 1_000_000), pgid=pgid,
                sid=sid, ppid=parent, state=state)


def group_absent(pgid: int) -> bool:
    """Only ESRCH proves absence. Signal zero has no effect on the group."""
    if pgid <= 1:
        raise ValueError("Expected a detached process group")
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


def owns_child(pid: int) -> bool:
    """Check child ownership without reaping a group leader that already exited.

    The caller is the sole waiter. Darwin exposes waitid in libc but not os.
    WNOWAIT keeps the child's PID reserved until Popen.wait() reaps it.
    """
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    info = ctypes.create_string_buffer(512)  # opaque siginfo_t, never interpreted
    return libc.waitid(os.P_PID, pid, info, os.WEXITED | os.WNOHANG | os.WNOWAIT) == 0
