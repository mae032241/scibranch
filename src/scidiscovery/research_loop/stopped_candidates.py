"""Explicit completed experiment candidates retained before a W return.

This handoff never creates a W result, seal, accepted-prefix member, scientific
qualification, or delivery decision. The final author chooses from verified
declared originals through the existing delivery contract.
"""
from __future__ import annotations

import copy
from pathlib import Path

from . import atomic_files, budget, contracts as c, execution, experiment_client, experiments, generic_results, history
from .protocol import stage_scope

VERSION = 1
LIMITATION = ('Completed experiment declarations only. The stopped W supplied no '
    'accepted scientific return; scientific validity and target optimality are unqualified. '
    'Delivery requires the final author\'s explicit choice.')


def _absolute(root, proof):
    """Normalize an acquired local archive binding without observing it again."""
    if proof.get('retention') is not None and proof['retention'] != 'archived':
        raise ValueError('Stopped candidate original was not retained')
    path = Path(proof.get('snapshot', proof['path']))
    return dict(path=str(path if path.is_absolute() else root / path),
        **{key: proof[key] for key in ('size_bytes', 'file_stat') if key in proof})


def freeze_for_final(root, step, stopped, *, context):
    """Bind the stopped call catalogue once, before publishing the final task."""
    job_path = root / 'jobs' / f'{stopped["step"]:03d}.json'
    job = c.read(c.regular(job_path))
    if job['role'] != 'W':
        return None
    # The durable stopped report already accepted this exact chain, including
    # any pre-submission refusal. Consume its retained receipts, rather than
    # demanding a newly started final attempt or reopening chain acceptance.
    origin = execution.origin(root, job['step'])
    if 'native-intent.json' not in stopped['records']:
        return None
    chain = execution.records(root, job['step'])
    if any((record / 'native-intent.json').relative_to(origin).as_posix() not in stopped['records']
            for record in chain):
        raise ValueError('Stopped candidate native chain changed after its report')
    outcome = c.read(c.regular(chain[-1] / 'native-outcome.json'))
    policy = c.settings(root, job)
    continuation_stop = stopped.get('continuation_stop')
    wall_stop = (continuation_stop.get('reason') == 'wall_limit'
        if continuation_stop is not None else
        budget.cleaned_wall_stop(policy, job, outcome)
        or len(chain) > 1 and outcome.get('stop_reason') == 'wall_limit'
            and outcome.get('native_started') is False)
    if (not wall_stop or budget.wall_deadline_policy(policy.get('wall_deadline')) is None
            or job.get('purpose') == 'closeout' or job.get('final_only') or job.get('final_report')):
        return None
    path = root / 'host-delivery/stopped-candidates' / f'{step:03d}.json'
    if path.resolve() != path:
        raise ValueError('Stopped candidate handoff path changed')
    if path.exists():
        bundle = validate(root, c.read(c.regular(path)))
        if bundle['source_step'] != job['step'] or bundle['job_ref'] != experiments.proof(job_path, context=context):
            raise ValueError('Stopped candidate handoff belongs to another W task')
    else:
        bundle = acquire(root, job, chain=chain, context=context)
        atomic_files.publish_bytes(path, experiments.encoded(bundle), existing_ok=True)
    return bundle if bundle['items'] else None


