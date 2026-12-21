"""Local Harbor supervisors. No task images, account or model required."""
import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from harbor_execution import process_guard


def test_guard_publication_never_follows_preexisting_part(tmp_path):
    original = tmp_path / 'original'
    original.write_bytes(b'preserved')
    (tmp_path / 'terminal.json.part').symlink_to(original)
    process_guard.atomic_json(tmp_path / 'terminal.json', dict(call_id='original'))
    assert original.read_bytes() == b'preserved'
    assert json.loads((tmp_path / 'terminal.json').read_text()) == dict(call_id='original')


@pytest.mark.parametrize('primary', [False, True])
def test_log_and_meter_failures_keep_terminal_and_original_error(tmp_path, monkeypatch, primary):
    from types import SimpleNamespace
    args = SimpleNamespace(cwd=tmp_path, stdin=tmp_path/'in', stdout=tmp_path/'out', stderr=tmp_path/'err',
        meter=tmp_path/'meter', token_target=None, deadline_epoch=None, receipt=tmp_path/'terminal.json')
    args.stdin.write_bytes(b'')
    monkeypatch.setattr(process_guard, 'host_children', lambda: None)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    monkeypatch.setattr(process_guard, '_STOP', not primary)
    def spawn(*args, **kwargs):
        raise PermissionError(13, 'spawn refused')
    def publish(self, *, terminal=False):
        if terminal:
            raise OSError(errno.EIO, 'meter')
    sync = os.fsync
    def fail_log(fd):
        if os.fstat(fd).st_ino == args.stdout.stat().st_ino:
            raise OSError(errno.ENOSPC, 'log full')
        sync(fd)
    monkeypatch.setattr(process_guard.UsageMeter, 'publish', publish)
    monkeypatch.setattr(os, 'fsync', fail_log)
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    with pytest.raises(OSError, match='spawn refused' if primary else 'log full'):
        process_guard.supervise(args, ['unused'])
    record = json.loads(args.receipt.read_text())
    assert record['reason'] == 'supervisor_error'
    assert record['errno'] == (13 if primary else errno.ENOSPC)
    assert record['cleanup_confirmed'] and record['log_truncated'] and not record['child_started']
    assert [item['errno'] for item in record['finalization_errors']] == [errno.ENOSPC, errno.EIO]


@pytest.mark.parametrize('reason', ['cancelled', 'timeout', 'deadline'])
def test_container_does_not_launch_after_setup_exhausts_budget(monkeypatch, reason):
    from types import SimpleNamespace
    from harbor_execution import container_command
    now = [0.]
    def preparation():
        if reason == 'cancelled':
            container_command.request_stop(None, None)
        else:
            now[0] = 2.
    monkeypatch.setattr(container_command, 'time', SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0]))
    monkeypatch.setattr(container_command, '_STOP', False)
    monkeypatch.setattr(container_command, 'subreaper', preparation)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('late spawn'))
    result = container_command.execute('unused', 1., 1. if reason == 'deadline' else None)
    assert result['cleanup_confirmed'] and result['child_started'] is False
    assert result['reason'] == reason and result['returncode'] is None


