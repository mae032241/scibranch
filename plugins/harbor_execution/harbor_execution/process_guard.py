"""Native-process lifecycle instrumentation, with an optional overall deadline.

Linux also copies this module into task containers without host dependencies.
Darwin supervision is restricted to the host and observes process metadata.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import time


MAX_PROCESSES = 32768
MAX_LOG_BYTES = 256 * 1024 * 1024
MAX_EVENT_BYTES = 4 * 1024 * 1024
COMMAND_MAX_SECONDS = 900.0
_STOP = False


def atomic_json(path, value):
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, allow_nan=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


async def finish_cleanup(operation):
    """Keep the same cleanup task alive through repeated caller cancellation."""
    task = asyncio.create_task(operation)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancelled = error
    result = task.result()
    if cancelled is not None:
        raise cancelled
    return result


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
    ctypes.set_errno(0)
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno() or None, "native descendant ownership unavailable")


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
    """Return false if a live adopted child still exists despite a quiet snapshot."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if not pid:
            return False


async def stop_transport(process):
    """Stop one detached asyncio command after a transport failure."""
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if sys.platform != 'darwin':
            raise
        # A zombie-only group can deny signals before the child watcher
        # publishes its status. The direct child may already be gone too.
        try:
            process.kill()
        except ProcessLookupError:
            pass
    try:
        # A pipe retained by a descendant can delay asyncio's wait callback.
        await asyncio.wait_for(process.wait(), timeout=3)
    except asyncio.TimeoutError:
        print("Host transport cleanup unconfirmed after kill", file=sys.stderr)


def session_exited(process):
    if sys.platform != 'darwin':
        return process.poll() is not None
    from scidiscovery.research_loop.darwin_process import _child_status
    return process.returncode is not None or _child_status(process.pid) == signal.SIGCHLD


def poll_session(process, number):
    if sys.platform != 'darwin':
        return process.poll()
    if number == signal.SIGKILL:
        from scidiscovery.research_loop.darwin_process import poll_session as poll
        return poll(process)
    if process.returncode is not None or not session_exited(process):
        return process.returncode
    # WNOWAIT pins the exited leader while residual group members get the
    # supervisor's normal TERM interval. Never target the group after wait().
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        # A lone zombie can return EPERM. stop() must still prove absence.
        return process.wait()
    return None


def stop_after_error(process, children):
    """The sole waiter must try both the owned session and retained peers."""
    try:
        if process.returncode is None:
            if sys.platform == 'darwin':
                from scidiscovery.research_loop.darwin_process import owns_child
                if not owns_child(process.pid):
                    return
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                process.kill()
            process.wait(timeout=3)
    finally:
        until = time.monotonic() + 3
        while not children.stop(process, signal.SIGKILL) and time.monotonic() < until:
            time.sleep(.05)


class LinuxChildren:
    def __init__(self):
        subreaper()

    def observe(self):
        pass  # Linux adopts orphaned descendants even between samples.

    def stop(self, child, number):
        members = owned_descendants()
        if members:
            signal_owned(members, number)
        return child.returncode is not None and reap_adopted() and not members


class DarwinChildren:
    """One dedicated supervisor, one detached launch. No Linux adoption claim."""

    def __init__(self):
        import psutil
        self.owner = psutil.Process()
        self.peers = set()
        self.owner.children()  # Require process visibility before launching anything.
        self.next_sample = 0.

    def observe(self, *, force=False):
        import psutil
        now = time.monotonic()
        if not force and now < self.next_sample:
            return
        self.next_sample = now + .25
        # Process objects retain birth time and recheck it before signalling.
        # Retain observed children even if an intermediate parent exits.
        complete = True
        try:
            visible = set(self.owner.children(recursive=True))
        except psutil.AccessDenied:
            visible = set()
            complete = False
        # A process reparented to launchd can still spawn its own detached
        # workers. Follow only retained, birth-checked peers missing from this
        # snapshot. One recursive scan already covers their visible descendants.
        for peer in self.peers:
            if peer in visible:
                continue
            try:
                if peer.is_running():
                    visible.update(peer.children(recursive=True))
            except psutil.NoSuchProcess:
                pass
            except psutil.AccessDenied:
                complete = False
        self.peers.update(visible)
        if len(self.peers) > MAX_PROCESSES:
            raise RuntimeError("native process snapshot exceeds its count bound")
        for peer in tuple(self.peers):
            try:
                if not peer.is_running() or peer.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    self.peers.discard(peer)
            except psutil.NoSuchProcess:
                self.peers.discard(peer)
            except psutil.AccessDenied:
                pass  # Keep the observed peer until it is known to have stopped.
        return complete

    def stop(self, child, number):
        import psutil
        from scidiscovery.research_loop.darwin_process import group_absent, owns_child
        # A persistent snapshot failure must not strand known detached peers.
        try:
            observed = self.observe(force=True)
        finally:
            for peer in self.peers:
                try:
                    peer.send_signal(number)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass  # The next observation must confirm disappearance.
        if not observed and child.returncode is None and owns_child(child.pid):
            # The first scan can fail before even the leader was recorded.
            try:
                os.killpg(child.pid, number)
            except (ProcessLookupError, PermissionError):
                pass  # Still unconfirmed until a successful scan and group probe.
        # Never signal a stale numeric group after losing the leader.
        if not observed or child.returncode is None or self.peers:
            return False
        try:
            return group_absent(child.pid)
        except PermissionError:
            return False  # EPERM can outlast the leader. Only ESRCH proves absence.


