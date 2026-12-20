import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from scidiscovery.research_loop import contracts as c, execution_wait_monitor as monitor, runtime


def waiting_call(tmp_path, *, live=True):
    root = tmp_path / 'instance'
    record = root / 'native-evidence/002'
    call = root / 'host-runtime/experiment-control/002/records/calls/' / ('c' * 32)
    record.mkdir(parents=True)
    call.mkdir(parents=True)
    c.write(call / 'accepted.json', dict(call_id=call.name))
    c.write(record / 'execution-wait.json', dict(calls=[dict(accepted=dict(path=str(call / 'accepted.json')))]))
    process = None
    if live:
        process = subprocess.Popen(['sleep', '30'], start_new_session=True)
        identity = runtime.process_identity(process.pid, dict(path=str(call / 'accepted.json')))
        (call / 'process.json').write_text(json.dumps(identity))
    return root, record, call, process


@pytest.mark.process_e2e
def test_observe_reports_live_process_log_tail_and_poll_age_without_adapter(tmp_path):
    root, record, call, process = waiting_call(tmp_path)
    try:
        lines = ''.join(f'line {n}\n' for n in range(100))
        (call / 'stdout.raw').write_text(lines + '\x1b[32mepoch 1\x1b[0m 10%\r epoch 1 90%\n' + root.as_posix() + '/secret\n')
        (call / 'stderr.raw').write_bytes(b'')
        monitor.record_poll(root, 2, {call.name: 'running'})
        value = monitor.observe(root, record, 2, include_logs=True,
                                clean=lambda text, limit: text.replace(root.as_posix(), '<instance>'))
        row = value['calls'][0]
        assert row['process'] == dict(pid=process.pid, alive=True)
        assert row['queried_state'] == 'running' and value['heartbeat_age'] < 5
        assert row['last_output_age'] < 5 and not row['result_ready']
        assert [log['name'] for log in row['logs']] == ['stdout']  # Empty stderr is omitted.
        text = row['logs'][0]['text'].splitlines()
        assert len(text) == monitor.LOG_TAIL_LINES and text[-2] == ' epoch 1 90%'
        assert text[-1] == '<instance>/secret' and '\x1b' not in row['logs'][0]['text']
        assert monitor.observe(root, record, 2)['calls'][0]['logs'] == []  # Read-only viewers get no logs.
    finally:
        process.kill(); process.wait()
    row = monitor.observe(root, record, 2)['calls'][0]
    assert row['process']['alive'] is None  # Absence in this PID namespace is not a positive stopped identity.


def test_record_poll_throttles_unchanged_states_but_writes_changes(tmp_path):
    root = tmp_path / 'instance'
    monitor.record_poll(root, 3, {'a': 'queued'})
    path = monitor.heartbeat_path(root, 3)
    first = json.loads(path.read_text())
    monitor.record_poll(root, 3, {'a': 'queued'})
    assert json.loads(path.read_text()) == first
    monitor.record_poll(root, 3, {'a': 'running'})
    assert json.loads(path.read_text())['states'] == {'a': 'running'}


def test_observe_is_absent_without_wait_and_tolerates_missing_local_files(tmp_path):
    root, record, call, _ = waiting_call(tmp_path, live=False)
    assert monitor.observe(root, tmp_path / 'missing', 2) is None
    row = monitor.observe(root, record, 2)['calls'][0]
    assert row['process'] is None and row['last_output_age'] is None and row['queried_state'] is None




def _lock_observation(expected):
    import fcntl
    return None if sys.platform == 'darwin' and not hasattr(fcntl, 'F_OFD_GETLK') else expected


def test_controller_observation_ignores_saved_running_and_does_not_create_lock(tmp_path):
    operation = dict(kind='controller', status='running', operation_id='a' * 32)
    assert monitor.controller_observation(tmp_path, [operation])['monitoring'] is None
    assert not (tmp_path / 'host-run.lock').exists()
    (tmp_path / 'host-run.lock').touch()
    observed = monitor.controller_observation(tmp_path, [operation], dict(heartbeat_age=1., stale_after=30.))
    assert observed == dict(monitoring=_lock_observation(False), host_locked=_lock_observation(False), exact_owner=False)


