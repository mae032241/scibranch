"""Mechanical batch contracts with inert public fixtures; no SDK or Docker calls."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from copy import deepcopy
from enum import Enum
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_provider import registered  # noqa: F401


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
def batch(monkeypatch, registered):
    # Installing Harbor is a separate check. These records expose exactly the
    # SDK surface consumed here and do not claim compatibility qualification.
    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.setattr(sys, 'path', [part for part in sys.path
        if '/.trial/' not in part and '/.agents/' not in part])
    if registered is not None:
        # The serial runner puts fixtures under .trial. Keep this exact
        # source registration while ignoring prior trial installations.
        monkeypatch.syspath_prepend(str(registered))
    monkeypatch.setenv('PYTHONPATH', '')
    for name in ('native_agent', 'process_guard', 'run_compare', 'cached_image', 'validate_launch_contract'):
        monkeypatch.setitem(sys.modules, name, None)  # Historical top-level imports are forbidden.
    names = ('harbor', 'harbor.agents', 'harbor.agents.base', 'harbor.environments',
        'harbor.environments.base', 'harbor.environments.definition', 'harbor.environments.docker',
        'harbor.environments.docker.docker', 'harbor.models', 'harbor.models.task',
        'harbor.constants', 'harbor.models.task.artifacts',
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
                agent=Record(**raw['agent']), verifier=Record(**dict(
                    dict(override_timeout_sec=None, disable=False), **raw.get('verifier', {}))),
                environment=Record(**dict(dict(env={},
                    **{'override_' + field: None for field in ('cpus', 'memory_mb', 'storage_mb', 'gpus', 'tpu')}),
                    **raw['environment'])))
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
        'harbor.constants': dict(MAIN_SERVICE_NAME='main'),
        'harbor.models.task.artifacts': dict(effective_artifact_service=lambda artifact:
            getattr(artifact, 'service', None) or 'main'),
        'harbor.agents.base': dict(BaseAgent=BaseAgent),
        'harbor.environments.base': dict(BaseEnvironment=BaseEnvironment),
        'harbor.environments.docker.docker': dict(DockerEnvironment=DockerEnvironment),
        'harbor.environments.definition': dict(should_upload_environment_dir=lambda *a, **k: False,
            should_use_prebuilt_docker_image=lambda *a, **k: True),
        'harbor.models.task.config': dict(TaskConfig=TaskConfig),
        'harbor.models.task.paths': dict(TaskPaths=TaskPaths),
        'harbor.models.task.verifier_mode': dict(resolve_verifier_environment_definition=lambda task, paths:
            SimpleNamespace(bundled_tests=True, directory=paths.tests_dir, config=task.verifier.environment)),
        'harbor.models.trial.config': dict(TrialConfig=TrialConfig, ArtifactConfig=Record, SourceTrialConfig=Record),
        'harbor.trial.trial': dict(Trial=Trial),
        'harbor.trial.artifact_handler': dict(artifact_host_path=lambda root, artifact:
            Path(root) / artifact.source.lstrip('/')),
    }
    for name, fields in bindings.items():
        vars(sys.modules[name]).update(fields)
    package = importlib.import_module('harbor_execution')
    for name in ('batch', 'batch_summary', 'cached_image', 'launch_contract', 'native_agent',
            'process_guard', 'harbor_agent', 'task_mcp', 'deferred_verification'):
        # Record both module and package-attribute originals before reimporting,
        # so no mechanical SDK bindings leak to another test's imports.
        monkeypatch.setitem(sys.modules, 'harbor_execution.' + name, None)
        monkeypatch.delitem(sys.modules, 'harbor_execution.' + name)
        monkeypatch.setattr(package, name, None, raising=False)
        monkeypatch.delattr(package, name)
    module = importlib.import_module('harbor_execution.batch')
    real_which = module.shutil.which
    monkeypatch.setattr(module.shutil, 'which',
        lambda name, *args, **kwargs: '/fixture/codex' if name == 'codex' else real_which(name, *args, **kwargs))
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
    monkeypatch.setattr(batch, 'native_home_blockers', lambda backend='codex', **kwargs: [])
    monkeypatch.setattr(batch.DockerEnvironment, '_EGRESS_CONTROL_KERNEL_PROBE_IMAGE',
        document['kernel_probe_image'], raising=False)
    async def inspect(argv, **kwargs):
        if argv[-1] == "--probe": return b""
        assert argv[:3] == ['docker', 'image', 'inspect']
        identity = document['kernel_probe_id'] if argv[-1] == document['kernel_probe_image'] else argv[-1]
        return json.dumps([dict(Id=identity)]).encode()
    monkeypatch.setattr(batch, 'command', AsyncMock(side_effect=inspect))
    monkeypatch.setattr(batch, 'project_resources',
        AsyncMock(return_value=dict(containers=[], networks=[], volumes=[])))


def _pi_document(tmp_path, resource_mode=None, *, template_changes=None):
    path, template = _document(tmp_path)
    # Reuse unchanged research/execution tables; construct Pi declarations
    # independently of the spelling or spacing of Codex field assignments.
    research, declarations = template.read_text().split('[agent]', 1)
    _, execution = declarations.split('[budget]', 1)
    permissions = dict(workspace='workspace-write', network=True,
        web='live' if resource_mode == 'configured' else 'disabled', subagents=False)
    sections = {
        'agent': dict(backend='pi', launcher=['pi'], model='openai-codex/gpt-6.1-sol',
            reasoning_effort='medium'),
        'agent.roles.H': dict(reasoning_effort='high'),
        'agent.roles.A': dict(reasoning_effort='high'),
        'permissions': dict(permissions),
    }
    if resource_mode is not None:
        sections['agent.native'] = dict(resource_mode=resource_mode)
    for (section, field), value in (template_changes or {}).items():
        sections.setdefault(section, {})[field] = value
    # These test fields are only strings, booleans and string lists, whose JSON
    # values are also TOML values. Keep table paths and fields explicit above.
    text = research + ''.join('\n[' + section + ']\n' + ''.join(
        key + ' = ' + json.dumps(value) + '\n' for key, value in fields.items())
        for section, fields in sections.items()) + '\n[budget]' + execution
    template.write_text(text)
    document = json.loads(path.read_text())
    document['profile'] = dict(backend='pi', model='openai-codex/gpt-6.1-sol', reasoning_effort='medium',
        native_permissions=permissions)
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    return path, template


@pytest.mark.parametrize('resource_mode', [None, 'closed', 'configured'])
def test_framework_pi_plan_uses_core_profiles_and_exact_original_bindings(batch, monkeypatch, tmp_path, resource_mode):
    from scidiscovery.research_loop import backends
    path, template = _pi_document(tmp_path, resource_mode)
    originals = path.read_bytes(), template.read_bytes()
    monkeypatch.setattr(batch.shutil, 'which', Mock(side_effect=AssertionError('plan must not discover a launcher')))
    document, jobs = batch.load_plan(path)
    job, = jobs
    contract = job['framework_contract']
    assert contract['backend'] == 'pi'
    assert contract['profile'] == dict(model='openai-codex/gpt-6.1-sol', reasoning_effort='medium')
    assert contract['role_profiles'] == {
        role: dict(model='openai-codex/gpt-6.1-sol', reasoning_effort='high' if role in 'HA' else 'medium',
            service_tier=None) for role in 'HWAE'}
    assert contract['permissions']['requested'] == document['profile']['native_permissions']
    effective = dict(document['profile']['native_permissions'],
        subagents=None if resource_mode == 'configured' else False)
    if sys.platform == 'darwin':
        effective['workspace'] = 'host'
        assert contract['permissions']['enforcement']['workspace'] == 'mac_pi_host'
    assert contract['permissions']['effective'] == effective
    assert contract['worker_subagents'] is False
    assert contract['budget']['max_seconds'] == 1200 and contract['budget']['max_tokens'] == 1000000
    assert contract['node_targets'] == {
        role: dict(max_observed_tokens=1000000, max_seconds=1200) for role in 'HWAE'}
    monkeypatch.setattr(batch.shutil, 'which', lambda name: '/fixture/pi')
    pi = backends.selected(dict(native_backend='pi', native_launcher_argv=['pi']))
    assert contract['resume_policy'] == pi.default_resume_policy()['policy']
    assert job['config'].agent.model_name == 'openai-codex/gpt-6.1-sol'
    assert job['config'].agent.kwargs['config_template_text'].encode() == originals[1]
    assert [role['original_config']['cpus'] for role in job['roles'].values()] == [2, 1]
    assert [role['image'] for role in job['roles'].values()] == ['sha256:' + 'a' * 64, 'sha256:' + 'b' * 64]
    assert (path.read_bytes(), template.read_bytes()) == originals
    batch.Trial.create.assert_not_awaited()


def test_framework_pi_plan_admits_codex_worker_subagents_and_preserves_explicit_resume(batch, monkeypatch, tmp_path):
    path, template = _pi_document(tmp_path)
    template.write_text(template.read_text() + '\n[agent.roles.W]\nbackend = "codex"\n'
        'model = "gpt-6.1-sol"\nsubagents = true\n[policies.resume]\nmax_attempts = 1\n')
    document = json.loads(path.read_text())
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    monkeypatch.setattr(batch.shutil, 'which', Mock(side_effect=AssertionError('plan must not discover a launcher')))
    _, jobs = batch.load_plan(path)
    contract = jobs[0]['framework_contract']
    assert contract['role_backends']['W'] == 'codex'
    assert contract['role_launchers']['W'] == ['codex']
    assert contract['worker_subagents'] is True
    assert contract['resume_policy'] == dict(protocol='pi_rpc_v1', usage_scope='turn', max_attempts=1)
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('section,field,value', [
    ('agent', 'backend', 'codex'),
    ('agent', 'launcher', ['/fixture/pi']),
    ('agent', 'launcher', ['pi', '--offline']),
    ('agent', 'reasoning_effort', 'high'),
    ('permissions', 'network', False),
    ('permissions', 'subagents', True),
])
def test_framework_pi_plan_refuses_template_binding_changes(batch, tmp_path, section, field, value):
    path, _ = _pi_document(tmp_path, template_changes={(section, field): value})
    with pytest.raises(ValueError, match='exact Backend profile or permissions'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('template_field,document_field,value', [
    (('agent', 'reasoning_effort'), ('profile', 'reasoning_effort'), 'unsupported'),
    (None, ('mode',), 'native'),
], ids=['core_thinking_rejection', 'native_mode'])
def test_framework_pi_plan_reuses_core_declaration_admission(
        batch, tmp_path, template_field, document_field, value):
    template_changes = {template_field: value} if template_field else {}
    path, _ = _pi_document(tmp_path, template_changes=template_changes)
    document = json.loads(path.read_text())
    if document_field:
        target = document
        for field in document_field[:-1]:
            target = target[field]
        target[document_field[-1]] = value
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match='Pi|Native subagents|unsupported batch profile'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


def test_pi_native_home_admission_preserves_original_directory_and_codex_default(batch, monkeypatch, tmp_path):
    pi_home, codex_home = tmp_path / 'original-pi-agent', tmp_path / 'original-codex-home'
    pi_home.mkdir()
    codex_home.mkdir()
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(pi_home))
    monkeypatch.setenv('CODEX_HOME', str(codex_home))
    monkeypatch.setattr(batch.os, 'access', lambda path, mode: path == codex_home)
    assert batch.native_home_blockers() == []
    assert batch.native_home_blockers('pi') == [
        'original native Pi agent directory must be writable in the launching host terminal: ' + str(pi_home)]
    assert list(pi_home.iterdir()) == [] and list(codex_home.iterdir()) == []
    assert os.environ['PI_CODING_AGENT_DIR'] == str(pi_home)


def test_pi_preflight_requires_pi_and_docker_and_distinguishes_host_admission(batch, monkeypatch, tmp_path):
    path, _ = _pi_document(tmp_path, 'configured')
    document, jobs = batch.load_plan(path)
    _cached_host(batch, monkeypatch, document)
    observed = []
    def which(name):
        observed.append(name)
        return '/fixture/' + name if name in ('pi', 'docker') else None
    monkeypatch.setattr(batch.shutil, 'which', which)
    admission = Mock(return_value=['original Pi agent directory is read-only'])
    monkeypatch.setattr(batch, 'native_home_blockers', admission)
    checked = asyncio.run(batch.preflight(document, jobs, check_native_home=False))
    assert checked['ready'] is True and checked['launch_ready'] is False
    assert checked['native_home_checked'] is False
    assert checked['remaining_launch_prerequisites'] == ['original_native_home_writable']
    assert observed == ['pi', 'docker']
    admission.assert_not_called()
    transports = batch.command.await_count
    blocked = asyncio.run(batch.preflight(document, jobs))
    assert blocked['ready'] is False and blocked['native_home_checked'] is True
    admission.assert_called_once_with('pi')
    assert batch.command.await_count == transports
    admission.return_value = []
    assert asyncio.run(batch.preflight(document, jobs))['launch_ready'] is True
    monkeypatch.setattr(batch.shutil, 'which', lambda name: '/fixture/docker' if name == 'docker' else None)
    with pytest.raises(RuntimeError, match='original launcher must exist: pi'):
        asyncio.run(batch.preflight(document, jobs))
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('mode', ['native', 'framework'])
def test_plan_uses_maintained_two_mode_dependencies_and_original_resources(batch, tmp_path, mode):
    path, template = _document(tmp_path, mode)
    document, jobs = batch.load_plan(path)
    config = jobs[0]['config']
    assert config.agent.import_path.startswith('harbor_execution.')
    assert config.agent.kwargs['max_seconds'] == 1800
    assert 'worker_guidance' not in config.agent.kwargs
    assert config.environment.override_cpus is None and config.environment.env == {}
    assert [role['original_config']['cpus'] for role in jobs[0]['roles'].values()] == [2, 1]
    assert all(role['declared_config'] == role['original_config'] for role in jobs[0]['roles'].values())
    assert document['profile']['reasoning_effort'] == 'high'
    if mode == 'native':
        assert 'closeout_seconds' not in config.agent.kwargs
        assert config.agent.kwargs['command_mode'] == 'shell'
        assert config.agent.kwargs['ephemeral'] is True
    else:
        assert config.agent.kwargs['closeout_seconds'] == 600
        assert jobs[0]['framework_contract']['budget']['max_seconds'] == 1200
        assert jobs[0]['framework_contract']['runtime_total_seconds'] == 1800
        assert config.agent.kwargs['config_template_text'] == template.read_text()
        assert jobs[0]['framework_contract']['permissions']['effective'] == document['profile']['native_permissions']
        assert jobs[0]['framework_contract']['role_profiles'] == {
            role: {key: document['profile'][key] for key in ('model', 'reasoning_effort', 'service_tier')}
            for role in 'HWAE'}
    batch.Trial.create.assert_not_awaited()


def test_framework_plan_rejects_workspace_projection_conflicting_with_task_profile(batch, tmp_path):
    path, template = _document(tmp_path)
    batch.load_plan(path)
    document = json.loads(path.read_text())
    agent = importlib.import_module('harbor_execution.harbor_agent')
    projection = agent.task_shape(document['cases'][0]['id'])['workspace_projection']
    projection['source'] = str(Path(projection['source']) / 'alternate')
    template.write_text(template.read_text() + '\n[executor.config.configuration.workspace_projection]\n'
        + ''.join(key + ' = ' + json.dumps(value) + '\n' for key, value in projection.items()))
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


def test_framework_plan_binds_explicit_worker_guidance_text(batch, tmp_path, capsys):
    path, _ = _document(tmp_path)
    original = json.loads(path.read_text())
    guidance = 'Wait for the original experiment.\nKeep its call identity.'
    original['cases'][0]['worker_guidance'] = guidance
    path.write_text(json.dumps(original))
    _, jobs = batch.load_plan(path)
    config = jobs[0]['config']
    assert config.agent.kwargs['worker_guidance'] == guidance
    original['cases'][0]['worker_guidance'] = 'later mutation'
    path.write_text(json.dumps(original))
    assert config.agent.kwargs['worker_guidance'] == guidance
    original['cases'][0]['worker_guidance'] = guidance
    path.write_text(json.dumps(original))
    assert asyncio.run(batch.main(['--config', str(path), '--plan'])) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned['jobs'][0]['config']['agent']['kwargs']['worker_guidance'] == guidance
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('subagents', [None, True])
def test_framework_plan_admits_pinned_worker_subagents_overlay(batch, tmp_path, capsys, subagents):
    path, template = _document(tmp_path)
    if subagents is not None:
        template.write_text(template.read_text() + '\n[agent.roles.W]\nsubagents = '
            + str(subagents).lower() + '\n')
    document = json.loads(path.read_text())
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    original = template.read_bytes()
    assert asyncio.run(batch.main(['--config', str(path), '--plan'])) == 0
    planned = json.loads(capsys.readouterr().out)
    contract = planned['jobs'][0]['framework_contract']
    assert contract['worker_subagents'] is (subagents if subagents is not None else False)
    assert contract['permissions']['effective'] == document['profile']['native_permissions']
    assert contract['permissions']['effective']['subagents'] is False
    assert contract['role_profiles']['W'] == dict(
        model='gpt-6.1-sol', reasoning_effort='high', service_tier='default')
    assert template.read_bytes() == original
    assert planned['jobs'][0]['config']['agent']['kwargs']['config_template_text'].encode() == original
    batch.Trial.create.assert_not_awaited()


def test_framework_plan_selects_core_role_profiles_and_inherits_worker(batch, tmp_path, capsys):
    path, template = _document(tmp_path)
    template.write_text(template.read_text() + ''.join(
        '\n[agent.roles.' + role + ']\nmodel = "gpt-6.1-terra"\nreasoning_effort = "max"\n'
        for role in 'HAE'))
    document = json.loads(path.read_text())
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    originals = path.read_bytes(), template.read_bytes()
    assert asyncio.run(batch.main(['--config', str(path), '--plan'])) == 0
    planned = json.loads(capsys.readouterr().out)
    contract = planned['jobs'][0]['framework_contract']
    assert contract['profile'] == dict(model='gpt-6.1-sol', reasoning_effort='high', service_tier='default')
    assert contract['role_profiles'] == {
        role: dict(model='gpt-6.1-sol' if role == 'W' else 'gpt-6.1-terra',
            reasoning_effort='high' if role == 'W' else 'max', service_tier='default')
        for role in 'HWAE'}
    assert contract['worker_subagents'] is False
    assert contract['permissions']['effective'] == document['profile']['native_permissions']
    assert (path.read_bytes(), template.read_bytes()) == originals
    assert planned['jobs'][0]['config']['agent']['kwargs']['config_template_text'].encode() == originals[1]
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('overlay', [
    '[agent.roles.W]\nsubagents = 1',
])
def test_framework_plan_uses_core_role_validation(batch, tmp_path, overlay):
    path, template = _document(tmp_path)
    template.write_text(template.read_text() + '\n' + overlay + '\n')
    document = json.loads(path.read_text())
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match='Role profile|Native subagents'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('overlay', ['[agent.workers]', '[agent.native]'])
def test_framework_plan_rejects_other_agent_additions(batch, tmp_path, overlay):
    path, template = _document(tmp_path)
    template.write_text(template.read_text() + '\n' + overlay + '\n')
    document = json.loads(path.read_text())
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match='framework template'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('before,after', [
    ('reasoning_effort = "high"', 'reasoning_effort = "low"'),
    ('subagents = false', 'subagents = true'),
])
def test_framework_worker_overlay_preserves_exact_base_profile_and_permissions(
        batch, tmp_path, before, after):
    path, template = _document(tmp_path)
    template.write_text(template.read_text().replace(before, after)
        + '\n[agent.roles.W]\nsubagents = true\n')
    document = json.loads(path.read_text())
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match='exact Backend profile or permissions'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('provider', ['docker_execution:experiment', 'harbor_execution:experiment'])
def test_framework_plan_pins_docker_dependency_without_rewriting_originals(
        batch, monkeypatch, tmp_path, provider):
    path, template = _document(tmp_path)
    template.write_text(template.read_text().replace('harbor_execution:experiment', provider))
    original = json.loads(path.read_text())
    if provider == 'docker_execution:experiment':
        original['framework']['pythonpath'].extend([str(tmp_path), str(REPO / 'plugins/docker_execution')])
    original['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(original))
    original_bytes = path.read_bytes(), template.read_bytes()
    # Observe the launch environment without letting this plan change later
    # tests' import path or child-process environment.
    monkeypatch.setattr(batch.sys, 'path', list(sys.path))
    monkeypatch.setattr(batch.os, 'environ', dict(os.environ))
    observed = []
    find_spec = batch.util.find_spec
    def pinned_spec(module):
        spec = find_spec(module)
        observed.append((module, spec.origin))
        return spec
    monkeypatch.setattr(batch.util, 'find_spec', pinned_spec)
    document, jobs = batch.load_plan(path)
    assert document['framework']['pythonpath'] == original['framework']['pythonpath']
    assert (path.read_bytes(), template.read_bytes()) == original_bytes
    assert provider in jobs[0]['config'].agent.kwargs['config_template_text']
    assert batch.os.environ['PYTHONPATH'].split(os.pathsep)[:3] == [
        str(REPO / 'src'), str(PLUGIN), str(REPO / 'plugins/docker_execution')]
    assert ('docker_execution.experiments',
        str(REPO / 'plugins/docker_execution/docker_execution/experiments.py')) in observed
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('issue', [None, 'missing', 'ambient', 'old_core', 'old_adapter', 'old_client', 'old_bridge', 'old_agent'])
def test_only_complete_pinned_framework_advertises_experiment_admission(
        batch, monkeypatch, tmp_path, capsys, issue):
    path, _ = _document(tmp_path)
    if issue == 'missing':
        client = REPO / 'plugins/docker_execution/docker_execution/pool_client.py'
        is_file = Path.is_file
        monkeypatch.setattr(Path, 'is_file', lambda p: p != client and is_file(p))
    elif issue == 'ambient':
        find_spec = batch.util.find_spec
        monkeypatch.setattr(batch.util, 'find_spec', lambda name:
            SimpleNamespace(origin='/ambient/pool_client.py')
            if name == 'docker_execution.pool_client' else find_spec(name))
    elif issue == 'old_agent':
        monkeypatch.setattr(importlib.import_module('harbor_execution.harbor_agent'), 'EXPERIMENT_ADMISSION_VERSION', 1)
    elif issue in ('old_client', 'old_bridge'):
        module = ('docker_execution.pool_client' if issue == 'old_client'
                  else 'scidiscovery.research_loop.worker_execution_bridge')
        monkeypatch.setattr(importlib.import_module(module), 'EXPERIMENT_ADMISSION_VERSION', 1)
    elif issue:
        module = 'scidiscovery.research_loop.experiments' if issue == 'old_core' else 'docker_execution.experiments'
        monkeypatch.delattr(importlib.import_module(module), 'EXPERIMENT_ADMISSION_VERSION')
    assert asyncio.run(batch.main(['--config', str(path), '--plan'])) == 0
    job, = json.loads(capsys.readouterr().out)['jobs']
    assert job['experiment_admission'] == (None if issue else 4)
    batch.Trial.create.assert_not_awaited()


def test_framework_plan_rejects_ambient_docker_dependency(batch, monkeypatch, tmp_path):
    path, _ = _document(tmp_path)
    find_spec = batch.util.find_spec
    monkeypatch.setattr(batch.util, 'find_spec', lambda module: (
        SimpleNamespace(origin='/ambient/site-packages/docker_execution/experiments.py')
        if module == 'docker_execution.experiments' else find_spec(module)))
    with pytest.raises(ValueError, match='pinned runtime: docker_execution.experiments'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


def test_framework_plan_refuses_missing_extracted_dependency(batch, monkeypatch, tmp_path):
    path, _ = _document(tmp_path)
    assert importlib.import_module('harbor_execution.harbor_agent').DOCKER_EXECUTOR == 'docker_execution:experiment'
    is_dir = Path.is_dir
    docker_root = REPO / 'plugins/docker_execution'
    monkeypatch.setattr(Path, 'is_dir', lambda path: False if path == docker_root else is_dir(path))
    with pytest.raises(ValueError, match='missing its Docker execution dependency'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


def test_framework_plan_keeps_frozen_unsplit_runtime_layout(batch, monkeypatch, tmp_path):
    path, _ = _document(tmp_path)
    docker_root = REPO / 'plugins/docker_execution'
    is_dir, find_spec = Path.is_dir, batch.util.find_spec
    legacy_entry = ModuleType('harbor_execution.harbor_agent')
    monkeypatch.setattr(batch, 'import_module', {legacy_entry.__name__: legacy_entry}.__getitem__)
    monkeypatch.setattr(Path, 'is_dir', lambda path: False if path == docker_root else is_dir(path))
    def original_spec(module):
        assert not module.startswith('docker_execution')
        return find_spec(module)
    monkeypatch.setattr(batch.util, 'find_spec', original_spec)
    monkeypatch.setattr(batch.sys, 'path', list(sys.path))
    monkeypatch.setattr(batch.os, 'environ', dict(os.environ))
    document, jobs = batch.load_plan(path)
    assert batch.os.environ['PYTHONPATH'].split(os.pathsep) == document['framework']['pythonpath']
    assert 'harbor_execution:experiment' in jobs[0]['config'].agent.kwargs['config_template_text']
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('guidance', [None, 'bad\x00text'])
def test_framework_plan_rejects_invalid_worker_guidance(batch, tmp_path, guidance):
    path, _ = _document(tmp_path)
    original = json.loads(path.read_text())
    original['cases'][0]['worker_guidance'] = guidance
    path.write_text(json.dumps(original))
    with pytest.raises(ValueError, match='worker_guidance'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('guidance', ['explicit advice', None])
def test_native_plan_refuses_worker_guidance(batch, tmp_path, guidance):
    path, _ = _document(tmp_path, 'native')
    original = json.loads(path.read_text())
    original['cases'][0]['worker_guidance'] = guidance
    path.write_text(json.dumps(original))
    with pytest.raises(ValueError, match='worker_guidance requires framework mode'):
        batch.load_plan(path)
    batch.Trial.create.assert_not_awaited()


def test_framework_plan_splits_original_total_wall_without_changing_template_pin(batch, tmp_path):
    path, template = _document(tmp_path)
    template.write_text(template.read_text().replace('max_seconds = 1800', 'max_seconds = 5400')
        .replace('max_seconds = 300', 'max_seconds = 1800'))
    original = template.read_bytes()
    document = json.loads(path.read_text())
    document['budget']['max_seconds'] = 5400
    document['source_hashes'][str(template)] = hashlib.sha256(original).hexdigest()
    path.write_text(json.dumps(document))
    _, jobs = batch.load_plan(path)
    job = jobs[0]
    assert job['max_seconds'] == 5400
    assert job['config'].agent.override_timeout_sec == 5520
    assert job['config'].agent.kwargs['config_template_text'].encode() == original
    assert template.read_bytes() == original
    assert job['framework_contract']['budget']['max_seconds'] == 4800
    assert job['framework_contract']['closeout_a_seconds'] == 390
    assert job['framework_contract']['profile'] == {
        key: document['profile'][key] for key in ('model', 'reasoning_effort', 'service_tier')}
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
    assert str(unknown) in str(blocked['blockers'])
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
    admission = batch.native_home_blockers
    _cached_host(batch, monkeypatch, document)
    home = Mock(side_effect=AssertionError('framework --check must not probe native HOME'))
    monkeypatch.setattr(batch, 'native_home_blockers', home)
    assert asyncio.run(batch.main(['--config', str(path), '--check'])) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked['ready'] is True
    assert checked['ready_scope'] == 'metadata_preflight'
    assert checked['native_home_checked'] is False and checked['launch_ready'] is False
    assert checked['remaining_launch_prerequisites'] == ['research_codex_home_writable']
    assert checked['no_model_or_container_started'] is True
    assert checked['scientific_model_qualified'] is False
    home.assert_not_called()
    transports = batch.command.await_count
    monkeypatch.setattr(batch, 'native_home_blockers', admission)
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'missing-state'))
    assert asyncio.run(batch.main(['--config', str(path)])) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked['ready'] is False and blocked['launch_ready'] is False
    assert blocked['ready_scope'] == 'launch_preflight' and blocked['native_home_checked'] is True
    assert 'scid-research codex-login' in blocked['blockers'][0]
    assert not (tmp_path / 'missing-state').exists()
    assert batch.command.await_count == transports
    assert not (root / 'launch.json').exists()
    assert not (root / document['cases'][0]['id']).exists()
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('explicit', [False, True])
def test_framework_preflight_uses_research_codex_home_without_personal_login(
        batch, monkeypatch, tmp_path, explicit):
    from scidiscovery.research_loop import session_store
    personal = tmp_path / 'personal'
    monkeypatch.setenv('CODEX_HOME', str(personal))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    path, template = _document(tmp_path)
    configured = str(tmp_path / 'selected profile') if explicit else None
    if explicit:
        template.write_text(template.read_text() + '\n[policies.resume]\nmax_attempts = 2\n'
            'output_repair = true\noutput_only = true\nnative_home = ' + json.dumps(configured) + '\n')
        original = json.loads(path.read_text())
        original['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
        path.write_text(json.dumps(original))
        with pytest.raises(ValueError, match='default resume settings'):
            batch.load_plan(path)
        return
    document, jobs = batch.load_plan(path)
    admission = batch.native_home_blockers
    _cached_host(batch, monkeypatch, document)
    monkeypatch.setattr(batch, 'native_home_blockers', admission)
    home = Path(session_store.codex_store(session_store.directory(), configured)['home'])
    blocked = asyncio.run(batch.preflight(document, jobs))
    assert not blocked['ready'] and 'scid-research codex-login' in blocked['blockers'][0]
    assert not home.exists()
    batch.command.assert_not_awaited()
    home.mkdir(mode=0o700, parents=True)
    assert asyncio.run(batch.preflight(document, jobs))['launch_ready']
    assert not personal.exists() and list(home.iterdir()) == []
    assert admission()  # The native control still needs its original home.
    monkeypatch.setattr(batch.os, 'access', lambda path, mode: path != home)
    readonly = asyncio.run(batch.preflight(document, jobs))
    assert not readonly['ready'] and 'research CODEX_HOME must be writable' in readonly['blockers'][0]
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
        try:
            import tomllib
        except ModuleNotFoundError:
            import tomli as tomllib
        if argv[-3:] == ['/bin/sh', '-c', 'cat /proc/sys/kernel/random/boot_id']:
            return entry.boot_id()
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
    monkeypatch.setattr(batch, 'native_home_blockers', lambda backend: ['original native home is read-only'])
    monkeypatch.setattr(batch, 'command', AsyncMock(side_effect=AssertionError('no transport before host admission')))
    checked = asyncio.run(batch.preflight(document, jobs))
    assert checked['ready'] is False
    assert checked['launch_ready'] is False and checked['native_home_checked'] is True
    assert checked['ready_scope'] == 'launch_preflight'
    batch.command.assert_not_awaited()


def _multi_document(tmp_path, case_specs, mode='native'):
    path, _ = _document(tmp_path, mode)
    document = json.loads(path.read_text())
    base_case = document['cases'][0]
    document['cases'] = [
        dict(base_case, id=case_id, trial_name=trial_name)
        for case_id, trial_name in case_specs
    ]
    path.write_text(json.dumps(document))
    return path, document


def _mock_trial_creator(created, *, fail_trials=(), ungraded_trials=(), on_run=None):
    async def create(config):
        created.append(config.trial_name)
        result_path = Path(config.trials_dir) / config.trial_name / 'result.json'
        verifier_session = config.trial_name + '__verifier__trial'

        async def run():
            if on_run is not None:
                await on_run(config)
            if config.trial_name in fail_trials:
                raise RuntimeError('single trial boom: ' + config.trial_name)
            result_path.parent.mkdir(parents=True, exist_ok=True)
            if config.trial_name not in ungraded_trials:
                ready_path = result_path.parent / 'agent/native-codex/task-first-ready.json'
                ready_path.parent.mkdir(parents=True, exist_ok=True)
                ready_path.write_text(json.dumps(dict(
                    call_id='0' * 32, server='original_task', tool='task_exec',
                    cleanup_confirmed=True, returncode=0, confirmed_at=1.0)))
            verifier = None if config.trial_name in ungraded_trials else dict(rewards=dict(reward=1.0))
            result_path.write_text(json.dumps(dict(
                trial_name=config.trial_name, started_at='2026-01-01T00:00:00Z',
                finished_at='2026-01-01T00:00:02Z', verifier_result=verifier)))
            return SimpleNamespace(exception_info=None)

        return SimpleNamespace(
            config=config,
            agent_environment=SimpleNamespace(session_id=config.trial_name + '__env'),
            agent_timeout_sec=config.agent.override_timeout_sec,
            id='call-' + config.trial_name,
            paths=SimpleNamespace(result_path=result_path),
            run=run,
            _artifact_handler=SimpleNamespace(upload_artifacts=AsyncMock()),
            _separate_verifier_session_id=lambda key, vs=verifier_session: vs)

    return AsyncMock(side_effect=create)


def test_cleaned_single_case_infra_error_does_not_abort_independent_cases(batch, monkeypatch, tmp_path):
    import csv

    path, document = _multi_document(tmp_path, [
        ('case-exc', 'trial-exc'),
        ('case-ungraded', 'trial-ungraded'),
        ('case-graded', 'trial-graded'),
    ], mode='native')
    run_root = Path(document['run_root'])
    run_root.mkdir()
    _cached_host(batch, monkeypatch, document)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: True)

    created = []
    monkeypatch.setattr(batch.Trial, 'create', _mock_trial_creator(
        created, fail_trials={'trial-exc'}, ungraded_trials={'trial-ungraded'}))

    assert asyncio.run(batch.main(['--config', str(path)])) == 1
    assert created == ['trial-exc', 'trial-ungraded', 'trial-graded']
    summary = json.loads((run_root / 'summary.json').read_text())
    assert [row['status'] for row in summary['cases']] == ['infra_error', 'infra_error', 'graded']
    assert summary['cases'][0]['infra_exception'] == [
        dict(exception_type='RuntimeError', exception_message='single trial boom: trial-exc')]
    assert summary['cases'][2]['scientific_reward'] == {'reward': 1.0}
    with (run_root / 'summary.csv').open() as stream:
        csv_rows = list(csv.DictReader(stream))
    assert [row['status'] for row in csv_rows] == ['infra_error', 'infra_error', 'graded']
    assert json.loads((run_root / 'case-exc/cleanup.json').read_text())['cleanup_confirmed'] is True
    assert json.loads((run_root / 'case-exc/launcher-terminal.json').read_text()) == dict(
        returncode=None, outer_interrupted=False)
    assert json.loads((run_root / 'case-graded/launcher-terminal.json').read_text())['returncode'] == 0


def test_all_graded_batch_returns_zero(batch, monkeypatch, tmp_path):
    path, document = _multi_document(tmp_path, [
        ('case-one', 'trial-one'),
        ('case-two', 'trial-two'),
    ], mode='native')
    run_root = Path(document['run_root'])
    run_root.mkdir()
    _cached_host(batch, monkeypatch, document)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: True)

    created = []
    monkeypatch.setattr(batch.Trial, 'create', _mock_trial_creator(created))
    assert asyncio.run(batch.main(['--config', str(path)])) == 0
    assert created == ['trial-one', 'trial-two']
    summary = json.loads((run_root / 'summary.json').read_text())
    assert [row['status'] for row in summary['cases']] == ['graded', 'graded']


def test_unconfirmed_cleanup_blocks_only_conflicting_cases_and_isolates_independent_cases(batch, monkeypatch, tmp_path):
    path, document = _multi_document(tmp_path, [
        ('case-unclean', 'trial-unclean'),
        ('case-dup-root', 'trial-dup-root'),
        ('case-shared-session', 'trial-shared-session'),
        ('case-independent', 'trial-independent'),
    ], mode='native')
    run_root = Path(document['run_root'])
    run_root.mkdir()
    loaded_doc, loaded_jobs = batch.load_plan(path)
    loaded_jobs[1]['case_root'] = str(Path(loaded_jobs[0]['case_root']) / '.')
    loaded_jobs[1]['config_path'] = str(Path(loaded_jobs[0]['case_root']) / 'trial.json')
    shared_session = next(iter(loaded_jobs[0]['roles']))
    loaded_jobs[2]['roles'][shared_session] = dict(next(iter(loaded_jobs[0]['roles'].values())))

    monkeypatch.setattr(batch, 'load_plan', lambda p: (loaded_doc, loaded_jobs))
    _cached_host(batch, monkeypatch, loaded_doc)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: True)

    created = []

    async def resources(session):
        if session == shared_session and created == ['trial-unclean']:
            return dict(containers=['leftover-container'], networks=[], volumes=[])
        return dict(containers=[], networks=[], volumes=[])

    original_write_json = batch.write_json
    terminal_writes = []

    def tracking_write_json(target, value):
        if Path(target).name == 'launcher-terminal.json':
            terminal_writes.append(Path(target))
        return original_write_json(target, value)

    monkeypatch.setattr(batch, 'write_json', tracking_write_json)
    monkeypatch.setattr(batch, 'project_resources', AsyncMock(side_effect=resources))
    monkeypatch.setattr(batch.Trial, 'create', _mock_trial_creator(created, fail_trials={'trial-unclean'}))

    assert asyncio.run(batch.main(['--config', str(path)])) == 1
    assert created == ['trial-unclean', 'trial-independent']
    summary = json.loads((run_root / 'summary.json').read_text())
    assert [row['status'] for row in summary['cases']] == ['infra_error', 'infra_error', 'infra_error', 'graded']
    assert [item['exception_message'] for item in summary['cases'][0]['infra_exception']] == [
        'single trial boom: trial-unclean', 'exact cleanup unconfirmed; reconcile original call without retry']
    assert summary['cases'][1]['infra_exception'][0]['exception_type'] == 'ResourceConflictError'
    assert 'case_root:' in summary['cases'][1]['infra_exception'][0]['exception_message']
    assert summary['cases'][2]['infra_exception'][0]['exception_type'] == 'ResourceConflictError'
    assert ('session:' + shared_session) in summary['cases'][2]['infra_exception'][0]['exception_message']
    assert summary['cases'][3]['scientific_reward'] == {'reward': 1.0}
    assert terminal_writes.count(run_root / 'case-unclean/launcher-terminal.json') == 1
    assert json.loads((run_root / 'case-unclean/launcher-terminal.json').read_text()) == dict(
        returncode=None, outer_interrupted=False)
    assert json.loads((run_root / 'case-shared-session/launcher-terminal.json').read_text()) == dict(
        returncode=None, outer_interrupted=False)
    assert not (run_root / 'case-shared-session/launch.json').exists()


@pytest.mark.parametrize('trigger', ['cancelled_error', 'task_cancelled', 'sigterm'])
def test_outer_cancellation_or_sigterm_aborts_batch_and_leaves_later_cases_not_started(
        batch, monkeypatch, tmp_path, trigger):
    import os
    import signal

    path, document = _multi_document(tmp_path, [
        ('case-first', 'trial-first'),
        ('case-second', 'trial-second'),
    ], mode='native')
    run_root = Path(document['run_root'])
    run_root.mkdir()
    _cached_host(batch, monkeypatch, document)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: True)

    created = []

    async def interrupt(config):
        if trigger == 'sigterm':
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(10)
        if trigger == 'task_cancelled':
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        raise asyncio.CancelledError('outer cancel')

    monkeypatch.setattr(batch.Trial, 'create', _mock_trial_creator(created, on_run=interrupt))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(batch.main(['--config', str(path)]))
    assert created == ['trial-first']
    summary = json.loads((run_root / 'summary.json').read_text())
    assert [row['status'] for row in summary['cases']] == ['infra_error', 'not_started']
    assert summary['cases'][0]['infra_exception'][0]['exception_type'] == 'CancelledError'
    assert json.loads((run_root / 'case-first/launcher-terminal.json').read_text()) == dict(
        returncode=None, outer_interrupted=True)
    assert not (run_root / 'case-second').exists()


@pytest.mark.parametrize('cleanup_failure', ['unconfirmed', 'timeout'])
def test_outer_cancellation_with_unconfirmed_cleanup_still_aborts_batch(
        batch, monkeypatch, tmp_path, cleanup_failure):
    path, document = _multi_document(tmp_path, [
        ('case-first', 'trial-first'),
        ('case-second', 'trial-second'),
    ], mode='native')
    run_root = Path(document['run_root'])
    run_root.mkdir()
    _cached_host(batch, monkeypatch, document)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: False)

    created = []

    async def resources(session):
        if created and cleanup_failure == 'timeout':
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.001)
        return dict(containers=[], networks=[], volumes=[])

    monkeypatch.setattr(batch, 'project_resources', AsyncMock(side_effect=resources))

    async def interrupt(config):
        raise asyncio.CancelledError('outer cancel')

    monkeypatch.setattr(batch.Trial, 'create', _mock_trial_creator(created, on_run=interrupt))
    expected = RuntimeError if cleanup_failure == 'unconfirmed' else (TimeoutError, asyncio.TimeoutError)
    with pytest.raises(expected):
        asyncio.run(batch.main(['--config', str(path)]))
    assert created == ['trial-first']
    summary = json.loads((run_root / 'summary.json').read_text())
    assert [row['status'] for row in summary['cases']] == ['infra_error', 'not_started']
    assert json.loads((run_root / 'case-first/launcher-terminal.json').read_text()) == dict(
        returncode=None, outer_interrupted=True)
    assert not (run_root / 'case-second').exists()


@pytest.mark.parametrize('trial_failed', [False, True])
def test_real_cleanup_timeout_retains_cancelled_context_and_continues_independent_cases(
        batch, monkeypatch, tmp_path, trial_failed):
    path, document = _multi_document(tmp_path, [
        ('case-timeout', 'trial-timeout'),
        ('case-conflict', 'trial-conflict'),
        ('case-independent', 'trial-independent'),
    ])
    run_root = Path(document['run_root'])
    run_root.mkdir()
    loaded_document, jobs = batch.load_plan(path)
    shared_session = next(iter(jobs[0]['roles']))
    jobs[1]['roles'][shared_session] = dict(jobs[0]['roles'][shared_session])
    monkeypatch.setattr(batch, 'load_plan', lambda path: (loaded_document, jobs))
    _cached_host(batch, monkeypatch, loaded_document)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: True)
    created, timeouts, timeout_contexts, originals = [], [], [], {}

    async def resources(session):
        if session == shared_session and created == ['trial-timeout']:
            for name in ('launch.json', 'original-call.json', 'trial.json'):
                original = run_root / 'case-timeout' / name
                originals[original] = original.read_bytes()
            try:
                # wait_for itself creates the CancelledError context; this is
                # the same exception shape as a timed-out native command.
                await asyncio.wait_for(asyncio.Event().wait(), timeout=0.001)
            except (TimeoutError, asyncio.TimeoutError) as error:
                timeouts.append(error)
                timeout_contexts.append(error.__context__)
                raise
        return dict(containers=[], networks=[], volumes=[])

    monkeypatch.setattr(batch, 'project_resources', AsyncMock(side_effect=resources))
    monkeypatch.setattr(batch.Trial, 'create', _mock_trial_creator(created,
        fail_trials={'trial-timeout'} if trial_failed else ()))

    assert asyncio.run(batch.main(['--config', str(path)])) == 1
    assert len(timeouts) == 1
    assert isinstance(timeout_contexts[0], asyncio.CancelledError)
    assert timeouts[0].__cause__ is timeout_contexts[0]
    cleanup = json.loads((run_root / 'case-timeout/cleanup.json').read_text())
    assert not cleanup['cleanup_confirmed']
    assert cleanup['errors'] == [dict(session=shared_session, phase='project_resources',
        exception_type='TimeoutError', exception_message='')]
    assert set(cleanup['remaining']) == set(jobs[0]['roles']) - {shared_session}
    assert not getattr(timeouts[0], 'outer_interrupted', False)
    assert created == ['trial-timeout', 'trial-independent']
    summary = json.loads((run_root / 'summary.json').read_text())['cases']
    assert [row['status'] for row in summary] == ['infra_error', 'infra_error', 'graded']
    failures = summary[0]['infra_exception']
    assert [error['exception_type'] for error in failures] == (
        ['RuntimeError', 'TimeoutError'] if trial_failed else ['TimeoutError'])
    if trial_failed:
        assert failures[0]['exception_message'] == 'single trial boom: trial-timeout'
    assert summary[1]['infra_exception'][0]['exception_type'] == 'ResourceConflictError'
    assert 'session:' + shared_session in summary[1]['infra_exception'][0]['exception_message']
    assert json.loads((run_root / 'case-timeout/launcher-terminal.json').read_text()) == dict(
        returncode=None, outer_interrupted=False)
    assert not (run_root / 'case-conflict/launch.json').exists()
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert json.loads((run_root / 'case-timeout/launch.json').read_text())['no_automatic_resubmission']
    assert all(row['max_seconds'] == document['budget']['max_seconds'] for row in summary)


def test_task_cancellation_during_shielded_cleanup_aborts_batch(batch, monkeypatch, tmp_path):
    path, document = _multi_document(tmp_path, [
        ('case-first', 'trial-first'),
        ('case-second', 'trial-second'),
    ])
    run_root = Path(document['run_root'])
    run_root.mkdir()
    _cached_host(batch, monkeypatch, document)
    monkeypatch.setattr(batch, 'cached_constructor_identity', lambda *a, **k: nullcontext())
    monkeypatch.setattr(batch, 'confirm_kernel_probe_cleanup', lambda *a: True)
    created = []
    parent = None

    async def resources(session):
        if created == ['trial-first']:
            parent.cancel()
        return dict(containers=[], networks=[], volumes=[])

    async def run():
        nonlocal parent
        parent = asyncio.current_task()
        return await batch.main(['--config', str(path)])

    monkeypatch.setattr(batch, 'project_resources', AsyncMock(side_effect=resources))
    monkeypatch.setattr(batch.Trial, 'create', _mock_trial_creator(created))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert created == ['trial-first']
    summary = json.loads((run_root / 'summary.json').read_text())['cases']
    assert [row['status'] for row in summary] == ['infra_error', 'not_started']
    assert json.loads((run_root / 'case-first/cleanup.json').read_text())['cleanup_confirmed']
    assert json.loads((run_root / 'case-first/launcher-terminal.json').read_text())['outer_interrupted']
    assert not (run_root / 'case-second').exists()


def _sealed_deferred_work(batch, tmp_path, *, work_failure=None, admitted=True,
        group='native', host_usage=None):
    path, _ = _document(tmp_path, 'native')
    document = json.loads(path.read_text())
    document['defer_verification'] = True
    path.write_text(json.dumps(document))
    _, jobs = batch.load_plan(path)
    job = jobs[0]
    job['group'] = group
    root, source = Path(job['case_root']), Path(job['result_path']).parent
    source.mkdir(parents=True)
    artifact = source / 'artifacts/app/regressor.py'
    artifact.parent.mkdir(parents=True)
    artifact.write_text('original delivery\n')
    convention = source / 'artifacts/logs/artifacts'
    (convention / 'nested').mkdir(parents=True)
    (convention / 'nested/data.bin').write_bytes(b'exact nested delivery\x00')
    manifest = [dict(source='/app/regressor.py', destination='artifacts/app/regressor.py', type='file', status='ok'),
        dict(source='/logs/artifacts', destination='artifacts/logs/artifacts', type='file', status='ok')]
    batch.write_json(source / 'artifacts/manifest.json', manifest)
    trial_id = '12345678-1234-1234-1234-123456789abc'
    batch.write_json(root / 'original-call.json', dict(trial_id=trial_id))
    batch.write_json(root / 'cleanup.json', dict(cleanup_confirmed=True))
    config = json.loads(job['config'].model_dump_json())
    batch.write_json(root / 'trial.json', config)
    batch.write_json(source / 'config.json', config)
    batch.write_json(source / 'result.json', dict(id=trial_id, trial_name=job['trial_name'],
        started_at='2026-01-01T00:00:00Z', finished_at='2026-01-01T00:00:02Z', verifier_result=None,
        exception_info=work_failure, agent_result=dict(n_input_tokens=15, n_cache_tokens=5, n_output_tokens=7)))
    ready = source / 'agent/native-codex/task-first-ready.json'
    ready.parent.mkdir(parents=True)
    if admitted:
        batch.write_json(ready, dict(call_id='0' * 32, server='original_task', tool='task_exec',
            cleanup_confirmed=True, returncode=0, confirmed_at=1.0))
    if host_usage is not None:
        status = source / 'agent/scidiscovery-host/final-status.json'
        status.parent.mkdir(parents=True)
        batch.write_json(status, dict(usage=host_usage))
    deferred = importlib.import_module('harbor_execution.deferred_verification')
    seal = deferred.seal_work(job, dict(returncode=0, outer_interrupted=False, runner_seconds=2))
    return path, document, job, deferred, seal


def test_deferred_config_defaults_off_and_requires_boolean(batch, tmp_path):
    path, _ = _document(tmp_path, 'native')
    assert batch.load_plan(path)[1][0]['config'].verifier.disable is False
    document = json.loads(path.read_text())
    document['defer_verification'] = 'true'
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match='must be a boolean'):
        batch.load_plan(path)


def test_deferred_work_seals_directory_contents_and_reports_pending(batch, tmp_path):
    _, _, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    assert job['config'].verifier.disable is True
    row = batch.summarize(job, dict(returncode=0, outer_interrupted=False))
    assert row['status'] == 'awaiting_verification'
    assert row['scientific_reward'] is None and row['infra_exception'] is None
    directory = seal['artifacts'][1]['identity']
    assert directory['kind'] == 'directory'
    assert [entry['path'] for entry in directory['entries']] == ['nested', 'nested/data.bin']
    assert seal['manifest'][1]['type'] == 'file'
    deferred.validate_originals(seal)
    # A known work error still remains an error even with scoring deferred.
    result = batch.read_json(job['result_path'])
    result['exception_info'] = dict(exception_type='AgentError', exception_message='known failure')
    batch.write_json(job['result_path'], result)
    assert batch.summarize(job, dict(returncode=0))['status'] == 'infra_error'


@pytest.mark.parametrize('change', ['nested_bytes', 'extra_file', 'removed_file', 'manifest', 'result'])
def test_deferred_seal_detects_original_tampering(batch, tmp_path, change):
    _, _, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    source = Path(job['result_path']).parent
    nested = source / 'artifacts/logs/artifacts/nested/data.bin'
    if change == 'nested_bytes':
        nested.write_bytes(b'changed')
    elif change == 'extra_file':
        nested.with_name('added.txt').write_text('changed membership')
    elif change == 'removed_file':
        nested.unlink()
    else:
        target = source / ('result.json' if change == 'result' else 'artifacts/manifest.json')
        target.write_text(target.read_text() + '\n')
    with pytest.raises(deferred.OriginalChangedError, match='changed'):
        deferred.validate_originals(seal)


def test_score_uses_exact_seal_without_agent_home_or_framework_preflight(batch, monkeypatch, tmp_path):
    path, document, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)
    monkeypatch.setattr(batch, 'load_plan', Mock(side_effect=AssertionError('no model/template admission')))
    monkeypatch.setattr(batch, 'preflight', AsyncMock(side_effect=AssertionError('no work preflight')))
    monkeypatch.setattr(batch, 'native_home_blockers', Mock(side_effect=AssertionError('no native home dependency')))
    original_bytes = {name: Path(name).read_bytes() for name in seal['files']}
    # Former agent template/runtime pins stay in the seal; grading does not
    # require those work-only inputs to remain installed after completion.
    for work_source in document['source_hashes']:
        Path(work_source).unlink()
    launched = []
    async def launch(score_job):
        launched.append(score_job)
        assert score_job['config'].verifier.disable is False
        assert score_job['config'].source_trial.path == Path(job['result_path']).parent
        assert [role['original_config'] for role in score_job['roles'].values()] == [
            role['original_config'] for role in job['roles'].values()]
        root = Path(score_job['case_root'])
        result = Path(score_job['result_path'])
        result.parent.mkdir(parents=True)
        batch.write_json(result, dict(trial_name=score_job['trial_name'], finished_at='2026-01-01T00:00:03Z',
            verifier_result=dict(rewards=dict(reward=0.75))))
        batch.write_json(root / ('dispatch-' + tuple(score_job['roles'])[1] + '.json'), dict(claimed_at=1))
        batch.write_json(root / 'cleanup.json', dict(cleanup_confirmed=True))
        return dict(returncode=0)
    monkeypatch.setattr(batch, 'launch_case', launch)
    assert asyncio.run(batch.main(['--config', str(path), '--score', '--case', job['case']])) == 0
    assert len(launched) == 1
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['status'] == 'graded' and receipt['scientific_reward'] == {'reward': 0.75}
    assert receipt['native_agent_started'] is False
    assert receipt['external_dispatch'] and receipt['dispatch_state'] == 'known_terminal'
    assert all(Path(name).read_bytes() == raw for name, raw in original_bytes.items())
    with pytest.raises(FileExistsError):
        asyncio.run(batch.main(['--config', str(path), '--score', '--case', job['case']]))
    assert len(launched) == 1


@pytest.mark.parametrize('failure,admitted', [
    (dict(exception_type='AgentTimeoutError', exception_message='work timed out'), True),
    (None, False),
])
def test_clean_score_retains_original_work_failure_admission_and_usage(
        batch, monkeypatch, tmp_path, failure, admitted):
    path, document, job, deferred, seal = _sealed_deferred_work(
        batch, tmp_path, work_failure=failure, admitted=admitted)
    _cached_host(batch, monkeypatch, document)
    async def launch(score_job):
        result = Path(score_job['result_path'])
        result.parent.mkdir(parents=True)
        batch.write_json(result, dict(trial_name=score_job['trial_name'], finished_at='2026-01-01T00:00:03Z',
            verifier_result=dict(rewards=dict(reward=1))))
        return dict(returncode=0)
    assert seal['original_work']['status'] == 'infra_error'
    assert asyncio.run(deferred.score_case(path, job['case'], launch)) == 0
    root = Path(job['case_root'])
    receipt = batch.read_json(root / 'score/score-receipt.json')
    row = batch.read_json(root / 'score-summary.json')['cases'][0]
    assert receipt['status'] == row['status'] == 'infra_error'
    assert receipt['verifier_status'] == row['verifier_status'] == 'graded'
    assert receipt['scientific_reward'] == row['scientific_reward'] == {'reward': 1}
    assert receipt['verifier_infra_exception'] is row['verifier_infra_exception'] is None
    assert receipt['original_work'] == row['original_work'] == seal['original_work']
    assert row['native_first_task_ready'] is admitted
    assert row['total_tokens'] == receipt['original_work']['total_tokens'] == 22
    expected = failure['exception_type'] if failure else 'NativeAdmissionError'
    assert row['infra_exception'][0]['exception_type'] == expected


def test_legacy_seal_preserves_verified_work_facts_without_inventing_admission(batch, tmp_path):
    failure = dict(exception_type='AgentError', exception_message='original failed')
    _, _, job, deferred, seal = _sealed_deferred_work(batch, tmp_path, work_failure=failure)
    for key in ('original_work', 'work_terminal', 'work_observations'):
        seal.pop(key)
    ready = str(Path(job['result_path']).parent / 'agent/native-codex/task-first-ready.json')
    seal['files'].pop(ready)
    deferred.validate_originals(seal)
    work = deferred.original_work_summary(seal)
    assert work['status'] == 'infra_error' and work['infra_exception'] == [failure]
    assert work['total_tokens'] == 22 and work['native_first_task_ready'] is None
    assert work['shell_returncode'] is None and work['runner_seconds'] is None
    result = batch.read_json(job['result_path'])
    result['exception_info'] = None
    batch.write_json(job['result_path'], result)
    seal['files'][job['result_path']] = deferred.file_identity(job['result_path'])
    work = deferred.original_work_summary(seal)
    assert work['status'] == 'unknown' and work['infra_exception'] is None


def test_clean_score_of_legacy_seal_succeeds_with_unknown_work_status(batch, monkeypatch, tmp_path):
    path, document, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)
    for key in ('original_work', 'work_terminal', 'work_observations'):
        seal.pop(key)
    seal['version'] = 1
    ready = str(Path(job['result_path']).parent / 'agent/native-codex/task-first-ready.json')
    seal['files'].pop(ready)
    batch.write_json(Path(job['case_root']) / 'deferred-seal.json', seal)
    async def launch(score_job):
        result = Path(score_job['result_path'])
        result.parent.mkdir(parents=True)
        batch.write_json(result, dict(trial_name=score_job['trial_name'], finished_at='2026-01-01T00:00:03Z',
            verifier_result=dict(rewards=dict(reward=0.5))))
        return dict(returncode=0)
    assert asyncio.run(deferred.score_case(path, job['case'], launch)) == 0
    row = batch.read_json(Path(job['case_root']) / 'score-summary.json')['cases'][0]
    assert row['status'] == 'original_work_unknown' and row['verifier_status'] == 'graded'
    assert row['original_work']['status'] == 'unknown' and row['native_first_task_ready'] is None
    assert row['total_tokens'] == 22 and row['scientific_reward'] == {'reward': 0.5}


@pytest.mark.parametrize('location', ['seal', 'launcher', 'infrastructure'])
def test_score_missing_infrastructure_is_not_a_missing_original(batch, monkeypatch, tmp_path, location):
    path, document, job, deferred, _ = _sealed_deferred_work(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)
    launch = AsyncMock(side_effect=FileNotFoundError('missing Harbor infrastructure file'))
    if location == 'seal':
        (Path(job['case_root']) / 'deferred-seal.json').unlink()
    elif location == 'infrastructure':
        monkeypatch.setattr(batch, 'command', AsyncMock(side_effect=FileNotFoundError('missing docker')))
    assert asyncio.run(deferred.score_case(path, job['case'], launch)) == 1
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['status'] == ('original_missing' if location == 'seal' else 'unscorable')
    assert launch.await_count == (1 if location == 'launcher' else 0)


@pytest.mark.parametrize('record', ['admission', 'missing_admission', 'framework_usage'])
def test_deferred_seal_freezes_work_admission_and_host_usage(batch, tmp_path, record):
    _, _, job, deferred, seal = _sealed_deferred_work(batch, tmp_path, admitted=record != 'missing_admission')
    source = Path(job['result_path']).parent
    ready = source / 'agent/native-codex/task-first-ready.json'
    if record == 'admission':
        ready.write_text('{}')
    elif record == 'missing_admission':
        batch.write_json(ready, {})
    else:
        status = source / 'agent/scidiscovery-host/final-status.json'
        status.parent.mkdir(parents=True)
        batch.write_json(status, dict(usage=dict(input_tokens=50, cached_input_tokens=2, output_tokens=3)))
        # Creating a previously absent work record changes a frozen observation.
    with pytest.raises(deferred.OriginalChangedError, match='changed'):
        deferred.validate_originals(seal)


def test_deferred_seal_retains_framework_host_usage_and_detects_tampering(batch, tmp_path):
    _, _, job, deferred, seal = _sealed_deferred_work(batch, tmp_path, group='framework',
        host_usage=dict(input_tokens=50, cached_input_tokens=2, output_tokens=3))
    assert seal['original_work']['total_tokens'] == 53
    assert seal['original_work']['usage_source'] == 'scidiscovery-host/final-status.json:usage'
    status = Path(job['result_path']).parent / 'agent/scidiscovery-host/final-status.json'
    assert str(status) in seal['files']
    status.write_text('{}')
    with pytest.raises(deferred.OriginalChangedError, match='changed'):
        deferred.validate_originals(seal)


@pytest.mark.parametrize('failure', ['missing', 'changed', 'unknown_dispatch'])
def test_score_original_and_unknown_failures_never_resubmit(batch, monkeypatch, tmp_path, failure):
    path, document, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)
    launch = AsyncMock()
    if failure == 'missing':
        Path(job['result_path']).unlink()
    elif failure == 'changed':
        Path(job['result_path']).write_text('changed')
    else:
        async def unknown(score_job):
            batch.write_json(Path(score_job['case_root']) / ('dispatch-' + tuple(score_job['roles'])[1] + '.json'), {})
            raise TimeoutError('original verifier start response unavailable')
        launch.side_effect = unknown
    assert asyncio.run(deferred.score_case(path, job['case'], launch)) == 1
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['status'] == {'missing': 'original_missing', 'changed': 'original_changed',
        'unknown_dispatch': 'unscorable'}[failure]
    assert receipt['no_automatic_resubmission'] is True
    assert launch.await_count == (1 if failure == 'unknown_dispatch' else 0)
    if failure == 'unknown_dispatch':
        assert receipt['dispatch_state'] == 'unknown_requires_reconciliation'
    else:
        assert receipt['dispatch_state'] == 'not_dispatched' and receipt['external_dispatch'] is False
    with pytest.raises(FileExistsError):
        asyncio.run(deferred.score_case(path, job['case'], launch))
    assert launch.await_count == (1 if failure == 'unknown_dispatch' else 0)


def test_score_sigterm_cancels_original_call_and_preserves_claim(batch, monkeypatch, tmp_path):
    import os
    import signal

    path, document, job, _, _ = _sealed_deferred_work(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)
    cleaned = []
    async def launch(score_job):
        batch.write_json(Path(score_job['case_root']) / ('dispatch-' + tuple(score_job['roles'])[1] + '.json'), {})
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(10)
        finally:
            cleaned.append(True)
            batch.write_json(Path(score_job['case_root']) / 'cleanup.json', dict(cleanup_confirmed=True))
    monkeypatch.setattr(batch, 'launch_case', launch)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(batch.main(['--config', str(path), '--score', '--case', job['case']]))
    assert cleaned == [True]
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['status'] == 'interrupted_requires_reconciliation'
    assert receipt['external_dispatch'] and receipt['dispatch_state'] == 'known_terminal_failure'
    assert (Path(job['case_root']) / 'score-claim.json').is_file()


@pytest.mark.parametrize('probe_clean', [True, False])
def test_score_kernel_probe_is_external_dispatch_even_before_environment_start(
        batch, monkeypatch, tmp_path, probe_clean):
    path, document, job, deferred, _ = _sealed_deferred_work(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)
    async def launch(score_job):
        batch.write_json(Path(score_job['case_root']) / 'kernel-probe.json', [dict(
            name='exact-private-probe', status='probe_returned_and_cleaned' if probe_clean else 'probe_cleanup_unconfirmed',
            dispatched=True, cleanup_confirmed=probe_clean, run_exception='TimeoutExpired')])
        raise RuntimeError('kernel probe failed')
    assert asyncio.run(deferred.score_case(path, job['case'], launch)) == 1
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['external_dispatch'] is True and receipt['environment_dispatches'] == []
    assert receipt['dispatch_state'] == ('known_terminal_failure' if probe_clean else 'unknown_requires_reconciliation')
    assert receipt['kernel_probe_dispatches'][0]['name'] == 'exact-private-probe'


@pytest.mark.parametrize('collection_status', ['ok', 'failed'])
def test_regrade_convention_type_observation_is_narrow_and_source_manifest_is_immutable(
        batch, monkeypatch, tmp_path, collection_status):
    import shutil

    _, _, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    # The observed manifest change here is an inert input to the adapter. A
    # real score first validates these bytes against its original seal.
    seal['manifest'][1]['status'] = collection_status
    manifest_path = Path(job['result_path']).parent / 'artifacts/manifest.json'
    original_bytes = manifest_path.read_bytes()
    artifact_manifest = ModuleType('harbor.models.trial.artifact_manifest')
    artifact_manifest.ArtifactManifestEntry = SimpleNamespace(model_validate=lambda raw: Record(**raw))
    monkeypatch.setitem(sys.modules, artifact_manifest.__name__, artifact_manifest)
    captured = []
    class RegradeTrial:
        verifier_timeout_sec = job['verifier_seconds']
        task = SimpleNamespace(config=SimpleNamespace(artifacts=job['artifacts']))
        config = SimpleNamespace(artifacts=[])
        paths = SimpleNamespace(artifacts_dir=tmp_path / 'score/artifacts')
        def _separate_verifier_session_id(self, key):
            return tuple(job['roles'])[1]
        def _artifact_coverage_problems(self, **facts):
            captured.extend(facts['entries'])
            return ['original collection failed'] if any(entry.status == 'failed' for entry in facts['entries']) else []
        def _raise_artifact_coverage_error(self, problems):
            if problems:
                raise ValueError(problems[0])
        def _materialize_empty_artifacts(self, **facts):
            pass
    regrade = ModuleType('harbor.trial.regrade')
    regrade.RegradeTrial = RegradeTrial
    monkeypatch.setitem(sys.modules, regrade.__name__, regrade)
    def copy_via_tar(source, destination):
        if source.is_dir():
            shutil.copytree(source, destination / source.name)
        else:
            shutil.copy2(source, destination / source.name)
        return []
    monkeypatch.setattr(sys.modules['harbor.trial.artifact_handler'], 'copy_via_tar', copy_via_tar, raising=False)
    score_root = tmp_path / 'score-observation'
    score_root.mkdir()
    trial = RegradeTrial()
    deferred.bind_regrade_source(trial, dict(job, source_seal=seal, case_root=str(score_root)))
    if collection_status == 'failed':
        with pytest.raises(ValueError, match='collection failed'):
            trial._validate_artifact_coverage()
        assert captured[1].type == 'file'
        assert batch.read_json(score_root / 'replay-manifest-observation.json') == []
    else:
        trial._validate_artifact_coverage()
        assert captured[1].type == 'directory'
        trial._seed_from_source()
        assert deferred.artifact_identity(trial.paths.artifacts_dir / 'logs/artifacts') == seal['artifacts'][1]['identity']
        assert batch.read_json(score_root / 'replay-manifest-observation.json')[0]['source_record_modified'] is False
    assert seal['manifest'][1]['type'] == 'file'
    assert manifest_path.read_bytes() == original_bytes


@pytest.mark.parametrize('mismatch', [None, 'source', 'service', 'destination', 'type', 'status', 'nonempty', 'later_failed'])
def test_score_upload_only_allows_exact_manifest_empty_directory(
        batch, tmp_path, mismatch):
    _, _, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    item = seal['artifacts'][0]
    original = Path(item['retained_path'])
    original.unlink()
    item['identity'] = dict(kind='missing', scorable=False)
    entry = seal['manifest'][0]
    entry.update(type='directory', status='empty')
    if mismatch in ('source', 'service', 'destination', 'type', 'status'):
        entry[mismatch] = dict(source='/other', service='other', destination='artifacts/other',
            type='file', status='failed')[mismatch]
    elif mismatch == 'later_failed':
        seal['manifest'].append(dict(entry, status='failed'))
    score_root = tmp_path / 'empty-score'
    score_root.mkdir()
    seeded = score_root / 'artifacts/app/regressor.py'
    seeded.mkdir(parents=True)
    if mismatch == 'nonempty':
        (seeded / 'unexpected.txt').write_text('tampered')
    # Keep this focused on the one absent declared delivery.
    artifact = job['artifacts'][0]
    upload = AsyncMock()
    trial = SimpleNamespace(id='score-id', _artifact_handler=SimpleNamespace(upload_artifacts=upload),
        _separate_verifier_session_id=lambda key: 'score-verifier')
    batch.bind_artifact_receipt(trial, dict(job, score=True, artifacts=[artifact],
        source_seal=seal, case_root=str(score_root)))
    async def run():
        await trial._artifact_handler.upload_artifacts(SimpleNamespace(session_id='score-verifier'),
            score_root / 'artifacts', source_artifacts_dir='/logs/artifacts', target_artifacts_dir='/logs/artifacts')
    if mismatch:
        with pytest.raises(deferred.OriginalChangedError, match='differs before original upload'):
            asyncio.run(run())
        upload.assert_not_awaited()
    else:
        asyncio.run(run())
        upload.assert_awaited_once()
        receipt = batch.read_json(score_root / 'artifact-upload.json')['entries'][0]
        assert receipt['materialization'] == 'verified_manifest_empty_directory'
        assert receipt['original_identity'] == item['identity']
    assert not original.exists()


def test_installed_harbor_empty_directory_materialization_keeps_original_missing(monkeypatch, tmp_path):
    """Exercise Harbor 0.25's real regrade materializer and upload boundary."""
    import logging

    handler_module = pytest.importorskip('harbor.trial.artifact_handler')
    if not hasattr(handler_module, 'ArtifactHandler'):
        pytest.skip('requires installed Harbor rather than inert mechanical SDK bindings')
    regrade_module = pytest.importorskip('harbor.trial.regrade')
    manifest_module = importlib.import_module('harbor.models.trial.artifact_manifest')
    config_module = importlib.import_module('harbor.models.trial.config')
    monkeypatch.syspath_prepend(str(PLUGIN))
    real_batch = importlib.import_module('harbor_execution.batch')
    deferred = importlib.import_module('harbor_execution.deferred_verification')
    artifact = config_module.ArtifactConfig(source='/app/empty-delivery')
    source = tmp_path / 'source'
    original = handler_module.artifact_host_path(source / 'artifacts', artifact)
    seeded_artifacts = tmp_path / 'score/artifacts'
    entry = manifest_module.ArtifactManifestEntry(source=artifact.source,
        destination='artifacts/app/empty-delivery', type='directory', status='empty')
    seal = dict(original_result=str(source / 'result.json'), manifest=[entry.model_dump(mode='json')],
        artifacts=[dict(declaration=artifact.model_dump(mode='json'), retained_path=str(original),
            identity=deferred.artifact_identity(original))])
    regrade_module.RegradeTrial._materialize_empty_artifacts(
        SimpleNamespace(agent_env_paths=SimpleNamespace(artifacts_dir=Path('/logs/artifacts'))),
        target_artifacts_dir=seeded_artifacts, entries=[entry], declared_artifacts=[artifact])
    seeded = handler_module.artifact_host_path(seeded_artifacts, artifact)
    assert seeded.is_dir() and not original.exists()
    handler = handler_module.ArtifactHandler(artifacts=[artifact], logger=logging.getLogger(__name__))
    target = SimpleNamespace(session_id='empty-verifier', empty_dirs=AsyncMock(), upload_dir=AsyncMock(),
        upload_file=AsyncMock(), ensure_dirs=AsyncMock())
    trial = SimpleNamespace(id='empty-score', _artifact_handler=handler,
        _separate_verifier_session_id=lambda key: target.session_id)
    real_batch.bind_artifact_receipt(trial, dict(case_root=str(tmp_path / 'score'), score=True,
        artifacts=[artifact], source_seal=seal))
    asyncio.run(handler.upload_artifacts(target, seeded_artifacts,
        source_artifacts_dir='/logs/artifacts', target_artifacts_dir='/logs/artifacts'))
    target.upload_dir.assert_awaited_once()
    assert target.upload_dir.await_args.kwargs['target_dir'] == artifact.source
    assert not original.exists()
    (seeded / 'tamper').write_text('unexpected')
    with pytest.raises(deferred.OriginalChangedError, match='differs before original upload'):
        asyncio.run(handler.upload_artifacts(target, seeded_artifacts,
            source_artifacts_dir='/logs/artifacts', target_artifacts_dir='/logs/artifacts'))
    assert target.upload_dir.await_count == 1


