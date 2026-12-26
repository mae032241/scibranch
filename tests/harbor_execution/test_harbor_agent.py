"""Host shim tests. SDK stubs are mechanical evidence, not Harbor qualification."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
import types
from unittest.mock import AsyncMock

import pytest


PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "harbor_execution"
ENTRY = PLUGIN / "harbor_execution" / "harbor_agent.py"
TEMPLATE = PLUGIN / "harbor_execution" / "examples" / "symbolic-regression.research.toml"


@pytest.fixture
def entry(monkeypatch):
    # The ordinary provider test environment deliberately needs no Harbor SDK.
    for name in ("harbor", "harbor.agents", "harbor.agents.base", "harbor.environments",
                 "harbor.environments.docker", "harbor.environments.docker.docker"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    class BaseAgent:
        def __init__(self, logs_dir, model_name=None, **kwargs):
            self.logs_dir, self.model_name = logs_dir, model_name
            self.extra_env = dict(kwargs.get("extra_env") or {})
    sys.modules["harbor.agents.base"].BaseAgent = BaseAgent
    sys.modules["harbor.environments.docker.docker"].DockerEnvironment = type("DockerEnvironment", (), {})
    spec = importlib.util.spec_from_file_location("harbor_execution._harbor_agent_mechanical_test", ENTRY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _confirmed(tmp_path, *, operation="1" * 64, content=b"def predict(x): return x\n"):
    target = tmp_path / operation
    target.mkdir()
    artifact = target / "artifact"
    artifact.write_bytes(content)
    reference = {"path": "/exact/retained/regressor.py", "size_bytes": len(content)}
    confirmed = dict(operation_id=operation, candidate_id="candidate-exact", artifact_ref=reference,
        status="confirmed", cleanup_confirmed=True)
    manifest = {key: confirmed[key] for key in ("operation_id", "candidate_id", "artifact_ref")}
    manifest["objects"] = {"artifact": reference}
    (target / "manifest.json").write_text(json.dumps(manifest))
    return {"closeout": {"status": "delivery_confirmed", "last_confirmed": confirmed}}, artifact


def test_usage_uses_existing_cumulative_input_including_cache(entry):
    context = types.SimpleNamespace()
    entry.publish_usage({"usage": {"input_tokens": 200, "cached_input_tokens": 150,
        "output_tokens": 25, "observed_tokens": 225}}, context)
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (200, 150, 25)


def test_final_selection_requires_exact_confirmation_and_manifest(entry, tmp_path):
    status, artifact = _confirmed(tmp_path)
    _confirmed(tmp_path, operation="2" * 64, content=b"newer-but-unselected")
    assert entry.confirmed_artifact(status, tmp_path) == artifact
    status["closeout"]["last_confirmed"]["candidate_id"] = "different"
    with pytest.raises(ValueError, match="differs"):
        entry.confirmed_artifact(status, tmp_path)


def test_unconfirmed_cleanup_never_exports(entry, tmp_path):
    status, _ = _confirmed(tmp_path)
    status["closeout"]["last_confirmed"]["cleanup_confirmed"] = False
    with pytest.raises(ValueError):
        entry.confirmed_artifact(status, tmp_path)


def test_task_navigation_retains_harbor_facts_without_duplicate_cli_tutorial(entry):
    for profile in entry._TASK_PROFILES:
        navigation = entry.task_navigation(profile)
        for fact in ("original scientific container", "host public files",
                     "final task artifact paths untouched during experiments", "Confirmed delivery"):
            assert fact in navigation, profile
        assert "--script code/<entry>" not in navigation, profile
        assert "Use the existing experiment interface" not in navigation, profile
        assert "scratch work/" not in navigation, profile
        assert "entry's code directory" not in navigation, profile
        assert "optional artifacts/result.json" not in navigation, profile
        assert "Execute Python entries" not in navigation, profile


def test_shared_navigation_preserves_unique_runtime_and_public_alias_facts(entry):
    mediation = entry.task_navigation('highdim-mediation-debiasing')
    assert "utils::tar(..., tar='internal')" in mediation
    assert "Rscript command interface" in mediation
    assert "detached same-user processes" in mediation
    eeg = entry.task_navigation('eeg-erp-recovery')
    assert "host metadata.json" in eeg
    assert "/app/data/metadata.json" in eeg
    ode = entry.task_navigation('ode-law-discovery')
    assert "/usr/bin/python3" in ode
    assert "Host metadata.json, grammar.json" in ode


def test_existing_execution_capability_keeps_worker_operating_facts(entry):
    from harbor_execution.experiments import HarborExecution
    executor = HarborExecution.__new__(HarborExecution)
    executor.config = {}
    capability = next(item for item in executor.capabilities() if item.key == 'task_container')
    summary = capability.public_summary
    assert summary['cwd'] == 'per_call_scratch_outside_app'
    assert summary['code'] == 'complete_host_frozen_code_directory'
    assert summary['optional_result']['path'] == 'artifacts/result.json'
    assert summary['optional_result']['schema']


@pytest.mark.parametrize('guidance,refused', [(None, False), ('Wait for the original call.\nKeep its identity.', False),
    ('--wait-seconds 0\nKeep the original call identity.', False), ('Explicit W advice', True)])
def test_worker_guidance_uses_existing_cli_after_prepare_before_run(
        entry, monkeypatch, tmp_path, guidance, refused):
    import scidiscovery.research_loop.generic_delivery as generic_delivery
    monkeypatch.setattr(generic_delivery, 'descriptor', lambda path: {'target': {'directory': str(path)}})
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs', config_template=TEMPLATE,
        scid_argv=['original-cli'], worker_guidance=guidance)
    agent.binding = dict(container_id='a'*64, docker_argv=['docker'], environment={}, user='0',
                         tools=['python3','gcc'])
    calls, rendered = [], {}
    class RunReached(Exception):
        pass
    async def command(argv, **kwargs):
        calls.append(argv)
        assert kwargs['env'] == agent._host_env
        assert 0 < kwargs['timeout'] <= 60
        if argv[1] == 'config-check':
            rendered.update(tomllib.loads(Path(argv[-1]).read_text()))
        elif argv[1] == 'prepare':
            (agent.private_root/'instance').mkdir()
        elif argv[1] == 'guidance-submit':
            assert (agent.private_root/'instance').is_dir()
            assert kwargs['output'] == agent.private_root/'worker-guidance.log'
            if refused:
                raise RuntimeError('existing guidance admission refused')
        else:
            raise AssertionError(argv)
        return ''
    async def spawn(*argv, **kwargs):
        calls.append(['run'])
        assert argv[-4:] == ('original-cli', 'run', '--root', str(agent.private_root/'instance'))
        raise RunReached
    async def download(source, destination):
        Path(destination).write_bytes(b'public original')
    monkeypatch.setattr(entry, '_command', command)
    monkeypatch.setattr(entry.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(agent, '_cleanup', AsyncMock())
    expected = RuntimeError if refused else RunReached
    with pytest.raises(expected):
        asyncio.run(agent.run('original objective', types.SimpleNamespace(download_file=download),
            types.SimpleNamespace()))
    verbs = [argv[1] if len(argv) > 1 else argv[0] for argv in calls]
    assert verbs == ['config-check', 'prepare'] + (['guidance-submit'] if guidance else []) + (
        [] if refused else ['run'])
    if guidance:
        assert calls[2] == ['original-cli', 'guidance-submit', '--root', str(agent.private_root/'instance'),
            '--target', 'W', '--scope', 'research', '--text=' + guidance]
    assert rendered['research']['user_updates'] == [str(agent.private_root/'navigation.md')]
    navigation = (agent.private_root/'navigation.md').read_text()
    assert 'Found python3, gcc.' in navigation and 'Missing python, cc, c++, g++' in navigation
    assert 'inspect.py' in navigation
    assert (agent.private_root/'objective.md').read_text() == 'original objective'


@pytest.mark.parametrize('guidance', ['bad\x00text'])
def test_agent_refuses_invalid_worker_guidance_before_private_root(entry, tmp_path, guidance):
    logs = tmp_path/'logs'
    with pytest.raises(ValueError, match='worker_guidance'):
        entry.SciDiscoveryHarborAgent(logs_dir=logs, config_template=TEMPLATE, worker_guidance=guidance)
    assert not logs.exists()


def test_template_keeps_frozen_first_trial_profile_and_budget(entry, tmp_path):
    bindings = dict(INSTANCE_ROOT=str(tmp_path / "instance"), OBJECTIVE=str(tmp_path / "objective"),
        PUBLIC_ROOT=str(tmp_path / "public"), NAVIGATION=str(tmp_path / "navigation"),
        DELIVERY_ADAPTER={"target": {"directory": str(tmp_path / "delivery")}},
        CONTAINER_ID="a" * 64, CONTAINER_ROOT="/tmp/scid-exact", DOCKER_ARGV=["docker"],
        CONTAINER_ENV={}, CONTAINER_USER="0", DEADLINE_EPOCH=123456.)
    _, parsed = entry.render_configuration(TEMPLATE.read_text(), bindings,
        max_seconds=1800, model_name="gpt-6.1-sol")
    assert parsed["budget"] == {"max_tokens": 1000000, "max_seconds": 1800, "max_steps": 80}
    assert parsed["agent"] == dict(backend="codex", launcher=["codex"], model="gpt-6.1-sol",
        reasoning_effort="high", service_tier="default")
    assert parsed["executor"]["config"]["executor"] == "docker_execution:experiment"
    assert parsed["executor"].get("mode") != "external"
    assert "breadth" not in parsed["budget"]
    local_template = TEMPLATE.read_text().replace("[executor.config]",
        '[executor]\nmode = "local"\n\n[executor.config]', 1)
    entry.render_configuration(local_template, bindings, max_seconds=1800, model_name="gpt-6.1-sol")
    with pytest.raises(ValueError, match="registered docker_execution:experiment"):
        entry.render_configuration(local_template.replace('mode = "local"', 'mode = "external"'),
            bindings, max_seconds=1800, model_name="gpt-6.1-sol")
    with pytest.raises(ValueError, match="same max_seconds"):
        entry.render_configuration(TEMPLATE.read_text(), bindings, max_seconds=5, model_name=None)


@pytest.mark.parametrize('provider', ['docker_execution:experiment', 'harbor_execution:experiment'])
def test_render_preserves_explicit_provider_identity(entry, provider):
    template = _split_template().replace('harbor_execution:experiment', provider)
    _, parsed = entry.render_configuration(template, {}, max_seconds=5400, model_name=None)
    assert parsed['executor']['config']['executor'] == provider


@pytest.mark.parametrize('provider', ['docker_execution:experiment', 'harbor_execution:experiment'])
def test_render_freezes_profile_projection_for_both_providers(entry, provider):
    template = _split_template().replace('harbor_execution:experiment', provider)
    projection = entry.task_shape('finite-free-stam')['workspace_projection']
    _, original = entry.render_configuration(template, {}, max_seconds=5400, model_name=None)
    assert 'workspace_projection' not in original['executor']['config']['configuration']
    text, _ = entry.render_configuration(template, {}, max_seconds=5400, model_name=None,
        workspace_projection=projection)
    assert tomllib.loads(text)['executor']['config']['configuration']['workspace_projection'] == projection
    projection['copy'].append('different.lean')
    with pytest.raises(ValueError):
        entry.render_configuration(text, {}, max_seconds=5400, model_name=None,
            workspace_projection=projection)


def test_render_rejects_other_registered_execution_providers(entry):
    template = _split_template().replace('harbor_execution:experiment', 'other:experiment')
    with pytest.raises(ValueError, match='registered docker_execution:experiment'):
        entry.render_configuration(template, {}, max_seconds=5400, model_name=None)


@pytest.mark.parametrize('provider,root', [
    ('docker_execution:experiment', '/app'),
    ('harbor_execution:experiment', '/app/scid-scratch'),
])
def test_harbor_render_protects_original_app_paths_for_both_providers(entry, provider, root):
    template = _split_template().replace('harbor_execution:experiment', provider)
    template += '\n[executor.config.configuration]\ncontainer_root = ' + json.dumps(root) + '\n'
    with pytest.raises(ValueError, match='scratch directory outside /app'):
        entry.render_configuration(template, {}, max_seconds=5400, model_name=None)


@pytest.mark.parametrize('root', ['/tmp/scid-original', '/application/scratch'])
def test_harbor_render_preserves_scratch_roots_outside_app(entry, root):
    template = _split_template()
    template += '\n[executor.config.configuration]\ncontainer_root = ' + json.dumps(root) + '\n'
    _, parsed = entry.render_configuration(template, {}, max_seconds=5400, model_name=None)
    assert parsed['executor']['config']['configuration']['container_root'] == root


def _split_template():
    return '''version = 1
stamp = 2026-11-22T10:20:30Z
items = [{ label = "a", values = [1, 2] }]
[budget]
max_seconds = 5400
max_tokens = 1000000
[agent]
model = "gpt-6.1-sol"
reasoning_effort = "high"
service_tier = "default"
[permissions]
workspace = "workspace-write"
network = false
web = "disabled"
subagents = false
[executor.config]
executor = "harbor_execution:experiment"
[delivery]
cleanup_seconds = 15
submit_seconds = 30
confirm_seconds = 30
[delivery.closeout_a]
max_seconds = 1800
max_observed_tokens = 300000
'''


@pytest.mark.parametrize('allowed', [None, False, True])
def test_render_preserves_operator_early_receipt_permission_without_inferring_it(entry, allowed):
    template = _split_template()
    if allowed is not None:
        template = template.replace('[executor.config]',
            '[executor]\nallow_early_receipt = ' + str(allowed).lower() + '\n[executor.config]', 1)
    cutoff = dict(boot_id='original-host-boot', at_boottime=5800.)
    text, parsed = entry.render_configuration(template, {}, max_seconds=5400,
        model_name=None, closeout_seconds=600, wall_deadline=cutoff)
    assert parsed['executor'].get('allow_early_receipt') is allowed
    assert ('allow_early_receipt' in parsed['executor']) is (allowed is not None)
    # Remote Docker's existing capability stays independent of permission to
    # expose an early receipt through the host's task-bound bridge.
    assert parsed['executor']['config']['configuration']['same_turn_wait'] is False
    assert tomllib.loads(text) == parsed


def test_render_split_preserves_profile_and_roundtrips_original_toml(entry):
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    template = _split_template()
    deadline = dict(boot_id='same-boot', at_boottime=5800.)
    original = tomllib.loads(template)
    text, parsed = entry.render_configuration(template, {}, max_seconds=5400,
        model_name='gpt-6.1-sol', closeout_seconds=600, wall_deadline=deadline)
    assert tomllib.loads(text) == parsed
    assert parsed['budget']['max_seconds'] == 4800
    assert parsed['budget']['wall_deadline'] == deadline
    assert parsed['delivery']['closeout_a'] == dict(max_seconds=390., max_observed_tokens=300000)
    for key in ('agent', 'permissions', 'stamp', 'items'):
        assert parsed[key] == original[key]
    assert entry.closeout_reservation(5400) == 600
    assert entry.closeout_reservation(900) == 300
    # Narrowing cannot make an unrelated original-budget mismatch acceptable.
    with pytest.raises(ValueError, match='same max_seconds'):
        entry.render_configuration(template, {}, max_seconds=6000,
            model_name=None, closeout_seconds=600, wall_deadline=deadline)


@pytest.mark.parametrize('native_supported', [False, True])
def test_render_binds_exact_supported_research_clock_and_preserves_total_deadline(entry, native_supported):
    template = _split_template() + '\n[executor.config.configuration]\ndeadline_epoch = 9000\n'
    cutoff = dict(boot_id='same-original-boot', at_boottime=5800.)
    total = dict(boot_id=cutoff['boot_id'], at_boottime=6400.)
    _, parsed = entry.render_configuration(template, {}, max_seconds=5400, model_name=None,
        closeout_seconds=600, wall_deadline=cutoff,
        native_research_deadline=cutoff if native_supported else None,
        native_collection_deadline=total if native_supported else None)
    provider = parsed['executor']['config']['configuration']
    assert provider['deadline_epoch'] == 9000
    assert provider['same_turn_wait'] is native_supported
    assert parsed['budget']['wall_deadline'] == cutoff
    if native_supported:
        assert provider['research_deadline'] == cutoff
        assert provider['collection_deadline'] == total
    else:
        assert 'research_deadline' not in provider
        assert 'collection_deadline' not in provider
    # An explicit async selection still carries the exact supported native
    # cutoff; wait mode cannot change the original execution permission.
    _, explicit = entry.render_configuration(template + 'same_turn_wait = false\n', {},
        max_seconds=5400, model_name=None, closeout_seconds=600, wall_deadline=cutoff,
        native_research_deadline=cutoff, native_collection_deadline=total)
    assert explicit['executor']['config']['configuration']['same_turn_wait'] is False
    assert explicit['executor']['config']['configuration']['research_deadline'] == cutoff
    assert explicit['executor']['config']['configuration']['collection_deadline'] == total


def test_split_vm_keeps_host_research_and_collection_clocks_distinct(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path)
    agent.max_seconds = 5400
    agent.closeout_seconds = 600
    agent.config_template_text = TEMPLATE.read_text().replace('max_seconds = 1800', 'max_seconds = 5400')
    monkeypatch.setattr(entry, 'boot_id', lambda: 'host')
    monkeypatch.setattr(entry, 'boottime', lambda: 1000.)

    async def command(argv, **kwargs):
        if argv[:2] == ['docker', 'exec']:
            return 'vm\n'
        assert 'config-check' in argv
        raise RuntimeError('stop before preparation')

    monkeypatch.setattr(entry, '_command', command)
    with pytest.raises(RuntimeError, match='stop before preparation'):
        asyncio.run(agent.run('objective', environment, types.SimpleNamespace()))
    parsed = tomllib.loads((agent.private_root / 'research.toml').read_text())
    provider = parsed['executor']['config']['configuration']
    assert provider['container_boot_id'] == 'vm' and provider['same_turn_wait'] is False
    assert provider['research_deadline'] == dict(boot_id='host', at_boottime=5800.)
    assert provider['collection_deadline'] == dict(boot_id='host',
        at_boottime=6400. - entry.CLEANUP_SECONDS - entry.EXPORT_SECONDS - entry.WORKER_STOP_SECONDS)
    assert events == ['container-stopped']


def test_render_rejects_reservation_that_cannot_fit_delivery_and_export(entry):
    deadline = dict(boot_id='same-boot', at_boottime=5800.)
    with pytest.raises(ValueError, match='cannot fit'):
        entry.render_configuration(_split_template(), {}, max_seconds=5400,
            model_name=None, closeout_seconds=150, wall_deadline=deadline)
    _, parsed = entry.render_configuration(_split_template(), {}, max_seconds=5400,
        model_name=None, closeout_seconds=600, wall_deadline=deadline, available_seconds=300)
    assert parsed['delivery']['closeout_a']['max_seconds'] == 90


def test_remote_finite_research_rejects_explicit_unenforceable_same_turn(entry):
    template = _split_template() + '\n[executor.config.configuration]\nsame_turn_wait = true\n'
    cutoff = dict(boot_id='original-host-boot', at_boottime=5800.)
    with pytest.raises(ValueError, match='same-boot research cutoff'):
        entry.render_configuration(template, {}, max_seconds=5400, model_name=None,
            closeout_seconds=600, wall_deadline=cutoff)
    _, parsed = entry.render_configuration(template.replace('same_turn_wait = true', 'same_turn_wait = false'),
        {}, max_seconds=5400, model_name=None, closeout_seconds=600, wall_deadline=cutoff)
    assert parsed['executor']['config']['configuration']['same_turn_wait'] is False
    _, legacy = entry.render_configuration(template, {}, max_seconds=5400, model_name=None)
    assert legacy['executor']['config']['configuration']['same_turn_wait'] is True


@pytest.mark.parametrize('boot_now, expected', [(9., 0), (11., 124)])
def test_host_supervisor_uses_boot_deadline_without_epoch_authority(entry, monkeypatch, tmp_path, boot_now, expected):
    import importlib

    runner = importlib.import_module('harbor_execution.host_runner')
    monkeypatch.setattr(runner, 'session_exited', lambda child: child.poll() is not None)
    monkeypatch.setattr(runner, 'poll_session', lambda child, number: child.poll())
    monkeypatch.setattr(runner.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(runner, 'host_children', lambda: types.SimpleNamespace(
        observe=lambda: None, stop=lambda child, number: True))
    monkeypatch.setattr(runner.time, 'time', lambda: 1.e12)
    monkeypatch.setattr(runner.time, 'clock_gettime', lambda clock: boot_now)
    calls = []
    def popen(argv, **kwargs):
        calls.append(argv)
        return types.SimpleNamespace(poll=lambda: 0)
    monkeypatch.setattr(runner.subprocess, 'Popen', popen)
    receipt = tmp_path / 'terminal.json'
    result = runner.supervise(['original-cli'], None, receipt,
        deadline_boottime=10., boot_id=entry.boot_id())
    assert result == expected
    assert calls == ([['original-cli']] if expected == 0 else [])
    assert json.loads(receipt.read_text())['cleanup_confirmed'] is True


def test_host_supervisor_keeps_term_and_kill_grace_across_suspend(entry, monkeypatch, tmp_path):
    import importlib

    runner = importlib.import_module('harbor_execution.host_runner')
    monkeypatch.setattr(runner, 'session_exited', lambda child: child.poll() is not None)
    monkeypatch.setattr(runner, 'poll_session', lambda child, number: child.poll())
    clocks = dict(boot=10., monotonic=0.)
    signals = []
    monkeypatch.setattr(runner, '_STOP', False)
    monkeypatch.setattr(runner.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *args, **kwargs: types.SimpleNamespace(poll=lambda: 0))
    monkeypatch.setattr(runner.time, 'clock_gettime', lambda clock: clocks['boot'])
    monkeypatch.setattr(runner.time, 'monotonic', lambda: clocks['monotonic'])
    monkeypatch.setattr(runner.time, 'sleep', lambda seconds: clocks.update(monotonic=clocks['monotonic']+seconds))
    def stop(child, number):
        if runner.signal.SIGKILL in signals:
            return True
        if not signals:
            clocks['boot'] += 60.
        signals.append(number)
        return False

    monkeypatch.setattr(runner, 'host_children', lambda: types.SimpleNamespace(
        observe=lambda: None, stop=stop))
    receipt = tmp_path / 'terminal.json'
    result = runner.supervise(['original-cli'], None, receipt,
        deadline_boottime=100., boot_id=entry.boot_id())
    assert result == 0
    assert signals[0] == runner.signal.SIGTERM and signals[-1] == runner.signal.SIGKILL
    assert json.loads(receipt.read_text())['cleanup_confirmed'] is True


@pytest.mark.parametrize('line', ['scid-tools: /private/path/g++', 'scid-tools: gcc gcc',
                                 'scid-tools: gcc\nuntrusted', 'scid-tools: unknown'])
def test_command_inventory_never_publishes_unrecognized_output(entry, line):
    with pytest.raises(ValueError, match='unsupported|invalid original'):
        entry._tool_inventory(line+'\nscid-original-environment-ok\n')


@pytest.mark.parametrize("native_user", ["", "root:1000"])
def test_binding_uses_only_exact_main_query_and_canonical_id(entry, monkeypatch, tmp_path, native_user):
    calls = []
    full = "a" * 64
    class Environment:
        session_id, context_id = "Exact_Trial", "context-id"
        @classmethod
        def runtime(cls):
            return types.SimpleNamespace(engine=("docker",))
        async def _run_docker_compose_command(self, command, **kwargs):
            calls.append(command)
            return types.SimpleNamespace(stdout=full[:12])
        def _merge_env(self, _value):
            return {"MODEL_API_KEY": "test-secret"}
        def _resolve_user(self, _value):
            return None
        async def exec(self, command, **kwargs):
            raise AssertionError("public exec carries the agent inference overlay")
    environment = Environment()
    monkeypatch.setattr(entry, "DockerEnvironment", Environment)
    monkeypatch.setattr(entry, "version", lambda name: "0.25.0")
    async def command(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "inspect":
            return json.dumps([{"Id": full, "State": {"Running": True},
                "Config": {"User": native_user, "Labels": {"com.docker.compose.service": "main",
                "com.docker.compose.project": "exact_trial"}}, "HostConfig": {"Memory": 2048, "NanoCpus": 1500000000}}])
        if argv[1] == "exec":
            assert argv[:8] == ["docker", "exec", "--user", native_user or "0", full,
                "/usr/local/bin/python", "-I", "-c"]
            assert 'shutil.which' in argv[8]
            return "scid-tools: python python3 gcc g++\nscid-original-environment-ok\n"
        raise AssertionError("binding must not issue another Docker command")
    monkeypatch.setattr(entry, "_command", command)
    result = asyncio.run(entry.bind_main_container(environment, tmp_path))
    assert calls[0] == ["ps", "--all", "--quiet", "main"]
    assert result["container_id"] == full
    assert result["memory_bytes"] == 2048 and result["nano_cpus"] == 1500000000
    assert result["environment"] == {}
    assert result["tools"] == ["python", "python3", "gcc", "g++"]
    assert "test-secret" not in (tmp_path / "binding.json").read_text()
    minimal = ('[budget]\nmax_seconds=1800\n'
        '[executor.config]\nexecutor="harbor_execution:experiment"\n'
        '[executor.config.configuration]\nenvironment=__SCID_CONTAINER_ENV__\n')
    rendered, _ = entry.render_configuration(minimal,
        {"CONTAINER_ENV": result["environment"]}, max_seconds=1800, model_name=None)
    assert "test-secret" not in rendered
    assert result["user"] == (native_user or "0")
    assert len(calls) == 3


def test_binding_rejects_ambiguous_main_before_inspection(entry, monkeypatch, tmp_path):
    class Environment:
        @classmethod
        def runtime(cls):
            return types.SimpleNamespace(engine=("docker",))
        async def _run_docker_compose_command(self, *args, **kwargs):
            return types.SimpleNamespace(stdout="a" * 64 + "\n" + "b" * 64)
    monkeypatch.setattr(entry, "DockerEnvironment", Environment)
    monkeypatch.setattr(entry, "version", lambda name: "0.25.0")
    with pytest.raises(ValueError, match="one Docker identity"):
        asyncio.run(entry.bind_main_container(Environment(), tmp_path))


@pytest.mark.parametrize('profile, interpreter', [
    ('finite-free-stam', ['/bin/bash']),
    ('duan-thesis', ['/usr/local/bin/Rscript', '--vanilla']),
    ('highdim-mediation-debiasing', ['/usr/bin/Rscript', '--vanilla']),
])
def test_shell_binding_probes_the_selected_original_interpreter(entry, monkeypatch, tmp_path, profile, interpreter):
    full = 'a' * 64
    class Environment:
        session_id, context_id = 'Exact_Trial', 'context-id'
        @classmethod
        def runtime(cls):
            return types.SimpleNamespace(engine=('docker',))
        async def _run_docker_compose_command(self, command, **kwargs):
            assert command == ['ps', '--all', '--quiet', 'main']
            return types.SimpleNamespace(stdout=full[:12])
        def _resolve_user(self, _value):
            return None
    calls = []
    async def command(argv, **kwargs):
        calls.append(argv)
        if argv[1] == 'inspect':
            return json.dumps([dict(Id=full, State=dict(Running=True), Config=dict(User='',
                Labels={'com.docker.compose.service': 'main',
                    'com.docker.compose.project': 'exact_trial'}))])
        assert argv[:8] == ['docker', 'exec', '--user', '0', full, '/bin/bash', '-p', '-c']
        assert 'test "$(id -u)" = 0' in argv[8]
        assert 'command -v "$tool"' in argv[8]
        assert argv[8].endswith('"$@"')
        assert argv[9:10 + len(interpreter)] == ['scid-interpreter-probe', *interpreter]
        readiness = argv[10 + len(interpreter):]
        if interpreter[0] == '/bin/bash':
            assert readiness == ['-c', "printf '%s\\n' scid-original-environment-ok"]
            assert all('Rscript' not in argument for argument in argv)
        else:
            assert readiness == ['-e', 'cat("scid-original-environment-ok\\n")']
        assert 'type -P "$tool"' in argv[8]
        return 'scid-tools:\nscid-original-environment-ok\n'
    monkeypatch.setattr(entry, 'DockerEnvironment', Environment)
    monkeypatch.setattr(entry, 'version', lambda _name: '0.25.0')
    monkeypatch.setattr(entry, '_command', command)
    binding = asyncio.run(entry.bind_main_container(Environment(), tmp_path, profile))
    assert binding['tools'] == []
    assert entry.task_shape(profile)['argv'] == interpreter
    assert binding['container_id'] == full
    assert [argv[1] for argv in calls] == ['inspect', 'exec']


# This fake framework performs no scientific computation and calls no model.
FAKE_CLI = r'''
import json, os, pathlib, subprocess, sys, time
try:
 import tomllib
except ModuleNotFoundError:
 import tomli as tomllib
verb = sys.argv[1]
if verb in ('config-check', 'prepare'):
    config = tomllib.loads(pathlib.Path(sys.argv[3]).read_text())
    if verb == 'prepare':
        root = pathlib.Path(config['research']['root']); root.mkdir()
        (root/'fake-config.json').write_text(json.dumps(config))
    raise SystemExit(0)
root = pathlib.Path(sys.argv[3]); config=json.loads((root/'fake-config.json').read_text())
if verb == 'status':
    path=root/'status.json'
    print(path.read_text() if path.exists() else json.dumps({'usage': {'input_tokens': 20, 'cached_input_tokens': 10, 'output_tokens': 5}}))
    raise SystemExit(0)
if verb == 'run':
    (root/'host-env-check.json').write_text(json.dumps({'sentinel': os.environ.get('SCID_HOST_TEST'), 'home': os.environ.get('HOME'), 'codex_home': os.environ.get('CODEX_HOME')}))
    if config['ui'].get('open_browser'):
        child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'], start_new_session=True)
        (root/'native-child.pid').write_text(str(child.pid))
        time.sleep(30)
    else:
        time.sleep(.1)
        operation='1'*64
        target=pathlib.Path(config['delivery']['adapter']['target']['directory'])/operation
        target.mkdir(); payload=b'def predict(x): return x\n'; (target/'artifact').write_bytes(payload)
        ref={'path': '/exact/retained/regressor.py', 'size_bytes': len(payload)}
        confirmed={'operation_id': operation, 'candidate_id': 'exact', 'artifact_ref': ref, 'status': 'confirmed', 'cleanup_confirmed': True}
        manifest={key: confirmed[key] for key in ('operation_id', 'candidate_id', 'artifact_ref')}
        manifest['objects']={'artifact': ref}; (target/'manifest.json').write_text(json.dumps(manifest))
        (root/'status.json').write_text(json.dumps({'usage': {'input_tokens': 100, 'cached_input_tokens': 60, 'output_tokens': 25}, 'closeout': {'status': 'delivery_confirmed', 'last_confirmed': confirmed}}))
'''


def _fake_agent(entry, monkeypatch, tmp_path, *, deadline=False, cancel=False, extra_env=None):
    import scidiscovery.research_loop.generic_delivery as generic_delivery
    monkeypatch.setattr(generic_delivery, "descriptor", lambda path: {"target": {"directory": str(path)}})
    template = tmp_path / "template.toml"
    seconds = .8 if deadline else 30 if cancel else 5
    text = TEMPLATE.read_text().replace("max_seconds = 1800", "max_seconds = " + str(seconds))
    if deadline or cancel:
        text = text.replace("open_browser = false", "open_browser = true")
    template.write_text(text)
    cli = tmp_path / "fake_cli.py"
    cli.write_text(FAKE_CLI)
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path / "logs", config_template=template,
        scid_argv=[sys.executable, str(cli)], max_seconds=seconds,
        poll_seconds=.05, model_name="gpt-6.1-sol", extra_env=extra_env)
    agent.binding = dict(container_id="a" * 64, docker_argv=["docker"], environment={}, user="0")
    events = []
    async def stopped():
        events.append("container-stopped")
    monkeypatch.setattr(agent, "_stop_container", stopped)
    original_command = entry._command
    async def command(argv, **kwargs):
        if argv[:2] == ['docker', 'exec'] and argv[-1] == 'cat /proc/sys/kernel/random/boot_id':
            return entry.boot_id() + '\n'
        return await original_command(argv, **kwargs)
    monkeypatch.setattr(entry, '_command', command)
    class Environment:
        async def download_file(self, source, destination):
            assert source == "/app/regressor.py"
            Path(destination).write_bytes(b"public-starter")
        async def upload_file(self, source, destination):
            assert destination == "/app/regressor.py"
            events.append(Path(source).read_bytes())
    return agent, Environment(), events


def test_supervisor_error_and_cleanup_are_reported_together(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path)
    monkeypatch.setattr(entry, '_command', AsyncMock(return_value=''))
    receipt = agent.private_root / 'host-terminal.json'
    async def launch(*args, **kwargs):
        receipt.write_text(json.dumps(dict(reason='supervisor_error', child_started=True,
            cleanup_confirmed=False, error_type='PermissionError', errno=13, returncode=-9)))
        return types.SimpleNamespace(returncode=1, wait=AsyncMock(return_value=1))
    monkeypatch.setattr(entry.asyncio, 'create_subprocess_exec', launch)
    reads = []
    read_text = Path.read_text
    def observe(path, *args, **kwargs):
        if path == receipt:
            reads.append(path)
        return read_text(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', observe)
    with pytest.raises(RuntimeError, match='supervisor_error.*PermissionError.*exit code -9.*cleanup confirmed False') as error:
        asyncio.run(agent.run('original task', environment, types.SimpleNamespace()))
    assert 'cleanup_unknown' in str(error.value.__cause__)
    assert events == ['container-stopped'] and reads == [receipt]


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper contract")
def test_foreground_fake_framework_usage_and_exact_export(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path,
        extra_env={"SCID_HOST_TEST": "configured-value"})
    context = types.SimpleNamespace()
    instruction = "original task instruction\nexact bytes"
    asyncio.run(agent.run(instruction, environment, context))
    assert (agent.private_root / "objective.md").read_text() == instruction
    assert events == [b"def predict(x): return x\n"]
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (100, 60, 25)
    assert json.loads((agent.private_root / "instance" / "host-env-check.json").read_text()) == {
        "sentinel": "configured-value", "home": os.environ.get("HOME"),
        "codex_home": os.environ.get("CODEX_HOME")}
    assert json.loads((agent.private_root / "host-terminal.json").read_text())["cleanup_confirmed"] is True


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper contract")
def test_busy_progress_poll_keeps_snapshot_and_continues_original_run(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path)
    cli = Path(agent.scid_argv[-1])
    cli.write_text(FAKE_CLI.replace("if verb == 'status':", """if verb == 'status':
    counter=root/'status-count'
    count=int(counter.read_text())+1 if counter.exists() else 1
    counter.write_text(str(count))
    if count == 2:
        print(json.dumps({'status':'error','code':'status_busy','error':'publication in progress'}))
        raise SystemExit(1)
    if count >= 3:
        (root/'progress-observed').touch()
