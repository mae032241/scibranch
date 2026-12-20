"""Host CLI supervisor using the shared Harbor process guard."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import signal
import subprocess
import time

from scidiscovery.research_loop import host_clock

if __package__:
    from .process_guard import atomic_json, host_children, poll_session, session_exited, stop_after_error
else:
    from process_guard import atomic_json, host_children, poll_session, session_exited, stop_after_error

_STOP = False


def _request_stop(_number, _frame):
    global _STOP
    _STOP = True


def supervise(argv, deadline_epoch, receipt, *, deadline_boottime=None, boot_id=None):
    children = host_children()
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, _request_stop)
    started = time.time()
    if deadline_boottime is not None:
        if host_clock.boot_id() != boot_id:
            raise ValueError('original host deadline boot identity differs')
        clock = host_clock.boottime
        cutoff = deadline_boottime
    else:
        clock = time.monotonic
        cutoff = None if deadline_epoch is None else clock() + max(0., deadline_epoch - started)
    process = None
    reason, returncode, cleanup = "deadline", None, True
    if cutoff is None or clock() < cutoff:
        process = subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL)
        reason, cleanup = "exited", False
    try:
        while process is not None:
            children.observe()
            if session_exited(process):
                break
            expired = cutoff is not None and (clock() >= cutoff or (
                deadline_boottime is None and time.time() >= deadline_epoch))
            if _STOP or expired:
                reason = "cancelled" if _STOP else "deadline"
                break
            time.sleep(.05)
        stop_started = time.monotonic()
        while process is not None and time.monotonic() - stop_started < 8:
            number = signal.SIGTERM if time.monotonic() - stop_started < 2 else signal.SIGKILL
            returncode = poll_session(process, number)
            if children.stop(process, number):
                cleanup = True
                break
            time.sleep(.05)
    except BaseException as error:
        reason = "supervisor_error"
        if process is not None:
            try:
                stop_after_error(process, children)
            except Exception as cleanup_error:
                raise error from cleanup_error
            finally:
                returncode = process.returncode
        raise
    finally:
        atomic_json(receipt, {"reason": reason, "returncode": returncode,
            "cleanup_confirmed": cleanup, "started_at": started,
            "finished_at": time.time()})
    return returncode if reason == "exited" and cleanup and returncode is not None else 124


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--deadline-epoch", type=float)
    parser.add_argument("--deadline-boottime", type=float)
    parser.add_argument("--boot-id")
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not argv or (args.deadline_epoch is not None and (
            not math.isfinite(args.deadline_epoch) or args.deadline_epoch <= 0)):
        parser.error("a command and, when supplied, finite positive original deadline are required")
    if ((args.deadline_boottime is None) != (args.boot_id is None)
            or args.deadline_boottime is not None and (
                not math.isfinite(args.deadline_boottime) or args.deadline_boottime <= 0
                or args.deadline_epoch is not None or not args.boot_id)):
        parser.error('boot deadline requires a finite positive cutoff and exact boot ID, without epoch deadline')
    return supervise(argv, args.deadline_epoch, args.receipt,
        deadline_boottime=args.deadline_boottime, boot_id=args.boot_id)


if __name__ == "__main__":
    raise SystemExit(main())