def test_foreground_controller_fresh_heartbeat_needs_no_detached_operation(tmp_path):
    import fcntl
    with (tmp_path / 'host-run.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        observed = monitor.controller_observation(tmp_path, [], dict(heartbeat_age=1., stale_after=30., owner_alive=True))
        assert observed['monitoring'] is _lock_observation(True) and observed['host_locked'] is _lock_observation(True)
        unknown = monitor.controller_observation(tmp_path, [], dict(heartbeat_age=90., stale_after=30., owner_alive=None))
        assert unknown['monitoring'] is None
        missing_pid = monitor.controller_observation(tmp_path, [], dict(heartbeat_age=1., stale_after=30., owner_alive=None))
        assert missing_pid['monitoring'] is None


def test_controller_observer_does_not_block_real_writer_at_observation_boundary(tmp_path, monkeypatch):
    from scidiscovery.research_loop import controller

    public = tmp_path / 'public'; public.mkdir()
    objective = public / 'objective.md'; objective.write_text('Observe one local controller.')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['fixture'], max_tokens=4000,
        max_seconds=60, max_steps=7, model='fixture', reasoning_effort='high',
        search_policy=None, experiment_mode='external',
        source_restrictions=[dict(source=str(objective), restriction='clear')])
    lock_path = root / 'host-run.lock'; lock_path.touch()
    base = c.settings(root)
    paused, resume = threading.Event(), threading.Event()
    results, errors = [], []
    original_stat = Path.stat

    def pause_after_observation(path, *args, **kwargs):
        if path == lock_path and threading.current_thread() is observer:
            paused.set()
            if not resume.wait(10):
                raise TimeoutError('observer was not released')
        return original_stat(path, *args, **kwargs)

    def observe():
        try:
            results.append(monitor.controller_observation(root, []))
        except BaseException as error:
            errors.append(error)

    observer = threading.Thread(target=observe)
    monkeypatch.setattr(Path, 'stat', pause_after_observation)
    observer.start()
    try:
        assert paused.wait(10), 'observer did not reach its final inode check'
        # Separate open file descriptions contend even inside this process.
        with controller._local_writer_from_base(root, base=base):
            operation = dict(kind='controller', status='running', operation_id='a' * 32)
            operation['process'] = runtime.process_identity(os.getpid(), operation['operation_id'])
            assert monitor.controller_observation(root, [operation]) == dict(
                monitoring=_lock_observation(True), host_locked=_lock_observation(True), exact_owner=True)
            with pytest.raises(RuntimeError, match='already has a running controller'):
                with controller._local_writer_from_base(root, base=base):
                    pytest.fail('a held controller lock admitted another writer')
    finally:
        resume.set()
        observer.join(10)
    assert not observer.is_alive() and not errors
    assert results == [dict(monitoring=_lock_observation(False), host_locked=_lock_observation(False), exact_owner=False)]


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin OFD lock observations')
@pytest.mark.parametrize('kind', ['posix', 'partial', 'whole']
                         if hasattr(fcntl, 'F_OFD_GETLK') else ['unobservable'])
def test_darwin_monitor_requires_a_whole_file_writer_conflict(tmp_path, kind):
    import struct
    with (tmp_path/'host-run.lock').open('wb') as writer:
        if kind == 'unobservable':
            fcntl.flock(writer, fcntl.LOCK_EX)
        elif kind == 'posix':
            fcntl.lockf(writer, fcntl.LOCK_EX)
        else:
            lock = struct.pack('qqihh', 0, int(kind == 'partial'), 0, fcntl.F_WRLCK, os.SEEK_SET)
            fcntl.fcntl(writer, fcntl.F_OFD_SETLK, lock)
        observation = monitor.controller_observation(tmp_path, [])
        assert observation['host_locked'] is (True if kind == 'whole' else None)
        assert observation['monitoring'] is None


def test_missing_darwin_lock_query_preserves_unknown(tmp_path, monkeypatch):
    import fcntl
    monkeypatch.setattr(monitor.sys, 'platform', 'darwin')
    monkeypatch.delattr(fcntl, 'F_OFD_GETLK', raising=False)
    (tmp_path/'host-run.lock').touch()
    assert monitor.controller_observation(tmp_path, [])['host_locked'] is None


def test_controller_observation_is_passive_and_only_counts_granted_flocks(tmp_path, monkeypatch):
    import fcntl

    lock_path = tmp_path / 'host-run.lock'; lock_path.touch()
    info = lock_path.stat()
    device = f'{os.major(info.st_dev):x}:{os.minor(info.st_dev):x}:{info.st_ino}'
    table = (f'1: -> FLOCK ADVISORY WRITE 42 {device} 0 EOF\n'
             f'2: POSIX ADVISORY WRITE 42 {device} 0 EOF\n'
             f'3: FLOCK ADVISORY WRITE 42 {device}0 0 EOF\n')
    monkeypatch.setattr(monitor.sys, 'platform', 'linux')
    original_read = Path.read_text

    def read_table(path, *args, **kwargs):
        return table if path == Path('/proc/locks') else original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read_table)
    monkeypatch.setattr(fcntl, 'flock', lambda *args: pytest.fail('display observer acquired a lock'))
    assert monitor.controller_observation(tmp_path, [])['host_locked'] is False
    assert monitor.controller_observation(tmp_path, [], dict(owner_alive=True)) == dict(
        monitoring=None, host_locked=False, exact_owner=False)
    unrelated = table
    for mode in ('READ', 'WRITE'):
        table = unrelated + f'4: FLOCK ADVISORY {mode} 42 {device} 0 EOF\n'
        assert monitor.controller_observation(tmp_path, [], dict(owner_alive=True)) == dict(
            monitoring=True, host_locked=True, exact_owner=False)


