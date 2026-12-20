"""Darwin Local launch boundaries, without a model or a scientific solver."""
import os
from pathlib import Path
import re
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
    with pytest.raises(experiments.UnsupportedExecution, match='Local IPC'):
        mac_command.command_prefix(read=(), write=(), protected=(), experiment=True, shm_name='outside')


def test_local_shm_requires_new_frozen_grant(local_case, tmp_path):
    subject, accepted, _, _ = local_case
    work = Path(accepted['cwd'])
    attempt = accepted['native_attempt'] = dict(number=0)
    record = tmp_path / 'native-execution-permissions.json'
    permissions = dict(executor='local_execution:command', native_attempt=attempt, workspace=str(work),
                       experiment_local_ipc=True)
    contracts.write(record, permissions)
    launch = mac_command.bind_local_python(tmp_path, work, attempt)
    argv, _, finish = launch(subject.config, accepted, accepted['command'], accepted['cwd'])
    try:
        assert not any('SCIBRANCH_SHM_NAME' in arg or 'ipc-posix' in arg for arg in argv)
    finally:
        finish(0, True, True)
    for change in (dict(experiment_named_shm='outside'), dict(experiment_named_shm=True, experiment_local_ipc=False)):
        contracts.write(record, {**permissions, **change})
        with pytest.raises(experiments.IntegrityError, match='attempt'):
            mac_command.bind_local_python(tmp_path, work, attempt)


def test_local_and_custom_signals_stay_inside_the_same_sandbox(local_case):
    subject, accepted, _, _ = local_case
    argv, _, finish = mac_command.local_python(subject.config, accepted, accepted['command'], accepted['cwd'])
    try:
        profile = argv[argv.index('-p') + 1]
        assert '(allow signal (target same-sandbox))' in profile
        assert '(allow signal)' not in profile
        ordinary = mac_command.command_prefix(read=(), write=(), protected=())[-1]
        assert '(allow signal (target same-sandbox))' in ordinary and '(allow signal)' not in ordinary
        assert 'network-outbound' not in ordinary and 'ipc-posix' not in ordinary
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


def _bind_attempt(local_case, monkeypatch, *, network, sandbox=None):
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
        native_options=dict(workspace='workspace-write', network=network, sandbox_workspace_write=sandbox or {}))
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


@pytest.mark.process_e2e
def test_local_excluded_tmpdir_preserves_artifact_writes(local_case, monkeypatch):
    subject, accepted, source, receipts = local_case
    _bind_attempt(local_case, monkeypatch, network=False, sandbox=dict(exclude_tmpdir_env_var=True))
    source.write_text('''from pathlib import Path
import os
assert 'SCIBRANCH_SHM_NAME' not in os.environ
for key in ('TMPDIR', 'HOME', 'XDG_RUNTIME_DIR'):
    try:
        (Path(os.environ[key]) / 'unexpected').touch()
    except PermissionError:
        continue
    raise AssertionError(key)
Path('artifacts/answer').write_text('42')
''')
    subject._execute('check', accepted)
    assert receipts['terminal.json']['returncode'] == 0, (source.parent / 'stderr.raw').read_text()
    assert (Path(accepted['cwd']) / 'artifacts/answer').read_text() == '42'


