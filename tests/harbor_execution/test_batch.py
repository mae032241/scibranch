"""Mechanical batch contracts with inert public fixtures; no SDK or Docker calls."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from copy import deepcopy
from enum import Enum
import hashlib
import importlib
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


REPO = Path(__file__).resolve().parents[2]
PLUGIN = REPO / 'plugins/harbor_execution'
FIXTURE = Path(__file__).with_name('fixtures') / 'batch'


def _plain(value):
    if isinstance(value, Record):
        return {key: _plain(part) for key, part in vars(value).items()}
    if isinstance(value, dict):
        return {key: _plain(part) for key, part in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(part) for part in value]
    if isinstance(value, Path):
        return str(value)
    return value


class Record:
    def __init__(self, **fields):
        vars(self).update(fields)

    def model_dump(self, mode=None):
        return _plain(self)

    def model_dump_json(self):
        return json.dumps(self.model_dump())

    def model_copy(self, *, deep=False, update=None):
        result = deepcopy(self) if deep else Record(**vars(self))
        vars(result).update(update or {})
        return result


@pytest.fixture
def batch(monkeypatch):
    # Installing Harbor is a separate check. These records expose exactly the
    # SDK surface consumed here and do not claim compatibility qualification.
    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.setattr(sys, 'path', [part for part in sys.path
        if '/.trial/' not in part and '/.agents/' not in part])
    monkeypatch.setenv('PYTHONPATH', '')
    for name in ('native_agent', 'process_guard', 'run_compare', 'cached_image', 'validate_launch_contract'):
        monkeypatch.setitem(sys.modules, name, None)  # Historical top-level imports are forbidden.
    names = ('harbor', 'harbor.agents', 'harbor.agents.base', 'harbor.environments',
        'harbor.environments.base', 'harbor.environments.definition', 'harbor.environments.docker',
        'harbor.environments.docker.docker', 'harbor.models', 'harbor.models.task',
        'harbor.models.task.config', 'harbor.models.task.paths', 'harbor.models.task.verifier_mode',
        'harbor.models.trial', 'harbor.models.trial.config', 'harbor.trial',
        'harbor.trial.artifact_handler', 'harbor.trial.trial')
    for name in names:
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    class BaseAgent:
        def __init__(self, logs_dir, model_name=None, **kwargs):
            self.logs_dir, self.model_name = logs_dir, model_name
            self.extra_env = dict(kwargs.get('extra_env') or {})
    class BaseEnvironment:
        @staticmethod
        def _maybe_override_task_env_config(probe):
            for field in ('cpus', 'memory_mb', 'storage_mb', 'gpus', 'tpu'):
                value = getattr(probe, '_override_' + field)
                if value is not None:
                    setattr(probe.task_env_config, field, value)
    class DockerEnvironment:
        start, stop = AsyncMock(), AsyncMock()
    class Mode(str, Enum):
        SEPARATE = 'separate'
    def environment(raw):
        return Record(**dict(dict(cpus=1, memory_mb=1024, storage_mb=1024,
            gpus=0, tpu=None, docker_image=None), **raw))
    class TaskConfig:
        @staticmethod
        def model_validate(raw):
            verifier = raw['verifier']
            return Record(agent=Record(**raw['agent']), environment=environment(raw['environment']),
                verifier=Record(timeout_sec=verifier['timeout_sec'], environment_mode=Mode.SEPARATE,
                    environment=environment(verifier['environment'])), steps=[], artifacts=['/app/regressor.py'])
    class TaskPaths:
        def __init__(self, root):
            self.environment_dir, self.tests_dir = root / 'environment', root / 'tests'
    class TrialConfig:
        @staticmethod
        def model_validate(raw):
            return Record(task=Record(path=Path(raw['task']['path'])),
                trial_name=raw['trial_name'], trials_dir=Path(raw['trials_dir']),
                agent=Record(**raw['agent']), verifier=Record(override_timeout_sec=None),
                environment=Record(**dict(raw['environment'], env={},
                    **{'override_' + field: None for field in ('cpus', 'memory_mb', 'storage_mb', 'gpus', 'tpu')})))
    class Trial:
        create = AsyncMock(side_effect=AssertionError('unexpected original call'))
        def _separate_verifier_session_id(self, key):
            return self.config.trial_name + '__verifier__' + key
        def _resolve_timeout_sec(self, override, default):
            return override if override is not None else default
        def _compute_agent_timeout_sec(self):
            return self._resolve_timeout_sec(self.config.agent.override_timeout_sec, self.task.config.agent.timeout_sec)
        def _compute_verifier_timeout_sec(self):
            return self._resolve_timeout_sec(self.config.verifier.override_timeout_sec, self.task.config.verifier.timeout_sec)
    bindings = {
        'harbor.agents.base': dict(BaseAgent=BaseAgent),
        'harbor.environments.base': dict(BaseEnvironment=BaseEnvironment),
        'harbor.environments.docker.docker': dict(DockerEnvironment=DockerEnvironment),
        'harbor.environments.definition': dict(should_upload_environment_dir=lambda *a, **k: False,
            should_use_prebuilt_docker_image=lambda *a, **k: True),
        'harbor.models.task.config': dict(TaskConfig=TaskConfig),
        'harbor.models.task.paths': dict(TaskPaths=TaskPaths),
        'harbor.models.task.verifier_mode': dict(resolve_verifier_environment_definition=lambda task, paths:
            SimpleNamespace(bundled_tests=True, directory=paths.tests_dir, config=task.verifier.environment)),
        'harbor.models.trial.config': dict(TrialConfig=TrialConfig, ArtifactConfig=Record),
        'harbor.trial.trial': dict(Trial=Trial),
        'harbor.trial.artifact_handler': dict(artifact_host_path=lambda root, artifact:
            Path(root) / artifact.source.lstrip('/')),
    }
    for name, fields in bindings.items():
        vars(sys.modules[name]).update(fields)
    package = importlib.import_module('harbor_execution')
    for name in ('batch', 'batch_summary', 'cached_image', 'launch_contract', 'native_agent',
            'process_guard', 'harbor_agent', 'task_mcp'):
        # Record both module and package-attribute originals before reimporting,
        # so no mechanical SDK bindings leak to another test's imports.
        monkeypatch.setitem(sys.modules, 'harbor_execution.' + name, None)
        monkeypatch.delitem(sys.modules, 'harbor_execution.' + name)
        monkeypatch.setattr(package, name, None, raising=False)
        monkeypatch.delattr(package, name)
    module = importlib.import_module('harbor_execution.batch')
    monkeypatch.setattr(module.Trial, 'create', AsyncMock(side_effect=AssertionError('unexpected original call')))
    return module


def _document(tmp_path, mode='framework'):
    template = tmp_path / 'accepted-template.toml'
    template.write_bytes((FIXTURE / 'research-template.toml').read_bytes())
    profile = dict(model='gpt-6.1-sol', reasoning_effort='high', service_tier='default')
    if mode == 'native':
        profile.update(ephemeral=True, native_permissions='original_defaults', native_version='0.166.0')
    else:
        profile['native_permissions'] = dict(workspace='workspace-write', network=False, web='disabled', subagents=False)
    document = dict(version=1, mode=mode, run_root=str(tmp_path / 'fresh-run'), profile=profile,
        budget=dict(max_seconds=1800, max_tokens=1000000),
        source_hashes={str(template): hashlib.sha256(template.read_bytes()).hexdigest()},
        framework=dict(runtime_root=str(REPO), pythonpath=[str(REPO / 'src'), str(PLUGIN)],
            scid_argv=[sys.executable, '-B', '-m', 'scidiscovery.research_loop.cli']),
        cases=[dict(id='symbolic-regression', trial_name='fresh-symbolic', task_path=str(FIXTURE),
            config_template=str(template), public_source_hashes={
                name: hashlib.sha256((FIXTURE / name).read_bytes()).hexdigest()
                for name in ('task.toml', 'environment/Dockerfile', 'tests/Dockerfile')},
            environment_id='sha256:' + 'a' * 64, verifier_id='sha256:' + 'b' * 64)],
        sidecar_image='sha256:' + 'c' * 64, kernel_probe_image='kernel-fixture', kernel_probe_id='sha256:' + 'd' * 64)
    path = tmp_path / 'batch.json'
    path.write_text(json.dumps(document))
    return path, template


def _cached_host(batch, monkeypatch, document):
    """Mechanical metadata only; never inspect Docker, native HOME or a provider."""
    monkeypatch.setattr(batch, 'version', lambda name: '0.25.0')
    monkeypatch.setattr(batch.DockerEnvironment, 'runtime',
        lambda: SimpleNamespace(engine=['docker']), raising=False)
    monkeypatch.setattr(batch.shutil, 'which', lambda name: '/fixture/' + name)
    monkeypatch.setattr(batch, 'native_home_blockers', lambda: [])
    monkeypatch.setattr(batch.DockerEnvironment, '_EGRESS_CONTROL_KERNEL_PROBE_IMAGE',
        document['kernel_probe_image'], raising=False)
    async def inspect(argv, **kwargs):
        assert argv[:3] == ['docker', 'image', 'inspect']
        identity = document['kernel_probe_id'] if argv[-1] == document['kernel_probe_image'] else argv[-1]
        return json.dumps([dict(Id=identity)]).encode()
    monkeypatch.setattr(batch, 'command', AsyncMock(side_effect=inspect))
    monkeypatch.setattr(batch, 'project_resources',
        AsyncMock(return_value=dict(containers=[], networks=[], volumes=[])))


@pytest.mark.parametrize('mode', ['native', 'framework'])
def test_plan_uses_maintained_two_mode_dependencies_and_original_resources(batch, tmp_path, mode):
    path, template = _document(tmp_path, mode)
    document, jobs = batch.load_plan(path)
    config = jobs[0]['config']
    assert config.agent.import_path.startswith('harbor_execution.')
    assert config.agent.kwargs['max_seconds'] == 1800
    assert config.environment.override_cpus is None and config.environment.env == {}
    assert [role['original_config']['cpus'] for role in jobs[0]['roles'].values()] == [2, 1]
    assert all(role['declared_config'] == role['original_config'] for role in jobs[0]['roles'].values())
    assert document['profile']['reasoning_effort'] == 'high'
    if mode == 'native':
        assert config.agent.kwargs['command_mode'] == 'shell'
        assert config.agent.kwargs['ephemeral'] is True
    else:
        assert config.agent.kwargs['config_template_text'] == template.read_text()
        assert jobs[0]['framework_contract']['permissions']['effective'] == document['profile']['native_permissions']
    batch.Trial.create.assert_not_awaited()


def test_native_scratch_uses_full_canonical_logs_and_preserves_same_original(batch, tmp_path):
    path, _ = _document(tmp_path, 'native')
    document = json.loads(path.read_text())
    native = importlib.import_module('harbor_execution.native_agent')
    workspaces = []
    for root, trial_uuid in (('first-root', '1' * 32), ('second-root', '1' * 32), ('first-root', '2' * 32)):
        # Normalize the original path at loading, rather than using a newly
        # generated preflight UUID that the actual Harbor launch would replace.
        document['run_root'] = str(tmp_path / root / trial_uuid / '..' / trial_uuid)
        path.write_text(json.dumps(document))
        accepted, jobs = batch.load_plan(path)
        config = jobs[0]['config']
        logs = Path(config.trials_dir) / config.trial_name / 'agent'
        agent = native.NativeCodexHarborAgent(logs_dir=logs,
            model_name=config.agent.model_name, **config.agent.kwargs)
        expected = batch.native_workspace(logs)
        assert agent.workspace == expected == native.native_workspace(logs)
        assert accepted['run_root'] == str((tmp_path / root / trial_uuid).resolve())
        workspaces.append(expected)
        original = agent.root / ('task-call-' + 'a' * 32 + '.json')
        original.write_bytes(b'{"status":"unknown","original_call":"retained"}')
        with pytest.raises(FileExistsError):
            native.NativeCodexHarborAgent(logs_dir=logs,
                model_name=config.agent.model_name, **config.agent.kwargs)
        assert original.read_bytes() == b'{"status":"unknown","original_call":"retained"}'
    assert len(set(workspaces)) == 3
    batch.Trial.create.assert_not_awaited()


def test_native_preflight_isolates_unknown_scratch_and_retains_legacy_state(batch, monkeypatch, tmp_path):
    path, _ = _document(tmp_path, 'native')
    first_document, first_jobs = batch.load_plan(path)
    document = json.loads(path.read_text())
    document['run_root'] = str(tmp_path / 'independent-run')
    path.write_text(json.dumps(document))
    next_document, next_jobs = batch.load_plan(path)
    config = first_jobs[0]['config']
    unknown = batch.native_workspace(Path(config.trials_dir) / config.trial_name / 'agent')
    legacy = Path('/tmp/native-codex-' + config.trial_name)
    retained = {unknown, legacy}
    observed = []
    exists = Path.exists
    def original_exists(path):
        observed.append(path)
        return path in retained or exists(path)
    monkeypatch.setattr(Path, 'exists', original_exists)
    _cached_host(batch, monkeypatch, first_document)
    blocked = asyncio.run(batch.preflight(first_document, first_jobs))
    assert blocked['ready'] is False
    assert blocked['blockers'] == ['original state requires reconciliation: ' + str(unknown)]
    checked = asyncio.run(batch.preflight(next_document, next_jobs))
    assert checked['ready'] is True and checked['launch_ready'] is True
    assert checked['native_home_checked'] is True and checked['ready_scope'] == 'launch_preflight'
    assert checked['remaining_launch_prerequisites'] == []
    next_config = next_jobs[0]['config']
    assert batch.native_workspace(Path(next_config.trials_dir) / next_config.trial_name / 'agent') in observed
    assert legacy not in observed
    batch.Trial.create.assert_not_awaited()


def test_framework_check_reports_remaining_home_admission_and_launch_refuses_before_claim(
        batch, monkeypatch, tmp_path, capsys):
    path, _ = _document(tmp_path)
    document, _ = batch.load_plan(path)
    root = Path(document['run_root'])
    root.mkdir()
    _cached_host(batch, monkeypatch, document)
    home = Mock(side_effect=AssertionError('framework --check must not probe native HOME'))
    monkeypatch.setattr(batch, 'native_home_blockers', home)
    assert asyncio.run(batch.main(['--config', str(path), '--check'])) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked['ready'] is True
    assert checked['ready_scope'] == 'metadata_preflight'
    assert checked['native_home_checked'] is False and checked['launch_ready'] is False
    assert checked['remaining_launch_prerequisites'] == ['original_native_home_writable']
    assert checked['no_model_or_container_started'] is True
    assert checked['scientific_model_qualified'] is False
    home.assert_not_called()
    transports = batch.command.await_count
    monkeypatch.setattr(batch, 'native_home_blockers', lambda: ['original native home is read-only'])
    assert asyncio.run(batch.main(['--config', str(path)])) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked['ready'] is False and blocked['launch_ready'] is False
    assert blocked['ready_scope'] == 'launch_preflight' and blocked['native_home_checked'] is True
    assert blocked['blockers'] == ['original native home is read-only']
    assert batch.command.await_count == transports
    assert not (root / 'launch.json').exists()
    assert not (root / document['cases'][0]['id']).exists()
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('change', ['profile', 'delete'])
def test_queued_template_change_consumes_accepted_original_at_real_agent_render(batch, monkeypatch, tmp_path, change):
    path, template = _document(tmp_path)
    _, jobs = batch.load_plan(path)
    config = jobs[0]['config']
    accepted = config.agent.kwargs['config_template_text']
    if change == 'delete':
        template.unlink()
    else:
        template.write_text(accepted.replace('reasoning_effort = "high"', 'reasoning_effort = "low"')
            .replace('service_tier = "default"', 'service_tier = "priority"')
            .replace('network = false', 'network = true'))
    entry = importlib.import_module('harbor_execution.harbor_agent')
    agent = entry.SciDiscoveryHarborAgent(tmp_path / 'logs', model_name='gpt-6.1-sol', **config.agent.kwargs)
    agent.binding = dict(container_id='a' * 64, docker_argv=['docker'], environment={}, user='0')
    captured = {}
    class Rendered(Exception):
        pass
    async def command(argv, **kwargs):
        import tomllib
        assert argv[-3] == 'config-check'
        captured.update(tomllib.loads(Path(argv[-1]).read_text()))
        raise Rendered
    async def download(source, destination):
        Path(destination).write_bytes(b'public fixture starter')
    monkeypatch.setattr(entry, '_command', command)
    monkeypatch.setattr(agent, '_cleanup', AsyncMock())
    with pytest.raises(Rendered):
        asyncio.run(agent.run('inert original objective', SimpleNamespace(download_file=download), SimpleNamespace()))
    assert captured['agent']['reasoning_effort'] == 'high'
    assert captured['agent']['service_tier'] == 'default'
    assert captured['permissions']['network'] is False
    assert agent.config_template_text == accepted


def test_once_claim_precedes_original_call_and_refuses_replay(batch, monkeypatch, tmp_path):
    path, _ = _document(tmp_path, 'native')
    _, jobs = batch.load_plan(path)
    job = jobs[0]
    Path(job['case_root']).parent.mkdir()
    session = next(iter(job['roles']))
    environment = SimpleNamespace(session_id=session)
    async def run():
        await batch.DockerEnvironment.start(environment, False)
        await batch.DockerEnvironment.stop(environment, True)
        return SimpleNamespace(exception_info=None)
    async def create(config):
        assert (Path(job['case_root']) / 'launch.json').is_file()
        return SimpleNamespace(config=config, agent_environment=environment, agent_timeout_sec=1920,
            id='new-original-call', paths=SimpleNamespace(result_path=Path(job['result_path'])), run=run,
            _artifact_handler=SimpleNamespace(upload_artifacts=AsyncMock()),
            _separate_verifier_session_id=lambda key: list(job['roles'])[1])
    async def cached(environment, force_build, **kwargs):
        assert kwargs['image'] == job['roles'][session]['image']
        assert (Path(job['case_root']) / ('dispatch-' + session + '.json')).is_file()
    creator, starter, stopper = AsyncMock(side_effect=create), AsyncMock(side_effect=cached), AsyncMock()
    monkeypatch.setattr(batch.Trial, 'create', creator)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'start_cached_environment', starter)
    monkeypatch.setattr(batch, 'project_resources', AsyncMock(return_value=dict(containers=[], networks=[], volumes=[])))
    monkeypatch.setattr(batch.DockerEnvironment, 'stop', stopper)
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: True)
    assert asyncio.run(batch.launch_case(job))['returncode'] == 0
    with pytest.raises(FileExistsError):
        asyncio.run(batch.launch_case(job))
    creator.assert_awaited_once()
    starter.assert_awaited_once()
    stopper.assert_awaited_once()
    assert json.loads((Path(job['case_root']) / 'cleanup.json').read_text())['cleanup_confirmed'] is True


def test_artifact_receipt_precedes_unchanged_original_upload(batch, tmp_path):
    payload = b'original,bytes\n1,2\n'
    retained = tmp_path / 'artifacts/app/result.csv'
    retained.parent.mkdir(parents=True)
    retained.write_bytes(payload)
    async def upload(*args, **kwargs):
        receipt = json.loads((tmp_path / 'artifact-upload.json').read_text())
        assert receipt['status'] == 'claimed_before_original_upload'
        assert receipt['entries'][0]['sha256'] == hashlib.sha256(payload).hexdigest()
        assert retained.read_bytes() == payload
    original = AsyncMock(side_effect=upload)
    trial = SimpleNamespace(id='exact-call', _artifact_handler=SimpleNamespace(upload_artifacts=original),
        _separate_verifier_session_id=lambda key: 'exact-verifier')
    job = dict(case_root=str(tmp_path), artifacts=['/app/result.csv', '/app/missing.csv'])
    assert batch.bind_artifact_receipt(trial, job) is original
    asyncio.run(trial._artifact_handler.upload_artifacts(SimpleNamespace(session_id='exact-verifier'),
        tmp_path / 'artifacts', source_artifacts_dir='/logs/artifacts', target_artifacts_dir='/logs/artifacts'))
    original.assert_awaited_once()
    receipt = json.loads((tmp_path / 'artifact-upload.json').read_text())
    assert receipt['status'] == 'original_upload_returned'
    assert receipt['entries'][1]['status'] == 'missing'
    assert receipt['receiver_hash_checked'] is False


def test_summary_retains_usage_and_original_verifier_facts_without_native_history(batch, tmp_path):
    path, _ = _document(tmp_path)
    _, jobs = batch.load_plan(path)
    job = jobs[0]
    result = Path(job['result_path'])
    result.parent.mkdir(parents=True)
    record = dict(trial_name=job['trial_name'], started_at='2026-01-01T00:00:00Z',
        finished_at='2026-01-01T00:00:03Z', verifier_result=dict(rewards=dict(reward=.25)),
        agent_result=dict(n_input_tokens=30, n_cache_tokens=20, n_output_tokens=5))
    result.write_text(json.dumps(record))
    terminal = dict(returncode=0, outer_interrupted=False, runner_seconds=3)
    row = batch.summarize(job, terminal)
    assert row['status'] == 'graded' and row['scientific_reward'] == {'reward': .25}
    assert row['total_tokens'] == 35 and row['cached_input_tokens'] == 20
    record['verifier_result'] = None
    result.write_text(json.dumps(record))
    row = batch.summarize(job, terminal)
    assert row['status'] == 'infra_error' and row['scientific_reward'] is None


def test_native_transport_closure_preserves_profile_paths_and_unknown_no_replay(batch, monkeypatch, tmp_path):
    native = importlib.import_module('harbor_execution.native_agent')
    transport = importlib.import_module('harbor_execution.task_mcp')
    argv = native.native_argv('codex', tmp_path / 'workspace', tmp_path / 'binding.json', reasoning_effort='medium')
    assert 'model_reasoning_effort="medium"' in argv
    assert 'service_tier="default"' in argv
    assert '--ephemeral' in argv
    assert any('harbor_execution/task_mcp.py' in arg for arg in argv)
    binding = dict(container_id='a' * 64, user='0', workdir='/app', command_mode='python',
        container_runner='/tmp/native-codex-instrumentation-r1/container_command.py', deadline_epoch=None)
    binding_path = tmp_path / 'binding.json'
    binding_path.write_text(json.dumps(binding))
    owner = transport.TaskTransport(binding_path)
    executions = []
    def executor(args, **kwargs):
        executions.append(args[args.index('--command') + 1])
        if len(executions) == 1:
            raise transport.subprocess.TimeoutExpired('original response', kwargs['timeout'])
        return SimpleNamespace(returncode=0, stdout=b'{"returncode":0,"cleanup_confirmed":true}', stderr=b'')
    monkeypatch.setattr(transport.subprocess, 'run', executor)
    with pytest.raises(RuntimeError, match='original call_id='):
        owner.execute({'command': 'original-unknown'})
    first_id = transport.registered_calls(tmp_path)[0]
    original = (tmp_path / ('task-call-' + first_id + '.json')).read_bytes()
    assert owner.execute({'command': 'independent'})['returncode'] == 0
    assert executions == ['original-unknown', 'independent']
    assert (tmp_path / ('task-call-' + first_id + '.json')).read_bytes() == original


def test_readonly_original_native_home_stops_before_any_transport(batch, monkeypatch, tmp_path):
    path, _ = _document(tmp_path, 'native')
    document, jobs = batch.load_plan(path)
    monkeypatch.setattr(batch, 'native_home_blockers', lambda: ['original native home is read-only'])
    monkeypatch.setattr(batch, 'command', AsyncMock(side_effect=AssertionError('no transport before host admission')))
    checked = asyncio.run(batch.preflight(document, jobs))
    assert checked['ready'] is False
    assert checked['launch_ready'] is False and checked['native_home_checked'] is True
    assert checked['ready_scope'] == 'launch_preflight'
    batch.command.assert_not_awaited()