def test_controller_observation_keeps_unavailable_or_malformed_lock_table_unknown(tmp_path, monkeypatch):
    (tmp_path / 'host-run.lock').touch()
    monkeypatch.setattr(monitor.sys, 'platform', 'linux')
    original_read = Path.read_text
    table = 'malformed lock row\n'

    def read_table(path, *args, **kwargs):
        if path == Path('/proc/locks'):
            if table is None:
                raise PermissionError('unavailable lock table')
            return table
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read_table)
    for table in ('malformed lock row\n', None):
        assert monitor.controller_observation(tmp_path, [], dict(owner_alive=True)) == dict(
            monitoring=None, host_locked=None, exact_owner=False)


def test_controller_observation_rejects_replaced_symlink_and_nonregular_lock(tmp_path, monkeypatch):
    lock_path = tmp_path / 'host-run.lock'; lock_path.touch()
    monkeypatch.setattr(monitor.sys, 'platform', 'linux')
    original_read = Path.read_text

    def replace_during_observation(path, *args, **kwargs):
        if path == Path('/proc/locks'):
            lock_path.rename(tmp_path / 'original.lock')
            lock_path.touch()
            return ''
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', replace_during_observation)
    assert monitor.controller_observation(tmp_path, [])['host_locked'] is None
    lock_path.unlink(); lock_path.symlink_to(tmp_path / 'original.lock')
    assert monitor.controller_observation(tmp_path, [])['host_locked'] is None
    lock_path.unlink(); lock_path.mkdir()
    assert monitor.controller_observation(tmp_path, [])['host_locked'] is None


def test_process_observation_preserves_unknown_and_detects_exact_dead_identity(monkeypatch):
    binding = dict(path='accepted.json')
    identity = dict(pid=42, boot_id='boot', start_ticks=3, pgid=42, sid=42, task_ref=binding)
    def missing(*args):
        raise FileNotFoundError('unavailable PID namespace')
    monkeypatch.setattr(runtime, 'process_identity', missing)
    assert monitor.process_observation(identity, binding) is None
    monkeypatch.setattr(runtime, 'process_identity', lambda *args: dict(identity, state='Z'))
    assert monitor.process_observation(identity, binding) is False
    monkeypatch.setattr(runtime, 'process_identity', lambda *args: dict(identity, state='S', start_ticks=4))
    assert monitor.process_observation(identity, binding) is False


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin hides zombie group IDs')
@pytest.mark.parametrize('lookup', ['getpgid', 'getsid'])
@pytest.mark.parametrize('state', ['zombie', 'running', 'denied', 'reused', 'gone'])
def test_darwin_wait_observer_only_reports_verified_zombie_as_stopped(monkeypatch, state, lookup):
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process as dp

    binding = dict(path='accepted.json')
    identity = dict(pid=42, boot_id='boot', start_ticks=1000000, pgid=42, sid=42, task_ref=binding)
    births = iter((1., 2. if state == 'reused' else 1.))
    def peer(pid):
        if state == 'gone':
            raise dp.psutil.NoSuchProcess(pid)
        return SimpleNamespace(_ident=(pid, next(births)), ppid=lambda: 3,
            status=lambda: dp.psutil.STATUS_RUNNING if state == 'running' else dp.psutil.STATUS_ZOMBIE)

    def missing(pid):
        if state == 'denied':
            raise PermissionError
        raise ProcessLookupError

    monkeypatch.setattr(dp.psutil, 'Process', peer)
    monkeypatch.setattr(dp.os, 'getpgid', lambda pid: 42)
    monkeypatch.setattr(dp.os, lookup, missing)
    monkeypatch.setattr(dp, '_child_status', lambda pid: pytest.fail('observer cannot wait for a peer'))
    errors = []
    result = monitor.process_observation(identity, binding, errors=errors)
    if state == 'zombie':
        assert result is False and not errors
    else:
        assert result is None and errors


def test_acquired_wait_is_reused_without_reopening_record(tmp_path, monkeypatch):
    root, record, call, _ = waiting_call(tmp_path, live=False)
    wait, source = monitor.read_wait(record)
    monkeypatch.setattr(monitor, 'read_wait', lambda *args: pytest.fail('consumer reopened wait'))
    observed = monitor.observe_acquired(root, 2, source)
    assert observed['calls'][0]['call_id'] == wait['calls'][0]['call_id']
    assert 'directories' not in wait
