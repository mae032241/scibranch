"""Darwin Local launch boundaries, without a model or a scientific solver."""
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import (contracts, experiments, local_experiments, mac_command,
                                        mac_input_view, worker_execution_bridge)

pytestmark = pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin Local execution')


@pytest.fixture
def local_case(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    root = tmp_path / 'instance'
    work = contracts.workspace(root, 1)
    (work / 'artifacts').mkdir(parents=True)
    contracts.write(root / 'jobs/001.json', dict(step=1))
    mac_input_view.prepare_links(root, work, [])
    records = root / 'host-runtime/experiment-control/001/records'
    directory = records / 'calls/check'
    directory.mkdir(parents=True)
    source = directory / 'source.py'
    source.write_text('pass\n')
    config = dict(run_argv=[sys.executable, '-I'], scope=dict(step=1),
                  record_dir=str(records), max_seconds=6)
    accepted = dict(command=[*config['run_argv'], str(source)], call_id='check',
                    script_index=2, interface={}, cwd=str(work))
    subject = object.__new__(local_experiments.LocalExecution)
    subject.config = config
    subject.frozen_interface = None
    receipts = {}
    subject.records = SimpleNamespace(root=records, directory=lambda _: directory,
        publish=lambda call, name, body: receipts.update({name: body}))
    subject.completion = lambda *args, **kwargs: {}
    monkeypatch.setattr(experiments, 'verify_scientific_inputs', lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_execution_bridge, 'local_process_launch',
        lambda *args, **kwargs: mac_command.local_python(*args))
    return subject, accepted, source, receipts


def test_experiment_signal_scope_is_local_only(local_case):
    subject, accepted, _, _ = local_case
    argv, _, finish = mac_command.local_python(subject.config, accepted, accepted['command'], accepted['cwd'])
    try:
        profile = argv[argv.index('-p') + 1]
        assert '(allow signal (target same-sandbox))' in profile
        assert '(allow signal)' not in profile
        ordinary = mac_command.command_prefix(read=(), write=(), protected=())[-1]
        assert '(allow signal (target self))' in ordinary and 'same-sandbox' not in ordinary
    finally:
        finish(0, True, True)


@pytest.mark.parametrize('expired', [False, True])
def test_local_does_not_inherit_bridge_watch_pipe(local_case, monkeypatch, tmp_path, expired):
    subject, accepted, _, _ = local_case
    def spawn(command, **options):
        assert not expired
        assert options.get('stdin') == subprocess.DEVNULL
        assert options['pass_fds'] == () and options['start_new_session']
        raise OSError('stop before spawn')
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    if expired:
        subject._execution_deadline = lambda accepted: 0.
    with pytest.raises(OSError, match='deadline reached' if expired else 'stop before spawn'):
        subject._execute('check', accepted)
    assert not any(p.name.startswith('scid-local-') for p in tmp_path.iterdir())


def test_prelaunch_cleanup_error_keeps_original_timeout(local_case, monkeypatch):
    subject, accepted, _, receipts = local_case
    subject._execution_deadline = lambda accepted: 0.

    def cleanup(returncode, stopped, complete):
        assert returncode is None and stopped and not complete
        raise PermissionError('cannot retire')

    monkeypatch.setattr(worker_execution_bridge, 'local_process_launch',
        lambda config, accepted, command, cwd, **kwargs: (command, cwd, cleanup))
    with pytest.raises(TimeoutError, match='deadline reached') as caught:
        subject._execute('check', accepted)
    assert isinstance(caught.value.__cause__, PermissionError)
    assert receipts == {}


def test_runtime_capture_failure_is_an_unsupported_launch(monkeypatch):
    from scidiscovery.plugin_configuration import PluginConfigurationError
    from scidiscovery.research_loop import native_execution, python_environment

    def unavailable(interpreter):
        raise PluginConfigurationError('python_probe_timeout', 'runtime probe expired')

    monkeypatch.setattr(python_environment, 'runtime_roots', unavailable)
    settings = dict(execution_config=dict(executor='local_execution:command',
        configuration=dict(run_argv=['/scientific/bin/python3'])))
    with pytest.raises(experiments.UnsupportedExecution, match='runtime could not be captured') as caught:
        native_execution._experiment_python(settings, sys.executable)
    assert isinstance(caught.value.__cause__, PluginConfigurationError)


@pytest.mark.parametrize('fault,clean', [
    ('process.json', True), ('terminal.json', True), ('process.json', False), ('process.json', None)])
def test_post_spawn_receipt_fault_retires_only_stopped_views(local_case, tmp_path, monkeypatch, fault, clean):
    from scidiscovery.research_loop import runtime
    subject, accepted, _, receipts = local_case
    def drained_pipe():
        reader, writer = os.pipe()
        os.close(writer)
        return os.fdopen(reader, 'rb')
    process = SimpleNamespace(pid=123, stdout=drained_pipe(), stderr=drained_pipe(), returncode=0)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: process)
    monkeypatch.setattr(runtime, 'process_identity', lambda *a, **kw: dict(pid=123))
    stopped = []
    monkeypatch.setattr(runtime, 'stop_session', lambda *a: stopped.append(a))
    def cleanup(identity):
        if clean is None:
            raise PermissionError('cannot inspect group')
        return 'observed_group_cleaned' if clean else 'cleanup_unknown'
    monkeypatch.setattr(runtime, 'cleanup_owned_group', cleanup)
    monkeypatch.setattr(runtime, 'poll_session', lambda process: 0)
    publish = subject.records.publish
    def fail(call, name, body):
        if name == fault:
            raise OSError('receipt unavailable')
        publish(call, name, body)
    subject.records.publish = fail
    with pytest.raises(OSError, match='receipt unavailable') as caught:
        subject._execute('check', accepted)
    if clean is None:
        assert isinstance(caught.value.__cause__, PermissionError)
    assert stopped == [(process, dict(pid=123))]
    assert process.stdout.closed and process.stderr.closed
    assert 'terminal.json' not in receipts
    assert bool(list(tmp_path.glob('scid-local-*'))) == (not clean)


@pytest.mark.process_e2e
def test_local_can_stop_own_children_but_not_external_peer(local_case):
    subject, accepted, source, receipts = local_case
    source.write_text('''import os, signal, subprocess, sys
assert os.path.samestat(os.fstat(0), os.stat('/dev/null')) and not sys.stdin.read(1)
try:
    os.kill(int(sys.argv[1]), signal.SIGCONT)
except PermissionError:
    pass
else:
    raise AssertionError('signal reached an outside peer')
with subprocess.Popen(['/bin/sleep', '3']) as child:
    child.terminate()
    assert child.wait(timeout=1) == -signal.SIGTERM
try:
    subprocess.run(['/bin/sleep', '3'], timeout=.2)
except subprocess.TimeoutExpired:
    pass
else:
    raise AssertionError('timeout did not kill the child')
''')
    with subprocess.Popen(['/bin/sleep', '10'], start_new_session=True) as outside:
        try:
            accepted['command'].append(str(outside.pid))
            subject._execute('check', accepted)
            terminal = receipts['terminal.json']
            assert terminal['returncode'] == 0, (source.parent / 'stderr.raw').read_text()
            assert terminal['cleanup_confirmed'] and terminal['transport_complete']
            assert outside.poll() is None
        finally:
            outside.kill()