def test_installed_harbor_directory_tar_upload_and_tamper_detection(monkeypatch, tmp_path):
    """Optional SDK transport contract; no Docker, model or provider is used."""
    import logging
    import shutil

    handler_module = pytest.importorskip('harbor.trial.artifact_handler')
    if not hasattr(handler_module, 'ArtifactHandler'):
        pytest.skip('requires installed Harbor rather than inert mechanical SDK bindings')
    monkeypatch.syspath_prepend(str(PLUGIN))
    real_batch = importlib.import_module('harbor_execution.batch')
    deferred = importlib.import_module('harbor_execution.deferred_verification')
    config_module = importlib.import_module('harbor.models.trial.config')
    artifact = config_module.ArtifactConfig(source='/app/delivery')
    artifacts = tmp_path / 'source/artifacts'
    directory = handler_module.artifact_host_path(artifacts, artifact)
    (directory / 'nested').mkdir(parents=True)
    (directory / 'nested/value.bin').write_bytes(b'exact nested transport\x00')
    (directory / 'empty').mkdir()
    expected = deferred.artifact_identity(directory)
    receiver = tmp_path / 'receiver'
    destinations = []
    async def upload_dir(*, source_dir, target_dir):
        destinations.append(target_dir)
        shutil.copytree(source_dir, receiver)
    target = SimpleNamespace(session_id='exact-verifier', empty_dirs=AsyncMock(),
        upload_dir=upload_dir, upload_file=AsyncMock(), ensure_dirs=AsyncMock())
    handler = handler_module.ArtifactHandler(artifacts=[artifact], logger=logging.getLogger(__name__))
    trial = SimpleNamespace(id='original-score', _artifact_handler=handler,
        _separate_verifier_session_id=lambda key: target.session_id)
    job = dict(case_root=str(tmp_path), artifacts=[artifact], score=True,
        source_seal=dict(artifacts=[dict(declaration=artifact.model_dump(mode='json'), identity=expected)]))
    original_upload = real_batch.bind_artifact_receipt(trial, job)
    try:
        asyncio.run(handler.upload_artifacts(target, artifacts,
            source_artifacts_dir='/logs/artifacts', target_artifacts_dir='/logs/artifacts'))
        assert destinations == ['/app/delivery']
        assert deferred.artifact_identity(receiver) == expected
        assert (receiver / 'nested/value.bin').read_bytes() == b'exact nested transport\x00'
        assert (receiver / 'empty').is_dir()
        receipt = real_batch.read_json(tmp_path / 'artifact-upload.json')
        assert receipt['status'] == 'original_upload_returned'
        assert receipt['entries'][0]['identity'] == expected
        (directory / 'nested/value.bin').write_bytes(b'tampered')
        with pytest.raises(deferred.OriginalChangedError, match='differs before original upload'):
            asyncio.run(handler.upload_artifacts(target, artifacts,
                source_artifacts_dir='/logs/artifacts', target_artifacts_dir='/logs/artifacts'))
        assert destinations == ['/app/delivery']
        assert (receiver / 'nested/value.bin').read_bytes() == b'exact nested transport\x00'
    finally:
        handler.upload_artifacts = original_upload


