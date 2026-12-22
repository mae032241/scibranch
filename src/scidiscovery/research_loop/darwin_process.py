"""Darwin peer identity. This does not provide Linux subreaper ownership."""
import ctypes
import errno
import signal
import os
import time

import psutil


class ZombieWithoutGroup(ProcessLookupError):
    """A stable, exited PID with no group identity or signal authority."""


def start_ticks(process: psutil.Process) -> int:
    """Darwin kernel birth time in microseconds, shared with the RSS guard."""
    # psutil 6/7 capture the unadjusted timestamp for PID reuse detection
    # at construction. Public create_time() may apply a clock correction
    # relative to the observing interpreter's import time.
    _, started = process._ident
    if started is None:
        # Process construction can suppress AccessDenied.
        raise psutil.AccessDenied(process.pid)
    return round(started * 1_000_000)


def snapshot(pid: int, *, session_child=False) -> dict:
    """session_child is reserved for the sole waiter after start_new_session."""
    if pid <= 0:
        raise ValueError("Expected a positive PID")
    try:
        process = psutil.Process(pid)
        start = start_ticks(process)
        try:
            pgid, sid = os.getpgid(pid), os.getsid(pid)
        except ProcessLookupError:
            # Darwin hides both IDs once a child exits. Successful setsid at
            # launch fixes both to pid, but only until this owner reaps it.
            if not session_child:
                # An observer can establish exit but cannot reconstruct the
                # session. Do not wait on a peer or publish a partial identity.
                if process.status() == psutil.STATUS_ZOMBIE and start_ticks(psutil.Process(pid)) == start:
                    raise ZombieWithoutGroup(errno.ESRCH, "Zombie group identity unavailable", pid)
                raise
            if not wait_child_exit(pid):
                raise
            status = process.status()
            if status != psutil.STATUS_ZOMBIE:
                raise
            pgid = sid = pid
        else:
            status = process.status()
        parent = process.ppid()
        # A new object avoids psutil's cached birth time after PID reuse.
        if start_ticks(psutil.Process(pid)) != start:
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
    return dict(pid=pid, start_ticks=start, pgid=pgid,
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


def _child_status(pid):
    """waitid without reaping. A zero si_signo means no exit was reported."""
    libc = ctypes.CDLL(None, use_errno=True)
    info = ctypes.create_string_buffer(512)
    while libc.waitid(os.P_PID, pid, info, os.WEXITED | os.WNOHANG | os.WNOWAIT) != 0:
        error = ctypes.get_errno()
        if error != errno.EINTR:
            raise OSError(error, os.strerror(error))
    return ctypes.c_int.from_buffer(info).value


def wait_child_exit(pid):
    """Bridge Darwin's gap between loss of signal visibility and waitable exit.

    Only the sole waiter can use this. WNOWAIT keeps the group number pinned.
    """
    deadline = time.monotonic() + .1
    while _child_status(pid) != signal.SIGCHLD:
        if time.monotonic() >= deadline:
            return False
        time.sleep(.001)
    return True


def wait_group_absent(pgid, timeout=3):
    """After reaping, observe only. Neither EPERM nor leader exit proves absence."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if group_absent(pgid):
                return True
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
        if time.monotonic() >= deadline:
            return False
        time.sleep(.02)


def owns_child(pid: int) -> bool:
    try:
        _child_status(pid)
        return True
    except OSError:
        return False


def poll_session(child):
    """Sole waiter for a Popen started with start_new_session=True.

    Keep the leader unreaped until its residual group is stopped. In particular,
    a short-lived leader can exit before any descendant sample was taken.
    """
    if child.returncode is not None:
        return child.returncode
    if child.pid <= 1:
        raise ValueError('Expected a detached session leader')
    if _child_status(child.pid) != signal.SIGCHLD:
        return None
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # Darwin may report EPERM for a lone zombie. The caller still has
        # to prove group absence independently after reaping.
        pass
    return child.wait()
