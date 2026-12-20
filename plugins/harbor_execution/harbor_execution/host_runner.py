"""Host CLI supervisor using the shared Harbor process guard."""
from __future__ import annotations

import argparse
import math
import os
from pathlib import Path
import select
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


def _pump_log(stream):
    # The agent supplies a regular append-only run.log. Bound each turn so
    # even a continuously writing CLI cannot starve the deadline check.
    if stream is None or stream.closed:
        time.sleep(.05)
    elif select.select([stream], [], [], .05)[0]:
        block = os.read(stream.fileno(), 65536)
        if not block:
            stream.close()
        while block:
            block = block[os.write(1, block):]


def supervise(argv, deadline_epoch, receipt, *, deadline_boottime=None, boot_id=None, combined_log=False):
    started = time.time()
    process = None
    log = None
    reason, returncode, cleanup = "deadline", None, True
    failure = {}
    try:
        children = host_children()
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, _request_stop)
        if deadline_boottime is not None:
            if host_clock.boot_id() != boot_id:
                raise ValueError('original host deadline boot identity differs')
            clock = host_clock.boottime
            cutoff = deadline_boottime
        else:
            clock = time.monotonic
            cutoff = None if deadline_epoch is None else clock() + max(0., deadline_epoch - started)

        def expired():
            return cutoff is not None and (clock() >= cutoff or (
                deadline_boottime is None and time.time() >= deadline_epoch))

        if _STOP:
            reason = "cancelled"
        elif not expired():
            process = subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if combined_log else None, stderr=subprocess.STDOUT if combined_log else None)
            if combined_log:
                log = process.stdout
            reason, cleanup = "exited", False
        while process is not None:
            children.observe()
            if session_exited(process):
                break
            if _STOP or expired():
                reason = "cancelled" if _STOP else "deadline"
                break
            _pump_log(log)
        stop_started = time.monotonic()
        while process is not None and time.monotonic() - stop_started < 8:
            number = signal.SIGTERM if time.monotonic() - stop_started < 2 else signal.SIGKILL
            returncode = poll_session(process, number)
            # A detached peer missed between Darwin samples may still hold
            # either log descriptor. EOF is necessary, never proof on its own.
            if children.stop(process, number) and (log is None or log.closed):
                cleanup = True
                break
            _pump_log(log)
    except BaseException as error:
        reason = "supervisor_error"
        failure["error_type"] = type(error).__name__
        if isinstance(error, OSError):
            failure["errno"] = error.errno
        if process is not None:
            try:
                stop_after_error(process, children)
            except Exception as cleanup_error:
                raise error from cleanup_error
            finally:
                returncode = process.returncode
        raise
    finally:
        if log is not None:
            log.close()
        atomic_json(receipt, {"reason": reason, "returncode": returncode,
            "cleanup_confirmed": cleanup, "started_at": started,
            "child_started": process is not None, "finished_at": time.time(), **failure})
    return returncode if reason == "exited" and cleanup and returncode is not None else 124


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--deadline-epoch", type=float)
    parser.add_argument("--deadline-boottime", type=float)
    parser.add_argument("--boot-id")
    parser.add_argument("--combined-log", action="store_true", help="forward both streams to the agent's run.log")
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
        deadline_boottime=args.deadline_boottime, boot_id=args.boot_id, combined_log=args.combined_log)


if __name__ == "__main__":
    raise SystemExit(main())
