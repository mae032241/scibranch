"""Darwin Local launch boundaries, without a model or a scientific solver."""
import os
from pathlib import Path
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


def test_standalone_cwd_projects_only_inputs_and_artifacts(local_case):
    subject, accepted, source, _ = local_case
    work = Path(accepted['cwd'])
    (work / 'unrelated').write_text('private')
    argv, cwd, finish = mac_command.local_python(subject.config, accepted, accepted['command'], accepted['cwd'])
    run = Path(cwd)
    try:
        assert run != work and set(run.iterdir()) == {run / 'inputs', run / 'artifacts'}
        for name in ('inputs', 'artifacts'):
            assert (run / name).samefile(work / name)
        assert argv[-1] == str(source)
        params = {Path(path): name for name, path in
                  (item[2:].split('=', 1) for item in argv if item.startswith('-D'))}
        profile = argv[argv.index('-p') + 1]
        assert f'(subpath (param "{params[work]}"))' not in profile
        assert f'(subpath (param "{params[run.parent]}"))' in profile
    finally:
        finish(0, True, True)
    assert not run.exists() and (work / 'unrelated').is_file()


@pytest.mark.parametrize('scope', ['parents/002', 'global'])
def test_local_script_requires_exact_registered_input(local_case, scope):
    from scidiscovery.research_loop.shared_input_views import InputBinding
    subject, accepted, snapshot, _ = local_case
    snapshot.unlink()
    work = Path(accepted['cwd'])
    root = work.parents[2]
    original = root / 'original.py'
    original.write_text('pass')
    logical = work / 'inputs' / scope / 'source.py'
    mac_input_view.retire(root, work)
    mac_input_view.prepare_links(root, work, [InputBinding(logical, original, 'material')])
    accepted.update(source_script=str(logical), script=experiments.proof(original))
    argv, cwd, finish = mac_command.local_python(subject.config, accepted, accepted['command'], accepted['cwd'])
    try:
        assert argv[-1] == str(logical)
        assert (Path(cwd) / logical.relative_to(work)).samefile(original)
    finally:
        finish(0, True, True)
    accepted['script']['size_bytes'] += 1
    with pytest.raises(experiments.IntegrityError, match='accepted original'):
        mac_command.local_python(subject.config, accepted, accepted['command'], accepted['cwd'])


def test_ipc_grant_requires_experiment_writable_directory(tmp_path):
    for experiment, write in ((False, {tmp_path}), (True, {tmp_path / 'scratch'})):
        with pytest.raises(experiments.UnsupportedExecution, match='Local IPC'):
            mac_command.command_prefix(read={tmp_path}, write=write, protected=(),
                                       experiment=experiment, ipc_directory=tmp_path)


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


def _bind_attempt(local_case, monkeypatch, *, network):
    from pathlib import Path
    from scidiscovery.research_loop import execution, native_execution
    subject, accepted, _, _ = local_case
    work = Path(accepted['cwd'])
    root = work.parents[2]
    record = execution.origin(root, 1)
    record.mkdir(parents=True, exist_ok=True)
    task = dict(path=str(root/'jobs/001.json'))
    intent = dict(task_ref=task)
    job = dict(step=1, role='W', experiment_mode='local')
    settings = dict(experiment_mode='local', execution_config=dict(
        executor='local_execution:command', configuration=dict(run_argv=subject.config['run_argv'])),
        native_options=dict(workspace='workspace-write', network=network))
    native = dict(record=record, intent=intent, task_ref=task,
                  intent_proof=dict(path=str(record/'native-intent.json')))
    facts = dict(root=root, work=work, target=work, job=job, native=native, policy=settings)
    native_execution.prepare_from_facts(root, 1, record, work, root/'home', ['codex'],
        resume_position=None, job=job, intent=intent, settings=settings, source_facts=facts,
        selected_code=[], material_sources={}, projection=None)
    attempt = accepted['native_attempt'] = dict(number=0, execution_key=task)
    launch = mac_command.bind_local_python(record, work, attempt)
    monkeypatch.setattr(worker_execution_bridge, 'local_process_launch', lambda *args, **kwargs: launch(*args))
    return launch


