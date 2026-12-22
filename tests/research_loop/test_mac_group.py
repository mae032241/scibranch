import sys

import pytest

from scidiscovery.research_loop import budget, runtime


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin detached session reuse')
@pytest.mark.parametrize('case', ['later', 'earlier', 'legacy', 'unrecognized', 'other_group',
                                  'other_session', 'zombie', 'same', 'denied', 'partial'])
def test_reuse_requires_live_replacement_session_not_just_a_different_birth(monkeypatch, case):
    from scidiscovery.research_loop import darwin_process as dp

    boot = 'bc834bf0-8874-43a1-9ded-8d3bdd17b154'
    monkeypatch.setattr(runtime.host_clock, 'boot_id', lambda: boot)
    facts = dict(pid=42, pgid=42, sid=42, ppid=2, start_ticks=100, state='S')
    monkeypatch.setattr(dp, 'snapshot', lambda pid, **kw: facts.copy())
    owner = runtime.process_identity(42, 'operation')
    if case == 'legacy':
        owner.pop('start_ticks_source', None)
    if case == 'unrecognized':
        owner['start_ticks_source'] = 'different-clock'
    facts.update(start_ticks=50 if case == 'earlier' else 200)
    if case == 'same':
        facts['start_ticks'] = 100
    if case == 'other_group':
        facts['pgid'] = 43
    if case == 'other_session':
        facts['sid'] = 43
    if case == 'zombie':
        facts['state'] = 'Z'
    if case == 'partial':
        facts.pop('ppid')
    if case == 'denied':
        def denied(*args, **kwargs):
            raise PermissionError
        monkeypatch.setattr(dp, 'snapshot', denied)
    replaced = case in {'earlier', 'later'}
    def forbidden(*args):
        pytest.fail('must not signal a replacement or scan its members')
    monkeypatch.setattr(runtime.os, 'kill', forbidden)
    monkeypatch.setattr(runtime.os, 'killpg', forbidden)
    monkeypatch.setattr(dp, 'group_absent', lambda pgid: False)
    assert runtime.bound_group_stopped(owner, 'operation') is replaced
    assert budget._delivery_group_live(owner) is not replaced
    proof = runtime.probe_owned_processes({'runner': owner}, 'operation', current_boot=boot)
    if replaced:
        assert proof['status'] == 'stopped' and proof['observed'] == {'runner': 'reused'}
        monkeypatch.setattr(runtime, '_observed_group_members', forbidden)
        assert runtime.cleanup_owned_group(owner) == 'observed_group_cleaned'
        assert runtime.stop_bound_group(owner, 'operation') == 'observed_group_cleaned'
        missing = dict(owner, pid=43, pgid=43, sid=43)
        assert runtime.probe_owned_processes({'runner': owner, 'native': missing},
            'operation', current_boot=boot)['status'] == 'unknown'
    else:
        assert proof['status'] == ('running' if case == 'same' else 'unknown')


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin group probe")
@pytest.mark.parametrize('absent', [True, False, None])
def test_darwin_delivery_recovery_requires_positive_absence(monkeypatch, absent):
    from scidiscovery.research_loop import darwin_process
    identity = dict(pid=33, pgid=33, sid=33, ppid=2, boot_id='boot', start_ticks=1, task_ref='operation')
    def probe(group):
        assert group == 33
        if absent is None:
            raise PermissionError
        return absent

    monkeypatch.setattr(runtime.host_clock, 'boot_id', lambda: 'boot')
    monkeypatch.setattr(runtime, 'process_matches', lambda *args: False)
    monkeypatch.setattr(darwin_process, 'group_absent', probe)
    runtime.prepare_group_owner()
    assert budget._delivery_group_live(identity) is (absent is not True)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin child ownership')
