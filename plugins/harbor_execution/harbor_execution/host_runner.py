"""Host CLI supervisor using the container runner's Linux process helpers."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import signal
import subprocess
import sys
import time

if __package__:
    from .runner import atomic_json, _subreaper, _owned_descendants, _signal_owned, _reap_adopted
else:
    from runner import atomic_json, _subreaper, _owned_descendants, _signal_owned, _reap_adopted

_STOP = False


def _request_stop(_number, _frame):
    global _STOP
    _STOP = True


def supervise(argv, deadline_epoch, receipt, *, deadline_boottime=None, boot_id=None):
    if sys.platform != "linux":
        raise RuntimeError("the host supervisor requires Linux")
    _subreaper()
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, _request_stop)
    started = time.time()
    if deadline_boottime is not None:
        if Path('/proc/sys/kernel/random/boot_id').read_text().strip() != boot_id:
            raise ValueError('original host deadline boot identity differs')
        clock = lambda: time.clock_gettime(time.CLOCK_BOOTTIME)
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
            returncode = process.poll()
            if returncode is not None:
                break
            expired = cutoff is not None and (clock() >= cutoff or (
                deadline_boottime is None and time.time() >= deadline_epoch))
            if _STOP or expired:
                reason = "cancelled" if _STOP else "deadline"
                break
            time.sleep(.05)
        stop_started = time.monotonic()
        while process is not None and time.monotonic() - stop_started < 8:
            returncode = process.poll()
            # Do not let generic adopted-child reaping consume Popen's status.
            if returncode is not None:
                _reap_adopted()
            observed = _owned_descendants()
            if not observed and returncode is not None:
                cleanup = True
                break
            number = signal.SIGTERM if time.monotonic() - stop_started < 2 else signal.SIGKILL
            _signal_owned(observed, number)
            time.sleep(.05)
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