def test_local_shm_scopes_name_and_cleanup_to_one_stopped_call(local_case, monkeypatch):
    import _posixshmem
    from scidiscovery.research_loop import host_clock
    subject, accepted, source, _ = local_case
    monkeypatch.setattr(host_clock, 'boot_id', lambda: 'aaaa1111-1111-1111-1111-111111111111')
    monkeypatch.setenv('SCIBRANCH_SHM_NAME', 'outside')
    launch = _bind_attempt(local_case, monkeypatch, network=False)
    removed = []
    def unlink(name):
        removed.append(name)
        raise PermissionError('cannot retire name')
    monkeypatch.setattr(_posixshmem, 'shm_unlink', unlink)
    names = set()
    for _ in range(2):
        argv, cwd, finish = launch(subject.config, accepted, accepted['command'], accepted['cwd'])
        name = next(arg.partition('=')[2] for arg in argv if arg.startswith('SCIBRANCH_SHM_NAME='))
        assert re.fullmatch('scid-[0-9a-f]{24}', name) and name not in names
        assert f'-DSHM=/{name}' in argv
        profile = argv[argv.index('-p') + 1]
        assert [line for line in profile.splitlines() if 'ipc-posix' in line] == [
            '(allow ipc-posix-shm* (ipc-posix-name (param "SHM")))']
        pending = source.parent / mac_command.SHM_PENDING
        assert not pending.exists()
        finish.publish_shm()
        finish(-9, False, False)
        assert Path(cwd).exists() and len(removed) == len(names)
        with pytest.raises(PermissionError, match='cannot retire name'):
            finish(-9, True, False)
        names.add(name)
        assert removed[-1] == '/' + name and not Path(cwd).exists()
        assert pending.read_text() == name and pending.stat().st_mode & 0o777 == 0o400
        identity = dict(mac_shm_binding=finish.mac_shm_binding, pid=123, pgid=123, sid=123,
                        boot_id='bbbb2222-2222-2222-2222-222222222222')
        with pytest.raises(experiments.IntegrityError, match='shared memory'):
            mac_command.recover_shm(source.parent, dict(identity, mac_shm_binding='changed'))
        mac_command.recover_shm(source.parent, identity)
        assert not pending.exists() and len(removed) == len(names)


@pytest.mark.parametrize('fault', ['identity', 'publish', 'marker', 'excluded_tmpdir', 'legacy', 'no_grant'])
def test_local_shm_failed_identity_never_releases_launcher(local_case, monkeypatch, fault):
    import _posixshmem
    from scidiscovery.research_loop import atomic_files, runtime
    subject, accepted, source, receipts = local_case
    named = fault in ('identity', 'publish', 'marker')
    if fault in ('legacy', 'no_grant'):
        work = Path(accepted['cwd'])
        record = source.parent / 'attempt'
        attempt = accepted['native_attempt'] = dict(number=0)
        if fault == 'legacy':
            contracts.write(record / 'native-execution-permissions.json', dict(
                executor='local_execution:command', native_attempt=attempt, workspace=str(work),
                experiment_local_ipc=True))
        launch = mac_command.bind_local_python(record, work, attempt)
        monkeypatch.setattr(worker_execution_bridge, 'local_process_launch', lambda *args, **kw: launch(*args))
    else:
        _bind_attempt(local_case, monkeypatch, network=False, sandbox=dict(exclude_tmpdir_env_var=not named))
    reader, writer = os.pipe()
    process = SimpleNamespace(pid=123, stdin=os.fdopen(writer, 'wb'), returncode=None,
        stdout=open(os.devnull, 'rb'), stderr=open(os.devnull, 'rb'))
    views = []
    pending = source.parent / mac_command.SHM_PENDING
    def spawn(command, **options):
        assert options['stdin'] == subprocess.PIPE
        assert 'read -r && exec </dev/null' in command[command.index('-c')+1]
        assert any(arg.startswith('SCIBRANCH_SHM_NAME=') for arg in command) is named
        assert not pending.exists()
        views.append(Path(options['cwd']))
        return process
    def fail(*args, **kwargs):
        raise OSError('identity unavailable')
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    monkeypatch.setattr(runtime, 'process_identity', fail if fault == 'identity' else lambda *a, **kw: dict(pid=123))
    monkeypatch.setattr(runtime, 'stop_session', lambda child, identity: setattr(child, 'returncode', 125))
    monkeypatch.setattr(runtime, 'cleanup_owned_group', lambda identity: 'observed_group_cleaned')
    monkeypatch.setattr(_posixshmem, 'shm_unlink', lambda name: pytest.fail('unreleased name'))
    if fault == 'marker':
        def fail_marker(path, data):
            assert path == pending
            assert receipts['process.json']['mac_shm_binding'] == mac_command._shm_binding(source.parent, data.decode())
            raise OSError('identity unavailable')
        monkeypatch.setattr(atomic_files, 'publish_bytes', fail_marker)
    else:
        def fail_process(call, filename, body):
            assert filename == 'process.json' and ('mac_shm_binding' in body) is named
            fail()
        subject.records.publish = fail_process
    with os.fdopen(reader, 'rb') as gate, process.stdin, process.stdout, process.stderr:
        with pytest.raises(OSError, match='identity unavailable'):
            subject._execute('check', accepted)
        assert process.stdin.closed and gate.read() == b''
    assert not views[0].exists() and not (source.parent / mac_command.SHM_PENDING).exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('excluded', [False, True])
