"""Darwin peer identity. This does not provide Linux subreaper ownership."""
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
            raise ProcessLookupError(pid)
    except psutil.NoSuchProcess as error:
        raise ProcessLookupError(pid) from error
    except psutil.Error as error:
        raise OSError(f"Cannot establish process identity for {pid}") from error
    state = {psutil.STATUS_ZOMBIE: 'Z', psutil.STATUS_DEAD: 'X',
             psutil.STATUS_RUNNING: 'R', psutil.STATUS_SLEEPING: 'S',
             psutil.STATUS_IDLE: 'I', psutil.STATUS_STOPPED: 'T'}.get(status)
    if not state:
        raise ValueError(f"Unknown Darwin process state: {status}")
    return dict(pid=pid, start_ticks=round(start * 1_000_000), pgid=pgid,
                sid=sid, ppid=parent, state=state)