def test_container_snapshot_error_after_registration_retains_original(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from harbor_execution import container_command
    calls = []
    def snapshot():
        raise RuntimeError('snapshot refused')
    monkeypatch.setattr(container_command, 'subreaper', lambda: None)
    monkeypatch.setattr(container_command, '_STOP', False)
    monkeypatch.setattr(container_command, 'owned_descendants', snapshot)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    monkeypatch.setattr(os, 'killpg', lambda *args: calls.append(args))
    monkeypatch.setattr(container_command.selectors, 'DefaultSelector', lambda: SimpleNamespace(
        register=lambda *args: None, close=lambda: None))
    with open(os.devnull, 'rb') as stdout, open(os.devnull, 'rb') as stderr:
        child = SimpleNamespace(pid=321, stdout=stdout, stderr=stderr,
            returncode=None, poll=lambda: None, wait=lambda timeout: -9)
        def spawn(*args, **kwargs):
            container_command.request_stop(None, None)
            return child
        monkeypatch.setattr(subprocess, 'Popen', spawn)
        receipt = tmp_path / 'receipt'
        monkeypatch.setattr(sys, 'argv', ['runner', '--timeout-seconds', '5', '--command', 'unused',
            '--receipt', str(receipt), '--call-id', 'a' * 32])
        assert container_command.main() == 125
    record = json.loads(receipt.read_text())
    assert calls == [(321, signal.SIGKILL)]
    assert record['child_started'] and not record['cleanup_confirmed'] and record['returncode'] == -9
    assert record['reason'] == 'supervisor_error' and record['error'] == 'snapshot refused'
    assert record['cleanup_error'] == record['error_type'] == 'RuntimeError'


@pytest.mark.parametrize('reported_errno', [errno.EINVAL, None])
def test_subreaper_refusal_never_inherits_stale_errno(monkeypatch, reported_errno):
    from types import SimpleNamespace

    def refuse(*args):
        if reported_errno is not None:
            process_guard.ctypes.set_errno(reported_errno)
        return -1

    monkeypatch.setattr(process_guard.ctypes, 'CDLL', lambda *a, **kw: SimpleNamespace(prctl=refuse))
    previous = process_guard.ctypes.set_errno(errno.EPERM)
    try:
        with pytest.raises(OSError, match='native descendant ownership unavailable') as error:
            process_guard.subreaper()
        assert error.value.errno == reported_errno
    finally:
        process_guard.ctypes.set_errno(previous)


def test_subreaper_requires_no_waitable_children_after_empty_snapshot(monkeypatch):
    from types import SimpleNamespace
    from harbor_execution import runner

    monkeypatch.setattr(process_guard, 'subreaper', lambda: None)
    monkeypatch.setattr(process_guard, 'owned_descendants', lambda: [])
    children = process_guard.LinuxChildren()
    leader = SimpleNamespace(returncode=0)
    for check in (lambda: children.stop(leader, signal.SIGKILL), runner._reap_adopted):
        # One zombie, then a live child reparented during the /proc scan.
        replies = iter([(222, 0), (0, 0), (223, 0)])
        def waitpid(pid, flags):
            assert pid == -1 and flags == os.WNOHANG
            try:
                return next(replies)
            except StopIteration:
                raise ChildProcessError
        monkeypatch.setattr(os, 'waitpid', waitpid)
        assert check() is False
        assert check() is True


@pytest.mark.parametrize('event', ['deadline', 'monotonic', 'cancelled'])
def test_native_preparation_cannot_start_after_stop(tmp_path, monkeypatch, event):
    from types import SimpleNamespace
    args = SimpleNamespace(cwd=tmp_path, stdin=tmp_path/'in', stdout=tmp_path/'out', stderr=tmp_path/'err',
        meter=tmp_path/'usage', token_target=None, deadline_epoch=100., receipt=tmp_path/'terminal.json')
    args.stdin.write_bytes(b'')
    monkeypatch.setattr(process_guard, 'host_children', lambda: None)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    monkeypatch.setattr(process_guard, '_STOP', False)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('late spawn'))
    now = [99., 0.]
    monkeypatch.setattr(process_guard, 'time', SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[1]))

    def open_input(*args, **kwargs):
        prompt = open(*args, **kwargs)
        if event == 'cancelled':
            process_guard.request_stop(signal.SIGTERM, None)
        elif event == 'deadline':
            now[0] = 100.
        else:
            now[1] = 1.
        return prompt

    monkeypatch.setattr(process_guard, 'open', open_input, raising=False)
    assert process_guard.supervise(args, ['unused']) == 124
    record = json.loads(args.receipt.read_text())
    assert record['reason'] == ('cancelled' if event == 'cancelled' else 'deadline')
    assert record['returncode'] is None and record['cleanup_confirmed']
    assert json.loads(args.meter.read_text())['terminal']
    assert args.stdout.read_bytes() == args.stderr.read_bytes() == b''


def test_host_prelaunch_stop_never_spawns(tmp_path, monkeypatch):
    from harbor_execution import host_runner
    monkeypatch.setattr(host_runner, 'host_children', lambda: None)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    monkeypatch.setattr(host_runner, '_STOP', True)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('late spawn'))
    receipt = tmp_path / 'terminal.json'
    assert host_runner.supervise(['unused'], None, receipt) == 124
    record = json.loads(receipt.read_text())
    assert record['reason'] == 'cancelled' and record['returncode'] is None and record['cleanup_confirmed']