def test_local_shm_bridge_eof_never_starts_python(local_case, monkeypatch, excluded):
    subject, accepted, source, _ = local_case
    launch = _bind_attempt(local_case, monkeypatch, network=False, sandbox=dict(exclude_tmpdir_env_var=excluded))
    source.write_text('raise AssertionError("unexpected execution")')
    command, cwd, finish = launch(subject.config, accepted, accepted['command'], accepted['cwd'])
    try:
        result = subprocess.run(command, cwd=cwd, input=b'', capture_output=True, timeout=5)
        assert result.returncode == 125, result.stderr
    finally:
        finish(None, True, False)


@pytest.mark.parametrize('terminal', [True, False])
def test_local_shm_watchdog_needs_stopped_owner(local_case, monkeypatch, tmp_path, terminal, request):
    import _posixshmem
    import shutil
    from scidiscovery.research_loop import configuration_updates, execution, host_clock, protocol, runtime
    subject, accepted, source, _ = local_case
    launch = _bind_attempt(local_case, monkeypatch, network=False)
    _, cwd, finish = launch(subject.config, accepted, accepted['command'], accepted['cwd'])
    request.addfinalizer(lambda: shutil.rmtree(Path(cwd).parent))
    directory = source.parent
    pending = directory / mac_command.SHM_PENDING
    finish.publish_shm()
    name = pending.read_text()
    removed = []
    monkeypatch.setattr(_posixshmem, 'shm_unlink', removed.append)
    monkeypatch.setattr(host_clock, 'boot_id', lambda: 'current')
    config = dict(subject.config, execution_interface=dict(executor='local_execution:command'))
    contracts.write(tmp_path / 'experiment-config.json', config)
    monkeypatch.setattr(execution, 'record', lambda *a: tmp_path)
    monkeypatch.setattr(configuration_updates, 'for_job', lambda *a: {})
    monkeypatch.setattr(protocol, 'stage_scope', lambda *a: config['scope'])
    monkeypatch.setattr(experiments, 'load', lambda *a, **kw: None)
    monkeypatch.setattr(experiments.Records, 'accepted', lambda *a: dict(local_observation_version=1))
    monkeypatch.setattr(runtime, 'signal_observed_group', lambda *a: 'observed_group_signalled')
    monkeypatch.setattr(runtime, 'bound_group_stopped', lambda *a: False)
    contracts.write(directory / 'process.json', dict(task_ref=dict(path=str(directory/'accepted.json')),
        pid=123, sid=123, pgid=123, boot_id='current', mac_shm_binding=finish.mac_shm_binding))
    job = dict(step=1, role='W', experiment_mode='local')
    assert local_experiments.cleanup(tmp_path, job, watchdog=True) == 'cleanup_unknown'
    assert pending.exists() and not removed
    if terminal:
        contracts.write(directory / 'terminal.json', dict(call_id='check', scope=config['scope'], cleanup_confirmed=True))
        with experiments.Records(config).lease('local-writer-check.lock'):
            assert local_experiments.cleanup(tmp_path, job, watchdog=True) == 'cleanup_unknown'
            assert pending.exists() and not removed
    else:
        observations = iter([False, True])
        monkeypatch.setattr(runtime, 'bound_group_stopped', lambda *a: next(observations))
    assert local_experiments.cleanup(tmp_path, job, watchdog=True) == 'observed_group_cleaned'
    assert removed == ['/' + name] and not pending.exists()
    mac_command.recover_shm(directory, {})
    assert removed == ['/' + name]


