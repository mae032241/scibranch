#!/usr/bin/env python3
"""Serial, once-only native or framework trials against pinned Harbor images."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from importlib import import_module, util
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
from types import SimpleNamespace

from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import TaskConfig
from harbor.models.task.paths import TaskPaths
from harbor.models.task.verifier_mode import resolve_verifier_environment_definition
from harbor.models.trial.config import ArtifactConfig
from harbor.models.trial.config import TrialConfig
from harbor.trial.artifact_handler import artifact_host_path
from harbor.trial.trial import Trial

from . import supported_host
from .cached_image import (CACHED_COMPOSE, CACHED_COMPOSE_TEXT, cached_constructor_identity,
    bounded_score_resources, confirm_kernel_probe_cleanup, effective_constructor_config, start_cached_environment)
from .native_agent import command, native_workspace
from .batch_summary import infrastructure_errors, initial_row, publish_summary, read_json, summarize, write_json
from .process_guard import finish_cleanup
from .deferred_verification import sha256_hexdigest
from .launch_contract import validate_launch_contract, validate_runtime_contract


def framework_configuration(document, case, config, template):
    """Normalize inert host bindings; never prepare an instance or start a model."""
    from harbor_execution import harbor_agent
    from scidiscovery.research_loop import backends, profiles, research_config

    profile, budget = document['profile'], document['budget']
    private = Path(config.trials_dir) / config.trial_name / 'agent/scidiscovery-host'
    bindings = dict(INSTANCE_ROOT=str(private / 'instance'), OBJECTIVE=str(private / 'objective.md'),
        PUBLIC_ROOT=str(private / 'public'), NAVIGATION=str(private / 'navigation.md'),
        DELIVERY_ADAPTER={}, CONTAINER_ID='0' * 64, CONTAINER_ROOT='/tmp/scid-preflight-only',
        DOCKER_ARGV=['docker'], CONTAINER_ENV={}, CONTAINER_USER='0',
        DEADLINE_EPOCH=time.time() + budget['max_seconds'])
    shape = harbor_agent.task_shape(case['id'])
    for key, value in (('CONTAINER_PYTHON_ARGV', shape['argv']), ('RUNNER_MODE', shape['runtime'])):
        if '__SCID_' + key + '__' in template:
            bindings[key] = value
    _, parsed = harbor_agent.render_configuration(template, bindings,
        max_seconds=budget['max_seconds'], model_name=profile['model'],
        closeout_seconds=config.agent.kwargs['closeout_seconds'],
        wall_deadline=dict(boot_id=harbor_agent.boot_id(), at_boottime=harbor_agent.boottime()
            + budget['max_seconds'] - config.agent.kwargs['closeout_seconds']),
        workspace_projection=shape.get('workspace_projection'))
    backend = profile.get('backend', 'codex')
    profile_fields = ('model', 'reasoning_effort', 'service_tier') if backend == 'codex' else ('model', 'reasoning_effort')
    expected_profile = {key: profile[key] for key in profile_fields}
    expected_agent = dict(backend=backend, launcher=[backend], **expected_profile)
    agent = parsed.get('agent', {})
    agent_fields = {'roles', 'native'} if backend == 'pi' else {'roles'}
    # The base launch stays pinned; role declarations use the core contract below.
    if (not isinstance(agent, dict)
            or {key: value for key, value in agent.items() if key not in agent_fields} != expected_agent
            or parsed.get('permissions') != profile['native_permissions']):
        raise ValueError('framework template differs from the exact Backend profile or permissions')
    execution = parsed['executor']['config']['configuration']
    if (execution.get('deadline_epoch') != bindings['DEADLINE_EPOCH']
            or execution.get('python_argv') != shape['argv']
            or execution.get('runner_mode', 'python') != shape['runtime']):
        raise ValueError('framework experiment deadline or original task runtime differs')
    declaration = research_config.from_document(parsed, base=private)
    if backend == 'codex' and declaration.get('resume_policy') is not None:
        # Batch templates pin the bare codex launcher. Only default recovery
        # resolves it to the absolute executable required by the controller.
        raise ValueError('The standard batch Codex launcher requires default resume settings')
    if backend == 'pi' and 'resume_policy' not in declaration:
        from scidiscovery.research_loop import native_recovery
        declaration['resume_policy'] = dict(backends.provider(backend).resume_policy_defaults(),
            automatic_recovery=native_recovery.policy({}))
    normalized = research_config.normalize(declaration, default_resume=backend != 'pi')
    settings = dict(native_backend=normalized['native_backend'],
        native_launcher_argv=normalized['launcher'], native_options=normalized['native_options'])
    permissions = backends.permission_summary(settings)
    role_profiles = {role: profiles.selected(normalized, role) for role in profiles.ROLES}
    normalized_roles_full = profiles.normalize(
        normalized.get('role_profiles') or {},
        dict(model=normalized['model'], reasoning_effort=normalized.get('reasoning_effort'),
             service_tier=normalized.get('service_tier'), native_backend=backend),
        normalized.get('worker_profiles'),
        (normalized.get('skills') or {}).get('sets'))
    role_backends = {role: row.get('backend', backend) for role, row in normalized_roles_full.items()}
    role_launchers = {
        role: row.get('launcher') or (normalized['launcher'] if role_backends[role] == backend
            else backends.provider(role_backends[role]).default_launcher())
        for role, row in normalized_roles_full.items()}
    research_codex = backend == 'codex'
    native_homes = [] if research_codex else [backend]
    for role, row in normalized_roles_full.items():
        name = role_backends[role]
        if name == 'codex' or row.get('subagents') is True:
            adapter = backends.selected(dict(native_backend=name,
                native_launcher_argv=role_launchers[role]))
            if row.get('subagents') is True and adapter.subagent_capability()['status'] == 'unsupported':
                raise ValueError(f'Native subagents are unsupported by the selected Backend for {role}')
            if name == 'codex' and adapter.standard:
                research_codex = True
                continue
        if name != 'protocol' and name not in native_homes:
            native_homes.append(name)
    worker_subagents = normalized_roles_full['W'].get('subagents',
        normalized['native_options']['subagents'])
    expected_options = {**agent.get('native', {}), **profile['native_permissions']}
    if (normalized['native_backend'] != backend
            or {key: normalized[key] for key in expected_profile} != expected_profile
            or type(worker_subagents) is not bool
            or normalized['native_options'] != expected_options
            or permissions['requested'] != profile['native_permissions']
            or (backend == 'codex' and permissions['effective'] != profile['native_permissions'])
            or normalized['max_seconds'] != budget['max_seconds'] - config.agent.kwargs['closeout_seconds']
            or normalized['max_tokens'] != budget['max_tokens']):
        raise ValueError('framework normalized profile, permissions or shared budget differs')
    return dict(backend=backend, role_backends=role_backends, role_launchers=role_launchers,
        native_homes=native_homes, research_codex=research_codex,
        profile=expected_profile, role_profiles=role_profiles,
        permissions=permissions, worker_subagents=worker_subagents,
        budget={key: normalized[key] for key in ('max_seconds', 'max_tokens', 'max_steps')},
        runtime_total_seconds=budget['max_seconds'],
        closeout_seconds=config.agent.kwargs['closeout_seconds'],
        closeout_a_seconds=parsed['delivery']['closeout_a']['max_seconds'],
        node_targets=normalized.get('node_budget_policy'), resume_policy=normalized.get('resume_policy'),
        supervision_policy=normalized.get('supervision_policy'),
        worker_fragment_policy=normalized.get('worker_fragment_policy'),
        experiment_runtime=shape['runtime'], experiment_argv=shape['argv'],
        scientific_model_started=False, scientific_model_qualified=False)


def load_plan(path):
    """Read original bindings once; plan mode has no subprocess or launch effects."""
    document = read_json(path)
    deferred = document.get('defer_verification', False)
    if type(deferred) is not bool:
        raise ValueError('defer_verification must be a boolean')
    forbid_work_probe = document.get('forbid_work_probe', False)
    if type(forbid_work_probe) is not bool or (forbid_work_probe and not deferred):
        raise ValueError('forbid_work_probe requires a deferred work config and a boolean value')
    profile, budget = document['profile'], document['budget']
    mode = document.get('mode', 'native')
    backend = profile.get('backend', 'codex')
    if (document['version'] != 1 or mode not in ('native', 'framework')
            or backend not in ('codex', 'pi') or (backend == 'pi' and mode != 'framework')):
        raise ValueError('unsupported batch profile')
    if backend == 'codex':
        if (profile['model'] != 'gpt-6.1-sol'
                or profile['reasoning_effort'] not in ('low', 'medium', 'high', 'xhigh')
                or profile['service_tier'] != 'default'):
            raise ValueError('unsupported batch profile')
    elif 'service_tier' in profile:
        raise ValueError('Pi does not support service_tier')
    if mode == 'native':
        if type(profile['ephemeral']) is not bool or profile['native_permissions'] != 'original_defaults':
            raise ValueError('unsupported native batch permissions')
    elif backend == 'codex' and profile['native_permissions'] != dict(workspace='workspace-write', network=False, web='disabled', subagents=False):
        raise ValueError('unsupported framework native permissions')
    for key in ('max_seconds', 'max_tokens'):
        value = budget[key]
        if value is None and key == 'max_tokens':
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError('budget requires a finite positive ' + key)
    accepted_sources = {}
    for source, digest in document['source_hashes'].items():
        original = Path(source).read_bytes()
        if hashlib.sha256(original).hexdigest() != digest:
            raise ValueError('pinned source changed: ' + source)
        accepted_sources[source] = original
    if mode == 'framework':
        runtime = Path(document['framework']['runtime_root'])
        if not runtime.is_absolute():
            raise ValueError('framework runtime root must be explicit and absolute')
        pythonpath = document['framework']['pythonpath']
        if (not isinstance(pythonpath, list) or len(pythonpath) < 2
                or any(not isinstance(path, str) or not Path(path).is_absolute()
                    or os.pathsep in path for path in pythonpath)
                or pythonpath[:2] != [str(runtime / 'src'), str(runtime / 'plugins/harbor_execution')]):
            raise ValueError('framework pythonpath must explicitly bind the pinned runtime and dependencies')
        # Older batch documents bind just the core and Harbor roots. The
        # extracted provider is a dependency from the same pinned runtime;
        # derive its path without rewriting those original documents or IDs.
        runtime_paths = list(pythonpath)
        sys.path[:0] = runtime_paths
        for module, relative in (
                ('scidiscovery.research_loop.cli', 'src/scidiscovery/research_loop/cli.py'),
                ('harbor_execution.harbor_agent', 'plugins/harbor_execution/harbor_execution/harbor_agent.py')):
            spec = util.find_spec(module)
            if spec is None or spec.origin is None or Path(spec.origin).resolve() != (runtime / relative).resolve():
                raise ValueError('framework import differs from the pinned runtime: ' + module)
        harbor_agent = import_module('harbor_execution.harbor_agent')
        docker_root = runtime / 'plugins/docker_execution'
        requires_docker = getattr(harbor_agent, 'DOCKER_EXECUTOR', None) is not None
        if requires_docker and not docker_root.is_dir():
            raise ValueError('pinned framework runtime is missing its Docker execution dependency')
        if docker_root.is_dir():
            runtime_paths = [*pythonpath[:2], str(docker_root),
                *(p for p in pythonpath[2:] if p != str(docker_root))]
            sys.path[:len(pythonpath)] = runtime_paths
            module = 'docker_execution.experiments'
            spec = util.find_spec(module)
            expected = runtime / 'plugins/docker_execution/docker_execution/experiments.py'
            if spec is None or spec.origin is None or Path(spec.origin).resolve() != expected.resolve():
                raise ValueError('framework import differs from the pinned runtime: ' + module)
        os.environ['PYTHONPATH'] = os.pathsep.join(runtime_paths)
        scid_argv = document['framework']['scid_argv']
        if (not isinstance(scid_argv, list) or not scid_argv or not Path(scid_argv[0]).is_absolute()
                or scid_argv[1:] != ['-B', '-m', 'scidiscovery.research_loop.cli']):
            raise ValueError('framework requires the explicit existing CLI interpreter')
    run_root = Path(document['run_root'])
    if not run_root.is_absolute():
        raise ValueError('run root must be explicit and absolute')
    run_root = run_root.resolve()
    document['run_root'] = str(run_root)
    jobs, names = [], set()
    for case in document['cases']:
        if 'worker_guidance' in case:
            if mode != 'framework':
                raise ValueError('worker_guidance requires framework mode')
            from .harbor_agent import validate_worker_guidance
            validate_worker_guidance(case['worker_guidance'])
        name = case['trial_name']
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', name) or name in names:
            raise ValueError('each trial requires a unique safe short name')
        names.add(name)
        task_path = Path(case['task_path'])
        for source, digest in case['public_source_hashes'].items():
            if hashlib.sha256((task_path / source).read_bytes()).hexdigest() != digest:
                raise ValueError('public original changed: ' + str(task_path / source))
        task = TaskConfig.model_validate(tomllib.loads((task_path / 'task.toml').read_text()))
        if task.verifier.environment_mode.value != 'separate' or task.verifier.environment is None or task.steps:
            raise ValueError('expected an original single-step separate verifier')
        if task.environment.docker_image or task.verifier.environment.docker_image:
            raise ValueError('task original unexpectedly supplies a prebuilt image')
        paths = TaskPaths(task_path)
        verifier = resolve_verifier_environment_definition(task, paths)
        if verifier is None or not verifier.bundled_tests or verifier.directory != paths.tests_dir:
            raise ValueError('original separate bundled verifier definition changed')
        case_root = (run_root / case['id']).resolve()
        if mode == 'native':
            agent = dict(import_path='harbor_execution.native_agent:NativeCodexHarborAgent',
                kwargs=dict(**budget, codex_command='codex', native_version=profile.get('native_version'),
                    service_tier_config=profile['service_tier'], ephemeral=profile['ephemeral'],
                    reasoning_effort=profile['reasoning_effort'], command_mode='shell'))
        else:
            from .harbor_agent import MAX_STATUS_BYTES, closeout_reservation
            template_path = case['config_template']
            if not Path(template_path).is_absolute() or template_path not in accepted_sources:
                raise ValueError('framework template requires an exact absolute source pin')
            if len(accepted_sources[template_path]) > MAX_STATUS_BYTES:
                raise ValueError('configuration template exceeds its read bound')
            template = accepted_sources[template_path].decode('utf-8')
            agent = dict(import_path='harbor_execution.harbor_agent:SciDiscoveryHarborAgent',
                kwargs=dict(config_template=template_path, config_template_text=template, task_profile=case['id'],
                    scid_argv=scid_argv, max_seconds=budget['max_seconds'], poll_seconds=5,
                    closeout_seconds=closeout_reservation(budget['max_seconds'])))
            if 'worker_guidance' in case:
                agent['kwargs']['worker_guidance'] = case['worker_guidance']
        config = TrialConfig.model_validate(dict(task=dict(path=str(task_path)),
            trial_name=name, trials_dir=str(case_root / 'trials'),
            agent=dict(**agent, model_name=profile['model'], skip_model_parsing=True,
                override_timeout_sec=budget['max_seconds'] + 120),
            environment=dict(type='docker'), verifier=dict(disable=deferred)))
        contract = framework_configuration(document, case, config, template) if mode == 'framework' else None
        verifier_session = Trial._separate_verifier_session_id(SimpleNamespace(config=config), 'trial')
        if mode == 'framework':
            validate_launch_contract(config, task.model_dump(mode='json'), trial_name=name,
                sessions=(name + '__env', verifier_session), research_seconds=contract['budget']['max_seconds'],
                runtime_total_seconds=budget['max_seconds'],
                harbor_seconds=config.agent.override_timeout_sec, verifier_seconds=task.verifier.timeout_sec)
        roles = {}
        for session, cfg, directory, image, sidecar in (
            (name + '__env', task.environment, paths.environment_dir, case['environment_id'], None),
            (verifier_session, verifier.config, verifier.directory, case['verifier_id'], document['sidecar_image'])):
            if not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
                raise ValueError('each cached role needs a complete image ID')
            roles[session] = dict(environment_dir=directory, declared_config=cfg.model_dump(mode='json'),
                original_config=effective_constructor_config(cfg, config.environment),
                image=image, sidecar_image=sidecar)
        jobs.append(dict(group=mode, case=case['id'], trial_name=name, case_root=str(case_root),
            config_path=str(case_root / 'trial.json'), result_path=str(case_root / 'trials' / name / 'result.json'),
            stdout_log=str(run_root / 'operator.log'), **budget,
            config=config, roles=roles, artifacts=task.artifacts,
            overlap_score_resources=bounded_score_resources(roles[verifier_session]['original_config']) if deferred else None,
            forbid_work_probe=forbid_work_probe,
            verifier_seconds=task.verifier.timeout_sec, framework_contract=contract,
            defer_verification=deferred, batch_config_path=str(Path(path).resolve()),
            work_source_hashes=document['source_hashes'],
            original_inputs={str(Path(path).resolve()): hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                **{str(task_path / source): digest for source, digest in case['public_source_hashes'].items()}}))
    if not jobs:
        raise ValueError('batch must declare explicit cases')
    return document, jobs


def native_home_blockers(backend='codex', *, research=False):
    """Metadata only. Never create a write probe or substitute a native home."""
    if backend == 'pi':
        from scidiscovery.research_loop.pi_namespace import agent_directory
        home = agent_directory()
        label = 'original native Pi agent directory'
    elif backend == 'codex' and research:
        from scidiscovery.research_loop import session_store
        home = session_store.codex_home(session_store.directory())
        label = 'research CODEX_HOME'
    elif backend == 'codex':
        home = Path(os.environ.get('CODEX_HOME') or str(Path.home() / '.codex'))
        label = 'original native CODEX_HOME'
    else:
        raise ValueError('unsupported batch backend')
    exists = home.is_dir()
    if research and not exists:
        return ['Missing research CODEX_HOME. Run scid-research codex-login in the launching host terminal.']
    if not exists or not os.access(home, os.W_OK) or os.statvfs(home).f_flag & os.ST_RDONLY:
        return [label + ' must be writable in the launching host terminal: ' + str(home)]
    return []


async def project_resources(session):
    value = {}
    for kind, args in (('containers', ['container', 'ls', '--all', '--quiet', '--no-trunc']),
                       ('networks', ['network', 'ls', '--quiet']), ('volumes', ['volume', 'ls', '--quiet'])):
        raw = await command(['docker', *args, '--filter', 'label=com.docker.compose.project=' + session], timeout=15)
        value[kind] = raw.decode().split()
    return value


async def preflight(document, jobs, *, check_native_home=True):
    required_backends = []
    research_codex = False
    launchers = []
    for job in jobs:
        contract = job.get('framework_contract') or {}
        if contract:
            launchers.extend(argv[0] for argv in contract['role_launchers'].values())
            required_backends.extend(contract['native_homes'])
            research_codex |= contract['research_codex']
        else:
            launchers.append('codex')
            required_backends.append('codex')
    blockers = []
    remaining = []
    if check_native_home:
        for backend in dict.fromkeys(required_backends):
            blockers.extend(native_home_blockers(backend))
        if research_codex:
            blockers.extend(native_home_blockers('codex', research=True))
    else:
        if required_backends:
            remaining.append('original_native_home_writable')
        if research_codex:
            remaining.append('research_codex_home_writable')
    scope = dict(ready_scope='launch_preflight' if check_native_home else 'metadata_preflight',
        native_home_checked=check_native_home, remaining_launch_prerequisites=remaining,
        no_model_or_container_started=True, scientific_model_qualified=False)
    if not blockers and check_native_home and sys.platform == 'darwin' and any(job.get('framework_contract') for job in jobs):
        from scidiscovery.research_loop import generic_delivery
        try:
            await command([sys.executable, '-I', '-B', '-S', generic_delivery.__file__, '--probe'], timeout=10)
        except (OSError, RuntimeError, TimeoutError) as error:
            blockers.append(f'Cannot isolate local framework delivery: {error}')
    if blockers:
        return dict(**scope, ready=False, launch_ready=False, blockers=blockers)
    if not supported_host(version('harbor')) or list(DockerEnvironment.runtime().engine) != ['docker']:
        raise RuntimeError('Harbor 0.25.0 with Docker on Linux or macOS is required')
    for name in dict.fromkeys([*launchers, 'docker']):
        if not shutil.which(name):
            raise RuntimeError('original launcher must exist: ' + name)
    if CACHED_COMPOSE.read_text() != CACHED_COMPOSE_TEXT:
        raise RuntimeError('shared cached Compose changed')
    if document['kernel_probe_image'] != DockerEnvironment._EGRESS_CONTROL_KERNEL_PROBE_IMAGE:
        raise RuntimeError('original cached kernel probe binding changed')
    images = sorted({role['image'] for job in jobs for role in job['roles'].values()} |
                    {document['sidecar_image'], DockerEnvironment._EGRESS_CONTROL_KERNEL_PROBE_IMAGE})
    observed = {}
    for image in images:
        metadata = json.loads(await command(['docker', 'image', 'inspect', image], timeout=15))
        expected_id = document['kernel_probe_id'] if image == document['kernel_probe_image'] else image
        if len(metadata) != 1 or metadata[0]['Id'] != expected_id:
            raise RuntimeError('cached image unavailable or changed: ' + image)
        observed[image] = metadata[0]['Id']
    for job in jobs:
        root = Path(job['case_root'])
        original_paths = [root / 'launch.json', root / 'trials']
        if job['group'] == 'native':
            config = job['config']
            original_paths.append(native_workspace(Path(config.trials_dir) / config.trial_name / 'agent'))
        for path in original_paths:
            if path.exists():
                blockers.append('original state requires reconciliation: ' + str(path))
        for session in job['roles']:
            resources = await project_resources(session)
            if any(resources.values()):
                blockers.append('exact project already has resources: ' + session)
    if (Path(document['run_root']) / 'launch.json').exists():
        blockers.append('batch already claimed; reconcile original calls without replay')
    return dict(**scope, ready=not blockers, launch_ready=not blockers and check_native_home,
                blockers=blockers, cached_images=observed)


def bind_artifact_receipt(trial, job):
    """Observe declared retained originals at Harbor's existing upload boundary."""
    handler = trial._artifact_handler
    original = handler.upload_artifacts
    receipt_path = Path(job['case_root']) / 'artifact-upload.json'
    verifier_session = trial._separate_verifier_session_id('trial')
    async def upload(target_env, artifacts_dir, *, source_artifacts_dir,
                     target_artifacts_dir, artifacts=None):
        if target_env.session_id != verifier_session:
            raise RuntimeError('artifact upload target differs from the exact verifier')
        entries = []
        for declared in job['artifacts']:
            artifact = ArtifactConfig(source=declared) if isinstance(declared, str) else declared
            retained = artifact_host_path(artifacts_dir, artifact)
            entry = dict(source=artifact.source, retained_path=str(retained), size_bytes=None, sha256=None)
            if retained.is_symlink():
                entry['status'] = 'symlink_not_hashed'
            elif retained.is_file():
                with retained.open('rb') as stream:
                    entry.update(size_bytes=os.fstat(stream.fileno()).st_size,
                        sha256=sha256_hexdigest(stream), status='retained_regular_file')
            elif retained.is_dir():
                entry['status'] = 'retained_directory'
            else:
                entry['status'] = 'missing' if not retained.exists() else 'not_a_regular_file'
            if job.get('score'):
                from .deferred_verification import (
                    artifact_identity, is_verified_empty_materialization, OriginalChangedError)
                entry['identity'] = artifact_identity(retained)
                sealed = next(item for item in job['source_seal']['artifacts']
                    if item['declaration'] == artifact.model_dump(mode='json'))
                expected = sealed['identity']
                if entry['identity'] != expected:
                    if not is_verified_empty_materialization(job['source_seal'], sealed, entry['identity']):
                        raise OriginalChangedError('seeded delivery differs before original upload: ' + artifact.source)
                    entry.update(original_identity=expected, materialization='verified_manifest_empty_directory')
            entries.append(entry)
        receipt = dict(trial_id=str(trial.id), target_session=verifier_session,
            status='claimed_before_original_upload', entries=entries, receiver_hash_checked=False)
        with receipt_path.open('x') as output:
            json.dump(receipt, output, indent=2)
        try:
            result = await original(target_env, artifacts_dir,
                source_artifacts_dir=source_artifacts_dir, target_artifacts_dir=target_artifacts_dir,
                artifacts=artifacts)
        except BaseException as error:
            receipt.update(status='original_upload_raised', exception_type=type(error).__name__)
            write_json(receipt_path, receipt)
            raise
        receipt['status'] = 'original_upload_returned'
        write_json(receipt_path, receipt)
        return result
    handler.upload_artifacts = upload
    return original


