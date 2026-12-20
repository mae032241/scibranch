"""One finite command in the original task container; no package installation."""
from __future__ import annotations

import argparse
import json
import math
import os
import selectors
import signal
import subprocess
import sys
import time

if __package__:
    from .process_guard import atomic_json, owned_descendants, reap_adopted, signal_owned, subreaper
else:
    from process_guard import atomic_json, owned_descendants, reap_adopted, signal_owned, subreaper


MAX_OUTPUT = 128 * 1024
_STOP = False


def request_stop(_number, _frame):
    global _STOP
    _STOP = True


def execute(command, seconds, deadline):
    selector = child = None
    output = dict(stdout=bytearray(), stderr=bytearray())
    truncated = dict(stdout=False, stderr=False)
    reason, cleanup, stopping = "exited", False, None
    returncode = None
    registered = False
    try:
        subreaper()
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, request_stop)
        remaining = min(seconds, deadline - time.time()) if deadline is not None else seconds
        cutoff = time.monotonic() + max(0.0, remaining)
        selector = selectors.DefaultSelector()
        if deadline is not None and time.time() >= deadline:
            return dict(returncode=None, reason="deadline", cleanup_confirmed=True, stdout="", stderr="")
        child = subprocess.Popen(["/bin/sh", "-lc", command], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        for name in output:
            stream = getattr(child, name)
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        registered = True
        while True:
            returncode = child.poll()
            # Draining a late pipe cannot turn an observed exit into a timeout
            # or change the stop request that initiated cleanup.
            if stopping is None and returncode is None:
                if _STOP:
                    reason = "cancelled"
                elif ((deadline is not None and time.time() >= deadline)
                        or time.monotonic() >= cutoff):
                    reason = "timeout"
            if reason != "exited" or returncode is not None:
                if stopping is None:
                    stopping = time.monotonic()
                members = owned_descendants()
                signal_owned(members, signal.SIGTERM if time.monotonic() - stopping < .3 else signal.SIGKILL)
                if returncode is not None and reap_adopted() and not members and not selector.get_map():
                    cleanup = True
                    break
                # Keep draining through both three-second cleanup windows.
                if time.monotonic() - stopping >= 6:
                    break
            for key, _ in selector.select(.04):
                raw = os.read(key.fileobj.fileno(), 65536)
                if not raw:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    continue
                name = key.data
                kept = raw[:max(0, MAX_OUTPUT - len(output[name]))]
                output[name].extend(kept)
                truncated[name] |= len(kept) != len(raw)
    except BaseException as error:
        if child is not None:
            until = time.monotonic() + 3
            while time.monotonic() < until:
                members = owned_descendants()
                signal_owned(members, signal.SIGKILL)
                returncode = child.poll()
                if returncode is not None and reap_adopted() and not members:
                    break
                time.sleep(.04)
        if registered or not isinstance(error, (OSError, ValueError, subprocess.SubprocessError)):
            raise
        # A registration fault leaves pipe EOF unobserved even after reaping.
        return dict(returncode=returncode, reason="supervisor_error",
            cleanup_confirmed=child is None, child_started=child is not None,
            error_type=type(error).__name__, errno=getattr(error, "errno", None),
            error=error.strerror if isinstance(error, OSError) else str(error), stdout="", stderr="")
    finally:
        if selector is not None:
            selector.close()
        if child is not None:
            for name in output:
                stream = getattr(child, name)
                if not stream.closed:
                    stream.close()
    return dict(returncode=returncode if cleanup else None, reason=reason if cleanup else "cleanup_unconfirmed",
        cleanup_confirmed=cleanup, stdout=output["stdout"].decode(errors="replace"),
        stderr=output["stderr"].decode(errors="replace"), output_truncated=truncated)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--deadline-epoch", type=float)
    parser.add_argument("--timeout-seconds", type=float, required=True)
    parser.add_argument("--command", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--call-id", required=True)
    args = parser.parse_args()
    if ((args.deadline_epoch is not None and not math.isfinite(args.deadline_epoch))
            or not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0):
        parser.error("a finite positive command timeout and finite deadline when supplied are required")
    result = execute(args.command, args.timeout_seconds, args.deadline_epoch)
    terminal = {key: result[key] for key in ("cleanup_confirmed", "returncode", "reason",
        "child_started", "error_type", "errno", "error") if key in result}
    atomic_json(args.receipt, dict(call_id=args.call_id, finished_at=time.time(), **terminal))
    if result["reason"] == "supervisor_error" and not result["cleanup_confirmed"]:
        print(f"{result['error_type']} (errno {result['errno']}): {result['error']}", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0 if result["cleanup_confirmed"] else 125


if __name__ == "__main__":
    raise SystemExit(main())