def test_local_runtime_binds_launcher_and_literal_dylib(local_case, monkeypatch, tmp_path):
    from scidiscovery.research_loop import python_environment as python
    subject, accepted, _, _ = local_case
    launcher = tmp_path / 'python'
    target = tmp_path / 'python3'
    target.touch(mode=0o700)
    launcher.symlink_to(target)
    subject.config['run_argv'][0] = accepted['command'][0] = str(launcher)
    cellar = tmp_path / 'Cellar'
    library = cellar / 'openssl/1/lib/libssl.dylib'
    library.parent.mkdir(parents=True)
    library.touch()
    monkeypatch.setattr(python, '_CELLARS', (cellar,))
    monkeypatch.setattr(python, 'runtime_roots', lambda _: [sys.base_prefix])
    monkeypatch.setattr(python, 'darwin_runtime_files', lambda *args: [str(library)])
    launch = _bind_attempt(local_case, monkeypatch, network=False)
    monkeypatch.setattr(python, 'darwin_runtime_files', lambda *args: pytest.fail('runtime re-probed'))
    argv, _, finish = launch(subject.config, accepted, accepted['command'], accepted['cwd'])
    try:
        profile = argv[argv.index('-p') + 1]
        parameters = {path: name for name, path in
                      (item[2:].split('=', 1) for item in argv if item.startswith('-D'))}
        assert f'(literal (param "{parameters[str(library)]}"))' in profile
        for path in (library, library.parent, cellar):
            assert f'(subpath (param "{parameters[str(path)]}"))' not in profile
        scratch = next(item.partition('=')[2] for item in argv if item.startswith('TMPDIR='))
        assert f'(allow network* (subpath (param "{parameters[scratch]}")))' in profile
        assert 'remote tcp' not in profile
    finally:
        finish(0, True, True)
    launcher.unlink()
    launcher.symlink_to(sys.executable)
    with pytest.raises(experiments.IntegrityError, match='launcher target'):
        launch(subject.config, accepted, accepted['command'], accepted['cwd'])
    subject.config['run_argv'][0] = accepted['command'][0] = sys.executable
    with pytest.raises(experiments.IntegrityError, match='frozen attempt'):
        launch(subject.config, accepted, accepted['command'], accepted['cwd'])


@pytest.mark.process_e2e
@pytest.mark.parametrize('network', [False, True])
def test_local_ipc_and_loopback_follow_attempt(local_case, monkeypatch, network):
    import socket
    subject, accepted, source, receipts = local_case
    _bind_attempt(local_case, monkeypatch, network=network)
    work = Path(accepted['cwd'])
    private = work / 'unrelated'
    private.write_text('private')
    source.write_text('''import errno, multiprocessing, os, socket, sys
from multiprocessing.connection import Listener, Client

def child(address):
    assert os.path.isdir("inputs")
    with open("artifacts/child", "w") as result:
        result.write(os.getcwd())
    with Client(address, family="AF_UNIX") as link:
        link.send(42)

if __name__ == "__main__":
    assert set(os.listdir(os.getcwd())) == {"inputs", "artifacts"}
    try:
        open(sys.argv[4]).close()
    except PermissionError:
        pass
    else:
        raise AssertionError("private workspace file readable")
    with socket.socket() as tcp:
        tcp.settimeout(1)
        status = tcp.connect_ex(("127.0.0.1", int(sys.argv[1])))
        if sys.argv[2] == "True":
            assert status == 0, status
        else:
            assert status in (errno.EPERM, errno.EACCES), status
    with socket.socket(socket.AF_UNIX) as outside:
        assert outside.connect_ex(sys.argv[3]) in (errno.EPERM, errno.EACCES)
    with Listener(family="AF_UNIX") as listener:
        assert listener.address.startswith(os.environ["TMPDIR"] + "/")
        process = multiprocessing.get_context("spawn").Process(target=child, args=(listener.address,))
        process.start()
        with listener.accept() as link:
            assert link.recv() == 42
        process.join(2)
        assert process.exitcode == 0, process.exitcode
''')
    with tempfile.TemporaryDirectory(dir='/private/tmp') as peer, socket.socket() as tcp, \
            socket.socket(socket.AF_UNIX) as outside:
        tcp.bind(('127.0.0.1', 0))
        tcp.listen()
        outside.bind(peer + '/outside')
        outside.listen()
        accepted['command'].extend([str(tcp.getsockname()[1]), str(network), outside.getsockname(), str(private)])
        subject._execute('check', accepted)
    terminal = receipts['terminal.json']
    assert terminal['returncode'] == 0, (source.parent / 'stderr.raw').read_text()
    assert terminal['cleanup_confirmed'] and terminal['transport_complete']
    artifact = work / 'artifacts/child'
    assert artifact.stat().st_mode & 0o077 == 0
    assert not Path(artifact.read_text()).exists()


@pytest.mark.process_e2e
def test_local_homebrew_python_stdlib_extensions(local_case, monkeypatch):
    from pathlib import Path
    subject, accepted, source, receipts = local_case
    for prefix in (Path('/opt/homebrew'), Path('/usr/local')):
        python = prefix / 'bin/python3'
        if python.is_file() and python.resolve().is_relative_to(prefix / 'Cellar'):
            break
    else:
        pytest.skip('No Homebrew python3 installation')
    subject.config['run_argv'][0] = accepted['command'][0] = str(python)
    _bind_attempt(local_case, monkeypatch, network=False)
    source.write_text('''import _decimal, lzma, multiprocessing, sqlite3, ssl
assert ssl.OPENSSL_VERSION and sqlite3.sqlite_version and lzma.compress(b"42")
''')
    subject._execute('check', accepted)
    terminal = receipts['terminal.json']
    assert terminal['returncode'] == 0, (source.parent / 'stderr.raw').read_text()
    assert terminal['cleanup_confirmed'] and terminal['transport_complete']