def acquire(root, job, *, chain, context=None):
    """Acquire exact saved call facts once, without provider queries or execution."""
    root = Path(root).absolute()
    if job.get('role') != 'W' or type(job.get('step')) is not int:
        raise ValueError('Stopped experiment candidates require an exact W task')
    step = job['step']
    path = root / 'jobs' / f'{step:03d}.json'
    if (c.host_record(c.workspace(root, step)) / 'result-identity.json').exists():
        raise ValueError('Sealed W candidates belong to accepted scientific history')
    job_ref = experiments.proof(path, context=context)
    scope = stage_scope(root, job)
    records = experiments.Records(dict(record_dir=str(experiment_client.record_directory(root, step))))
    items, public, references, scientific_results = [], [], {}, {}
    diagnostics, unresolved = [], []
    sci_number = 0
    for directory in records.calls():
        accepted_path = directory / 'accepted.json'
        if not accepted_path.exists() and not accepted_path.is_symlink():
            if not directory.name.startswith('probe-'):
                sci_number += 1
            diagnostics.append(dict(call_id=directory.name, code='retained_call_original_missing'))
            continue
        try:
            accepted_doc = c.read(c.regular(accepted_path))
        except FileNotFoundError:
            if not directory.name.startswith('probe-'):
                sci_number += 1
            diagnostics.append(dict(call_id=directory.name, code='retained_call_original_missing'))
            continue
        if not isinstance(accepted_doc, dict):
            raise history.ObserverIntegrityError('Managed original escaped its stage owner')
        if 'debug_probe' in accepted_doc:
            if accepted_doc.get('scope') != scope or accepted_doc.get('call_id') != directory.name:
                raise history.ObserverIntegrityError('Managed original escaped its stage owner')
            try:
                experiments.validate_probe_job_eligibility(job, accepted_doc, scope)
            except ValueError as error:
                raise history.ObserverIntegrityError('Invalid diagnostic probe original') from error
            continue
        sci_number += 1
        metadata = {}
        try:
            row, = history._observe_managed_calls_from_facts(root, job,
                chain=chain, scope=scope, context=context, call_ids=[directory.name], metadata=metadata)
        except FileNotFoundError:
            diagnostics.append(dict(call_id=directory.name, code='retained_call_original_missing'))
            continue
        if row['status'] == 'unknown':
            unresolved.append(row['call_id'])
        facts = metadata[row['call_id']]
        selected = generic_results.candidates([row], diagnostics=diagnostics) if facts['observed'] is not None else []
        if not selected:
            continue
        accepted = facts['accepted']
        completed = facts['completed']
        attempt = accepted.get('native_attempt') or {}
        attempt_number = attempt.get('number', 0)
        expected_attempt = dict(number=attempt_number,
            execution_key=execution.identity_from_chain(root, step, chain, attempt_number))
        if accepted.get('native_attempt') is not None and attempt != expected_attempt:
            raise ValueError('Stopped candidate changed its accepted native attempt')
        authored_results = [proof for proof in facts['observed'].get('scientific_outputs', [])
            if proof.get('name') == 'result.json']
        if len(authored_results) == 1:
            retained = [proof for proof in row.get('outputs', [])
                if proof.get('name') == 'result.json'
                and proof['size_bytes'] == authored_results[0]['size_bytes']
                and root / proof['path'] == Path(authored_results[0]['path'])]
            if len(retained) != 1:
                raise ValueError('Stopped scientific result lost its exact retained output')
            scientific_results[row['call_id']] = _absolute(root, retained[0])
        if 'entry' not in accepted and 'code_version' not in accepted:
            diagnostics.append(dict(call_id=row['call_id'], code='retained_experiment_inputs_unavailable'))
            continue
        declarations = {item['artifact']: item for item in generic_results.declarations(row)
            if isinstance(item, dict) and isinstance(item.get('artifact'), str)}
        for candidate in selected:
            # candidates() already paired this declaration with one unique output.
            artifact = candidate['evidence'][1]
            declaration = declarations['artifacts/' + artifact['name']]
            source = generic_results.source_from_originals(row, declaration,
                candidate['id'], accepted, completed, original_root=str(root))
            source['ledger'] = _absolute(root, source['ledger'])
            if 'registration' in source:
                source['registration'] = _absolute(root, source['registration'])
            source['objects'] = {name: _absolute(root, proof)
                for name, proof in source['objects'].items()}
            if source['context'].get('source_code_version') is not None:
                source['context']['accepted'] = _absolute(root, row['accepted'])
            origin = dict(artifact, snapshot=artifact['path'])
            source['artifact_origin'] = _absolute(root, origin)
            reference = f'W{step:03d}-C{sci_number:03d}/{declaration["artifact"]}'
            if candidate['id'] in references or reference in references.values():
                raise ValueError('Stopped candidate identity is ambiguous')
            references[candidate['id']] = reference
            public.append(dict(candidate_id=candidate['id'], reference=reference,
                call_id=row['call_id'], artifact=declaration['artifact'],
                **{key: candidate.get(key) for key in
                    ('label', 'metric', 'evaluation_key', 'direction', 'status')}))
            items.append(source)
    bundle = dict(version=VERSION, source_step=step, job_ref=job_ref,
        items=items, candidates=public, candidate_references=references,
        scientific_results=scientific_results,
        unresolved_calls=unresolved,
        limitation=LIMITATION)
    if diagnostics:
        bundle['candidate_diagnostics'] = diagnostics
    return validate(root, bundle)


