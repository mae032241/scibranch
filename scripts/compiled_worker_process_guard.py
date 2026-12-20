"""Bound one local compiled Worker process tree and forward termination signals."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple


MEMORY_LIMIT_EXIT_CODE = 86


class ProcessIdentity(NamedTuple):
    pid: int
    boot_id: str
    start_ticks: int


class _ProcessRecord(NamedTuple):
    identity: ProcessIdentity
    parent_pid: int
    resident_kib: int | None  # Darwin defers task inspection until membership is known.
    process_group: int
    session: int


def _boot_id() -> str:
    if sys.platform == "darwin":
        from scidiscovery.research_loop.host_clock import boot_id
        return boot_id()
    return Path("/proc/sys/kernel/random/boot_id").read_text("utf-8").strip()


def _darwin_record(pid: int, boot_id: str) -> _ProcessRecord | None:
    import psutil
    from scidiscovery.research_loop.darwin_process import start_ticks

    try:
        peer = psutil.Process(pid)
        started = start_ticks(peer)
        parent = peer.ppid()
        try:
            group, session = os.getpgid(pid), os.getsid(pid)
            rss = None
        except (ProcessLookupError, psutil.ZombieProcess):
            if peer.status() != psutil.STATUS_ZOMBIE:
                return None
            # Darwin loses group metadata on exit. A zombie cannot consume RSS.
            group, session, rss = -1, -1, 0
        if start_ticks(psutil.Process(pid)) != started:
            return None
        return _ProcessRecord(ProcessIdentity(pid, boot_id, started),
                              parent, rss, group, session)
    except (psutil.NoSuchProcess, ProcessLookupError):
        return None


def _darwin_rss_kib(identity: ProcessIdentity) -> int:
    """Read only a selected peer. A recycled PID must not contribute to the sample."""
    import psutil
    from scidiscovery.research_loop.darwin_process import start_ticks

    try:
        peer = psutil.Process(identity.pid)
        if start_ticks(peer) != identity.start_ticks:
            return 0
        rss = peer.memory_info().rss // 1024
        if start_ticks(psutil.Process(identity.pid)) != identity.start_ticks:
            return 0
        return rss
    except (psutil.NoSuchProcess, ProcessLookupError):
        # Includes ZombieProcess. AccessDenied on a live owned peer must propagate.
        return 0


def _darwin_table(boot: str) -> dict[int, _ProcessRecord]:
    import psutil

    table = {}
    for pid in psutil.pids():
        if pid <= 0:
            continue
        # Darwin restricts task inspection across users. Test children inherit
        # the supervisor's credentials. Do not hide same-user sampling errors.
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            continue
        record = _darwin_record(pid, boot)
        if record:
            table[pid] = record
    if os.getpid() not in table:
        raise PermissionError("Darwin process snapshot excludes the supervisor")
    return table


def _preflight_sampler() -> None:
    if sys.platform == "darwin":
        table = _process_table()
        _darwin_rss_kib(table[os.getpid()].identity)


def _process_record(pid: int, boot_id: str) -> _ProcessRecord | None:
    if sys.platform == "darwin":
        return _darwin_record(pid, boot_id)
    try:
        # comm may contain spaces and parentheses; stat fields follow its final ')'.
        fields = Path(f"/proc/{pid}/stat").read_text("utf-8").rsplit(")", 1)[1].split()
        return _ProcessRecord(
            ProcessIdentity(pid, boot_id, int(fields[19])),
            int(fields[1]), int(fields[21]) * os.sysconf("SC_PAGE_SIZE") // 1024,
            int(fields[2]), int(fields[3]),
        )
    except (OSError, ValueError, IndexError):
        return None


def _process_identity(pid: int) -> ProcessIdentity | None:
    boot_id = _boot_id()
    record = _process_record(pid, boot_id)
    return record.identity if record else None


def _process_table() -> dict[int, _ProcessRecord]:
    """Return identities, parents and resident KiB from the current process snapshot."""

    boot_id = _boot_id()
    if sys.platform == "darwin":
        return _darwin_table(boot_id)
    table = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            record = _process_record(int(entry.name), boot_id)
            if record is not None:
                table[record.identity.pid] = record
    return table


def _descendant_rss_kib(owned: set[ProcessIdentity], *, diagnostic: dict | None = None) -> tuple[set[ProcessIdentity], int]:
    return _tree_sample(_process_table(), owned, diagnostic)


def _observed_members(owned: set[ProcessIdentity]) -> set[ProcessIdentity]:
    """Reaping and cleanup must still work when memory inspection is denied."""
    table = _process_table()
    if sys.platform == "darwin":
        _restore_owned_rows(table, owned, sampling=False)
    return _tree_members(table, owned)


def _linked_member(owner, member):
    if member.identity.start_ticks >= owner.identity.start_ticks:
        return True
    if sys.platform != "darwin":
        return False
    # Darwin birth times can run backwards across a clock adjustment. Only
    # for inverted edges reached from an owned root, check the member's
    # current link, then prove the owner still has the snapshot identity.
    current = _process_record(member.identity.pid, _boot_id())
    if current is None or current.identity != member.identity:
        return False
    pid = owner.identity.pid
    same_parent = member.parent_pid == current.parent_pid == pid
    same_group = (owner.process_group == owner.session == pid
                  and member.process_group == member.session == pid
                  and current.process_group == current.session == pid)
    return (same_parent or same_group) and _process_identity(pid) == owner.identity


def _tree_members(table, owned):
    children: dict[int, list[int]] = {}
    for pid, record in table.items():
        if record.parent_pid in table:
            children.setdefault(record.parent_pid, []).append(pid)
    descendants: set[int] = set()
    # Observed descendants remain roots after reparenting. Reused PIDs never do.
    pending = [identity.pid for identity in tuple(owned)
               if identity.pid in table and table[identity.pid].identity == identity]
    # An unreaped original session leader also anchors ordinary children that
    # reparented before this sample. A recycled leader cannot anchor a group.
    for pid in tuple(pending):
        leader = table[pid]
        if leader.process_group == pid and leader.session == pid:
            pending.extend(member for member, record in table.items()
                           if record.process_group == pid and record.session == pid
                           and record.parent_pid != pid
                           and _linked_member(leader, record))
    while pending:
        pid = pending.pop()
        if pid in descendants:
            continue
        descendants.add(pid)
        pending.extend(child for child in children.get(pid, ())
                       if child not in descendants and _linked_member(table[pid], table[child]))
    return {table[pid].identity for pid in descendants}


def _restore_owned_rows(table, owned, *, sampling):
    # Keep a confirmed zombie as an anchor for children still in the table.
    # A missing live row is not evidence of zero RSS, but can anchor cleanup.
    for identity in tuple(owned):
        if identity.pid in table:
            continue
        row = _process_record(identity.pid, _boot_id())
        if row is None or row.identity != identity:
            continue
        if sampling and row.resident_kib != 0:
            raise PermissionError(f"Darwin process snapshot excludes an owned process (pid={identity.pid})")
        table[identity.pid] = row


def _tree_sample(table, owned, diagnostic=None):
    if sys.platform == "darwin":
        _restore_owned_rows(table, owned, sampling=True)
    members = _tree_members(table, owned)
    samples = []
    for identity in members:
        row = table[identity.pid]
        if row.resident_kib is None:
            row = row._replace(resident_kib=_darwin_rss_kib(identity))
        samples.append(row)
    total = sum(row.resident_kib for row in samples)
    if diagnostic is not None:
        ordered = sorted(samples, key=lambda item: (-item.resident_kib, item.identity.pid))
        diagnostic.clear()
        diagnostic.update(sampled_at_unix=time.time(), observed_tree_rss_kib=total,
            process_count=len(ordered), omitted_count=max(0, len(ordered)-16),
            processes=[dict(pid=item.identity.pid, boot_id=item.identity.boot_id, start_ticks=item.identity.start_ticks,
                parent_pid=item.parent_pid, resident_kib=item.resident_kib, process_group=item.process_group,
                session=item.session) for item in ordered[:16]],
            limitation='One process table pass of identity-bound observed descendants; sampled RSS is not a hard quota or inferred scientific call membership.')
    return members, total


def _poll_process(process: subprocess.Popen, observed: set[ProcessIdentity]) -> int | None:
    """Observe the original leader's group before reaping releases its PID."""
    if process.returncode is None:
        if sys.platform == "darwin":
            import psutil
            try:
                if psutil.Process(process.pid).status() != psutil.STATUS_ZOMBIE:
                    return None
            except psutil.NoSuchProcess:
                return process.poll()
            # Both launch paths use start_new_session. While this direct child
            # remains unreaped, its numeric session ID cannot be reused.
            table = _process_table()
            _restore_owned_rows(table, observed, sampling=False)
            leader = table.get(process.pid)
            if leader and leader.identity in observed:
                # A wall-clock rollback can put a later child's birth time
                # before the leader's. The unreaped session is authoritative.
                observed.update(r.identity for r in table.values()
                                if r.session == process.pid and r.identity.boot_id == leader.identity.boot_id)
            descendants = _tree_members(table, observed)
        else:
            exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if exited is None:
                return None
            descendants = _observed_members(observed)
        observed.update(descendants)
    return process.poll()