def test_unreleased_marker_already_retired_when_writer_lease_acquired(tmp_path):
    # A concurrent writer retired the marker before cleanup took the lease.
    mac_command.discard_unreleased_marker(tmp_path, {})


@pytest.mark.parametrize('conflict', [None, 'lookup', 'wrong_handle', 'sealed', 'output', 'marker', 'terminal', 'unreadable_process'])
def test_local_shm_legacy_unreleased_marker_requires_writer_lease(local_case, monkeypatch, tmp_path, conflict):
    import _posixshmem
    from scidiscovery.research_loop import configuration_updates, execution, protocol
    subject, accepted, source, _ = local_case
    config = dict(subject.config, execution_interface=dict(executor='local_execution:command'))
    contracts.write(tmp_path / 'experiment-config.json', config)
    monkeypatch.setattr(execution, 'record', lambda *a: tmp_path)
    monkeypatch.setattr(configuration_updates, 'for_job', lambda *a: {})
    monkeypatch.setattr(protocol, 'stage_scope', lambda *a: config['scope'])
    monkeypatch.setattr(experiments, 'load', lambda *a, **kw: None)
    monkeypatch.setattr(experiments.Records, 'accepted', lambda self, call: self._accepted_document(self.directory(call)))
    monkeypatch.setattr(_posixshmem, 'shm_unlink', lambda name: pytest.fail('unbound OS name'))
    directory = source.parent
    contracts.write(directory / 'accepted.json', dict(accepted, scope=config['scope'], local_observation_version=1))
    pending = directory / mac_command.SHM_PENDING
    pending.write_text('invalid' if conflict == 'marker' else 'scid-' + 'a'*24)
    for stream in ('stdout.raw', 'stderr.raw'):
        (directory / stream).touch()
    if conflict == 'sealed':
        (directory / 'stdout.raw').chmod(0o400)
    elif conflict == 'output':
        (directory / 'stderr.raw').write_bytes(b'error')
    elif conflict == 'terminal':
        contracts.write(directory / 'terminal.json', dict(call_id='check', scope=config['scope'], cleanup_confirmed=True))
    elif conflict == 'unreadable_process':
        (directory / 'process.json').symlink_to(directory / 'missing')
    elif conflict in ('lookup', 'wrong_handle'):
        handle = dict(call_id='check', scope=config['scope'], external_run_id='check' if conflict == 'lookup' else 'other')
        contracts.write(directory / 'submission.json', handle)
    job = dict(step=1, role='W', experiment_mode='local')
    with experiments.Records(config).lease('local-writer-check.lock'):
        assert local_experiments.cleanup(tmp_path, job) == 'cleanup_unknown'
        assert pending.exists()
    assert local_experiments.cleanup(tmp_path, job) == 'cleanup_unknown'
    assert pending.exists() is (conflict not in (None, 'lookup'))
    if conflict in ('lookup', 'wrong_handle'):
        assert contracts.read(directory / 'submission.json') == handle
    assert not (directory / 'completed.json').exists()


