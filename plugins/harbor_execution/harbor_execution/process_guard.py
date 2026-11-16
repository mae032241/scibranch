"""Native-process lifecycle instrumentation, with an optional overall deadline.

The Linux descendant helpers follow the repository's existing standard-library
runner lifecycle. Only /proc process metadata is enumerated; task files are not.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import time


MAX_PROCESSES = 32768
MAX_LOG_BYTES = 256 * 1024 * 1024
MAX_EVENT_BYTES = 4 * 1024 * 1024
COMMAND_MAX_SECONDS = 900.0
_STOP = False


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + ".part")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream, allow_nan=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def process_identity(pid):
    fields = Path("/proc/%s/stat" % pid).read_text().rsplit(")", 1)[1].split()
    return dict(pid=int(pid), start_ticks=int(fields[19]), ppid=int(fields[1]),
                state=fields[0], boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())


def process_matches(expected):
    try:
        current = process_identity(expected["pid"])
        return all(current[key] == expected[key] for key in ("start_ticks", "boot_id")) and current["state"] != "Z"
    except (OSError, ValueError, KeyError, IndexError):
        return False


def subreaper():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "native descendant ownership unavailable")


def owned_descendants():
    snapshot = {}
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            if len(snapshot) >= MAX_PROCESSES:
                raise RuntimeError("native process snapshot exceeds its count bound")
            try:
                item = process_identity(int(entry.name))
                snapshot[item["pid"]] = item
            except (OSError, ValueError, IndexError):
                continue
    owned = {os.getpid()}
    while True:
        expanded = owned | {pid for pid, item in snapshot.items() if item["ppid"] in owned}
        if expanded == owned:
            break
        owned = expanded
    return [snapshot[pid] for pid in owned if pid != os.getpid() and snapshot[pid]["state"] != "Z"]


def signal_owned(items, number):
    for item in items:
        if process_matches(item):
            try:
                os.kill(item["pid"], number)
            except ProcessLookupError:
                pass


def reap_adopted():
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if not pid:
            return


def request_stop(_number, _frame):
    global _STOP
    _STOP = True


class UsageMeter:
    """Only completed native-turn usage has established additive semantics."""

    def __init__(self, path, *, token_target):
        self.path = Path(path) if path else None
        self.token_target = token_target
        self.pending = b""
        self.events = 0
        self.total = dict(input_tokens=0, cached_input_tokens=0, output_tokens=0)
        self.dropped_event_bytes = False
        self.publish()

    def feed(self, block):
        self.pending += block
        while b"\n" in self.pending:
            line, self.pending = self.pending.split(b"\n", 1)
            if len(line) > MAX_EVENT_BYTES:
                self.dropped_event_bytes = True
                continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or event.get("type") != "turn.completed":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0 for key in self.total):
                continue
            self.events += 1
            for key in self.total:
                self.total[key] += usage[key]
            self.publish()
        if len(self.pending) > MAX_EVENT_BYTES:
            self.pending = b""
            self.dropped_event_bytes = True

    def publish(self, *, terminal=False):
        if self.path is None:
            return
        known = self.total if self.events else {key: None for key in self.total}
        atomic_json(self.path, dict(observed_usage=known, completed_usage_events=self.events,
            observed_total_tokens=(self.total["input_tokens"] + self.total["output_tokens"]) if self.events else None,
            input_includes_cached_tokens=True, token_target=self.token_target,
            token_target_enforcement="soft_observed" if self.token_target is not None else "none",
            live_usage_available=self.events > 0, terminal=terminal, updated_at=time.time(),
            discarded_oversized_json_event=self.dropped_event_bytes))


def supervise(args, argv):
    subreaper()
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, request_stop)
    started = time.time()
    cutoff = (time.monotonic() + max(0.0, args.deadline_epoch - started)
        if args.deadline_epoch is not None else None)
    meter = UsageMeter(args.meter, token_target=args.token_target)
    selector = selectors.DefaultSelector()
    streams = {}
    sizes = dict(stdout=0, stderr=0)
    child = None
    reason, returncode, cleanup = "deadline", None, True
    cleanup_started = None
    try:
        for name in sizes:
            descriptor = os.open(getattr(args, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            streams[name] = os.fdopen(descriptor, "wb")
        if args.deadline_epoch is None or started < args.deadline_epoch:
            with open(args.stdin, "rb") as prompt:
                child = subprocess.Popen(argv, stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=args.cwd, start_new_session=True, close_fds=True)
            reason, cleanup = "exited", False
            for name in sizes:
                stream = getattr(child, name)
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            while True:
                returncode = child.poll()
                if _STOP:
                    reason = "cancelled"
                elif args.deadline_epoch is not None and (
                        time.time() >= args.deadline_epoch or time.monotonic() >= cutoff):
                    reason = "deadline"
                if reason != "exited" or returncode is not None:
                    if cleanup_started is None:
                        cleanup_started = time.monotonic()
                    members = owned_descendants()
                    signal_owned(members, signal.SIGTERM if time.monotonic() - cleanup_started < 1 else signal.SIGKILL)
                    if returncode is not None:
                        reap_adopted()
                    if not members and returncode is not None and not selector.get_map():
                        cleanup = True
                        break
                    if time.monotonic() - cleanup_started > 8:
                        break
                for key, _ in selector.select(.04):
                    block = os.read(key.fileobj.fileno(), 65536)
                    if not block:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    name = key.data
                    keep = block[:max(0, MAX_LOG_BYTES - sizes[name])]
                    streams[name].write(keep)
                    streams[name].flush()
                    sizes[name] += len(keep)
                    if name == "stdout":
                        meter.feed(keep)
                    if len(keep) != len(block):
                        reason = "log_limit"
    except BaseException:
        reason = "supervisor_error"
        raise
    finally:
        if child is not None and not cleanup:
            until = time.monotonic() + 8
            while time.monotonic() < until:
                members = owned_descendants()
                signal_owned(members, signal.SIGKILL)
                returncode = child.poll()
                if returncode is not None:
                    reap_adopted()
                if not members and returncode is not None:
                    cleanup = True
                    break
                time.sleep(.04)
        selector.close()
        for stream in streams.values():
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
        meter.publish(terminal=True)
        atomic_json(args.receipt, dict(reason=reason, returncode=returncode,
            cleanup_confirmed=cleanup, started_at=started, finished_at=time.time(),
            deadline_epoch=args.deadline_epoch, log_bytes=sizes, native_argv=argv,
            token_target=args.token_target,
            home_preserved=True, codex_home_preserved=True))
    return returncode if reason == "exited" and cleanup and returncode is not None else 124


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--deadline-epoch", type=float)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--stdout", required=True)
    parser.add_argument("--stderr", required=True)
    parser.add_argument("--stdin", required=True)
    parser.add_argument("--meter")
    parser.add_argument("--token-target", type=float)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if (not argv or (args.deadline_epoch is not None and not math.isfinite(args.deadline_epoch))
            or (args.token_target is not None and (
                not math.isfinite(args.token_target) or args.token_target <= 0))):
        parser.error("an explicit command and finite deadline / positive token target when supplied are required")
    return supervise(args, argv)


if __name__ == "__main__":
    raise SystemExit(main())
