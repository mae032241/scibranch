"""Operator-only seals and once-only replay of explicit Harbor deliveries."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from types import MethodType, SimpleNamespace

from harbor.models.trial.config import ArtifactConfig, TrialConfig
from harbor.trial.artifact_handler import artifact_host_path
from harbor.trial.trial import Trial

from . import supported_host
from .batch_summary import (infrastructure_errors, initial_row, publish_summary, read_json,
    retain_original_work, summarize, write_json)


class OriginalMissingError(ValueError):
    pass


class OriginalChangedError(ValueError):
    pass


def sha256_hexdigest(stream):
    if hasattr(hashlib, 'file_digest'):
        return hashlib.file_digest(stream, 'sha256').hexdigest()
    digest = hashlib.sha256()
    while chunk := stream.read(65536):
        digest.update(chunk)
    return digest.hexdigest()


def file_identity(path):
    path = Path(path)
    if path.is_symlink():
        raise OriginalChangedError('original is a symlink: ' + str(path))
    if path.exists() and not path.is_file():
        raise OriginalChangedError('original is no longer a regular file: ' + str(path))
    try:
        with path.open('rb') as stream:
            return dict(size_bytes=os.fstat(stream.fileno()).st_size,
                sha256=sha256_hexdigest(stream))
    except FileNotFoundError as error:
        raise OriginalMissingError('original is missing: ' + str(path)) from error


def artifact_identity(path):
    """Hash only this exact declared delivery, including directory membership.

    This is deliberately not source discovery: recursion is confined to one
    declared artifact. Links and special files are retained as an explicit
    unscorable observation, never followed into another tree.
    """
    path = Path(path)
    if path.is_symlink():
        return dict(kind='symlink', scorable=False)
    if path.is_file():
        return dict(kind='file', scorable=True, **file_identity(path))
    if not path.exists():
        return dict(kind='missing', scorable=False)
    if not path.is_dir():
        return dict(kind='special', scorable=False)
    entries = []
    def visit(directory):
        for child in sorted(directory.iterdir()):
            name = child.relative_to(path).as_posix()
            if child.is_symlink():
                entries.append(dict(path=name, kind='symlink'))
            elif child.is_dir():
                entries.append(dict(path=name, kind='directory'))
                visit(child)
            elif child.is_file():
                entries.append(dict(path=name, kind='file', **file_identity(child)))
            else:
                entries.append(dict(path=name, kind='special'))
    visit(path)
    return dict(kind='directory', entries=entries,
        scorable=all(entry['kind'] in ('file', 'directory') for entry in entries))


def declarations(artifacts):
    result = [ArtifactConfig(source=item) if isinstance(item, str) else item for item in artifacts]
    if not any(item.source.rstrip('/') == '/logs/artifacts' for item in result):
        result.append(ArtifactConfig(source='/logs/artifacts'))
    return result


def retained_entries(source, artifacts):
    return [dict(declaration=artifact.model_dump(mode='json'),
        retained_path=str(artifact_host_path(source / 'artifacts', artifact)),
        identity=artifact_identity(artifact_host_path(source / 'artifacts', artifact)))
        for artifact in declarations(artifacts)]


def seal_work(job, terminal):
    root, source = Path(job['case_root']), Path(job['result_path']).parent
    result = read_json(job['result_path'])
    call = read_json(root / 'original-call.json')
    cleanup = read_json(root / 'cleanup.json')
    if (not result.get('finished_at') or result.get('trial_name') != job['trial_name']
            or str(result.get('id')) != call['trial_id'] or not cleanup.get('cleanup_confirmed')):
        raise ValueError('deferred work lacks a completed exact original and confirmed cleanup')
    if result.get('verifier_result') is not None or not job['config'].verifier.disable:
        raise ValueError('deferred work unexpectedly ran verification')
    records = [root / name for name in ('trial.json', 'original-call.json', 'cleanup.json')]
    records += [source / name for name in ('config.json', 'result.json', 'artifacts/manifest.json')]
    records.append(Path(job['config'].task.path) / 'task.toml')
    files = {str(path): file_identity(path) for path in records}
    # Admission and host usage are work evidence too. Freeze their exact bytes
    # or their observed absence; a later verifier cannot replace those facts.
    observations = {}
    for path in (source / 'agent/native-codex/task-first-ready.json',
            source / 'agent/scidiscovery-host/final-status.json'):
        if path.exists() or path.is_symlink():
            files[str(path)] = file_identity(path)
        else:
            observations[str(path)] = dict(kind='missing', scorable=False)
    for path, digest in job['original_inputs'].items():
        observed = file_identity(path)
        if observed['sha256'] != digest:
            raise OriginalChangedError('original input changed: ' + path)
        files[path] = observed
    seal = dict(version=2, original_trial_id=call['trial_id'], original_trial_name=job['trial_name'],
        batch_config_path=job['batch_config_path'], case=job['case'],
        work_source_hashes=job['work_source_hashes'],
        original_result=job['result_path'], original_cleanup=str(root / 'cleanup.json'),
        files=files, work_observations=observations, work_terminal=terminal,
        original_work=summarize(job, terminal), artifacts=retained_entries(source, job['artifacts']),
        manifest=read_json(source / 'artifacts/manifest.json'),
        config=json.loads(job['config'].model_dump_json()),
        roles={session: {**role, 'environment_dir': str(role['environment_dir'])}
            for session, role in job['roles'].items()},
        job={key: job[key] for key in ('group', 'case', 'trial_name', 'case_root', 'config_path',
            'result_path', 'stdout_log', 'max_seconds', 'max_tokens', 'verifier_seconds')})
    with (root / 'deferred-seal.json').open('x') as stream:
        json.dump(seal, stream, indent=2)
    return seal


def validate_originals(seal):
    for path, expected in seal['files'].items():
        if file_identity(path) != expected:
            raise OriginalChangedError('original bytes changed: ' + path)
    for path, expected in seal.get('work_observations', {}).items():
        if artifact_identity(path) != expected:
            raise OriginalChangedError('original work observation changed: ' + path)
    for artifact in seal['artifacts']:
        if artifact_identity(artifact['retained_path']) != artifact['identity']:
            raise OriginalChangedError('original delivery changed: ' + artifact['retained_path'])


def original_work_summary(seal):
    if 'original_work' in seal:
        return seal['original_work']
    # Compatibility: only consult exact originals whose identities were frozen
    # by the old seal. In particular, never invent a zero launcher return code
    # or treat an unfrozen admission record as present or absent.
    source = Path(seal['original_result']).parent
    records = {'result': read_json(seal['original_result'])}
    for key, path in (('native_ready', source / 'agent/native-codex/task-first-ready.json'),
            ('framework_status', source / 'agent/scidiscovery-host/final-status.json')):
        if str(path) in seal['files']:
            records[key] = read_json(path)
    terminal_path = str(Path(seal['job']['case_root']) / 'launcher-terminal.json')
    terminal = read_json(terminal_path) if terminal_path in seal['files'] else None
    return summarize(dict(seal['job'], defer_verification=True), terminal, records=records)


def is_verified_empty_materialization(seal, item, observed):
    """Accept only Harbor's exact manifest-declared missing-directory replay."""
    from harbor.constants import MAIN_SERVICE_NAME
    from harbor.models.task.artifacts import effective_artifact_service

    if (item['identity'] != dict(kind='missing', scorable=False)
            or observed != dict(kind='directory', entries=[], scorable=True)):
        return False
    artifact = ArtifactConfig(**item['declaration'])
    destination = Path(item['retained_path']).relative_to(Path(seal['original_result']).parent).as_posix()
    matching = [entry for entry in seal['manifest']
        if entry['source'].rstrip('/') == artifact.source.rstrip('/')
        and (entry.get('service') or MAIN_SERVICE_NAME) == effective_artifact_service(artifact)
        and entry['destination'] == destination]
    return bool(matching and matching[-1]['status'] == 'empty' and matching[-1]['type'] == 'directory')