@pytest.mark.parametrize('fault', ['missing', 'malformed', 'denied', 'binding', 'owner', 'null_pid', 'accepted_key', 'accepted_type'])
def test_local_shm_cleanup_continues_after_one_damaged_call(local_case, monkeypatch, tmp_path, fault, caplog):
    import _posixshmem
    from scidiscovery.research_loop import configuration_updates, execution, host_clock, protocol, runtime
    subject, _, source, _ = local_case
    config = dict(subject.config, execution_interface=dict(executor='local_execution:command'))
    contracts.write(tmp_path / 'experiment-config.json', config)
    monkeypatch.setattr(execution, 'record', lambda *a: tmp_path)
    monkeypatch.setattr(configuration_updates, 'for_job', lambda *a: {})
    monkeypatch.setattr(protocol, 'stage_scope', lambda *a: config['scope'])
    monkeypatch.setattr(experiments, 'load', lambda *a, **kw: None)
    def load_accepted(self, call):
        if call == 'check' and fault in ('accepted_key', 'accepted_type'):
            raise (KeyError if fault == 'accepted_key' else TypeError)('damaged original')
        return dict(local_observation_version=1)
    monkeypatch.setattr(experiments.Records, 'accepted', load_accepted)
    monkeypatch.setattr(host_clock, 'boot_id', lambda: 'current')
    stopped = []
    def stop(identity):
        stopped.append(identity['pid'])
        return 'observed_group_cleaned'
    monkeypatch.setattr(runtime, 'cleanup_owned_group', stop)
    removed = []
    def unlink(name):
        if fault == 'denied' and name == '/scid-' + 'a'*24:
            raise PermissionError('cannot retire first object')
        removed.append(name)
    monkeypatch.setattr(_posixshmem, 'shm_unlink', unlink)
    first = source.parent
    second = first.with_name('second')
    second.mkdir()
    for directory, pid, digit in ((first, 123, 'a'), (second, 456, 'b')):
        name = 'scid-' + digit*24
        (directory / mac_command.SHM_PENDING).write_text(name)
        identity = dict(task_ref=dict(path=str(directory/'accepted.json')), pid=pid, pgid=pid, sid=pid,
                        mac_shm_binding=mac_command._shm_binding(directory, name), boot_id='current')
        if directory == first:
            contracts.write(directory / 'terminal.json', dict(call_id=directory.name, scope=config['scope'],
                                                              cleanup_confirmed=True))
            if fault == 'missing':
                del identity['boot_id']
            elif fault == 'malformed':
                identity['boot_id'] = 'not-a-uuid'
            elif fault == 'binding':
                identity['mac_shm_binding'] = 'other-call'
            elif fault == 'owner':
                identity['task_ref'] = dict(path=str(second/'accepted.json'))
            elif fault == 'null_pid':
                identity.update(pid=None, sid=None, pgid=None)
        contracts.write(directory / 'process.json', identity)
    job = dict(step=1, role='W', experiment_mode='local')
    expected = 'cleanup_unknown' if fault in ('owner', 'null_pid', 'accepted_key', 'accepted_type') else 'observed_group_cleaned'
    assert local_experiments.cleanup(tmp_path, job) == expected
    assert 'Local cleanup pending for check' in caplog.text
    assert {'denied': 'PermissionError', 'accepted_key': 'KeyError', 'accepted_type': 'TypeError'}.get(
        fault, 'IntegrityError') in caplog.text
    assert 'scid-' + 'a'*24 not in caplog.text
    assert stopped == [456] and removed == ['/scid-' + 'b'*24]
    assert (first / mac_command.SHM_PENDING).exists() and not (second / mac_command.SHM_PENDING).exists()