@pytest.mark.parametrize('runner,phase', [
    ('host_runner', 'ownership'), ('host_runner', 'boot'), ('host_runner', 'spawn'),
    ('process_guard', 'ownership'), ('process_guard', 'signals'), ('process_guard', 'meter'),
    ('process_guard', 'selector'), ('process_guard', 'spawn'),
])
def test_host_start_failure_has_no_child(tmp_path, monkeypatch, runner, phase):
    from types import SimpleNamespace
    from harbor_execution import host_runner

    def fail(*args, **kwargs):
        raise PermissionError(13, 'permission denied', '/private/command')

    module = host_runner if runner == 'host_runner' else process_guard
    monkeypatch.setattr(module, 'host_children', fail if phase == 'ownership' else lambda: None)
    monkeypatch.setattr(signal, 'signal', fail if phase == 'signals' else lambda *args: None)
    monkeypatch.setattr(module, '_STOP', False)
    if phase == 'meter':
        monkeypatch.setattr(process_guard, 'UsageMeter', fail)
    if phase == 'selector':
        monkeypatch.setattr(process_guard.selectors, 'DefaultSelector', fail)
    monkeypatch.setattr(host_runner.host_clock, 'boot_id', lambda: 'current')
    monkeypatch.setattr(subprocess, 'Popen', fail if phase == 'spawn' else lambda *a, **kw: pytest.fail('spawn'))
    receipt = tmp_path / 'terminal.json'
    expected = ValueError if phase == 'boot' else PermissionError
    with pytest.raises(expected):
        if runner == 'host_runner':
            host_runner.supervise(['unused'], None, receipt, **(
                dict(deadline_boottime=1., boot_id='previous') if phase == 'boot' else {}))
        else:
            args = SimpleNamespace(cwd=tmp_path, stdin=tmp_path/'in', stdout=tmp_path/'out', stderr=tmp_path/'err',
                meter=tmp_path/'usage', token_target=None, deadline_epoch=None, receipt=receipt)
            args.stdin.write_bytes(b'')
            process_guard.supervise(args, ['unused'])
    record = json.loads(receipt.read_text())
    assert record['reason'] == 'supervisor_error' and record['error_type'] == expected.__name__
    assert record['child_started'] is False and record['returncode'] is None and record['cleanup_confirmed']
    assert '/private/command' not in receipt.read_text()
    if phase != 'boot':
        assert record['errno'] == 13
    if runner == 'process_guard' and phase in ('selector', 'spawn'):
        assert json.loads(args.meter.read_text())['terminal']


@pytest.mark.parametrize('already_exited', [True, False])
@pytest.mark.parametrize('stop', ['timeout', 'cancelled'])
def test_container_exit_at_stop_poll(monkeypatch, already_exited, stop):
    from types import SimpleNamespace
    from harbor_execution import container_command

    now = [0.]
    def poll():
        now[0] = 1.
        container_command._STOP = stop == 'cancelled'
        return next(codes, 7)

    codes = iter([] if already_exited else [None])
    monkeypatch.setattr(container_command, '_STOP', False)
    monkeypatch.setattr(container_command, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(container_command, 'subreaper', lambda: None)
    monkeypatch.setattr(container_command, 'owned_descendants', lambda: [])
    monkeypatch.setattr(container_command, 'reap_adopted', lambda: True)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    out, writer = os.pipe()
    err, err_writer = os.pipe()
    os.close(writer)
    os.close(err_writer)
    with os.fdopen(out, 'rb') as stdout, os.fdopen(err, 'rb') as stderr:
        child = SimpleNamespace(poll=poll, stdout=stdout, stderr=stderr)
        monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: child)
        result = container_command.execute('unused', .5, None)
    assert result['cleanup_confirmed'] and result['returncode'] == 7
    assert result['reason'] == ('exited' if already_exited else stop)


@pytest.mark.parametrize('late_eof', [False, True])
def test_container_cleanup_requires_eof_through_kill_window(monkeypatch, late_eof):
    from types import SimpleNamespace
    from harbor_execution import container_command

    now = [0]
    read_fd, write_fd = os.pipe()
    err_read, err_write = os.pipe()
    os.close(err_write)
    with os.fdopen(write_fd, 'wb') as writer, os.fdopen(read_fd, 'rb') as stdout, os.fdopen(err_read, 'rb') as stderr:
        def descendants():
            now[0] += 1
            if now[0] == 4:
                writer.write(b'tail')
                writer.flush()
                if late_eof:
                    writer.close()
            return []

        child = SimpleNamespace(poll=lambda: 0, stdout=stdout, stderr=stderr)
        monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: child)
        monkeypatch.setattr(signal, 'signal', lambda *args: None)
        monkeypatch.setattr(container_command, 'time', SimpleNamespace(monotonic=lambda: now[0]))
        monkeypatch.setattr(container_command, 'subreaper', lambda: None)
        monkeypatch.setattr(container_command, 'owned_descendants', descendants)
        monkeypatch.setattr(container_command, 'reap_adopted', lambda: True)
        # The leader has already exited when the timeout elapses during drain.
        result = container_command.execute('unused', .5, None)
    assert result['cleanup_confirmed'] is late_eof
    assert result['reason'] == ('exited' if late_eof else 'cleanup_unconfirmed')
    assert result['stdout'] == 'tail'