def bind_regrade_source(trial, job):
    """Use Harbor's validation and tar transport on the accepted declared inputs."""
    from harbor.models.trial.artifact_manifest import ArtifactManifestEntry
    from harbor.trial.artifact_handler import copy_via_tar
    from harbor.trial.regrade import RegradeTrial

    if type(trial) is not RegradeTrial or trial.verifier_timeout_sec != job['verifier_seconds']:
        raise ValueError('expected the exact bounded single-step Harbor regrade')
    if trial._separate_verifier_session_id('trial') != tuple(job['roles'])[1]:
        raise ValueError('regrade verifier session differs from the exact cached binding')
    seal = job['source_seal']
    source = Path(seal['original_result']).parent
    entries = [ArtifactManifestEntry.model_validate(item) for item in seal['manifest']]
    observations = []
    by_path = {item['retained_path']: item['identity'] for item in seal['artifacts']}
    for index, entry in enumerate(entries):
        path = str(source / entry.destination)
        if (entry.source == '/logs/artifacts' and entry.destination == 'artifacts/logs/artifacts'
                and entry.status == 'ok' and entry.type == 'file'
                and by_path.get(path, {}).get('kind') == 'directory'
                and by_path[path]['scorable']):
            entries[index] = entry.model_copy(update=dict(type='directory'))
            observations.append(dict(source=entry.source, destination=entry.destination,
                recorded_type='file', observed_type='directory', source_record_modified=False))
    write_json(Path(job['case_root']) / 'replay-manifest-observation.json', observations)

    def validate_coverage(self):
        problems = self._artifact_coverage_problems(source_artifacts_dir=source / 'artifacts',
            source_record_dir=source, entries=entries,
            declared_artifacts=[*self.task.config.artifacts, *self.config.artifacts])
        self._raise_artifact_coverage_error(problems)

    def seed(self):
        # Regrade's default copies every agent log and artifact. Only these
        # explicitly sealed deliveries are verifier inputs; use Harbor's own
        # sanitized tar copy for them and retain source metadata in its result.
        for item in seal['artifacts']:
            artifact = ArtifactConfig(**item['declaration'])
            original = Path(item['retained_path'])
            target = artifact_host_path(self.paths.artifacts_dir, artifact)
            if artifact_identity(original) != item['identity']:
                raise OriginalChangedError('original delivery changed before seeding: ' + str(original))
            if item['identity']['kind'] == 'missing':
                continue  # Harbor coverage owns the honest empty/failed decision.
            if not item['identity']['scorable']:
                raise ValueError('declared delivery contains unsupported links or special files: ' + artifact.source)
            target.parent.mkdir(parents=True, exist_ok=True)
            refused = copy_via_tar(original, target.parent)
            if refused or artifact_identity(target) != item['identity']:
                raise OriginalChangedError('Harbor tar transport did not retain exact declared delivery: ' + artifact.source)
        self._materialize_empty_artifacts(target_artifacts_dir=self.paths.artifacts_dir,
            entries=entries, declared_artifacts=[*self.task.config.artifacts, *self.config.artifacts])

    trial._validate_artifact_coverage = MethodType(validate_coverage, trial)
    trial._seed_from_source = MethodType(seed, trial)