async def launch_case(job):
    root, config, roles = Path(job['case_root']), job['config'], job['roles']
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / 'launch.json').open('x') as stream:
        json.dump(dict(claimed_at=time.time(), trial_name=job['trial_name'],
            original_call='Harbor Trial.create then Trial.run exactly once',
            no_automatic_retry=True, no_automatic_resubmission=True), stream, indent=2)
    write_json(job['config_path'], json.loads(config.model_dump_json()))
    original_start, original_stop = DockerEnvironment.start, DockerEnvironment.stop
    bindings, owned, stopped, probes = {}, {}, set(), []
    publish = lambda value: write_json(root / 'cached-image-bindings.json', value)
    async def start(environment, force_build):
        session = environment.session_id
        if job.get('score') and session != tuple(roles)[1]:
            raise RuntimeError('deferred scoring permits only the exact separate verifier')
        if session not in roles or id(environment) in owned:
            raise RuntimeError('unbound or repeated environment start; reconcile without retry')
        for pending in roles.keys() - {item.session_id for item in owned.values()}:
            if any((await project_resources(pending)).values()):
                raise RuntimeError('project appeared before dispatch; no cleanup authority')
        write_json(root / ('dispatch-' + session + '.json'), dict(session=session, claimed_at=time.time()))
        owned[id(environment)] = environment
        return await start_cached_environment(environment, force_build, original_start=original_start,
            expected_sessions=tuple(roles), **roles[session], cached_compose_text=CACHED_COMPOSE_TEXT,
            bindings=bindings, publish_binding=publish)
    async def stop(environment, delete):
        if id(environment) not in owned or id(environment) in stopped:
            return None
        value = await original_stop(environment, delete=delete)
        stopped.add(id(environment))
        return value
    DockerEnvironment.start, DockerEnvironment.stop = start, stop
    trial, result, original_upload, caught = None, None, None, None
    started = time.monotonic()
    try:
        with cached_constructor_identity(roles, probe_records=probes,
                forbid_probe=job.get('forbid_work_probe', False) and not job.get('score'),
                publish_probe=lambda value: write_json(root / 'kernel-probe.json', value)):
            trial = await Trial.create(config)
            if not job.get('score') and (trial.agent_environment.session_id != next(iter(roles))
                    or trial.agent_timeout_sec != config.agent.override_timeout_sec):
                raise RuntimeError('actual Harbor environment identity or budget differs')
            if job.get('score'):
                from .deferred_verification import bind_regrade_source
                bind_regrade_source(trial, job)
            elif job['group'] == 'framework':
                validate_runtime_contract(trial, sessions=tuple(roles),
                    harbor_seconds=config.agent.override_timeout_sec, verifier_seconds=job['verifier_seconds'])
            write_json(root / 'original-call.json', dict(trial_id=str(trial.id), trial_name=job['trial_name'],
                result_path=str(trial.paths.result_path), status='claimed_before_Trial.run',
                artifact_declarations=[item if isinstance(item, str) else item.model_dump(mode='json')
                    for item in job['artifacts']], verifier_seconds=job['verifier_seconds']))
            original_upload = bind_artifact_receipt(trial, job)
            result = await trial.run()
    except BaseException as error:
        caught = error
        raise
    finally:
        if original_upload is not None:
            trial._artifact_handler.upload_artifacts = original_upload
        async def cleanup():
            errors = []
            for environment in owned.values():
                try:
                    await stop(environment, True)
                except Exception as error:
                    errors.append(dict(session=environment.session_id, phase='stop',
                        exception_type=type(error).__name__, exception_message=str(error)))
            remaining = {}
            observation_error = None
            for session in roles:
                try:
                    remaining[session] = await project_resources(session)
                except Exception as error:
                    observation_error = observation_error or error
                    errors.append(dict(session=session, phase='project_resources',
                        exception_type=type(error).__name__, exception_message=str(error)))
            clean = not errors and not any(any(value.values()) for value in remaining.values())
            clean = confirm_kernel_probe_cleanup(probes) and clean
            write_json(root / 'cleanup.json', dict(cleanup_confirmed=clean,
                remaining=remaining, errors=errors, owned_projects=[env.session_id for env in owned.values()]))
            if observation_error is not None:
                raise observation_error
            return clean
        try:
            clean = await finish_cleanup(cleanup())
            if not clean:
                err = RuntimeError('exact cleanup unconfirmed; reconcile original call without retry')
                err.cleanup_confirmed = False
                raise err
        except BaseException as error:
            if isinstance(caught, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                error.outer_interrupted = True
            elif isinstance(caught, Exception) and isinstance(error, Exception):
                caught.cleanup_confirmed = False
                caught.cleanup_error = error
                raise caught from error
            raise
        finally:
            DockerEnvironment.start, DockerEnvironment.stop = original_start, original_stop
        if caught is not None:
            try:
                caught.cleanup_confirmed = True
            except AttributeError:
                pass
    terminal = dict(returncode=0 if result is not None else None, runner_seconds=time.monotonic() - started,
        outer_interrupted=False)
    if job.get('defer_verification') and not job.get('score'):
        from .deferred_verification import seal_work
        try:
            seal_work(job, terminal)
        except Exception as error:
            error.cleanup_confirmed = True
            raise
    return terminal


def _job_conflict_keys(job):
    return {'case_root:' + str(Path(job['case_root']).resolve()),
        *('session:' + session for session in job['roles'])}


def _experiment_admission(runtime):
    """Advertise optional admission only for a complete, pinned implementation."""
    for module, base, version in (
            ('harbor_execution.harbor_agent', 'plugins/harbor_execution', 1),
            ('scidiscovery.research_loop.experiments', 'src', 2),
            ('scidiscovery.research_loop.worker_execution_bridge', 'src', 2),
            ('docker_execution.config', 'plugins/docker_execution', 1),
            ('docker_execution.experiments', 'plugins/docker_execution', 1),
            ('docker_execution.pool_client', 'plugins/docker_execution', 2)):
        expected = runtime / base / (module.replace('.', '/') + '.py')
        if not expected.is_file():
            return None
        try:
            spec = util.find_spec(module)
            if spec is None or not spec.origin or Path(spec.origin).resolve() != expected.resolve():
                return None
            component = import_module(module)
        except ImportError:
            return None
        if getattr(component, 'EXPERIMENT_ADMISSION_VERSION', None) != version:
            return None
    return 2


async def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--plan', action='store_true')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--score', action='store_true')
    parser.add_argument('--bounded-score', action='store_true',
        help='with --score, cap verifier plus auxiliaries to 4 CPU and 4096 MiB')
    parser.add_argument('--case', help='exact case ID for a single deferred score call')
    args = parser.parse_args(argv)
    if args.bounded_score and not args.score:
        parser.error('--bounded-score requires --score')
    if args.score:
        if args.plan or args.check or not args.case:
            parser.error('--score requires --case and cannot combine with --plan or --check')
        from .deferred_verification import score_case
        loop, current = asyncio.get_running_loop(), asyncio.current_task()
        loop.add_signal_handler(signal.SIGTERM, current.cancel)
        try:
            return await score_case(args.config, args.case, launch_case, bounded_score=args.bounded_score)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
    if args.case:
        parser.error('--case requires --score; prepare a one-case work config for concurrent processes')
    document, jobs = load_plan(args.config)
    if args.plan:
        admission = (_experiment_admission(Path(document['framework']['runtime_root']))
                     if document.get('mode') == 'framework' else None)
        print(json.dumps(dict(profile=document['profile'], budget=document['budget'],
            jobs=[{**{key: value for key, value in job.items() if key not in ('config', 'roles')},
                'config': json.loads(job['config'].model_dump_json()),
                'experiment_admission': admission if job['group'] == 'framework' else None,
                'role_resources': {session: role['original_config'] for session, role in job['roles'].items()}}
                for job in jobs]), indent=2, default=str))
        return 0
    checked = await preflight(document, jobs,
        check_native_home=not (args.check and document.get('mode') == 'framework'))
    if args.check or not checked['ready']:
        print(json.dumps(checked, indent=2))
        return 0 if checked['ready'] else 2
    root = Path(document['run_root'])
    with (root / 'launch.json').open('x') as stream:
        json.dump(dict(claimed_at=time.time(), config=str(args.config.resolve()),
            order=[job['trial_name'] for job in jobs], preflight=checked,
            no_automatic_retry=True, no_automatic_resubmission=True), stream, indent=2)
    rows = [initial_row(job) for job in jobs]
    publish_summary(root, rows)
    loop, current = asyncio.get_running_loop(), asyncio.current_task()
    sigterm_received = False
    def _on_sigterm():
        nonlocal sigterm_received
        sigterm_received = True
        current.cancel()
    loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
    uncleaned_resources: set[str] = set()
    try:
        for index, job in enumerate(jobs):
            case_root = Path(job['case_root'])
            overlapping = sorted(_job_conflict_keys(job) & uncleaned_resources)
            if overlapping:
                row = initial_row(job)
                row.update(status='infra_error', infra_exception=[dict(
                    exception_type='ResourceConflictError',
                    exception_message='uncleaned prior case shares resource: ' + ', '.join(overlapping))])
                if not (case_root / 'launch.json').exists() and not (case_root / 'launcher-terminal.json').exists():
                    case_root.mkdir(mode=0o700, exist_ok=True)
                    write_json(case_root / 'launcher-terminal.json', dict(returncode=None, outer_interrupted=False))
                rows[index] = row
                publish_summary(root, rows)
                print('Completed ' + job['case'] + ': ' + row['status'], flush=True)
                continue
            rows[index]['status'] = 'running'
            publish_summary(root, rows)
            print('Starting ' + job['trial_name'], flush=True)
            try:
                terminal = await launch_case(job)
                row = summarize(job, terminal)
            except BaseException as error:
                outer = (isinstance(error, (asyncio.CancelledError, KeyboardInterrupt, SystemExit))
                    or (current.cancelling() > 0 if hasattr(current, 'cancelling') else
                        bool(getattr(current, '_must_cancel', False) or sigterm_received))
                    or getattr(error, 'outer_interrupted', False))
                terminal = dict(returncode=None, outer_interrupted=outer)
                row = initial_row(job)
                row.update(status='infra_error', infra_exception=infrastructure_errors(error))
                case_root.mkdir(mode=0o700, exist_ok=True)
                terminal_path = case_root / 'launcher-terminal.json'
                if outer or not terminal_path.exists():
                    write_json(terminal_path, terminal)
                rows[index] = row
                publish_summary(root, rows)
                if outer:
                    raise
                if getattr(error, 'cleanup_confirmed', False) is not True:
                    uncleaned_resources |= _job_conflict_keys(job)
                print('Completed ' + job['case'] + ': ' + row['status'], flush=True)
                continue
            write_json(case_root / 'launcher-terminal.json', terminal)
            rows[index] = row
            publish_summary(root, rows)
            print('Completed ' + job['case'] + ': ' + row['status'], flush=True)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
    return 0 if all(item['status'] in ('graded', 'awaiting_verification') for item in rows) else 1


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