def host_children():
    if sys.platform == 'darwin':
        return DarwinChildren()
    if sys.platform == 'linux':
        return LinuxChildren()
    raise RuntimeError('Harbor supervision requires a Linux or macOS host')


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
    started = time.time()
    cutoff = (time.monotonic() + max(0.0, args.deadline_epoch - started)
        if args.deadline_epoch is not None else None)

    def stop_reason():
        if _STOP:
            return "cancelled"
        if cutoff is not None and (time.time() >= args.deadline_epoch or time.monotonic() >= cutoff):
            return "deadline"
        return None

    meter = selector = None
    failure = {}
    streams = {}
    sizes = dict(stdout=0, stderr=0)
    log_truncated = False
    child = None
    reason, returncode, cleanup = "deadline", None, True
    cleanup_started = None
    try:
        children = host_children()
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, request_stop)
        meter = UsageMeter(args.meter, token_target=args.token_target)
        selector = selectors.DefaultSelector()
        for name in sizes:
            descriptor = os.open(getattr(args, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            streams[name] = os.fdopen(descriptor, "wb")
        reason = stop_reason()
        if reason is None:
            with open(args.stdin, "rb") as prompt:
                reason = stop_reason()
                if reason is None:
                    child = subprocess.Popen(argv, stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        cwd=args.cwd, start_new_session=True, close_fds=True)
        if child is not None:
            cleanup = False
            for name in sizes:
                stream = getattr(child, name)
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            while True:
                children.observe()
                # Once the leader exits or a stop is requested, draining
                # remaining pipes must not reclassify it as a late deadline.
                if cleanup_started is None:
                    if reason is None:
                        reason = "exited" if session_exited(child) else stop_reason()
                    if reason is not None:
                        cleanup_started = time.monotonic()
                if cleanup_started is not None:
                    number = signal.SIGTERM if time.monotonic() - cleanup_started < 1 else signal.SIGKILL
                    returncode = poll_session(child, number)
                    if children.stop(child, number) and not selector.get_map():
                        cleanup = True
                        break
                    # Keep draining and metering both pipes through the second
                    # eight-second kill window. Only EOF proves writer closure.
                    if time.monotonic() - cleanup_started > 16:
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
                        log_truncated = True
                        if cleanup_started is None:
                            reason = "log_limit"
    except BaseException as error:
        reason = "supervisor_error"
        failure["error_type"] = type(error).__name__
        if isinstance(error, OSError):
            failure["errno"] = error.errno
        if child is not None:
            cleanup = False
            try:
                stop_after_error(child, children)
            except Exception as cleanup_error:
                raise error from cleanup_error
            finally:
                returncode = child.returncode
        raise
    finally:
        if selector is not None:
            selector.close()
        if child is not None:
            # Popen owns both pipes even if selector registration failed.
            child.stdout.close()
            child.stderr.close()
        final_errors = []
        for stream in streams.values():
            try:
                with stream:
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError as error:
                final_errors.append(error)
                log_truncated = True
        if meter is not None:
            try:
                meter.publish(terminal=True)
            except (OSError, ValueError) as error:
                final_errors.append(error)
        if final_errors:
            original_failure = reason == "supervisor_error"
            failure["finalization_errors"] = [
                dict(error_type=type(error).__name__, errno=getattr(error, "errno", None))
                for error in final_errors]
            if not original_failure:
                reason = "supervisor_error"
                failure.update(failure["finalization_errors"][0])
        atomic_json(args.receipt, dict(reason=reason, returncode=returncode,
            cleanup_confirmed=cleanup, started_at=started, finished_at=time.time(),
            deadline_epoch=args.deadline_epoch, log_bytes=sizes, log_truncated=log_truncated, native_argv=argv,
            token_target=args.token_target, child_started=child is not None, **failure,
            home_preserved=True, codex_home_preserved=True))
        if final_errors and not original_failure:
            raise final_errors[0]
    return returncode if reason == "exited" and cleanup and not log_truncated and returncode is not None else 124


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