@pytest.mark.process_e2e
@pytest.mark.parametrize('runner', ['host_runner', 'process_guard'])
@pytest.mark.parametrize('mode', ['exit', 'deadline', 'cancel'])
def test_host_supervisor(tmp_path, runner, mode):
    receipt = tmp_path/'terminal.json'
    ready = tmp_path/'ready'
    args = [sys.executable, str(Path(process_guard.__file__).with_name(runner+'.py')),
            '--receipt', str(receipt)]
    if runner == 'process_guard':
        (tmp_path/'prompt').write_text('')
        args.extend(['--cwd', str(tmp_path), '--stdin', str(tmp_path/'prompt'),
                     '--stdout', str(tmp_path/'out'), '--stderr', str(tmp_path/'err')])
    elif sys.platform == 'darwin':
        args.append('--combined-log')
    if mode == 'deadline':
        args.extend(['--deadline-epoch', str(time.time()+2)])
    program = 'raise SystemExit(7)' if mode == 'exit' else """
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(20)
"""
    with subprocess.Popen([*args, '--', sys.executable, '-c', program, str(ready)]) as guard:
        if mode == 'cancel':
            end = time.monotonic()+5
            while not ready.exists() and guard.poll() is None and time.monotonic() < end:
                time.sleep(.03)
            assert ready.exists()
            time.sleep(.5)
            guard.send_signal(signal.SIGTERM)
        assert guard.wait(timeout=14) == (7 if mode == 'exit' else 124)
    record = json.loads(receipt.read_text())
    assert record['reason'] == dict(exit='exited', deadline='deadline', cancel='cancelled')[mode]
    assert record['cleanup_confirmed'] is True
    if mode != 'exit':
        with pytest.raises(ProcessLookupError):
            os.kill(int(ready.read_text()), 0)


@pytest.mark.process_e2e
def test_combined_log_drains_both_streams_before_receipt(tmp_path):
    receipt = tmp_path/'terminal.json'
    program = "import os; os.write(1, b'x' * 262144); os.write(2, b'last'); raise SystemExit(7)"
    with (tmp_path/'run.log').open('ab') as log:
        result = subprocess.run([sys.executable, str(Path(process_guard.__file__).with_name('host_runner.py')),
            '--receipt', str(receipt), '--combined-log', '--', sys.executable, '-c', program],
            stdout=log, stderr=log, timeout=14)
    assert result.returncode == 7
    assert (tmp_path/'run.log').read_bytes() == b'x' * 262144 + b'last'
    assert json.loads(receipt.read_text())['cleanup_confirmed'] is True


def test_combined_log_open_after_group_exit_prevents_confirmation(tmp_path, monkeypatch):
    from itertools import count
    from types import SimpleNamespace
    from harbor_execution import host_runner

    receipt = tmp_path/'terminal.json'
    reader, writer = os.pipe()
    with os.fdopen(writer, 'wb'), os.fdopen(reader, 'rb') as stream:
        process = SimpleNamespace(returncode=0, stdout=stream)
        monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: process)
        monkeypatch.setattr(signal, 'signal', lambda *a: None)
        monkeypatch.setattr(host_runner, 'session_exited', lambda child: True)
        monkeypatch.setattr(host_runner, 'poll_session', lambda child, number: 0)
        monkeypatch.setattr(host_runner, 'host_children', lambda: SimpleNamespace(
            observe=lambda: None, stop=lambda child, number: True))
        monkeypatch.setattr(host_runner, 'time', SimpleNamespace(time=time.time, monotonic=count(0, 3).__next__))
        assert host_runner.supervise(['unused'], None, receipt, combined_log=True) == 124
        assert stream.closed
    record = json.loads(receipt.read_text())
    assert record['returncode'] == 0 and not record['cleanup_confirmed']