def _wait_process(
    process: subprocess.Popen, observed: set[ProcessIdentity], timeout: float | None = None,
) -> int:
    """Every reap path observes the original leader before releasing its PID."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        return_code = _poll_process(process, observed)
        if return_code is not None:
            return return_code
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(.01 if deadline is None else min(.01, max(0., deadline - time.monotonic())))


def _signal_processes(identities: set[ProcessIdentity], signum: int) -> None:
    # Never signal a numeric group after its leader exits: that PGID can be reused.
    for identity in sorted(identities, reverse=True):
        if _process_identity(identity.pid) != identity:
            continue
        try:
            os.kill(identity.pid, signum)
        except ProcessLookupError:
            pass


def _cleanup_after_root_exit(observed: set[ProcessIdentity]) -> None:
    """Do not let observed background descendants outlive one completed Worker."""

    descendants = _observed_members(observed)
    observed.update(descendants)
    _signal_processes(observed, signal.SIGTERM)
    time.sleep(0.05)
    descendants = _observed_members(observed)
    observed.update(descendants)
    _signal_processes(observed, signal.SIGKILL)


def run_process_group(
    command: list[str],
    environment: dict[str, str],
    *,
    aggregate_memory_limit_mib: int,
    sample_interval_seconds: float = 0.1,
) -> tuple[int, int, bool]:
    """Run one process tree.

    Returns ``(exit_code, peak_tree_rss_kib, memory_limit_exceeded)``.  The
    process sampler is a trusted-local emergency brake, not an OS isolation
    boundary; production backends still need a cgroup or equivalent.
    """

    if aggregate_memory_limit_mib <= 0:
        raise ValueError("aggregate memory limit must be positive")
    if sample_interval_seconds <= 0:
        raise ValueError("sample interval must be positive")
    _preflight_sampler()
    process = subprocess.Popen(command, env=environment, start_new_session=True)
    memory_limit_kib = aggregate_memory_limit_mib * 1024
    peak_rss_kib = 0
    memory_limit_exceeded = False
    termination_started: float | None = None
    previous: dict[int, Any] = {}
    identity = _process_identity(process.pid)
    observed: set[ProcessIdentity] = {identity} if identity else set()

    def forward(signum: int, _frame: Any) -> None:
        nonlocal termination_started
        if process.returncode is not None:
            return
        descendants = _observed_members(observed)
        observed.update(descendants)
        if termination_started is None:
            termination_started = time.monotonic()
            _signal_processes(observed, signum)
        else:
            _signal_processes(observed, signal.SIGKILL)

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        previous[signum] = signal.signal(signum, forward)
    try:
        while True:
            descendants, resident_kib = _descendant_rss_kib(observed)
            observed.update(descendants)
            peak_rss_kib = max(peak_rss_kib, resident_kib)
            if resident_kib > memory_limit_kib:
                memory_limit_exceeded = True
                _signal_processes(observed, signal.SIGKILL)
                _wait_process(process, observed)
                _cleanup_after_root_exit(observed)
                return MEMORY_LIMIT_EXIT_CODE, peak_rss_kib, True
            return_code = _poll_process(process, observed)
            if return_code is not None:
                _cleanup_after_root_exit(observed)
                return return_code, peak_rss_kib, memory_limit_exceeded
            if (
                termination_started is not None
                and time.monotonic() - termination_started >= 5
            ):
                descendants = _observed_members(observed)
                observed.update(descendants)
                _signal_processes(observed, signal.SIGKILL)
            time.sleep(sample_interval_seconds)
    finally:
        if process.returncode is None:
            descendants = _observed_members(observed)
            observed.update(descendants)
            _signal_processes(observed, signal.SIGTERM)
            try:
                _wait_process(process, observed, timeout=5)
            except subprocess.TimeoutExpired:
                descendants = _observed_members(observed)
                observed.update(descendants)
                _signal_processes(observed, signal.SIGKILL)
                _wait_process(process, observed)
            _cleanup_after_root_exit(observed)
        for signum, handler in previous.items():
            signal.signal(signum, handler)


__all__ = ["MEMORY_LIMIT_EXIT_CODE", "run_process_group"]
