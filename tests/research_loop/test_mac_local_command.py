"""Darwin Local launch boundaries, without a model or a scientific solver."""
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