@pytest.mark.parametrize('late_eof', [False, True])
def test_late_cleanup_requires_pipe_eof(tmp_path, monkeypatch, late_eof):
    from types import SimpleNamespace

    prompt = tmp_path/'prompt'
    prompt.write_text('')
    args = SimpleNamespace(cwd=tmp_path, stdin=prompt, stdout=tmp_path/'out', stderr=tmp_path/'err',
        meter=tmp_path/'usage', token_target=None, deadline_epoch=1., receipt=tmp_path/'terminal.json')
    # The leader exited, but a peer outside the observed group retained stdout.
    read_fd, write_fd = os.pipe()
    err_read, err_write = os.pipe()
    os.close(err_write)
    now = [0]
    tail = b'{"type":"turn.completed","usage":{"input_tokens":2,"cached_input_tokens":1,"output_tokens":3}}\n'

    def stop(child, number):
        now[0] += 3
        if now[0] == 9:
            assert number == signal.SIGKILL
            writer.write(tail)
            writer.flush()
            if late_eof:
                writer.close()
        return True

    with os.fdopen(write_fd, 'wb') as writer, os.fdopen(read_fd, 'rb') as stdout, os.fdopen(err_read, 'rb') as stderr:
        process = SimpleNamespace(returncode=7, poll=lambda: 7, stdout=stdout, stderr=stderr)
        children = SimpleNamespace(observe=lambda: None, stop=stop)
        monkeypatch.setattr(process_guard, 'host_children', lambda: children)
        monkeypatch.setattr(signal, 'signal', lambda *args: None)
        monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: process)
        monkeypatch.setattr(process_guard, 'time', SimpleNamespace(time=lambda: now[0],
            monotonic=lambda: now[0], sleep=lambda seconds: None))
        assert process_guard.supervise(args, ['unused']) == (7 if late_eof else 124)
        assert stdout.closed
    record = json.loads(args.receipt.read_text())
    assert record['returncode'] == 7 and record['reason'] == 'exited'
    assert record['cleanup_confirmed'] is late_eof
    assert args.stdout.read_bytes() == tail
    assert json.loads(args.meter.read_text())['observed_total_tokens'] == 5


@pytest.mark.parametrize('exited', [False, True])
def test_native_log_limit_and_exit_survive_late_deadline(tmp_path, monkeypatch, exited):
    from types import SimpleNamespace

    args = SimpleNamespace(cwd=tmp_path, stdin=tmp_path/'in', stdout=tmp_path/'out', stderr=tmp_path/'err',
        meter=None, token_target=None, deadline_epoch=1., receipt=tmp_path/'terminal.json')
    args.stdin.write_bytes(b'')
    now = [0.]
    def observe():
        now[0] += 1.
    monkeypatch.setattr(process_guard, 'host_children', lambda: SimpleNamespace(
        observe=observe, stop=lambda child, number: True))
    monkeypatch.setattr(process_guard, 'time', SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0]))
    monkeypatch.setattr(process_guard, 'session_exited', lambda child: exited)
    monkeypatch.setattr(process_guard, 'poll_session', lambda child, number: 7)
    monkeypatch.setattr(process_guard, 'MAX_LOG_BYTES', 1)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    out, writer = os.pipe()
    os.write(writer, b'ab')
    os.close(writer)
    err, err_writer = os.pipe()
    os.close(err_writer)
    with os.fdopen(out, 'rb') as stdout, os.fdopen(err, 'rb') as stderr:
        child = SimpleNamespace(stdout=stdout, stderr=stderr)
        monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: child)
        if not exited:
            args.deadline_epoch = 2.  # First poll still live, limit reached during read.
        assert process_guard.supervise(args, ['unused']) == 124
    record = json.loads(args.receipt.read_text())
    assert record['reason'] == ('exited' if exited else 'log_limit')
    assert record['log_truncated'] and record['cleanup_confirmed'] and record['returncode'] == 7
    assert args.stdout.read_bytes() == b'a'


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process ownership')
@pytest.mark.parametrize('fault', ['none', 'denied', 'overflow'])
def test_reparented_peer_descendants_are_retained_before_signalling(monkeypatch, fault):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process
    signals = []

    class Peer:
        def __init__(self, pid):
            self.pid = pid
            self.live = True
            self.descendants = []

        def is_running(self):
            return self.live

        def status(self):
            return psutil.STATUS_RUNNING

        def children(self, recursive):
            assert recursive and self.live
            return self.descendants

        def send_signal(self, number):
            signals.append((self.pid, number))

    parent, leaf = Peer(41), Peer(42)
    visible = [parent]
    monkeypatch.setattr(psutil.Process, 'children', lambda *a, **kw: list(visible))
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: True)
    tracker = process_guard.host_children()
    tracker.observe(force=True)
    visible.clear()
    if fault == 'denied':
        def denied_once(*args, **kwargs):
            monkeypatch.setattr(psutil.Process, 'children', lambda *a, **kw: [])
            raise psutil.AccessDenied(40)
        monkeypatch.setattr(psutil.Process, 'children', denied_once)
    parent.descendants = [leaf]
    leader = SimpleNamespace(pid=40, returncode=0)
    if fault == 'overflow':
        monkeypatch.setattr(process_guard, 'MAX_PROCESSES', 1)
        with pytest.raises(RuntimeError, match='count bound'):
            tracker.observe(force=True)
        with pytest.raises(RuntimeError, match='count bound'):
            tracker.stop(leader, signal.SIGKILL)
        assert set(signals) == {(peer.pid, signal.SIGKILL) for peer in (parent, leaf)}
        return
    assert not tracker.stop(leader, signal.SIGTERM)
    assert (leaf.pid, signal.SIGTERM) in signals
    parent.live = False
    assert not tracker.stop(leader, signal.SIGKILL)
    assert signals[-1] == (leaf.pid, signal.SIGKILL)
    leaf.live = False
    assert tracker.stop(leader, signal.SIGKILL)


