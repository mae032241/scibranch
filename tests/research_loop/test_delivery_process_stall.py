"""Finite real leaf fault injection; no model, remote service or resubmission."""
import subprocess
import sys
import io
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import delivery


@pytest.mark.process_e2e
@pytest.mark.parametrize('fault', ['identity', 'receipt', 'read', 'spool'])
def test_post_spawn_fault_reaps_owned_leaf_and_closes_pipes(tmp_path, monkeypatch, fault):
    adapter = tmp_path / 'leaf.py'
    adapter.write_text('import os,time\nwhile True:\n os.write(1,b"output\\n");time.sleep(.01)\n')
    spawned = []
    popen = subprocess.Popen
    def launch(*args, **kwargs):
        process = popen(*args, **kwargs)
        spawned.append(process)
        return process
    monkeypatch.setattr(delivery.subprocess, 'Popen', launch)
    def fail(*args, **kwargs):
        raise OSError('injected ' + fault)
    if fault == 'identity':monkeypatch.setattr(delivery.runtime, 'process_identity', fail)
    temporary = delivery.tempfile.TemporaryFile
    if fault == 'spool':
        class BrokenSpool:
            def __enter__(self):
                self.stream = temporary()
                return self
            def __exit__(self, *args):self.stream.close()
            def write(self, block):fail()
        def open_file(*args, **kwargs):
            return temporary(*args, **kwargs) if kwargs.get('mode') == 'w+' else BrokenSpool()
        monkeypatch.setattr(delivery.tempfile, 'TemporaryFile', open_file)
    def receipt(*args):
        if fault == 'receipt':fail()
        if fault == 'read':monkeypatch.setattr(delivery.os, 'read', fail)
    with pytest.raises(OSError, match='injected ' + fault):
        delivery._call(dict(launcher_argv=[sys.executable], adapter=str(adapter)),
            dict(operation_id='original-operation', phase='promote'), 1, on_process=receipt)
    assert len(spawned) == 1
    process = spawned[0]
    try:
        assert process.wait(timeout=1) is not None
        assert process.stdout.closed and process.stderr.closed
    finally:
        if process.poll() is None:process.kill();process.wait(timeout=2)


@pytest.mark.parametrize('fault,expected', [
    ('timeout', 'TimeoutError'), ('exit', 'returncode=7'), ('json', 'JSONDecodeError')])
def test_leaf_transport_cause_is_reported_once_without_replaying(tmp_path, monkeypatch, fault, expected):
    """Exercise the real collector with inert pipes, never dispatch an adapter."""
    class Pipe(io.BytesIO):
        def __init__(self, content, number):super().__init__(content);self.number = number
        def fileno(self):return self.number
    process = SimpleNamespace(pid=123, returncode=None if fault == 'timeout' else 7 if fault == 'exit' else 0,
        stdout=Pipe(b'not JSON', 101),
        stderr=Pipe(b'OSError: broken transport endpoint=private.invalid token=secret-value /private/location/hidden.bin', 102))
    process.poll = lambda: process.returncode
    process.wait = lambda timeout: process.returncode
    process.kill = lambda: setattr(process, 'returncode', -9)
    calls = []
    def launch(*args, **kwargs):calls.append((args, kwargs));return process
    class Selector:
        def __init__(self):self.pipes = {}
        def __enter__(self):return self
        def __exit__(self, *args):pass
        def register(self, pipe, event):self.pipes[pipe.fileno()] = pipe
        def unregister(self, pipe):del self.pipes[pipe.fileno()]
        def get_map(self):return self.pipes
        def select(self, timeout):
            assert polls, 'An inherited open pipe must not hide leader exit'
            return [(SimpleNamespace(fileobj=pipe), None) for pipe in self.pipes.values()]
    monkeypatch.setattr(delivery.subprocess, 'Popen', launch)
    monkeypatch.setattr(delivery.selectors, 'DefaultSelector', Selector)
    pipes = {pipe.fileno(): pipe for pipe in (process.stdout, process.stderr)}
    monkeypatch.setattr(delivery.os, 'read', lambda descriptor, size: pipes[descriptor].read(size))
    monkeypatch.setattr(delivery.runtime, '_subreaper', lambda: None)
    monkeypatch.setattr(delivery.runtime, 'process_identity', lambda *args, session_child: dict(task_ref='f'*64, pgid=123))
    polls = []
    def poll(child):
        polls.append(child.pid)
        return child.poll()
    monkeypatch.setattr(delivery.runtime, 'poll_session', poll)
    monkeypatch.setattr(delivery.runtime, 'process_matches', lambda *args: False)
    monkeypatch.setattr(delivery.runtime, 'cleanup_owned_group', lambda identity: 'observed_group_cleaned')
    ticks = iter([0., 2.])
    monkeypatch.setattr(delivery.time, 'clock_gettime', lambda clock: next(ticks) if fault == 'timeout' else 0.)
    spec = dict(launcher_argv=['inert-launcher'], adapter='inert-adapter')
    request = dict(operation_id='f'*64, phase='promote')
    diagnostics, record = delivery._diagnostic_recorder(tmp_path, spec, request)
    value = delivery._call(spec, request, 1, evidence=delivery.leaf_output(tmp_path), on_diagnostic=record)
    assert value is None and len(calls) == 1 and len(diagnostics) == 1
    diagnostic = diagnostics[0]
    assert expected in diagnostic and 'operation_id=' + 'f'*64 in diagnostic
    assert 'host-delivery/leaf-output/' in diagnostic and 'phase=promote' in diagnostic
    if fault != 'timeout':
        assert 'OSError: broken transport' in diagnostic
        assert all(private not in diagnostic for private in ('private.invalid', 'secret-value', 'hidden.bin'))
    assert process.stdout.closed and process.stderr.closed


def test_leaf_start_error_keeps_original_exception_type_and_reference(tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):raise FileNotFoundError(2, 'launcher original missing', '/private/hidden/bin')
    monkeypatch.setattr(delivery.subprocess, 'Popen', unavailable)
    monkeypatch.setattr(delivery.runtime, '_subreaper', lambda: None)
    spec = dict(launcher_argv=['inert-launcher'], adapter='inert-adapter')
    request = dict(operation_id='e'*64, phase='confirm', candidate_id='original', artifact_ref={})
    diagnostics, record = delivery._diagnostic_recorder(tmp_path, spec, request)
    value = delivery._call(spec, request, 1, evidence=delivery.leaf_output(tmp_path), on_diagnostic=record)
    assert value['status'] == 'unknown' and value['note'] == 'delivery_process_unavailable'
    assert len(diagnostics) == 1
    assert 'FileNotFoundError' in diagnostics[0] and 'Errno 2' in diagnostics[0]
    assert 'host-delivery/leaf-output/' in diagnostics[0] and 'hidden' not in diagnostics[0]
