"""Inspect Local preparation and isolated host imports without a model."""
from pathlib import Path

import pytest

from scidiscovery.research_loop import contracts, execution, experiments, mac_command
from test_mac_local_command import local_case


@pytest.mark.process_e2e
def test_isolated_host_uses_only_selected_thin_package(tmp_path, monkeypatch):
    import subprocess
    from scidiscovery.research_loop import shared_input_views as views
    site = tmp_path.resolve() / "operator's site"
    package = site / 'scidiscovery'
    package.mkdir(parents=True)
    (package/'__init__.py').write_text('label = "selected"\n')
    monkeypatch.setattr(views, '__file__', str(package/'research_loop/shared_input_views.py'))
    (tmp_path/'scidiscovery.py').write_text('raise AssertionError("wrong package")\n')
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    command = views.isolated_host_python('print(scidiscovery.label, sys.argv[1], sys.flags.isolated)')
    result = subprocess.run([*command, 'argument'], cwd=tmp_path, timeout=10,
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == 'selected argument 1'
    (package/'__init__.py').unlink()
    result = subprocess.run([*command, 'argument'], cwd=tmp_path, timeout=10, capture_output=True, text=True)
    assert result.returncode and ('ImportError' in result.stderr or 'ModuleNotFoundError' in result.stderr)


@pytest.mark.parametrize('network,exclude_tmpdir,exclude_slash_tmp', [
    (False, False, True), (True, True, False), (False, True, True), (None, False, False)])
def test_local_bridge_uses_only_frozen_attempt_network(local_case, monkeypatch, network, exclude_tmpdir, exclude_slash_tmp):
    from scidiscovery.research_loop import backends, native_execution, python_environment, worker_execution_bridge as bridge
    from types import SimpleNamespace
    # Only preparation selects the macOS permissions branch. Keep actual
    # filesystem sync and shared-memory operations on the test host's OS.
    host = native_execution.sys
    monkeypatch.setattr(native_execution, 'sys', SimpleNamespace(
        platform='darwin', executable=host.executable, prefix=host.prefix, base_prefix=host.base_prefix))
    monkeypatch.setattr(python_environment, 'darwin_runtime_files', lambda *args: [])
    subject, accepted, _, _ = local_case
    work = Path(accepted['cwd'])
    root = work.parents[2]
    record = execution.origin(root, 1)
    record.mkdir(parents=True, exist_ok=True)
    task = dict(path=str(root/'jobs/001.json'))
    intent = dict(task_ref=task)
    job = dict(step=1, role='W', experiment_mode='local')
    executor = 'local_execution:command'
    base = dict(experiment_mode='local', execution_config=dict(
        executor=executor, configuration=dict(run_argv=subject.config['run_argv'])),
        native_options=dict(workspace='workspace-write', network=not network),
        role_backends={'W': dict(native_options=None if network is None else
                                 dict(workspace='workspace-write', network=network,
                                      sandbox_workspace_write=dict(exclude_tmpdir_env_var=exclude_tmpdir,
                                                                   exclude_slash_tmp=exclude_slash_tmp)))})
    settings = backends.role_settings(base, job=job)
    native = dict(record=record, intent=intent, task_ref=task,
                  intent_proof=dict(path=str(record/'native-intent.json')))
    facts = dict(root=root, work=work, target=work, job=job, native=native, policy=settings)
    native_execution.prepare_from_facts(root, 1, record, work, root/'home', ['codex'],
        resume_position=None, job=job, intent=intent, settings=settings, source_facts=facts,
        selected_code=[], material_sources={}, projection=None)
    attempt = accepted['native_attempt'] = dict(number=0, execution_key=task)
    server = SimpleNamespace(record=record, root=root, config_sha256='hash', work=work,
        configuration=dict(native_attempt=attempt, execution_interface=dict(executor=executor)))
    monkeypatch.setattr(bridge, '_server', lambda *args: (server, None))
    monkeypatch.setattr(bridge, '_bridge_process', lambda *args: None)
    from scidiscovery.research_loop import public_output
    monkeypatch.setattr(public_output, 'cleaner', lambda root: None)
    bridge._mac_bridge(work, 'hash', 1, 2)
    # The fresh bridge must not reopen the permission receipt for each launch.
    (record/'native-execution-permissions.json').unlink()
    argv, _, finish = server.launch(subject.config, accepted, accepted['command'], accepted['cwd'])
    try:
        profile = argv[argv.index('-p')+1]
        assert ('network-outbound' in profile) is (network is True)
        params = {path: key for key, path in
                  (item[2:].split('=', 1) for item in argv if item.startswith('-D'))}
        tmp = next(arg.partition('=')[2] for arg in argv if arg.startswith('TMPDIR='))
        writes = [line for line in profile.splitlines() if line.startswith('(allow file-read* file-write*')]
        assert any(f'(subpath (param "{params[tmp]}"))' in line for line in writes) is not exclude_tmpdir
        if exclude_tmpdir:
            assert 'ipc-posix' not in profile and '(allow network*' not in profile
    finally:
        finish(0, True, True)
    accepted['native_attempt'] = dict(attempt, number=1)
    with pytest.raises(experiments.IntegrityError, match='attempt'):
        server.launch(subject.config, accepted, accepted['command'], accepted['cwd'])


@pytest.mark.parametrize('change', [dict(workspace='/other'), dict(native_attempt=dict(number=1)),
                                    dict(executor='other'), dict(experiment_network=1),
                                    dict(experiment_tmpdir_write=1),
                                    dict(experiment_tmpdir_write=False, experiment_local_ipc=True)])
def test_local_bridge_rejects_mismatched_or_invalid_grant(tmp_path, change):
    attempt = dict(number=0)
    receipt = dict(executor='local_execution:command', native_attempt=attempt,
                   workspace=str(tmp_path), experiment_network=True)
    contracts.write(tmp_path/'native-execution-permissions.json', {**receipt, **change})
    with pytest.raises(experiments.IntegrityError, match='attempt'):
        mac_command.bind_local_python(tmp_path, tmp_path, attempt)


@pytest.fixture
def alternate_python(local_case, tmp_path):
    subject, accepted, _, _ = local_case
    target = tmp_path / 'installation/bin/python3'
    target.parent.mkdir(parents=True)
    target.touch(mode=0o700)
    launcher = tmp_path / 'launcher/python'
    launcher.parent.mkdir()
    launcher.symlink_to(target)
    subject.config['run_argv'][0] = accepted['command'][0] = str(launcher)
    accepted['native_attempt'] = dict(number=0)
    prefix = tmp_path / 'framework'
    prefix.mkdir()
    record = tmp_path / 'attempt'
    contracts.write(record / 'native-execution-permissions.json', dict(
        executor='local_execution:command', native_attempt=accepted['native_attempt'], workspace=accepted['cwd'],
        experiment_python=dict(run_argv=subject.config['run_argv'], runtime_roots=[str(prefix)])))
    launch = mac_command.bind_local_python(record, Path(accepted['cwd']), accepted['native_attempt'])
    return subject.config, accepted, launcher, target, launch


def test_selected_launcher_and_target_are_literal_reads(alternate_python):
    config, accepted, launcher, target, launch = alternate_python
    argument = 'quoted $HOME; exit 1'
    accepted['command'].append(argument)
    argv, _, finish = launch(config, accepted, accepted['command'], accepted['cwd'])
    try:
        env = dict(item.split('=', 1) for item in argv[2:argv.index('/usr/bin/sandbox-exec')])
        assert 'network-outbound' not in argv[argv.index('-p')+1]
        scratch = Path(env['TMPDIR'])
        assert env['HOME'] == env['XDG_RUNTIME_DIR'] == str(scratch)
        assert scratch.stat().st_mode & 0o777 == 0o700
        assert env['PYTHONDONTWRITEBYTECODE'] == '1'
        profile = argv[argv.index('-p') + 1]
        parameters = {Path(path): name for name, path in
                      (item[2:].split('=', 1) for item in argv if item.startswith('-D'))}
        for path in (launcher, target):
            literal = f'(literal (param "{parameters[path]}"))'
            assert any(line.startswith('(allow file-read* ') and literal in line
                       for line in profile.splitlines())
            for entry in (path, path.parent):
                assert f'(subpath (param "{parameters[entry]}"))' not in profile
        assert 'network-outbound' not in profile
        assert argv[argv.index('/bin/bash'):] == [
            '/bin/bash', '--noprofile', '--norc', '-c',
            'read -r && exec </dev/null || exit 125; umask 077; exec "$@"', 'scid-local', str(launcher),
            '-I', '-B', '-E', '-s', accepted['command'][2], argument]
        finish(None, False, False)
        assert scratch.exists()
    finally:
        finish(1, True, False)
    assert not scratch.parent.exists()


def test_python_venv_chain_reads_only_intermediate_launchers(alternate_python, tmp_path):
    config, accepted, launcher, target, launch = alternate_python
    prefix = tmp_path / 'prefix'
    prefix.mkdir()
    entry = prefix / 'python3'
    entry.symlink_to(target)
    alias = tmp_path / 'opt'
    alias.symlink_to(prefix.name)
    launcher.unlink()
    launcher.symlink_to(alias / 'python3')
    argv, _, finish = launch(config, accepted, accepted['command'], accepted['cwd'])
    try:
        params = {Path(path): name for name, path in
                  (item[2:].split('=', 1) for item in argv if item.startswith('-D'))}
        profile = argv[argv.index('-p') + 1]
        for path in (launcher, alias, entry, target):
            literal = f'(literal (param "{params[path]}"))'
            assert any(line.startswith('(allow file-read* ') and literal in line
                       for line in profile.splitlines())
            assert f'(subpath (param "{params[path]}"))' not in profile
            assert f'(subpath (param "{params[path.parent]}"))' not in profile
    finally:
        finish(0, True, True)


def test_selected_launcher_cannot_read_a_private_target(alternate_python, tmp_path):
    config, accepted, launcher, _, launch = alternate_python
    private = tmp_path / 'instance/private'
    private.touch(mode=0o700)
    launcher.unlink()
    launcher.symlink_to(private)
    with pytest.raises(experiments.UnsupportedExecution, match='overlaps private controls'):
        launch(config, accepted, accepted['command'], accepted['cwd'])


def test_view_cleanup_error_preserves_preparation_failure(local_case, monkeypatch):
    subject, accepted, _, _ = local_case
    accepted['command'][2] = '/wrong-script'
    remove = mac_command.shutil.rmtree

    def cleanup(view):
        remove(view)
        raise PermissionError('cleanup failed')

    monkeypatch.setattr(mac_command.shutil, 'rmtree', cleanup)
    with pytest.raises(experiments.IntegrityError, match='retained snapshot') as caught:
        mac_command.local_python(subject.config, accepted, accepted['command'], accepted['cwd'])
    assert isinstance(caught.value.__cause__, PermissionError)