@pytest.mark.parametrize('runner,phase', [
    ('host_runner', 'observe'), ('process_guard', 'observe'),
    ('process_guard', 'stdout'), ('process_guard', 'stderr'),
])
@pytest.mark.parametrize('wait_timeout', [False, True])
def test_host_supervisor_fault_stops_group_and_retained_children(tmp_path, monkeypatch, runner, phase, wait_timeout):
    from harbor_execution import host_runner
    from types import SimpleNamespace
    from unittest.mock import Mock
    events = []
    process = SimpleNamespace(pid=42, returncode=None)
    def wait(timeout):
        events.append('wait')
        if wait_timeout:
            raise subprocess.TimeoutExpired('unused', timeout)
        process.returncode = -signal.SIGKILL
        return process.returncode
    process.wait = wait
    process.poll = lambda: process.returncode
    process.kill = lambda: events.append('leader-only')
    def fail(stage='observe'):
        raise RuntimeError(f'original {stage} failed')
    def register(stream, events, name):
        if name == phase:
            fail(name)
    def stop(child, number):
        events.append(('peers', number))
        return True
    supervisor = host_runner if runner == 'host_runner' else process_guard
    monkeypatch.setattr(supervisor, 'host_children', lambda: SimpleNamespace(observe=fail, stop=stop))
    if sys.platform == 'darwin':
        from scidiscovery.research_loop import darwin_process
        monkeypatch.setattr(darwin_process, 'owns_child', lambda pid: pid == process.pid)
    monkeypatch.setattr(host_runner.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(host_runner.subprocess, 'Popen', lambda *a, **kw: process)
    monkeypatch.setattr(os, 'killpg', lambda pid, number: events.append(('group', pid, number)))
    receipt = tmp_path/'terminal.json'
    with pytest.raises(RuntimeError, match=f'original {phase} failed'):
        if runner == 'host_runner':
            host_runner.supervise(['unused'], None, receipt)
        else:
            prompt = tmp_path/'prompt'
            prompt.write_text('')
            args = SimpleNamespace(cwd=tmp_path, stdin=prompt, stdout=tmp_path/'out', stderr=tmp_path/'err',
                meter=None, token_target=None, deadline_epoch=None, receipt=receipt)
            process.stdout, process.stderr = Mock(), Mock()
            monkeypatch.setattr(os, 'set_blocking', lambda *args: None)
            monkeypatch.setattr(process_guard.selectors, 'DefaultSelector',
                lambda: SimpleNamespace(register=register, get_map=dict, close=lambda: None))
            process_guard.supervise(args, ['unused'])
    if runner == 'process_guard':
        process.stdout.close.assert_called_once_with()
        process.stderr.close.assert_called_once_with()
    assert events.index(('group', 42, signal.SIGKILL)) < events.index('wait')
    assert ('peers', signal.SIGKILL) in events
    record = json.loads(receipt.read_text())
    assert record['reason'] == 'supervisor_error'
    assert record['child_started'] is True and record['error_type'] == 'RuntimeError'
    assert record['returncode'] == (None if wait_timeout else -signal.SIGKILL)
    assert record['cleanup_confirmed'] is False


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin session ownership')
def test_exited_leader_pins_group_until_kill_grace(monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process
    signals = []
    child = SimpleNamespace(pid=42, returncode=None)

    def wait():
        child.returncode = 7
        return child.returncode

    child.wait = wait
    monkeypatch.setattr(darwin_process, '_child_status', lambda pid: signal.SIGCHLD)
    monkeypatch.setattr(os, 'killpg', lambda pid, number: signals.append((pid, number)))
    assert process_guard.session_exited(child)
    assert process_guard.poll_session(child, signal.SIGTERM) is None
    assert child.returncode is None and signals == [(42, signal.SIGTERM)]
    assert process_guard.poll_session(child, signal.SIGKILL) == 7
    assert process_guard.poll_session(child, signal.SIGTERM) == 7
    assert signals == [(42, signal.SIGTERM), (42, signal.SIGKILL)]


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin session ownership')
def test_lost_child_on_error_only_stops_retained_peers(monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process
    events = []
    child = SimpleNamespace(pid=42, returncode=None)
    monkeypatch.setattr(darwin_process, 'owns_child', lambda pid: False)
    monkeypatch.setattr(os, 'killpg', lambda *args: pytest.fail("lost group authority"))

    def stop(process, number):
        events.append((process.pid, number))
        return True

    process_guard.stop_after_error(child, SimpleNamespace(stop=stop))
    assert events == [(42, signal.SIGKILL)]


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process ownership')
def test_unobserved_group_never_confirms_cleanup(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process
    monkeypatch.setattr(psutil.Process, 'children', lambda *a, **kw: [])
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: False)
    tracker = process_guard.host_children()
    assert not tracker.stop(SimpleNamespace(returncode=0, pid=1234), signal.SIGTERM)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin group visibility')
def test_group_denial_requires_later_positive_absence(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process

    def denied(pgid):
        raise PermissionError

    monkeypatch.setattr(psutil.Process, 'children', lambda *args, **kwargs: [])
    tracker = process_guard.host_children()
    child = SimpleNamespace(returncode=0, pid=1234)
    monkeypatch.setattr(darwin_process, 'group_absent', denied)
    assert not tracker.stop(child, signal.SIGKILL)
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: True)
    assert tracker.stop(child, signal.SIGKILL)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin peer observation')
@pytest.mark.parametrize('phase', ['status', 'send'])
def test_inaccessible_peer_cannot_confirm_cleanup(monkeypatch, phase):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process

    class Peer:
        def is_running(self):
            return True

        def status(self):
            if phase == 'status':
                raise psutil.AccessDenied(42)
            return psutil.STATUS_RUNNING

        def send_signal(self, number):
            raise psutil.AccessDenied(42)

    peer = Peer()
    monkeypatch.setattr(psutil.Process, 'children', lambda *args, **kwargs: [peer])
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: True)
    tracker = process_guard.host_children()
    assert not tracker.stop(SimpleNamespace(returncode=0, pid=1234), signal.SIGKILL)
    assert peer in tracker.peers


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin peer observation')
def test_denied_descendant_scan_must_be_rechecked(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process

    def children(owner, *, recursive=False):
        if recursive:
            raise psutil.AccessDenied(42)
        return []

    monkeypatch.setattr(psutil.Process, 'children', children)
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: True)
    tracker = process_guard.host_children()
    child = SimpleNamespace(returncode=None, pid=1234)
    signals = []
    monkeypatch.setattr(darwin_process, 'owns_child', lambda pid: pid == child.pid)
    monkeypatch.setattr(os, 'killpg', lambda pid, sig: signals.append((pid, sig)))
    assert not tracker.stop(child, signal.SIGTERM)
    child.returncode = -signal.SIGTERM
    assert not tracker.stop(child, signal.SIGKILL)
    assert signals == [(child.pid, signal.SIGTERM)]
    monkeypatch.setattr(psutil.Process, 'children', lambda *args, **kwargs: [])
    assert tracker.stop(child, signal.SIGKILL)