""").replace("time.sleep(.1)", """while not (root/'progress-observed').exists():
            time.sleep(.01)
        time.sleep(.1)"""))
    context = types.SimpleNamespace()
    original_status = agent._status
    busy_at = []
    next_poll_at = []

    async def status(*args, **kwargs):
        if busy_at and not next_poll_at:
            next_poll_at.append(time.monotonic())
        try:
            return await original_status(*args, **kwargs)
        except entry._StatusBusy:
            busy_at.append(time.monotonic())
            retained = json.loads((agent.private_root/'final-status.json').read_text())
            assert retained['usage']['input_tokens'] == context.n_input_tokens == 20
            raise

    monkeypatch.setattr(agent, '_status', status)
    asyncio.run(agent.run('original task instruction', environment, context))
    assert len(busy_at) == len(next_poll_at) == 1
    assert next_poll_at[0] - busy_at[0] >= agent.poll_seconds * .8
    assert events == [b'def predict(x): return x\n']
    assert context.n_input_tokens == 100
    assert json.loads((agent.private_root/'host-terminal.json').read_text())['returncode'] == 0
    assert not (agent.private_root/'status-command-error.json').exists()


@pytest.mark.parametrize('returncode,response', [
    (1, dict(status='error', code='ledger_integrity_error')),
    (2, dict(status='error', code='status_busy')),
    (1, dict(status='ok', code='status_busy')),
    (1, 'unstructured failure'),
])
def test_status_busy_requires_exact_cli_error_and_keeps_private_failure_diagnostic(
        entry, monkeypatch, tmp_path, returncode, response):
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs', config_template=TEMPLATE)
    original = json.dumps(response) if isinstance(response, dict) else response
    private_detail = 'exact private subprocess diagnostic'

    async def command(*args, **kwargs):
        raise entry._HostCommandError(returncode, original, private_detail)

    monkeypatch.setattr(entry, '_command', command)
    with pytest.raises(RuntimeError, match='host status command failed') as caught:
        asyncio.run(agent._status(tmp_path/'instance', types.SimpleNamespace()))
    assert not isinstance(caught.value, entry._StatusBusy)
    assert private_detail not in str(caught.value)
    diagnostic = agent.private_root/'status-command-error.json'
    assert str(diagnostic) in str(caught.value)
    assert json.loads(diagnostic.read_text()) == dict(returncode=returncode,
        stdout=original, stderr=private_detail)


def test_final_status_read_does_not_accept_busy_as_completion(entry, monkeypatch, tmp_path):
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs', config_template=TEMPLATE)
    retained = agent.private_root/'final-status.json'
    retained.write_text('{"usage":{"input_tokens":20}}')
    context = types.SimpleNamespace(n_input_tokens=20)

    async def command(*args, **kwargs):
        raise entry._HostCommandError(1, json.dumps(dict(status='error', code='status_busy')), '')

    monkeypatch.setattr(entry, '_command', command)
    with pytest.raises(entry._StatusBusy):
        asyncio.run(agent._status(tmp_path/'instance', context))
    assert retained.read_text() == '{"usage":{"input_tokens":20}}'
    assert context.n_input_tokens == 20


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux subreaper contract')
@pytest.mark.parametrize('outcome, expected_reads', [('fresh', 4), ('busy', 4), ('error', 1)])
def test_final_status_retries_only_busy_and_requires_fresh_delivery(
        entry, monkeypatch, tmp_path, outcome, expected_reads):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path)
    context = types.SimpleNamespace()
    progress = dict(usage=dict(input_tokens=20, cached_input_tokens=10, output_tokens=5))
    original_command = entry._command
    original_cleanup = agent._cleanup
    progress_reads, final_reads = [], []
    cleaning = False

    async def command(argv, **kwargs):
        if argv[:len(agent.scid_argv)+1] == [*agent.scid_argv, 'status'] and not cleaning:
            if agent._runner.returncode is None:
                progress_reads.append(kwargs['timeout'])
                return json.dumps(progress)
            final_reads.append(kwargs['timeout'])
            if outcome != 'fresh' or len(final_reads) < expected_reads:
                retained = json.loads((agent.private_root/'final-status.json').read_text())
                assert retained == progress
                assert context.n_input_tokens == 20
                code = 'ledger_integrity_error' if outcome == 'error' else 'status_busy'
                raise entry._HostCommandError(1, json.dumps(dict(status='error', code=code)), '')
        return await original_command(argv, **kwargs)

    async def cleanup(*args):
        nonlocal cleaning
        cleaning = True
        await original_cleanup(*args)

    monkeypatch.setattr(entry, '_command', command)
    monkeypatch.setattr(agent, '_cleanup', cleanup)
    if outcome == 'fresh':
        asyncio.run(agent.run('original task instruction', environment, context))
        assert events == [b'def predict(x): return x\n']
        assert context.n_input_tokens == 100
        retained = json.loads((agent.private_root/'final-status.json').read_text())
        assert retained['closeout']['status'] == 'delivery_confirmed'
    else:
        expected_error = entry._StatusBusy if outcome == 'busy' else RuntimeError
        with pytest.raises(expected_error) as caught:
            asyncio.run(agent.run('original task instruction', environment, context))
        assert isinstance(caught.value, entry._StatusBusy) is (outcome == 'busy')
        assert events == ['container-stopped']
    assert progress_reads
    assert len(final_reads) == expected_reads
    assert all(0 < seconds <= 15 for seconds in final_reads)
    assert final_reads == sorted(final_reads, reverse=True)
    assert (agent.private_root/'status-command-error.json').exists() is (outcome == 'error')


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux boot clock contract')
def test_split_wall_starts_before_download_and_ignores_epoch_jump(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path)
    agent.max_seconds = 5400
    agent.closeout_seconds = 600
    agent.config_template_text = TEMPLATE.read_text().replace('max_seconds = 1800', 'max_seconds = 5400')
    initial = entry.boottime()
    clock = [initial]
    monkeypatch.setattr(entry, 'boottime', lambda: clock[0])
    original_download = environment.download_file
    async def download(*args):
        await original_download(*args)
        clock[0] += 120
        monkeypatch.setattr(entry.time, 'time', lambda: 1.e12)
    monkeypatch.setattr(environment, 'download_file', download)
    asyncio.run(agent.run('same exact objective', environment, types.SimpleNamespace()))
    parsed = json.loads((agent.private_root / 'instance/fake-config.json').read_text())
    assert parsed['budget']['max_seconds'] == 4800
    assert parsed['budget']['wall_deadline'] == dict(boot_id=entry.boot_id(), at_boottime=initial+4800)
    assert parsed['executor']['config']['configuration']['research_deadline'] == parsed['budget']['wall_deadline']
    assert parsed['executor']['config']['configuration']['same_turn_wait'] is True
    assert parsed['executor']['config']['configuration']['collection_deadline'] == dict(
        boot_id=entry.boot_id(), at_boottime=agent._transport_cutoff-entry.EXPORT_SECONDS-entry.WORKER_STOP_SECONDS)
    assert (parsed['executor']['config']['configuration']['collection_deadline']['at_boottime']
        + entry.WORKER_STOP_SECONDS == agent._transport_cutoff-entry.EXPORT_SECONDS)
    assert agent._total_cutoff == initial+5400
    assert events == [b'def predict(x): return x\n']


@pytest.mark.parametrize('over_total_wall', [False, True])
def test_split_wall_cancels_blocked_transfer_after_boottime_jump(entry, monkeypatch, tmp_path, over_total_wall):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path)
    agent.max_seconds = 5400
    agent.closeout_seconds = 600
    initial = entry.boottime()
    clock = [initial]
    monkeypatch.setattr(entry, 'boottime', lambda: clock[0])
    async def download(*args):
        events.append('download-started')
        # The suspended transfer never returns by itself, including when
        # the clock jumps past both the active and total cutoffs.
        clock[0] = initial + 5401 - (0 if over_total_wall else entry.CLEANUP_SECONDS)
        try:
            await asyncio.Event().wait()
        finally:
            events.append('download-cancelled')
    monkeypatch.setattr(environment, 'download_file', download)
    async def run():
        with pytest.raises(TimeoutError, match='original Harbor trial deadline'):
            await asyncio.wait_for(agent.run('original objective', environment,
                types.SimpleNamespace()), timeout=1)
    asyncio.run(run())
    assert events == ['download-started', 'download-cancelled', 'container-stopped']
    assert agent._runner is None


@pytest.mark.parametrize('failure', [False, True])
def test_boot_deadline_keeps_the_outcome_of_a_completed_task(entry, monkeypatch, failure):
    clock = [0.]
    monkeypatch.setattr(entry, 'boottime', lambda: clock[0])
    original_error = ValueError('transport failed before it could return a result')
    receipt = object()

    async def complete():
        clock[0] = 1.
        if failure:
            raise original_error
        return receipt

    if failure:
        with pytest.raises(ValueError) as caught:
            asyncio.run(entry._await_boottime(complete(), 1.))
        assert caught.value is original_error
    else:
        assert asyncio.run(entry._await_boottime(complete(), 1.)) is receipt


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper contract")
def test_nonzero_host_exit_reports_original_failure_with_confirmed_cleanup(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path)
    Path(agent.scid_argv[-1]).write_text(FAKE_CLI.replace("if verb == 'run':", """if verb == 'run':
    def finaldelivery():
        raise KeyError('command')
    finaldelivery()"""))
    with pytest.raises(RuntimeError, match="foreground host work failed") as error:
        asyncio.run(agent.run("exact objective", environment, types.SimpleNamespace()))
    message = str(error.value)
    run_log = agent.private_root / "run.log"
    receipt_path = agent.private_root / "host-terminal.json"
    assert str(run_log) in message
    assert str(receipt_path) in message
    assert "KeyError" not in message
    assert events == ["container-stopped"]
    receipt = json.loads(receipt_path.read_text())
    assert receipt["reason"] == "exited"
    assert receipt["returncode"] == 1
    assert receipt["cleanup_confirmed"] is True
    original_error = run_log.read_text()
    assert "Traceback (most recent call last):" in original_error
    assert "in finaldelivery" in original_error
    assert "KeyError: 'command'" in original_error


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper contract")
def test_deadline_stops_foreground_native_session_and_container(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path, deadline=True)
    with pytest.raises((TimeoutError, asyncio.TimeoutError, RuntimeError)):
        asyncio.run(agent.run("exact objective", environment, types.SimpleNamespace()))
    assert events == ["container-stopped"]
    receipt = json.loads((agent.private_root / "host-terminal.json").read_text())
    assert receipt["cleanup_confirmed"] is True
    pid = int((agent.private_root / "instance" / "native-child.pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper contract")
def test_outer_cancellation_waits_for_native_and_container_cleanup(entry, monkeypatch, tmp_path):
    agent, environment, events = _fake_agent(entry, monkeypatch, tmp_path, cancel=True)
    marker = agent.private_root / "instance" / "native-child.pid"
    async def cancel_active():
        task = asyncio.create_task(agent.run("exact objective", environment, types.SimpleNamespace()))
        try:
            for _ in range(100):
                if marker.exists():
                    break
                await asyncio.sleep(.05)
            assert marker.exists(), "fake native child did not start"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
    asyncio.run(cancel_active())
    assert events == ["container-stopped"]
    assert json.loads((agent.private_root / "host-terminal.json").read_text())["cleanup_confirmed"] is True
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


@pytest.mark.parametrize("key", ["HOME", "CODEX_HOME"])
def test_host_environment_rejects_native_auth_home_changes(entry, tmp_path, key):
    with pytest.raises(ValueError, match="original host HOME and CODEX_HOME"):
        entry.SciDiscoveryHarborAgent(logs_dir=tmp_path / "logs", config_template=TEMPLATE,
            extra_env={key: "/different/native/home"})


def _technical_status(root, *, attempt=0):
    stopped=dict(phase='native_prelaunch',stage='technical_pause',pending_step=1,
        pending_role='H',reason='native_metadata_unsupported',repair_scope='worker_attempt',
        recovery_available=True,recheck_required=True,expected_attempt=attempt,
        supported_actions=['worker-resume'])
    return dict(instance=str(root.resolve()),goal_id='same-research',technical_stop=stopped,
        nodes=[dict(step=1,role='H',state='native_not_submitted',technical_stop=stopped)],
        closeout=None,usage=dict(input_tokens=0,cached_input_tokens=0,output_tokens=0))


@pytest.mark.parametrize('change',[
    {'returncode':1},{'reason':'deadline'},{'cleanup_confirmed':False},
])
def test_only_clean_technical_cli_exit_can_hold_original_container(entry,tmp_path,change):
    terminal=dict(reason='exited',returncode=2,cleanup_confirmed=True)
    status=_technical_status(tmp_path)
    assert entry.technical_pause_hold(status,terminal,instance=str(tmp_path.resolve()))
    terminal.update(change)
    assert not entry.technical_pause_hold(status,terminal,instance=str(tmp_path.resolve()))


@pytest.mark.parametrize('change',[
    {'recovery_available':False},{'phase':'native_running'},
    {'supported_actions':[]},{'reason':'native_error_unknown'},
])
def test_unknown_or_unavailable_original_never_enters_technical_hold(entry,tmp_path,change):
    status=_technical_status(tmp_path)
    status['technical_stop'].update(change)
    assert not entry.technical_pause_hold(status,dict(reason='exited',returncode=2,
        cleanup_confirmed=True),instance=str(tmp_path.resolve()))


def _explicit_recovery(root, *, sequence=1, state='applied', report=None, expected=0):
    operation_id=str(sequence)*32
    return dict(operation_id=str(sequence)*32,sequence=sequence,kind='controller',status=state,
        action=dict(kind='worker_resume',step=1,expected_attempt=expected,
            job_ref=dict(path=str(root/'jobs/001.json'))),
        process=dict(task_ref=operation_id,boot_id='same-boot',pid=2_000_000_000,
            start_ticks=1,pgid=2_000_000_000,sid=2_000_000_000,ppid=1),result=report)


def test_technical_hold_observes_explicit_repair_and_existing_controller_completion(entry,monkeypatch,tmp_path):
    agent=entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs',config_template=TEMPLATE,
        max_seconds=5,poll_seconds=.05)
    root=agent.private_root/'instance';root.mkdir()
    initial=_technical_status(root)
    running=dict(initial,technical_stop=None,nodes=[dict(step=1,role='H',state='running')])
    finished=dict(initial,technical_stop=None,nodes=[dict(step=1,role='A',state='seal_present_unverified')],
        closeout=dict(status='delivery_confirmed'))
    statuses=iter([initial,running,finished])
    observations=iter([[],[_explicit_recovery(root,state='running')],
        [_explicit_recovery(root,report=dict(status='delivery_confirmed'))]])
    async def status(*args,**kwargs):return next(statuses)
    async def operations(*args,**kwargs):return next(observations)
    monkeypatch.setattr(agent,'_status',status)
    monkeypatch.setattr(agent,'_operations',operations)
    monkeypatch.setattr(entry,'_command',lambda *args,**kwargs:pytest.fail('hold submitted a command'))
    from scidiscovery.research_loop import runtime
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    result,report=asyncio.run(agent._wait_technical_recovery(root,types.SimpleNamespace(),
        deadline=time.time()+5,monotonic_deadline=time.monotonic()+5,initial_status=initial))
    assert result is finished and report['status']=='delivery_confirmed'
    assert agent.binding is None  # Observation never rebinds or starts an environment.


def test_technical_hold_retains_original_deadline_without_an_explicit_repair(entry,monkeypatch,tmp_path):
    agent=entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs',config_template=TEMPLATE,
        max_seconds=5,poll_seconds=.05)
    root=agent.private_root/'instance';root.mkdir()
    initial=_technical_status(root)
    async def status(*args,**kwargs):return initial
    async def operations(*args,**kwargs):return []
    monkeypatch.setattr(agent,'_status',status);monkeypatch.setattr(agent,'_operations',operations)
    with pytest.raises(TimeoutError,match='original Harbor trial deadline'):
        asyncio.run(agent._wait_technical_recovery(root,types.SimpleNamespace(),
            deadline=time.time()+5,monotonic_deadline=time.monotonic()+.02,initial_status=initial))


def test_busy_technical_hold_poll_keeps_original_deadline_and_poll_interval(entry, monkeypatch, tmp_path):
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs', config_template=TEMPLATE,
        max_seconds=5, poll_seconds=.05)
    root = agent.private_root/'instance'
    root.mkdir()
    initial = _technical_status(root)
    polls = []
    clock = [0.]
    original_sleep = asyncio.sleep
    monkeypatch.setattr(agent, '_remaining_wall', lambda *args: .12-clock[0])

    async def sleep(seconds):
        clock[0] += seconds
        await original_sleep(0)

    async def status(*args, **kwargs):
        polls.append(clock[0])
        raise entry._StatusBusy('publication in progress')

    async def operations(*args, **kwargs):
        pytest.fail('busy status must not pair stale status with operation observations')

    monkeypatch.setattr(agent, '_status', status)
    monkeypatch.setattr(agent, '_operations', operations)
    monkeypatch.setattr(entry.asyncio, 'sleep', sleep)
    with pytest.raises(TimeoutError, match='original Harbor trial deadline'):
        asyncio.run(agent._wait_technical_recovery(root, types.SimpleNamespace(),
            deadline=time.time()+5, monotonic_deadline=time.monotonic()+.12, initial_status=initial))
    assert polls == [0., .05, .1]
    assert clock[0] == .12
    assert agent._technical_hold_binding['technical_stop'] == initial['technical_stop']


def test_technical_hold_stops_a_blocked_status_read_before_export_window(entry, monkeypatch, tmp_path):
    agent = entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs', config_template=TEMPLATE,
        max_seconds=5400, closeout_seconds=600, poll_seconds=.05)
    root = agent.private_root/'instance'
    root.mkdir()
    initial = _technical_status(root)
    agent._transport_cutoff = 1000.
    cutoff = agent._transport_cutoff - entry.EXPORT_SECONDS
    clock = [cutoff - 5.]
    finished = []
    monkeypatch.setattr(entry, 'boottime', lambda: clock[0])

    async def status(*args, **kwargs):
        clock[0] = cutoff + 1.
        try:
            await asyncio.Event().wait()
        finally:
            finished.append(True)

    monkeypatch.setattr(agent, '_status', status)

    async def recover():
        with pytest.raises(TimeoutError, match='original Harbor trial deadline'):
            await asyncio.wait_for(agent._wait_technical_recovery(root, types.SimpleNamespace(),
                deadline=time.time()+5., monotonic_deadline=time.monotonic()+5., initial_status=initial), timeout=1.)

    asyncio.run(recover())
    assert clock[0] < agent._transport_cutoff and finished == [True]


def test_recovery_operation_must_name_exact_failed_attempt(entry,tmp_path):
    stopped=_technical_status(tmp_path)['technical_stop']
    original=_explicit_recovery(tmp_path)
    assert entry._recovery_action(original,stopped,instance=str(tmp_path))
    assert not entry._recovery_action(_explicit_recovery(tmp_path,expected=1),stopped,instance=str(tmp_path))
    changed=dict(original,action=dict(original['action'],job_ref=dict(path='/different/jobs/001.json')))
    assert not entry._recovery_action(changed,stopped,instance=str(tmp_path))


def _native_failure_status(root,*,attempt=2):
    status=_technical_status(root,attempt=attempt)
    record=root/'native-evidence/001'
    if attempt:record=record/'continuations'/f'{attempt:03d}'
    status['technical_stop'].update(phase='native_failure',reason='automatic_recovery_attempt_limit',
        native_intent_ref=dict(path=str(record/'native-intent.json')),after_interrupt=True,new_context=False)
    status['nodes'][-1]['state']='native_outcome_unsealed'
    return status


@pytest.mark.parametrize('change',[None,'attempt','reference','node','cleanup'])
def test_native_failure_hold_requires_exact_clean_original(entry,tmp_path,change):
    status=_native_failure_status(tmp_path)
    terminal=dict(reason='exited',returncode=2,cleanup_confirmed=True)
    if change=='attempt':status['technical_stop']['expected_attempt']=1
    if change=='reference':status['technical_stop']['native_intent_ref']={'path':'/foreign/native-intent.json'}
    if change=='node':status['nodes'][-1]['step']=2
    if change=='cleanup':terminal['cleanup_confirmed']=False
    assert entry.technical_pause_hold(status,terminal,instance=str(tmp_path.resolve())) is (change is None)


def test_native_failure_recovery_operation_requires_original_resume_proof(entry,tmp_path):
    stopped=_native_failure_status(tmp_path)['technical_stop']
    operation=_explicit_recovery(tmp_path,expected=2)
    assert not entry._recovery_action(operation,stopped,instance=str(tmp_path))
    operation['action'].update(after_interrupt=True,new_context=False,native_intent_ref=stopped['native_intent_ref'])
    assert entry._recovery_action(operation,stopped,instance=str(tmp_path))
    operation['action']['native_intent_ref']={'path':'/foreign/native-intent.json'}
    assert not entry._recovery_action(operation,stopped,instance=str(tmp_path))


def test_native_failure_hold_keeps_original_finite_deadline(entry,monkeypatch,tmp_path):
    agent=entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs',config_template=TEMPLATE,
        max_seconds=5,poll_seconds=.05)
    root=agent.private_root/'instance';root.mkdir()
    status=_native_failure_status(root)
    async def current(*args,**kwargs):return status
    async def operations(*args,**kwargs):return []
    monkeypatch.setattr(agent,'_status',current);monkeypatch.setattr(agent,'_operations',operations)
    monkeypatch.setattr(entry,'_command',lambda *args,**kwargs:pytest.fail('Hold submitted new work'))
    with pytest.raises(TimeoutError,match='original Harbor trial deadline'):
        asyncio.run(agent._wait_technical_recovery(root,types.SimpleNamespace(),deadline=time.time()+5,
            monotonic_deadline=time.monotonic()+.02,initial_status=status))


def test_applied_recovery_requires_exact_original_controller_receipt(entry,tmp_path):
    operation=_explicit_recovery(tmp_path)
    assert entry._controller_process(operation)==operation['process']
    operation['process']['task_ref']='different-operation'
    with pytest.raises(ValueError,match='exact controller process identity'):
        entry._controller_process(operation)


def _fake_technical_exit(agent):
    status=_technical_status(agent.private_root/'instance')
    source=("if verb == 'run':\n"
        f"    retained=json.loads({json.dumps(json.dumps(status))})\n"
        "    (root/'status.json').write_text(json.dumps(retained))\n"
        "    print(json.dumps({'status':'technical_pause'}))\n"
        "    raise SystemExit(2)\n"
        "if verb == 'run':")
    Path(agent.scid_argv[-1]).write_text(FAKE_CLI.replace("if verb == 'run':",source))


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux',reason='Linux subreaper contract')
def test_clean_technical_exit_holds_same_container_until_explicit_recovery_delivery(entry,monkeypatch,tmp_path):
    agent,environment,events=_fake_agent(entry,monkeypatch,tmp_path)
    _fake_technical_exit(agent)
    root=agent.private_root/'instance'
    receipt_bytes=[]
    original_binding=dict(agent.binding)
    async def operations(*args,**kwargs):
        receipt=agent.private_root/'host-terminal.json'
        if not receipt_bytes:
            receipt_bytes.append(receipt.read_bytes())
            status,_=_confirmed(agent.private_root/'delivery')
            status.update(instance=str(root.resolve()),goal_id='same-research',
                nodes=[dict(step=1,role='A',state='seal_present_unverified')])
            (root/'status.json').write_text(json.dumps(status))
        return [_explicit_recovery(root,report=dict(status='delivery_confirmed'))]
    monkeypatch.setattr(agent,'_operations',operations)
    from scidiscovery.research_loop import runtime
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    asyncio.run(agent.run('same original objective',environment,types.SimpleNamespace()))
    assert events==[b'def predict(x): return x\n']
    assert agent.binding==original_binding
    assert (agent.private_root/'host-terminal.json').read_bytes()==receipt_bytes[0]
    assert json.loads(receipt_bytes[0])['returncode']==2
    assert json.loads((agent.private_root/'run.log').read_text())['status']=='technical_pause'


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux',reason='Linux subreaper contract')
@pytest.mark.parametrize('accept_race',[False,True])
def test_cancellation_during_technical_hold_cleans_original_container(entry,monkeypatch,tmp_path,accept_race):
    agent,environment,events=_fake_agent(entry,monkeypatch,tmp_path)
    _fake_technical_exit(agent)
    confirmations=[]
    from scidiscovery.research_loop import control_operations
    def confirmed(selected,**binding):
        confirmations.append((selected,binding))
        return dict(status='cleanup_unknown' if accept_race else 'held_recovery_stopped',
            cleanup_confirmed=not accept_race,no_replacement=not accept_race)
    monkeypatch.setattr(control_operations,'confirm_no_held_recovery',confirmed)
    monkeypatch.setattr(control_operations,'stop_held_recovery',lambda *args,**kwargs:
        pytest.fail('cleanup guessed an unobserved repair process'))
    async def cancelled():
        observed=asyncio.Event();calls=0
        async def operations(*args,**kwargs):
            nonlocal calls
            calls+=1
            if calls>1:return []
            observed.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(agent,'_operations',operations)
        task=asyncio.create_task(agent.run('same original objective',environment,types.SimpleNamespace()))
        await asyncio.wait_for(observed.wait(),3)
        before=(agent.private_root/'host-terminal.json').read_bytes()
        task.cancel()
        if accept_race:
            with pytest.raises(RuntimeError,match='cleanup_unknown'):await task
        else:
            with pytest.raises(asyncio.CancelledError):await task
        assert (agent.private_root/'host-terminal.json').read_bytes()==before
    asyncio.run(cancelled())
    assert events==['container-stopped']
    root=agent.private_root/'instance'
    assert confirmations==[(root,dict(goal_id='same-research',step=1,expected_attempt=0))]
    receipt=json.loads((agent.private_root/'held-recovery-cleanup.json').read_text())
    assert receipt['cleanup_confirmed'] is (not accept_race)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux',reason='Linux subreaper contract')
def test_cancellation_stops_exact_explicit_recovery_owner_before_container_cleanup(entry,monkeypatch,tmp_path):
    agent,environment,events=_fake_agent(entry,monkeypatch,tmp_path)
    _fake_technical_exit(agent)
    root=agent.private_root/'instance'
    from scidiscovery.research_loop import control_operations
    stops=[]
    def stopped(selected,**bindings):
        stops.append((selected,bindings))
        return dict(status='held_recovery_stopped',cleanup_confirmed=True)
    monkeypatch.setattr(control_operations,'stop_held_recovery',stopped)
    async def cancelled():
        observed=asyncio.Event();calls=0
        async def operations(*args,**kwargs):
            nonlocal calls
            calls+=1
            if calls==2:
                observed.set()
                await asyncio.Event().wait()
            return [_explicit_recovery(root,state='running')]
        monkeypatch.setattr(agent,'_operations',operations)
        task=asyncio.create_task(agent.run('same original objective',environment,types.SimpleNamespace()))
        await asyncio.wait_for(observed.wait(),3)
        before=(agent.private_root/'host-terminal.json').read_bytes()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert (agent.private_root/'host-terminal.json').read_bytes()==before
    asyncio.run(cancelled())
    assert events==['container-stopped']
    assert stops==[(root,dict(held_operation_id='1'*32,active_operation_id='1'*32))]
    assert json.loads((agent.private_root/'held-recovery-cleanup.json').read_text())['cleanup_confirmed'] is True


def test_unconfirmed_recovery_cleanup_is_explicit_and_still_stops_container(entry,monkeypatch,tmp_path):
    agent=entry.SciDiscoveryHarborAgent(logs_dir=tmp_path/'logs',config_template=TEMPLATE)
    root=agent.private_root/'instance';root.mkdir()
    agent._held_recovery_operation_id='1'*32;agent._held_recovery_sequence=1
    events=[]
    async def operations(*args,**kwargs):return [_explicit_recovery(root,state='running')]
    async def container():events.append('container-stopped')
    async def status(*args,**kwargs):return _technical_status(root)
    monkeypatch.setattr(agent,'_operations',operations);monkeypatch.setattr(agent,'_stop_container',container)
    monkeypatch.setattr(agent,'_status',status)
    from scidiscovery.research_loop import control_operations
    monkeypatch.setattr(control_operations,'stop_held_recovery',lambda *args,**kwargs:
        dict(status='cleanup_unknown',cleanup_confirmed=False))
    with pytest.raises(RuntimeError,match='cleanup_unknown'):
        asyncio.run(agent._cleanup(root,types.SimpleNamespace()))
    assert events==['container-stopped']
    assert json.loads((agent.private_root/'held-recovery-cleanup.json').read_text())['status']=='cleanup_unknown'


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux',reason='Linux subreaper contract')
@pytest.mark.parametrize('blocked',['status','operations'])
def test_cancel_before_first_hold_poll_stops_already_accepted_exact_repair(entry,monkeypatch,tmp_path,blocked):
    agent,environment,events=_fake_agent(entry,monkeypatch,tmp_path)
    _fake_technical_exit(agent)
    root=agent.private_root/'instance'
    from scidiscovery.research_loop import control_operations
    stops=[]
    def stopped(selected,**bindings):
        stops.append((selected,bindings))
        return dict(status='held_recovery_stopped',cleanup_confirmed=True)
    monkeypatch.setattr(control_operations,'stop_held_recovery',stopped)
    original_status=agent._status
    async def cancelled():
        observed=asyncio.Event();interrupted=False
        # The explicit operator has accepted this exact repair before the
        # first hold poll returns. Cleanup must discover it independently.
        accepted=[_explicit_recovery(root,state='running')]
        async def status(*args,**kwargs):
            nonlocal interrupted
            if blocked=='status' and hasattr(agent,'_technical_hold_binding') and not interrupted:
                interrupted=True;observed.set()
                await asyncio.Event().wait()
            return await original_status(*args,**kwargs)
        async def operations(*args,**kwargs):
            nonlocal interrupted
            if blocked=='operations' and not interrupted:
                interrupted=True;observed.set()
                await asyncio.Event().wait()
            return accepted
        monkeypatch.setattr(agent,'_status',status);monkeypatch.setattr(agent,'_operations',operations)
        task=asyncio.create_task(agent.run('same original objective',environment,types.SimpleNamespace()))
        await asyncio.wait_for(observed.wait(),3)
        assert not hasattr(agent,'_held_recovery_operation_id')
        assert agent._technical_hold_binding['instance']==str(root.resolve())
        before=(agent.private_root/'host-terminal.json').read_bytes()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert (agent.private_root/'host-terminal.json').read_bytes()==before
    asyncio.run(cancelled())
    assert stops==[(root,dict(held_operation_id='1'*32,active_operation_id='1'*32))]
    assert events==['container-stopped']
    assert json.loads((agent.private_root/'held-recovery-cleanup.json').read_text())['cleanup_confirmed'] is True


def test_path_only_template_entry_retains_existing_file_requirement(entry, tmp_path):
    missing = tmp_path / "missing.toml"
    with pytest.raises(ValueError, match="existing absolute TOML file"):
        entry.SciDiscoveryHarborAgent(logs_dir=tmp_path / "logs", config_template=missing)
    with pytest.raises(ValueError, match="accepted TOML original text"):
        entry.SciDiscoveryHarborAgent(logs_dir=tmp_path / "accepted-logs",
            config_template=missing, config_template_text=b"not text")


@pytest.mark.parametrize('mode', ['logged', 'captured', 'native'])
@pytest.mark.parametrize('error', [ProcessLookupError, PermissionError])
def test_transport_cleanup_preserves_original_timeout(entry, tmp_path, monkeypatch, mode, error):
    from harbor_execution import process_guard
    calls = []
    class Process:
        pid = 1234
        returncode = None
        stdout = stderr = types.SimpleNamespace(read=AsyncMock(return_value=b''))

        async def wait(self):
            calls.append('wait')
            if len(calls) == 1:
                raise TimeoutError('original timeout')
            self.returncode = -9

        def kill(self):
            calls.append('kill')

    def denied(pid, number):
        assert pid == 1234
        calls.append('group')
        raise error

    launch = AsyncMock(return_value=Process())
    monkeypatch.setattr(entry.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(process_guard, 'sys', types.SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(entry.os, 'killpg', denied)
    if mode == 'native':
        spec = importlib.util.spec_from_file_location('harbor_execution._native_transport_test',
                                                     ENTRY.with_name('native_agent.py'))
        native = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native)
        command = native.command(['fixture'])
    else:
        command = entry._command(['fixture'], output=tmp_path/'log' if mode == 'logged' else None)
    with pytest.raises(TimeoutError, match='original timeout'):
        asyncio.run(command)
    launch.assert_awaited_once()
    assert calls == ['wait', 'group'] + (['kill'] if error is PermissionError else []) + ['wait']


def test_transport_timeout_does_not_wait_forever_for_inherited_pipe(entry, monkeypatch, capsys):
    from harbor_execution import process_guard
    waits = []
    async def wait():
        waits.append('waiting')
        await asyncio.Event().wait()

    process = types.SimpleNamespace(pid=1234, returncode=None, wait=wait,
        stdout=types.SimpleNamespace(read=AsyncMock(return_value=b'')),
        stderr=types.SimpleNamespace(read=AsyncMock(return_value=b'')))
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(entry.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(process_guard.os, 'killpg', lambda pid, sig: None)
    async def run():
        with pytest.raises(asyncio.TimeoutError):
            await entry._command(['fixture'], timeout=.02)
    asyncio.run(asyncio.wait_for(run(), 5))
    launch.assert_awaited_once()
    assert waits == ['waiting', 'waiting']
    assert 'cleanup unconfirmed' in capsys.readouterr().err