async def score_case(config_path, case_id, launch, *, bounded_score=False):
    """One score claim per exact original; no agent/home/framework preflight."""
    from harbor.models.trial.config import SourceTrialConfig
    from . import batch
    from .cached_image import CACHED_COMPOSE, CACHED_COMPOSE_TEXT, bounded_score_resources

    document = read_json(config_path)
    if document.get('defer_verification') is not True:
        raise ValueError('--score requires the exact deferred work config')
    cases = [case for case in document['cases'] if case['id'] == case_id]
    if len(cases) != 1:
        raise ValueError('--case must identify exactly one original job')
    original_root = Path(document['run_root']) / case_id
    with (original_root / 'score-claim.json').open('x') as stream:
        json.dump(dict(claimed_at=time.time(), config=str(Path(config_path).resolve()), case=case_id,
            no_automatic_retry=True, no_automatic_resubmission=True), stream, indent=2)
    root = original_root / 'score'
    root.mkdir(mode=0o700, exist_ok=False)
    receipt = dict(case=case_id, status='claimed_before_validation', external_dispatch=False,
        original_seal=str(original_root / 'deferred-seal.json'), native_agent_started=False,
        bounded_score_requested=bounded_score,
        no_automatic_retry=True, no_automatic_resubmission=True)
    write_json(root / 'score-receipt.json', receipt)
    job, terminal, work = None, None, None
    try:
        try:
            seal = read_json(original_root / 'deferred-seal.json')
        except FileNotFoundError as error:
            raise OriginalMissingError('original deferred seal is missing') from error
        if (seal['batch_config_path'] != str(Path(config_path).resolve()) or seal['case'] != case_id
                or seal['original_trial_name'] != cases[0]['trial_name']):
            raise OriginalChangedError('score selection differs from the sealed exact original')
        validate_originals(seal)
        work = original_work_summary(seal)
        receipt['original_work'] = work
        original = TrialConfig.model_validate(seal['config'])
        name = 'score-' + hashlib.sha256((seal['original_trial_id'] + ':' + case_id).encode()).hexdigest()[:24]
        config = original.model_copy(deep=True, update=dict(trial_name=name, trials_dir=root / 'trials',
            verifier=original.verifier.model_copy(update=dict(disable=False)),
            source_trial=SourceTrialConfig(action='regrade', type='local',
                path=Path(seal['original_result']).parent, trial_id=seal['original_trial_id'])))
        sessions = (name + '__env', Trial._separate_verifier_session_id(SimpleNamespace(config=config), 'trial'))
        roles = {session: {**role, 'environment_dir': Path(role['environment_dir'])}
            for session, role in zip(sessions, seal['roles'].values(), strict=True)}
        if bounded_score:
            resources = bounded_score_resources(roles[sessions[1]]['original_config'])
            if resources is None:
                raise ValueError('sealed verifier resources have no bounded-score auxiliary headroom')
            roles[sessions[1]]['bounded_score_resources'] = resources
            receipt['bounded_score_resources'] = resources
        job = dict(seal['job'], case_root=str(root), config_path=str(root / 'trial.json'),
            result_path=str(root / 'trials' / name / 'result.json'), trial_name=name,
            config=config, roles=roles, artifacts=[ArtifactConfig(**item['declaration'])
                for item in seal['artifacts']], source_seal=seal, score=True, defer_verification=False)
        if (not supported_host(batch.version('harbor'))
                or list(batch.DockerEnvironment.runtime().engine) != ['docker']
                or not shutil.which('docker') or CACHED_COMPOSE.read_text() != CACHED_COMPOSE_TEXT
                or document['kernel_probe_image'] != batch.DockerEnvironment._EGRESS_CONTROL_KERNEL_PROBE_IMAGE):
            raise RuntimeError('Harbor 0.25.0 with cached Docker transport on Linux or macOS is required')
        if bounded_score:
            daemon = json.loads(await batch.command(['docker', 'info', '--format', '{{json .}}'], timeout=15))
            if (daemon.get('MemoryLimit') is not True or daemon.get('SwapLimit') is not True
                    or not any(daemon.get(key) is True for key in ('CpuCfsQuota', 'CPUCfsQuota'))):
                raise RuntimeError('bounded scoring requires Docker CPU, memory and swap limit support')
            receipt['bounded_score_host_limit_support'] = dict(cpu=True, memory=True, swap=True)
        for image, identity in ((roles[sessions[1]]['image'], roles[sessions[1]]['image']),
                (document['sidecar_image'], document['sidecar_image']),
                (document['kernel_probe_image'], document['kernel_probe_id'])):
            observed = json.loads(await batch.command(['docker', 'image', 'inspect', image], timeout=15))
            if len(observed) != 1 or observed[0]['Id'] != identity:
                raise RuntimeError('cached score image unavailable or changed: ' + image)
        for session in roles:
            if any((await batch.project_resources(session)).values()):
                raise RuntimeError('exact score project requires reconciliation: ' + session)
        # The verifier uses this fresh score identity, not the work session.
        receipt['verifier_session'] = sessions[1]
        write_json(root / 'score-receipt.json', receipt)
        terminal = await launch(job)
        write_json(root / 'launcher-terminal.json', terminal)
        validate_originals(seal)
        row = retain_original_work(summarize(job, terminal), work)
        receipt.update(status=row['status'], score_result=job['result_path'],
            original_result=seal['original_result'], original_trial_id=seal['original_trial_id'],
            scientific_reward=row['scientific_reward'], infra_exception=row['infra_exception'],
            verifier_status=row['verifier_status'], verifier_infra_exception=row['verifier_infra_exception'])
    except BaseException as error:
        receipt.update(status='original_missing' if isinstance(error, OriginalMissingError) else
            'original_changed' if isinstance(error, OriginalChangedError) else 'unscorable',
            exception_type=type(error).__name__, exception_message=str(error))
        row = initial_row(job) if job else dict(case=case_id, status=receipt['status'])
        row.update(status=receipt['status'], infra_exception=infrastructure_errors(error))
        if work is not None:
            retain_original_work(row, work)
        receipt.update(infra_exception=row['infra_exception'], verifier_status=row.get('verifier_status'),
            verifier_infra_exception=row.get('verifier_infra_exception'))
        if not isinstance(error, Exception):
            receipt['status'] = 'interrupted_requires_reconciliation'
            raise
    finally:
        # A dispatch receipt marks the exact call boundary, even if the response
        # or final cleanup is absent. Such calls must never be submitted again.
        if not job:
            receipt['dispatch_state'] = 'not_dispatched'
        else:
            sessions_dispatched = [session for session in job['roles']
                if (root / ('dispatch-' + session + '.json')).exists()]
            probes = read_json(root / 'kernel-probe.json') if (root / 'kernel-probe.json').is_file() else []
            dispatched_probes = [probe for probe in probes if probe.get('dispatched') is True]
            cleanup = read_json(root / 'cleanup.json') if (root / 'cleanup.json').is_file() else {}
            probes_clean = all(probe.get('cleanup_confirmed') is True
                and probe.get('final_cleanup_confirmed') is not False for probe in dispatched_probes)
            receipt.update(external_dispatch=bool(sessions_dispatched or dispatched_probes),
                environment_dispatches=sessions_dispatched,
                kernel_probe_dispatches=[dict(name=probe['name'], status=probe['status'],
                    cleanup_confirmed=probe.get('cleanup_confirmed'),
                    final_cleanup_confirmed=probe.get('final_cleanup_confirmed'),
                    returncode=probe.get('returncode'), run_exception=probe.get('run_exception'))
                    for probe in dispatched_probes], cleanup_confirmed=cleanup.get('cleanup_confirmed'))
            known_failure = probes_clean and (cleanup.get('cleanup_confirmed') is True
                or (dispatched_probes and not sessions_dispatched))
            receipt['dispatch_state'] = ('known_terminal' if terminal is not None else
                'known_terminal_failure' if known_failure else 'unknown_requires_reconciliation'
                if receipt['external_dispatch'] else 'not_dispatched')
        receipt['cleanup_path'] = str(root / 'cleanup.json')
        write_json(root / 'score-receipt.json', receipt)
    if job:
        publish_summary(root, [row])
    write_json(original_root / 'score-summary.json', dict(version=1, cases=[row], receipt=str(root / 'score-receipt.json')))
    print(json.dumps(receipt, indent=2))
    return 0 if receipt.get('verifier_status') == 'graded' else 1