def validate(root, bundle, *, job=None):
    """Validate an already acquired handoff's bindings; perform no filesystem IO."""
    root = Path(root).absolute()
    if (not isinstance(bundle, dict) or type(bundle.get('version')) is not int
            or bundle['version'] != VERSION or type(bundle.get('source_step')) is not int
            or bundle['source_step'] < 1):
        raise ValueError('Stopped candidate handoff has no exact version and W step')
    step = bundle['source_step']
    if (bundle.get('job_ref', {}).get('path') != str(root / 'jobs' / f'{step:03d}.json')
            or job is not None and (job.get('role') != 'A' or job.get('final_only') is not True
                or job.get('step', 0) <= step)):
        raise ValueError('Stopped candidates escaped their exact final author task')
    candidates, items = bundle.get('candidates'), bundle.get('items')
    if not isinstance(candidates, list) or not isinstance(items, list):
        raise ValueError('Stopped candidate handoff requires explicit candidate inventories')
    ids = [row.get('candidate_id') for row in candidates]
    if (any(not isinstance(identity, str) for identity in ids) or len(ids) != len(set(ids))
            or [row.get('candidate_id') for row in items] != ids
            or bundle.get('candidate_references') !=
                {row['candidate_id']: row['reference'] for row in candidates}):
        raise ValueError('Stopped candidate source inventory differs from its declarations')
    for candidate, source in zip(candidates, items):
        declaration = source.get('context', {}).get('candidate', {})
        if (source.get('status') != 'audit_pending'
                or source.get('context', {}).get('kind') != 'managed_local_result'
                or source['context'].get('call_id') != candidate.get('call_id')
                or declaration.get('artifact') != candidate.get('artifact')
                or source.get('objects', {}).get('artifact') !=
                    source.get('objects', {}).get('outputs/' + candidate['artifact'].removeprefix('artifacts/'))):
            raise ValueError('Stopped candidate differs from its exact original declaration')
        proofs = [source.get('ledger'), source.get('artifact_origin'),
            *source.get('objects', {}).values()]
        if 'registration' in source:
            proofs.append(source['registration'])
        result_proof = bundle.get('scientific_results', {}).get(candidate['call_id'])
        if result_proof is not None:
            proofs.append(result_proof)
        if 'accepted' in source['context']:
            proofs.append(source['context']['accepted'])
        for proof in proofs:
            if (not isinstance(proof, dict) or not isinstance(proof.get('path'), str)
                    or not Path(proof['path']).is_absolute()
                    or type(proof.get('size_bytes')) is not int or proof['size_bytes'] < 0):
                raise ValueError('Stopped candidate requires exact retained original bindings')
    return bundle


def verify_originals(root, bundle, *, candidate_id=None, job=None, context=None):
    """Own source-identity acquisition at an actual action boundary; never recollect."""
    validate(root, bundle, job=job)
    proofs = [bundle['job_ref']]
    items = [source for source in bundle['items']
        if candidate_id is None or source['candidate_id'] == candidate_id]
    if candidate_id is not None and len(items) != 1:
        raise ValueError('Stopped candidate is outside the frozen final task')
    for source in items:
        proofs.extend([source['ledger'], source['artifact_origin'], *source['objects'].values()])
        if 'registration' in source:
            proofs.append(source['registration'])
        result_proof = bundle.get('scientific_results', {}).get(source['context']['call_id'])
        if result_proof is not None:
            proofs.append(result_proof)
        if 'accepted' in source['context']:
            proofs.append(source['context']['accepted'])
    known = {}
    for proof in proofs:
        path = proof['path']
        if path not in known:
            known[path] = experiments.proof(path, context=context)
        if any(known[path].get(key) != proof[key]
                for key in ('size_bytes', 'file_stat') if key in proof):
            raise ValueError('Stopped candidate frozen original changed')
    return bundle


def public_view(bundle, *, max_candidates=8):
    """Project safe scientific references without paths, controls or hidden inputs."""
    rows = bundle['candidates'] if max_candidates is None else bundle['candidates'][:max_candidates]
    def text(value):
        return value[:256] if isinstance(value, str) else None
    return dict(source=f'W{bundle["source_step"]:03d}',
        candidates=[dict(candidate=row['reference'],
            artifact_path=f'inputs/stopped-worker/{row["call_id"]}/{row["artifact"]}',
            **(dict(result_path=f'inputs/stopped-worker/{row["call_id"]}/artifacts/result.json')
                if row['call_id'] in bundle.get('scientific_results', {}) else {}),
            **{key: copy.deepcopy(row.get(key)) for key in ('call_id', 'artifact', 'metric', 'status')},
            **{key: text(row.get(key)) for key in ('label', 'evaluation_key', 'direction')})
            for row in rows],
        unresolved_calls=list(bundle['unresolved_calls']), omitted_count=len(bundle['candidates']) - len(rows),
        limitation=bundle['limitation'])


def inputs(bundle):
    """Declare exact authored scientific outputs; expose no host controls."""
    result = {}
    for source in bundle['items']:
        prefix = f'inputs/stopped-worker/{source["context"]["call_id"]}/'
        artifact = source['context']['candidate']['artifact']
        rows = [(prefix + artifact, source['objects']['artifact'])]
        result_proof = bundle.get('scientific_results', {}).get(source['context']['call_id'])
        if result_proof is not None:
            rows.append((prefix + 'artifacts/result.json', result_proof))
        for path, proof in rows:
            material = dict(path=path, source=proof['path'], size_bytes=proof['size_bytes'],
                kind='stopped_experiment_original',
                **{key: copy.deepcopy(proof[key]) for key in ('file_stat',) if key in proof})
            if path in result and result[path] != material:
                raise ValueError('Stopped scientific original has ambiguous task bindings')
            result[path] = material
    return list(result.values())
