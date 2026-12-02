"""Mechanical bounded-score checks; no container, verifier, or model is run."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import importlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_batch import Record, _cached_host, _sealed_deferred_work, batch, registered  # noqa: F401


@pytest.fixture
def cached(batch, monkeypatch):
    module = importlib.import_module('harbor_execution.cached_image')
    monkeypatch.setattr(module.DockerEnvironment, '_EGRESS_CONTROL_SERVICE_NAME', 'egress-control', raising=False)
    monkeypatch.setattr(module.DockerEnvironment, '_engine_cmd',
        staticmethod(lambda *parts: ['docker', *parts]), raising=False)
    return module


def verifier_config(**updates):
    return dict(dict(cpus=1, memory_mb=1024, storage_mb=1024,
        os='linux', gpus=0, tpu=None, docker_image=None), **updates)


@pytest.mark.parametrize('updates', [{}, {'cpus': 0.25}, {'cpus': 0.01, 'memory_mb': 6}, {'cpus': 3.99, 'memory_mb': 4090}])
def test_bounded_score_reserves_complete_main_sidecar_budget(cached, updates):
    config = verifier_config(**updates)
    original = deepcopy(config)

    assert cached.bounded_score_resources(config) == dict(cpus=4, memory_mb=4096)
    assert config == original


@pytest.mark.parametrize('updates', [
    {'cpus': None}, {'cpus': True}, {'cpus': 0}, {'cpus': -1}, {'cpus': 4},
    {'cpus': float('inf')}, {'cpus': float('nan')}, {'cpus': 1.0000000001},
    {'cpus': 0.009}, {'cpus': 3.990000001}, {'cpus': 3.999999999, 'memory_mb': 4095},
    {'memory_mb': None}, {'memory_mb': True}, {'memory_mb': 0}, {'memory_mb': 4096},
    {'memory_mb': 5}, {'memory_mb': 4091}, {'memory_mb': 1024.0}, {'os': None}, {'os': 'windows'}, {'gpus': 1}, {'tpu': 0},
])
def test_bounded_score_refuses_unknown_or_non_headroom_resources(cached, updates):
    config = verifier_config(**updates)

    assert cached.bounded_score_resources(config) is None
    with pytest.raises(RuntimeError, match='headroom'):
        cached.bounded_score_service_limits(config)


@pytest.mark.parametrize('overrides, eligible', [
    ({}, True), ({'cpus': 2, 'memory_mb': 2048}, True),
    ({'cpus': 4}, False), ({'memory_mb': 4096}, False),
    ({'gpus': 1}, False), ({'tpu': 'v5'}, False),
])
def test_eligibility_uses_effective_runtime_overrides_without_mutating_declaration(cached, overrides, eligible):
    declared = Record(**verifier_config())
    runtime = SimpleNamespace(**{'override_' + name: overrides.get(name)
        for name in ('cpus', 'memory_mb', 'storage_mb', 'gpus', 'tpu')})

    effective = cached.effective_constructor_config(declared, runtime)

    assert (cached.bounded_score_resources(effective) is not None) is eligible
    assert effective == verifier_config(**overrides)
    assert declared.model_dump() == verifier_config()


def test_service_limits_preserve_main_declaration_and_assign_only_remaining_headroom(cached):
    config = verifier_config(cpus=1.5, memory_mb=3072)

    limits = cached.bounded_score_service_limits(config)

    assert limits == {'main': (1500000000, 3072 * 2**20),
        'egress-control': (2500000000, 1024 * 2**20)}
    assert sum(cpu for cpu, _ in limits.values()) == 4 * 10**9
    assert sum(memory for _, memory in limits.values()) == 4096 * 2**20


def test_generated_compose_limits_both_services_and_disables_swap(cached, tmp_path):
    path = tmp_path / 'final-egress-overlay.json'
    original = {'services': {'main': {'environment': {'KEEP': 'main'}},
        'egress-control': {'image': 'sha256:exact-sidecar', 'pull_policy': 'never'}}}
    calls = []

    def write_overlay():
        calls.append(True)
        path.write_text(json.dumps(original))
        return path

    environment = SimpleNamespace(_write_egress_control_services_compose_file=write_overlay)
    limits = cached.bind_bounded_score_limits(environment, verifier_config(cpus=1.5, memory_mb=3072))

    assert environment._write_egress_control_services_compose_file() == path
    assert calls == [True]
    actual = json.loads(path.read_text())
    assert actual['services']['main']['environment'] == {'KEEP': 'main'}
    assert actual['services']['egress-control']['image'] == 'sha256:exact-sidecar'
    assert actual['services']['egress-control']['pull_policy'] == 'never'
    for name, (cpu, memory) in limits.items():
        service = actual['services'][name]
        assert float(service['cpus']) * 10**9 == cpu
        assert service['mem_limit'] == memory
        assert service['memswap_limit'] == memory


def test_bounded_overlay_requires_generated_sidecar_file(cached):
    environment = SimpleNamespace(_write_egress_control_services_compose_file=lambda: None)
    cached.bind_bounded_score_limits(environment, verifier_config())

    with pytest.raises(RuntimeError, match='sidecar overlay'):
        environment._write_egress_control_services_compose_file()


def container(name, cpu, memory):
    return {'Id': 'id-' + name, 'Config': {'Labels': {'com.docker.compose.service': name}},
        'HostConfig': {'NanoCpus': cpu, 'Memory': memory, 'MemorySwap': memory}}


def inspect_transport(cached, monkeypatch, containers, *, ids=None):
    native = importlib.import_module('harbor_execution.native_agent')
    observed_ids = ids if ids is not None else ' '.join(item['Id'] for item in containers)

    async def command(argv, **kwargs):
        assert kwargs == {'timeout': 15}
        if argv[1:3] == ['container', 'ls']:
            assert argv == ['docker', 'container', 'ls', '--all', '--quiet', '--no-trunc',
                '--filter', 'label=com.docker.compose.project=score-session']
            return observed_ids.encode()
        assert argv == ['docker', 'container', 'inspect', *observed_ids.split()]
        return json.dumps(containers).encode()

    transport = AsyncMock(side_effect=command)
    monkeypatch.setattr(native, 'command', transport)
    return transport


def test_actual_container_limits_confirm_exact_main_sidecar_and_no_swap(cached, monkeypatch):
    limits = cached.bounded_score_service_limits(verifier_config())
    containers = [container(name, cpu, memory) for name, (cpu, memory) in limits.items()]
    command = inspect_transport(cached, monkeypatch, containers)

    observed = asyncio.run(cached.confirm_bounded_score_limits(SimpleNamespace(session_id='score-session'), limits))

    assert command.await_count == 2
    assert observed == {name: dict(container_id='id-' + name, nanocpus=cpu,
        memory_bytes=memory, memory_swap_bytes=memory) for name, (cpu, memory) in limits.items()}


@pytest.mark.parametrize('mismatch', ['no_containers', 'missing_sidecar', 'extra', 'duplicate',
    'cpu', 'memory', 'swap_unlimited', 'swap_extra'])
def test_actual_limits_fail_closed_on_service_or_resource_mismatch(cached, monkeypatch, mismatch):
    limits = cached.bounded_score_service_limits(verifier_config())
    containers = [container(name, cpu, memory) for name, (cpu, memory) in limits.items()]
    ids = None
    if mismatch == 'no_containers':
        ids = ''
    elif mismatch == 'missing_sidecar':
        containers.pop()
    elif mismatch == 'extra':
        containers.append(container('unexpected', 1, 1))
    elif mismatch == 'duplicate':
        duplicate = deepcopy(containers[0])
        duplicate['Id'] = 'duplicate-main'
        containers.append(duplicate)
    else:
        host = containers[0]['HostConfig']
        field = {'cpu': 'NanoCpus', 'memory': 'Memory',
            'swap_unlimited': 'MemorySwap', 'swap_extra': 'MemorySwap'}[mismatch]
        host[field] = -1 if mismatch == 'swap_unlimited' else host[field] + 1
    inspect_transport(cached, monkeypatch, containers, ids=ids)

    with pytest.raises(RuntimeError, match='bounded score'):
        asyncio.run(cached.confirm_bounded_score_limits(SimpleNamespace(session_id='score-session'), limits))


def test_kernel_probe_is_bounded_no_pull_and_cleaned_before_return(cached, monkeypatch, tmp_path):
    # The implementation swaps the native function's globals; keep subprocess
    # there rather than importing it inside that function.
    def native_probe(cls):
        result = subprocess.run(cls._engine_cmd('container', 'run', '--rm',
            cls._EGRESS_CONTROL_KERNEL_PROBE_IMAGE, 'sh', '-c', cls._EGRESS_CONTROL_KERNEL_PROBE_SCRIPT),
            capture_output=True, text=True, timeout=30)
        return result.returncode == 0

    monkeypatch.setattr(cached.DockerEnvironment, '__init__', lambda self, *args, **kwargs: None)
    monkeypatch.setattr(cached.DockerEnvironment, '_egress_control_kernel_support',
        classmethod(native_probe), raising=False)
    monkeypatch.setattr(cached.DockerEnvironment, '_EGRESS_CONTROL_KERNEL_PROBE_IMAGE',
        'exact-kernel-image', raising=False)
    monkeypatch.setattr(cached.DockerEnvironment, '_EGRESS_CONTROL_KERNEL_PROBE_SCRIPT',
        'exit 0', raising=False)
    role = dict(environment_dir=tmp_path, image='sha256:' + 'a' * 64,
        sidecar_image='sha256:' + 'b' * 64, original_config=verifier_config(),
        bounded_score_resources=dict(cpus=4, memory_mb=4096))
    commands, records, snapshots = [], [], []

    def runner(argv, **kwargs):
        commands.append((argv, kwargs))
        if argv[1:3] == ['container', 'ls']:
            return SimpleNamespace(returncode=0, stdout='')
        assert argv[1:4] == ['container', 'run', '--rm']
        assert records[0]['status'] == 'probe_dispatched'
        return SimpleNamespace(returncode=0, stdout='')

    with cached.cached_constructor_identity({'score-session': role}, probe_records=records,
            publish_probe=lambda values: snapshots.append(deepcopy(values)), probe_runner=runner):
        assert cached.DockerEnvironment._egress_control_kernel_support() is True
        with pytest.raises(RuntimeError, match='already attempted'):
            cached.DockerEnvironment._egress_control_kernel_support()

    run_commands = [argv for argv, _ in commands if argv[1:3] == ['container', 'run']]
    assert len(run_commands) == 1
    argv = run_commands[0]
    for flag, value in [('--cpus', '4'), ('--memory', str(4096 * 2**20)),
            ('--memory-swap', str(4096 * 2**20))]:
        assert argv[argv.index(flag) + 1] == value
    assert '--pull=never' in argv
    assert argv[argv.index('--name') + 1] == cached.kernel_probe_name('score-session')
    assert argv[-4:] == ['exact-kernel-image', 'sh', '-c', 'exit 0']
    assert snapshots[0][0]['status'] == 'claimed_before_probe'
    assert any(items[0]['status'] == 'probe_dispatched' for items in snapshots)
    assert records[0]['cleanup_confirmed'] is True
    assert records[0]['native_kernel_support'] is True
    assert records[0]['bounded_score_resources'] == dict(cpus=4, memory_mb=4096)
    assert records[0]['status'] == 'probe_returned_and_cleaned'


@pytest.mark.parametrize('mode_flags', [[], ['--plan'], ['--check']])
def test_cli_refuses_bounded_score_without_score_before_loading_config(batch, tmp_path, capsys, mode_flags):
    with pytest.raises(SystemExit) as error:
        asyncio.run(batch.main(['--config', str(tmp_path / 'absent.json'), '--bounded-score', *mode_flags]))

    assert error.value.code == 2
    assert '--bounded-score requires --score' in capsys.readouterr().err
    batch.Trial.create.assert_not_awaited()


@pytest.mark.parametrize('bounded', [False, True])
def test_cli_passes_explicit_bounded_score_flag_to_one_original_score(batch, monkeypatch, tmp_path, bounded):
    deferred = importlib.import_module('harbor_execution.deferred_verification')
    score = AsyncMock(return_value=0)
    monkeypatch.setattr(deferred, 'score_case', score)
    path = tmp_path / 'original-batch.json'
    argv = ['--config', str(path), '--score', '--case', 'exact-case']
    if bounded:
        argv.append('--bounded-score')

    assert asyncio.run(batch.main(argv)) == 0

    score.assert_awaited_once_with(path, 'exact-case', batch.launch_case, bounded_score=bounded)
    batch.Trial.create.assert_not_awaited()


def _bound_sealed_verifier(batch, tmp_path, **updates):
    path, document, job, deferred, seal = _sealed_deferred_work(batch, tmp_path)
    verifier = tuple(seal['roles'].values())[1]
    verifier['original_config'].update(verifier_config(**updates))
    batch.write_json(Path(job['case_root']) / 'deferred-seal.json', seal)
    return path, document, job, deferred, seal


def test_score_eligibility_uses_sealed_effective_resources_before_any_dispatch(batch, monkeypatch, tmp_path):
    path, _, job, deferred, seal = _bound_sealed_verifier(batch, tmp_path, cpus=4)
    # The original declaration would fit, but the sealed effective override
    # leaves no sidecar headroom. The original is retained, never downsized.
    tuple(seal['roles'].values())[1]['declared_config'] = verifier_config()
    batch.write_json(Path(job['case_root']) / 'deferred-seal.json', seal)
    command = AsyncMock(side_effect=AssertionError('must reject before host transport'))
    monkeypatch.setattr(batch, 'command', command)
    launch = AsyncMock()

    assert asyncio.run(deferred.score_case(path, job['case'], launch, bounded_score=True)) == 1

    launch.assert_not_awaited()
    command.assert_not_awaited()
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['bounded_score_requested'] is True
    assert receipt['external_dispatch'] is False
    assert receipt['status'] == 'unscorable'
    assert 'headroom' in receipt['exception_message']


@pytest.mark.parametrize('unsupported', ['MemoryLimit', 'SwapLimit', 'CpuCfsQuota'])
def test_bounded_score_rejects_unsupported_daemon_limits_before_launch(batch, monkeypatch, tmp_path, unsupported):
    path, document, job, deferred, _ = _bound_sealed_verifier(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)
    daemon = dict(MemoryLimit=True, SwapLimit=True, CpuCfsQuota=True)
    daemon[unsupported] = False
    command = AsyncMock(return_value=json.dumps(daemon).encode())
    monkeypatch.setattr(batch, 'command', command)
    launch = AsyncMock()

    assert asyncio.run(deferred.score_case(path, job['case'], launch, bounded_score=True)) == 1

    launch.assert_not_awaited()
    command.assert_awaited_once_with(['docker', 'info', '--format', '{{json .}}'], timeout=15)
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['external_dispatch'] is False
    assert 'limit support' in receipt['exception_message']


def test_bounded_score_binds_only_verifier_role_and_records_confirmed_host_support(batch, monkeypatch, tmp_path):
    path, document, job, deferred, _ = _bound_sealed_verifier(batch, tmp_path)
    _cached_host(batch, monkeypatch, document)

    async def command(argv, **kwargs):
        assert kwargs == {'timeout': 15}
        if argv == ['docker', 'info', '--format', '{{json .}}']:
            return json.dumps(dict(MemoryLimit=True, SwapLimit=True, CPUCfsQuota=True)).encode()
        assert argv[:3] == ['docker', 'image', 'inspect']
        image = argv[-1]
        identity = document['kernel_probe_id'] if image == document['kernel_probe_image'] else image
        return json.dumps([dict(Id=identity)]).encode()

    monkeypatch.setattr(batch, 'command', AsyncMock(side_effect=command))
    launched = []

    async def launch(score_job):
        launched.append(score_job)
        work_role, verifier_role = tuple(score_job['roles'].values())
        assert 'bounded_score_resources' not in work_role
        assert verifier_role['bounded_score_resources'] == dict(cpus=4, memory_mb=4096)
        assert all(verifier_role['original_config'][key] == value
            for key, value in verifier_config().items())
        result = Path(score_job['result_path'])
        result.parent.mkdir(parents=True)
        batch.write_json(result, dict(trial_name=score_job['trial_name'], finished_at='2026-01-01T00:00:03Z',
            verifier_result=dict(rewards=dict(reward=0.5))))
        return dict(returncode=0)

    assert asyncio.run(deferred.score_case(path, job['case'], launch, bounded_score=True)) == 0

    assert len(launched) == 1
    receipt = batch.read_json(Path(job['case_root']) / 'score/score-receipt.json')
    assert receipt['bounded_score_requested'] is True
    assert receipt['bounded_score_resources'] == dict(cpus=4, memory_mb=4096)
    assert receipt['bounded_score_host_limit_support'] == dict(cpu=True, memory=True, swap=True)
    assert receipt['verifier_status'] == 'graded'