def test_group_signal_refuses_already_reaped_leader(monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process
    process = SimpleNamespace(pid=33, returncode=None)
    identity = dict(pid=33, sid=33, pgid=33)
    monkeypatch.setattr(darwin_process, 'owns_child', lambda pid: False)
    monkeypatch.setattr(runtime.os, 'killpg', lambda *_: pytest.fail('signalled an unowned group'))
    assert not runtime.signal_child_group(process, identity, 9)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin child ownership')
def test_session_poll_closes_unsampled_descendant_without_losing_exit_status():
    import subprocess
    import time
    from scidiscovery.research_loop import darwin_process
    code = 'import subprocess; subprocess.Popen(["/bin/sleep", "6"]); raise SystemExit(7)'
    with subprocess.Popen([sys.executable, '-c', code], start_new_session=True,
                          stdout=subprocess.PIPE) as child:
        deadline = time.monotonic() + 3
        while runtime.poll_session(child) is None:
            assert time.monotonic() < deadline
            time.sleep(.02)
        assert child.returncode == 7
        assert child.communicate(timeout=1)[0] == b''
        assert runtime.poll_session(child) == 7
        while time.monotonic() < deadline:
            try:
                if darwin_process.group_absent(child.pid):
                    return
            except PermissionError:
                pass
            time.sleep(.02)
        pytest.fail('Unobserved child still occupies the original group')


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin zombie identity')
def test_exited_detached_child_keeps_session_identity_until_reaped():
    import os
    import signal
    import subprocess
    import time
    from scidiscovery.research_loop import darwin_process

    with subprocess.Popen([sys.executable, '-c', 'raise SystemExit(7)'], start_new_session=True) as child:
        deadline = time.monotonic() + 3
        while darwin_process._child_status(child.pid) != signal.SIGCHLD:
            assert time.monotonic() < deadline
            time.sleep(.01)
        identity = darwin_process.snapshot(child.pid, session_child=True)
        assert identity['state'] == 'Z' and identity['ppid'] == os.getpid()
        assert identity['pid'] == identity['pgid'] == identity['sid'] == child.pid
        assert identity['start_ticks'] > 0
        assert runtime.poll_session(child) == 7
        assert not darwin_process.owns_child(child.pid)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin zombie identity')
@pytest.mark.parametrize('case', ['ordinary', 'unowned', 'pending', 'reused', 'running', 'denied', 'exited', 'delayed'])
def test_missing_session_requires_proven_exited_child(monkeypatch, case):
    import signal
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process as dp

    starts = iter([1., 2. if case == 'reused' else 1.])
    def observe(pid):
        return SimpleNamespace(_ident=(pid, next(starts)), ppid=lambda: 2,
            status=lambda: dp.psutil.STATUS_RUNNING if case == 'running' else dp.psutil.STATUS_ZOMBIE)

    def missing(pid):
        raise PermissionError if case == 'denied' else ProcessLookupError

    monkeypatch.setattr(dp.psutil, 'Process', observe)
    monkeypatch.setattr(dp.os, 'getpgid', missing)
    reports = iter([0, signal.SIGCHLD])
    def child_status(pid):
        if case == 'unowned':
            raise ChildProcessError
        if case == 'delayed':
            return next(reports)
        return 0 if case == 'pending' else signal.SIGCHLD

    monkeypatch.setattr(dp, '_child_status', child_status)
    if case in ('exited', 'delayed'):
        owner = dp.snapshot(42, session_child=True)
        assert owner['pgid'] == owner['sid'] == 42 and owner['state'] == 'Z'
        return
    expected = {'denied': PermissionError, 'unowned': ChildProcessError}
    with pytest.raises(expected.get(case, ProcessLookupError)):
        dp.snapshot(42, session_child=case != 'ordinary')


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin signal semantics')
def test_zombie_signal_denial_does_not_confirm_group_cleanup(monkeypatch):
    import signal
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process

    child = SimpleNamespace(pid=42, returncode=None)
    owner = dict(pid=42, pgid=42, sid=42)
    monkeypatch.setattr(darwin_process, 'owns_child', lambda pid: True)
    def denied(group, number):
        assert group == 42
        raise PermissionError

    monkeypatch.setattr(runtime.os, 'killpg', denied)
    assert not runtime.signal_child_group(child, owner, signal.SIGTERM)
    with pytest.raises(PermissionError):
        darwin_process.group_absent(42)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin wait before reap')
@pytest.mark.parametrize('missing', [True, False])
def test_term_exit_kills_residual_group_before_wait(monkeypatch, missing):
    import signal
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process

    events = []
    def wait(timeout=None):
        events.append('reap')
        child.returncode = 7
        return 7

    child = SimpleNamespace(pid=42, returncode=None, wait=wait)
    owner = None if missing else dict(pid=42, pgid=42, sid=42)
    monkeypatch.setattr(darwin_process, '_child_status', lambda pid: signal.SIGCHLD if missing or events else 0)
    monkeypatch.setattr(runtime.os, 'killpg', lambda group, number: events.append((group, number)))
    runtime.stop_session(child, owner)
    runtime.stop_session(child, owner)
    assert events == ([] if missing else [(42, signal.SIGTERM)]) + [(42, signal.SIGKILL), 'reap']
    assert child.returncode == 7


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin wait before reap')
def test_terminate_session_closes_pipe_held_by_term_ignoring_descendant():
    import signal
    import subprocess
    import time
    import selectors
    from scidiscovery.research_loop import darwin_process

    peer = 'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print("ready",flush=True); time.sleep(12)'
    leader = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c",sys.argv[1]]); time.sleep(12)'
    with subprocess.Popen([sys.executable, '-c', leader, peer],
                          start_new_session=True, stdout=subprocess.PIPE) as child:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                assert selector.select(3) and child.stdout.readline() == b'ready\n'
            owner = darwin_process.snapshot(child.pid, session_child=True)
            runtime.stop_session(child, owner)
            assert child.returncode == -signal.SIGTERM
            assert child.communicate(timeout=1)[0] == b''
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    if darwin_process.group_absent(child.pid):
                        return
                except PermissionError:
                    pass
                time.sleep(.02)
            pytest.fail('Session group remained after leader exit')
        finally:
            if child.returncode is None:
                child.kill()


@pytest.mark.parametrize('platform', ['linux', pytest.param('darwin', marks=pytest.mark.skipif(
    sys.platform != 'darwin', reason='Darwin child status'))])
def test_hung_session_escalates_after_term_grace(monkeypatch, platform):
    import signal
    import subprocess
    from types import SimpleNamespace

    events = []
    def wait(timeout):
        assert timeout == 5
        if events == [signal.SIGTERM]:
            raise subprocess.TimeoutExpired('fixture', timeout)
        child.returncode = -signal.SIGKILL
        return child.returncode

    child = SimpleNamespace(pid=42, returncode=None, wait=wait)
    owner = dict(pid=42, pgid=42, sid=42, task_ref='owner')
    now = [0.]
    monkeypatch.setattr(runtime, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(runtime, 'time', SimpleNamespace(monotonic=lambda: now[0],
                        sleep=lambda delay: now.__setitem__(0, now[0]+1)))
    monkeypatch.setattr(runtime, 'process_matches', lambda identity, binding: True)
    if platform == 'darwin':
        from scidiscovery.research_loop import darwin_process
        monkeypatch.setattr(darwin_process, '_child_status', lambda pid: 0)
    monkeypatch.setattr(runtime.os, 'killpg', lambda group, number: events.append(number))
    runtime.stop_session(child, owner)
    assert events == [signal.SIGTERM, signal.SIGKILL]
    assert child.returncode == -signal.SIGKILL
    if platform == 'darwin':
        assert now == [5.]


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin boot identity')
@pytest.mark.parametrize('case', ['previous', 'unavailable', 'invalid', 'bad_current', 'unbound', 'reserved'])
def test_boot_boundary_precedes_numeric_group_operations(monkeypatch, case):
    import uuid

    current = 'invalid' if case == 'bad_current' else str(uuid.uuid4())
    identity = dict(pid=42, pgid=42, sid=42, ppid=1, start_ticks=2, task_ref='operation',
                    boot_id='invalid' if case == 'invalid' else str(uuid.uuid4()))
    if case == 'unbound':
        identity['sid'] = 99
    if case == 'reserved':
        identity.update(pid=1, pgid=1, sid=1)

    def boot():
        if case == 'unavailable':
            raise PermissionError
        return current

    def forbidden(*args):
        pytest.fail('A foreign or unproven boot cannot authorize PID or group probes')

    monkeypatch.setattr(runtime.host_clock, 'boot_id', boot)
    monkeypatch.setattr(runtime, 'process_identity', forbidden)
    monkeypatch.setattr(runtime, 'process_matches', forbidden)
    monkeypatch.setattr(runtime, '_observed_group_members', forbidden)
    monkeypatch.setattr(runtime.os, 'killpg', forbidden)
    monkeypatch.setattr(runtime.os, 'kill', forbidden)
    previous = case == 'previous'
    assert runtime.bound_group_stopped(identity, 'operation') is previous
    assert budget._delivery_group_live(identity) is not previous
    expected = 'observed_group_cleaned' if previous else 'cleanup_unknown'
    assert runtime.cleanup_owned_group(identity) == expected
    assert runtime.stop_bound_group(identity, 'operation') == expected
    probe = runtime.probe_owned_processes({'owner': identity}, 'operation',
        current_boot=None if case == 'unavailable' else current)
    assert probe['status'] == ('stopped' if previous else 'unknown')


@pytest.mark.parametrize('case', ['stopped', 'residual', 'member_denied', 'table_denied', 'absent', 'forked', 'forked_zombie', 'denied'])
def test_delete_requires_observed_linux_delivery_group_absence(monkeypatch, case):
    from types import SimpleNamespace
    from scidiscovery.research_loop import instance_archive as archive

    def group(pgid, number):
        assert (pgid, number) == (42, 0)
        if case == 'absent':
            raise ProcessLookupError
        if case == 'denied':
            raise PermissionError

    listings = iter((['43'], ['43', '44'] if case == 'forked_zombie' else ['43']))

    def pids(directory):
        assert directory == '/proc' and case not in ('absent', 'denied')
        if case == 'table_denied':
            raise PermissionError
        return next(listings)

    def member(pid, task):
        assert task == 'operation'
        if case == 'forked_zombie':
            return dict(pgid=42, sid=42, state='Z' if pid == 43 else 'S')
        assert pid == 43
        if case == 'member_denied':
            raise PermissionError
        if case == 'forked':
            raise ProcessLookupError(3, 'member exited after forking')
        return dict(pgid=42, sid=42, state='Z' if case == 'stopped' else 'S')

    monkeypatch.setattr(budget, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(budget, 'os', SimpleNamespace(listdir=pids, killpg=group))
    monkeypatch.setattr(runtime.host_clock, 'boot_id', lambda: 'current')
    monkeypatch.setattr(runtime, 'process_matches', lambda *_: False)
    monkeypatch.setattr(runtime, 'process_identity', member)
    identity = dict(pid=42, pgid=42, sid=42, ppid=2, start_ticks=2, task_ref='operation', boot_id='current')
    if case in ('stopped', 'absent'):
        archive._dead_operation(identity, 'operation')
    else:
        with pytest.raises(archive.files.ArchiveError, match='process group'):
            archive._dead_operation(identity, 'operation')


@pytest.mark.parametrize('platform', ['darwin', 'linux'])
def test_delivery_same_boot_reserved_group_is_never_probed(monkeypatch, platform):
    from types import SimpleNamespace
    monkeypatch.setattr(budget, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(runtime, 'sys', budget.sys)
    monkeypatch.setattr(runtime.host_clock, 'boot_id', lambda: 'current')
    monkeypatch.setattr(runtime, 'process_matches', lambda *_: pytest.fail('Reserved group probed'))
    identity = dict(pid=1, pgid=1, sid=1, ppid=2, start_ticks=2, task_ref='operation', boot_id='current')
    assert budget._delivery_group_live(identity)


@pytest.mark.parametrize('platform', ['darwin', 'linux'])
def test_previous_boot_excludes_local_delivery_writer_but_not_unsettled_operation(tmp_path, monkeypatch, platform):
    import uuid
    from types import SimpleNamespace
    from scidiscovery.research_loop import accepted_budget, audit_recovery, candidate_audit, contracts, delivery

    current = str(uuid.uuid4())
    monkeypatch.setattr(budget, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(runtime, 'sys', budget.sys)
    identity = dict(pid=42, pgid=42, sid=42, ppid=1, start_ticks=2, task_ref='operation', boot_id=str(uuid.uuid4()))
    intent = dict(action_id='action', operation_id='operation', action_kind='submit')
    state = dict(begin=None, actions=[dict(intent=intent, outcome=None)], unresolved_operation_count=1)
    monkeypatch.setattr(contracts, 'settings', lambda root: {})
    monkeypatch.setattr(audit_recovery, 'blocked', lambda root: False)
    monkeypatch.setattr(candidate_audit, 'blocked', lambda root: False)
    monkeypatch.setattr(delivery, 'preparation_blocked', lambda root: False)
    monkeypatch.setattr(budget, 'closeout_state', lambda root: state)
    class Head(dict):
        def row(self, key):
            assert key == 'delivery-operation/operation'
            return dict(pending=1)

    monkeypatch.setattr(accepted_budget, 'read', lambda root: Head(current_native=None))
    monkeypatch.setattr(runtime.host_clock, 'boot_id', lambda: current)
    monkeypatch.setattr(runtime, 'process_matches', lambda *args: pytest.fail('Reused PID probed'))
    path = tmp_path/'host-delivery/action-processes/action-promote.json'
    contracts.write(path, dict(intent, phase='promote', identity=identity))
    assert budget.execution_blocked(tmp_path, include_managed=False)
    assert not budget.execution_blocked(tmp_path, ignore_operation='operation', include_managed=False)
    for bad in (dict(boot_id='invalid'), dict(sid=77), dict(pid=1, sid=1, pgid=1)):
        assert budget._delivery_group_live(dict(identity, **bad))
    state['unresolved_operation_count'] = 2
    assert budget.execution_blocked(tmp_path, ignore_operation='operation', include_managed=False)
    state['unresolved_operation_count'] = 1
    path.unlink()
    assert budget.execution_blocked(tmp_path, ignore_operation='operation', include_managed=False)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin birth timestamps')
def test_watchdog_does_not_drop_child_born_after_clock_rollback(monkeypatch):
    import psutil
    leader = dict(pid=701, pgid=701, sid=701, task_ref='original', boot_id='boot', start_ticks=200, state='S')
    peers = {701: leader, 702: dict(leader, pid=702, start_ticks=100),
             703: dict(leader, pid=703, sid=703), 704: dict(leader, pid=704, state='Z')}
    monkeypatch.setattr(psutil, 'pids', lambda: list(peers))
    monkeypatch.setattr(runtime, 'process_identity', lambda pid, ref: peers[pid])
    signalled = []
    monkeypatch.setattr(runtime.os, 'kill', lambda pid, sig: signalled.append(pid))
    assert runtime.signal_observed_group(leader) == 'observed_group_signalled'
    assert signalled == [701, 702]
    peers[701] = dict(leader, start_ticks=500)
    assert runtime.signal_observed_group(leader) == 'cleanup_unknown'
    assert signalled == [701, 702]