@pytest.mark.parametrize('completed', [False, True])
@pytest.mark.parametrize('fault', [None, 'binding', 'denied'])
@pytest.mark.parametrize('operation', ['result', 'status_details'])
def test_local_shm_recovery_retires_stopped_original_only(local_case, monkeypatch, completed, fault, operation, caplog):
    import _posixshmem
    from scidiscovery.research_loop import host_clock, protocol, runtime
    subject, accepted, source, _ = local_case
    directory = source.parent
    subject.config['scope']['handoff_protocol'] = protocol.CURRENT
    mechanism = dict(mechanism_ref='fixture')
    accepted.update(scope=subject.config['scope'], mechanism_binding=mechanism,
                    script=experiments.proof(source), parent=dict(candidate_id=None))
    contracts.write(directory / 'accepted.json', accepted)
    records = subject.records = experiments.Records(subject.config)
    # The fixture supplies a previously selected mechanism; exercise real
    # control reads, recovery, binding, atomic publication and result checks.
    monkeypatch.setattr(records, 'accepted', lambda call: records._accepted_document(records.directory(call)))
    name = 'scid-' + 'a'*24
    pending = directory / mac_command.SHM_PENDING
    pending.write_text(name)
    binding = 'changed' if fault == 'binding' else mac_command._shm_binding(directory, name)
    contracts.write(directory / 'process.json', dict(task_ref=dict(path=str(directory/'accepted.json')),
        pid=123, pgid=123, sid=123, start_ticks=1, mac_shm_binding=binding, boot_id='current'))
    terminal = dict(call_id='check', scope=accepted['scope'], cleanup_confirmed=True,
                    returncode=1, transport_complete=False, mechanism_binding=mechanism)
    contracts.write(directory / 'terminal.json', terminal)
    for stream in ('stdout.raw', 'stderr.raw'):
        (directory / stream).touch()
    target = directory / 'completed.json'
    controls = ('accepted.json', 'process.json', 'terminal.json')
    if completed:
        contracts.write(target, dict(call_id='check', scope=accepted['scope'], status='known_failed',
            returncode=1, mechanism_binding=mechanism, proofs=[experiments.proof(directory / key) for key in controls]))
    removed = []
    def unlink(key):
        if fault == 'denied':
            raise PermissionError('cannot unlink')
        removed.append(key)
    monkeypatch.setattr(host_clock, 'boot_id', lambda: 'current')
    monkeypatch.setattr(_posixshmem, 'shm_unlink', unlink)
    monkeypatch.setattr(runtime, 'process_matches', lambda *a: False)
    with subject._execution_writer_lease('check'):
        subject._receipts(accepted, status=True)
        assert pending.exists() and target.exists() is completed and not removed
    read, proof = experiments.read, experiments.proof
    reads, proofs = [], []
    def observe(path, *args, **kwargs):
        reads.append(Path(path).name)
        return read(path, *args, **kwargs)
    def observe_proof(path, *args, **kwargs):
        proofs.append(Path(path).name)
        return proof(path, *args, **kwargs)
    monkeypatch.setattr(experiments, 'read', observe)
    monkeypatch.setattr(experiments, 'proof', observe_proof)
    result = getattr(subject, operation).__wrapped__(subject, 'check')
    assert result.get('state', result.get('status')) == ('failed' if operation == 'status_details' else 'known_failed')
    assert result['public_error']['code'] == 'execution_nonzero_exit'
    for filename in controls:
        assert reads.count(filename) == proofs.count(filename) == 1
    assert reads.count('completed.json') == int(completed)
    assert contracts.read(target)['mechanism_binding'] == mechanism
    if operation == 'result':
        assert result['mechanism_binding'] == mechanism
    if fault:
        assert not removed and pending.read_text() == name
        assert ('IntegrityError' if fault == 'binding' else 'PermissionError') in caplog.text
    else:
        assert removed == ['/' + name] and not pending.exists()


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
    alias = library.with_name('libssl.1.dylib')
    alias.symlink_to(library.name)
    other = library.with_name('unrelated.dylib')
    other.touch()
    opt = tmp_path / 'opt/openssl'
    opt.parent.mkdir()
    opt.symlink_to('../Cellar/openssl/1')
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
        for path in (library, alias, opt, opt / 'lib' / alias.name, opt / 'lib' / library.name):
            assert f'(literal (param "{parameters[str(path)]}"))' in profile
        assert str(other) not in parameters
        for path in (library, library.parent, cellar, opt, opt / 'lib'):
            assert f'(subpath (param "{parameters[str(path)]}"))' not in profile
        scratch = next(item.partition('=')[2] for item in argv if item.startswith('TMPDIR='))
        assert f'(allow network* (subpath (param "{parameters[scratch]}")))' in profile
        assert 'remote tcp' not in profile
    finally:
        finish(0, True, True)
    alias.unlink()
    alias.symlink_to(other.name)
    with pytest.raises(experiments.IntegrityError, match='library alias'):
        launch(subject.config, accepted, accepted['command'], accepted['cwd'])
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
def test_local_shared_memory_spawn_and_host_isolation(local_case, monkeypatch):
    import _multiprocessing
    import _posixshmem
    import secrets
    subject, accepted, source, receipts = local_case
    launch = _bind_attempt(local_case, monkeypatch, network=False)
    issued = []
    def observe(*args, **kwargs):
        command, cwd, finish = launch(*args)
        issued.append(next(arg.partition('=')[2] for arg in command if arg.startswith('-DSHM=')))
        return command, cwd, finish
    monkeypatch.setattr(worker_execution_bridge, 'local_process_launch', observe)
    source.write_text('''import _multiprocessing, _posixshmem, multiprocessing, os, sys
from multiprocessing.shared_memory import SharedMemory

def child():
    shm = SharedMemory(name=os.environ["SCIBRANCH_SHM_NAME"])
    try:
        assert shm.buf[0] == 41
        shm.buf[0] += 1
    finally:
        shm.close()

if __name__ == "__main__":
    assert os.path.samestat(os.fstat(0), os.stat('/dev/null')) and not sys.stdin.read(1)
    name = os.environ["SCIBRANCH_SHM_NAME"]
    context = multiprocessing.get_context("spawn")
    shm = SharedMemory(name=name, create=True, size=1)
    try:
        shm.buf[0] = 41
        process = context.Process(target=child)
        process.start()
        process.join(2)
        assert process.exitcode == 0 and shm.buf[0] == 42
    finally:
        shm.close()
        shm.unlink()

    host = sys.argv[1]
    for flags in (os.O_RDONLY, os.O_RDWR):
        try:
            fd = _posixshmem.shm_open(host, flags, 0o600)
        except PermissionError:
            continue
        os.close(fd)
        raise AssertionError("host shared memory opened")
    try:
        _posixshmem.shm_unlink(host)
    except PermissionError:
        pass
    else:
        raise AssertionError("host shared memory unlinked")
    semaphore = sys.argv[2]
    try:
        _multiprocessing.SemLock._rebuild(0, 1, 1, semaphore)
    except PermissionError:
        pass
    else:
        raise AssertionError("host semaphore opened")
    try:
        _multiprocessing.sem_unlink(semaphore)
    except PermissionError:
        pass
    else:
        raise AssertionError("host semaphore unlinked")
    create = os.O_CREAT | os.O_EXCL | os.O_RDWR
    adjacent = "/" + name + "x"
    try:
        fd = _posixshmem.shm_open(adjacent, create, 0o600)
    except PermissionError:
        pass
    else:
        os.close(fd)
        _posixshmem.shm_unlink(adjacent)
        raise AssertionError("shared memory name prefix was authorized")
    # Simulate a child leaving a name outside the Python resource tracker.
    os.close(_posixshmem.shm_open("/" + name, create, 0o600))
''')
    peer = '/scid-' + secrets.token_hex(12)
    os.close(_posixshmem.shm_open(peer, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    try:
        semaphore = _multiprocessing.SemLock(1, 1, 1, '/scid-' + secrets.token_hex(12), False)
        try:
            accepted['command'].extend([peer, semaphore.name])
            subject._execute('check', accepted)
        finally:
            _multiprocessing.sem_unlink(semaphore.name)
        terminal = receipts['terminal.json']
        assert terminal['returncode'] == 0, (source.parent / 'stderr.raw').read_text()
        assert terminal['cleanup_confirmed'] and terminal['transport_complete']
        name, = issued
        with pytest.raises(FileNotFoundError):
            _posixshmem.shm_unlink(name)
    finally:
        _posixshmem.shm_unlink(peer)


def _homebrew_python(prefixes=(Path('/opt/homebrew'), Path('/usr/local'))):
    def installed(path):
        if not (path.is_absolute() and re.fullmatch(r'python3(?:\.[0-9]+)?', path.name)
                and path.is_file() and os.access(path, os.X_OK)):
            return False
        target = path.resolve(strict=True)
        return any(target.is_relative_to(cellar := prefix / 'Cellar')
                   and re.fullmatch(r'python(?:@3(?:\.[0-9]+)?)?', target.relative_to(cellar).parts[0])
                   for prefix in prefixes)

    if 'SCIBRANCH_TEST_HOMEBREW_PYTHON' in os.environ:
        path = Path(os.environ['SCIBRANCH_TEST_HOMEBREW_PYTHON'])
        if not installed(path):
            pytest.fail('SCIBRANCH_TEST_HOMEBREW_PYTHON must select an executable Homebrew Python')
        return path
    for prefix in prefixes:
        candidates = [prefix / 'bin/python3', *sorted((prefix / 'bin').glob('python3.[0-9]*'))]
        for formula in sorted((prefix / 'opt').glob('python@3.[0-9]*')):
            candidates.append(formula / 'bin' / formula.name.replace('@', ''))
        for path in candidates:
            if installed(path):
                return path
    pytest.skip('No Homebrew Python installation')


def test_homebrew_selection_finds_versioned_python_and_requires_explicit_pin(tmp_path, monkeypatch):
    monkeypatch.delenv('SCIBRANCH_TEST_HOMEBREW_PYTHON', raising=False)
    target = tmp_path / 'Cellar/python@3.12/3.12.5/bin/python3.12'
    target.parent.mkdir(parents=True)
    target.touch(mode=0o755)
    opt = tmp_path / 'opt/python@3.12'
    opt.parent.mkdir()
    opt.symlink_to(target.parents[1])
    assert _homebrew_python((tmp_path,)) == opt / 'bin/python3.12'
    linked = tmp_path / 'bin/python3.12'
    linked.parent.mkdir()
    linked.symlink_to(target)
    assert _homebrew_python((tmp_path,)) == linked
    monkeypatch.setenv('SCIBRANCH_TEST_HOMEBREW_PYTHON', str(opt / 'bin/python3.12'))
    assert _homebrew_python((tmp_path,)) == opt / 'bin/python3.12'
    for invalid in (tmp_path / 'missing/python3', Path(sys.executable)):
        monkeypatch.setenv('SCIBRANCH_TEST_HOMEBREW_PYTHON', str(invalid))
        with pytest.raises(pytest.fail.Exception, match='SCIBRANCH_TEST_HOMEBREW_PYTHON'):
            _homebrew_python((tmp_path,))


@pytest.mark.process_e2e
@pytest.mark.parametrize('venv', [False, True], ids=['base', 'venv'])
def test_local_python_stdlib_extensions(local_case, monkeypatch, tmp_path, venv):
    subject, accepted, source, receipts = local_case
    if 'SCIBRANCH_TEST_HOMEBREW_PYTHON' in os.environ:
        python = _homebrew_python()
    else:
        result = subprocess.run(['uv', 'python', 'find', '--managed-python', '--no-python-downloads',
                                 '--system', '--no-project', 'cpython@3.12'],
                                capture_output=True, text=True, check=True, timeout=20)
        python = Path(result.stdout.strip())
        assert python.is_absolute() and python.is_file()
        if 'UV_PYTHON_INSTALL_DIR' in os.environ:
            assert python.resolve().is_relative_to(Path(os.environ['UV_PYTHON_INSTALL_DIR']).resolve())
    if venv:
        environment = tmp_path / 'selected'
        subprocess.run([python, '-I', '-B', '-m', 'venv', '--without-pip', '--symlinks', environment],
                       check=True, timeout=20)
        python = environment / 'bin/python'
        accepted['command'].append(str(environment))
    subject.config['run_argv'][0] = accepted['command'][0] = str(python)
    _bind_attempt(local_case, monkeypatch, network=False)
    source.write_text('''import _decimal, lzma, multiprocessing, os, sqlite3, ssl, sys
from multiprocessing.shared_memory import SharedMemory
if len(sys.argv) > 1:
    assert sys.prefix != sys.base_prefix and os.path.samefile(sys.prefix, sys.argv[1])
assert ssl.OPENSSL_VERSION and sqlite3.sqlite_version and lzma.compress(b"42")
shm = SharedMemory(name=os.environ["SCIBRANCH_SHM_NAME"], create=True, size=1)
shm.close()
shm.unlink()
''')
    subject._execute('check', accepted)
    terminal = receipts['terminal.json']
    assert terminal['returncode'] == 0, (source.parent / 'stderr.raw').read_text()
    assert terminal['cleanup_confirmed'] and terminal['transport_complete']