def test_preflight_blocks_mixed_codex_and_pi_role_when_pi_native_home_or_launcher_unavailable(batch, monkeypatch, tmp_path):
    path, template = _document(tmp_path)
    wrapper = str(tmp_path / 'pi-wrapper')
    template.write_text(
        template.read_text()
        + '\n[agent.roles.A]\nlauncher = ' + json.dumps([wrapper]) + '\nbackend = "pi"\nmodel = "openai-codex/gpt-6.1-sol"\nreasoning_effort = "high"\n'
        + '[agent.roles.A.permissions]\nnetwork = true\n',
        encoding='utf-8',
    )
    document = json.loads(path.read_text())
    document['source_hashes'][str(template)] = hashlib.sha256(template.read_bytes()).hexdigest()
    path.write_text(json.dumps(document))

    monkeypatch.setattr('shutil.which', lambda name, *a, **kw: f'/fixture/{name}' if name in {'codex', 'pi', 'docker'} else None)
    loaded_doc, jobs = batch.load_plan(path)
    assert jobs[0]['framework_contract']['backend'] == 'codex'
    assert jobs[0]['framework_contract']['role_backends']['A'] == 'pi'

    _cached_host(batch, monkeypatch, loaded_doc)
    monkeypatch.setattr(
        batch,
        'native_home_blockers',
        lambda backend='codex', **kwargs: (['original native Pi agent directory must be writable'] if backend == 'pi' else []),
    )
    blocked = asyncio.run(batch.preflight(loaded_doc, jobs, check_native_home=True))
    assert blocked['ready'] is False
    assert blocked['launch_ready'] is False
    assert any('Pi agent directory' in item for item in blocked['blockers'])

    admission = Mock(return_value=[])
    monkeypatch.setattr(batch, 'native_home_blockers', admission)
    monkeypatch.setattr(batch.shutil, 'which', lambda name: '/fixture/' + name if name in {'/fixture/codex', 'pi', 'docker'} else None)
    with pytest.raises(RuntimeError, match='pi-wrapper'):
        asyncio.run(batch.preflight(loaded_doc, jobs, check_native_home=True))

    monkeypatch.setattr(batch.shutil, 'which', lambda name: name if name in {'/fixture/codex', wrapper, 'docker'} else None)
    ready = asyncio.run(batch.preflight(loaded_doc, jobs, check_native_home=True))
    assert ready['ready'] is True
    assert ready['launch_ready'] is True
    admission.assert_any_call('pi')
    admission.assert_any_call('codex', research=True)
