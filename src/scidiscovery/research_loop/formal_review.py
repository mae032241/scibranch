"""Opt-in exact-subject review through the existing native A node lifecycle.

These host facts grant review qualification only. They do not grant execution,
renew budgets, or establish independence for unobserved native helpers.
"""
import copy
import json
from pathlib import Path
import sys
from typing import get_args

from . import configuration_updates
from ..operations import review_rules
from . import contracts as c, execution, handoff_state, qualification as q

QUESTION = ('Assess the exact supplied artifact against the original objective and constraints. '
            'Identify supported claims, counterevidence, missing evidence and limitations; no favorable verdict is presumed.')
REVIEW_EVIDENCE_GUIDANCE = (
    'Assess the exact requested claims within the original objective and authorized scope. '
    'Tie key findings to locatable sources or observations and their experiment conditions; distinguish measurements, inferences and assumptions. '
    'Separate target metrics from proxies and sensitivity checks, limiting generalization to supported conditions. '
    'Address conflicting evidence, uncertainty and missing inputs without inventing evidence or presuming a favorable verdict.')


def schema():
    fields = dict(verdict=dict(type='string', enum=list(get_args(review_rules.ReviewVerdict))),
        summary=dict(type='string'), scientific_result=dict(type='string'),
        limitations=dict(type='array', items=dict(type='string')))
    return dict(type='object', properties=fields, required=list(fields), additionalProperties=False)


def configuration(value):
    if value is not None and (not isinstance(value,dict) or value != {'version': 1} or type(value.get('version')) is not int):
        raise ValueError('Formal review requires the explicit version 1 operator policy')
    return value


def _contract():
    return dict(version=1, instruction=review_rules.REVIEW_INSTRUCTION+' '+REVIEW_EVIDENCE_GUIDANCE,
        scope='Review only the exact supplied material and scientific question. Do not edit the subject. '
              'Use revise, blocked or inconclusive for unsupported claims. Review grants no execution permission.',
        schema=schema(), authors_contract='native_participants_implementations_and_worker_influence_v2',
        default_inputs='exact_subject_and_global_objective_constraints_v1')


def freeze_contract(root, directory=None):
    root = Path(root).resolve()
    path = Path(directory) / 'review-contract.json' if directory is not None else root / 'qualification/review-contract.json'
    return dict(version=1, contract=q._save(root, path, _contract()))


def contract(root, job=None):
    settings = configuration_updates.for_job(root, job) if job is not None else configuration_updates.current(root)
    return _contract_for_settings(root, settings)


def _contract_for_settings(root, settings):
    policy = settings.get('formal_review_policy')
    if policy is None:
        return None
    current = _contract()
    original=q._read(root, policy['contract'])
    if ({key:value for key,value in original.items() if key!='implementation'} !=
            {key:value for key,value in current.items() if key!='implementation'}):
        raise q.IntegrityError('Current formal review contract differs from its frozen original')
    return policy['contract']


def _legacy_pi_host(backend):
    # Before the Darwin host policy was corrected, a closed Pi role could
    # freeze full authorship support even though the host was unisolated.
    return (sys.platform == 'darwin' and backend.name == 'pi'
        and backend.settings['native_options'].get('resource_mode', 'closed') == 'closed'
        and (backend.settings.get('native_capabilities') or {}).get('complete_native_authorship') is True)


def capture_participants(root, job):
    """Retain actual native identity, never inferred from role or subject inputs."""
    root = Path(root).resolve()
    from . import backends, continuation
    adapter = backends.selected(backends.role_settings(configuration_updates.for_job(root, job), job=job)).for_job(job)
    directory = c.host_record(c.workspace(root, job['step']))
    target = directory / 'native-authorship.json'
    previous = c.read(c.regular(target)) if _legacy_pi_host(adapter) and target.exists() else None
    rows, participants, complete = [], set(), True
    for number, record in enumerate(execution.records(root, job['step'])):
        if not (record / 'native-outcome.json').exists():
            continuation.interruption(root, job, record)
            rows.append(dict(attempt=number, intent=q._ref(root, record / 'native-intent.json'),
                outcome=None, interruption=q._ref(root, record / 'interruption.json'),
                status='unsupported', reason='native_execution_interrupted'))
            complete = False
            continue
        outcome = c.read(c.regular(record / 'native-outcome.json'))
        row = dict(attempt=number, intent=q._ref(root, record / 'native-intent.json'),
                   outcome=q._ref(root, record / 'native-outcome.json'))
        binding = outcome.get('native_identity') or {}
        path = directory / 'authorship' / f'{number:03d}.json'
        prior = (previous['attempts'][number] if previous is not None
            and number < len(previous['attempts']) else {})
        if prior.get('status') == 'known':
            # A crash can leave the identity receipt ahead of result-identity.
            # Reconstruct its exact row from the old metadata, never a live home.
            if (binding.get('backend') != adapter.name
                    or (outcome.get('shared_inputs') or {}).get('enforcement') != 'mac_pi_host'):
                raise q.IntegrityError('Retained Pi author changed its original host binding')
            retained = q._ref(root, path)
            metadata = q._read(root, retained)
            if metadata != dict(version=1, kind=adapter.authorship_proof_kind(binding),
                    session=metadata['session'], intent=row['intent'], outcome=row['outcome'],
                    native_process=q._ref(root, record / 'native-process.json')):
                raise q.IntegrityError('Retained Pi author metadata changed')
            row.update(status='known', session=metadata['session'], proof_kind=metadata['kind'], metadata=retained)
            identity = _metadata_participant(row, metadata, outcome, q._read(root, row['intent']),
                q._read(root, metadata['native_process']), c.workspace(root, job['step']),
                c.record_ref(record / 'native-intent.json'))
            participants.add(identity)
            rows.append(dict(row, participant=list(identity)))
            continue
        if prior.get('status') == 'unsupported' and prior.get('reason') == 'pi_controlled_native_proof_invalid':
            # The old closed launcher attempted acquisition. Today's host gate
            # stops earlier, so reproduce only the old retained-proof failure.
            from . import pi_backend
            permissions = outcome.get('native_permissions') or {}
            if (outcome.get('native_backend') != 'pi' or not adapter.authorship_scope(binding)
                    or not binding.get('path')
                    or (outcome.get('shared_inputs') or {}).get('enforcement') != 'mac_pi_host'
                    or permissions.get('enforcement', {}).get('workspace') != 'mac_pi_host'
                    or permissions.get('effective', {}).get('workspace') != 'host'):
                raise q.IntegrityError('Retained Pi failure changed its original host binding')
            intent = q._read(root, row['intent'])
            try:
                pi_backend._participant(outcome, intent, c.workspace(root, job['step']), retained=True)
            except ValueError as error:
                if str(error) != prior['reason']:
                    raise q.IntegrityError('Retained Pi authorship failure changed') from error
                complete = False
                rows.append(dict(row, status='unsupported', reason=str(error)))
                continue
            raise q.IntegrityError('Retained Pi failure now has a valid native identity')
        try:
            provider=backends.participant_provider(binding)
            if not adapter.complete_authorship or provider.name != adapter.name or not binding.get('path',):
                raise ValueError('native_participant_identity_unsupported')
            intent = q._read(root, row['intent'])
            original = adapter.acquire_participant_session(outcome, intent, c.workspace(root, job['step']))
            path.parent.mkdir(parents=True, exist_ok=True)
            kind=provider.authorship_proof_kind(binding)
            metadata = dict(version=1, kind=kind, session=original,
                intent=row['intent'], outcome=row['outcome'],
                native_process=q._ref(root, record / 'native-process.json'))
            retained = q._save(root, path, metadata)
            identity = provider.validate_participant_event(outcome.get('native_thread_event'),outcome,
                intent,c.workspace(root,job['step']))
            participants.add(identity)
            row.update(status='known', participant=list(identity), session=original,
                proof_kind=kind, metadata=retained)
        except q.IntegrityError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            complete = False
            row.update(status='unsupported', reason=str(error))
        rows.append(row)
    proof = dict(version=2, complete=complete and bool(rows), participants=[list(row) for row in sorted(participants)],
        attempts=rows, scope='Actual controlled native participants only; arbitrary shell work remains outside this proof.')
    if previous is None:
        return q._save(root, target, proof)
    if previous != proof:
        raise q.IntegrityError('Frozen source receipt changed')
    return q._ref(root, target)


def _metadata_participant(row, metadata, outcome, intent, process, workspace, intent_reference):
    """Validate common bindings, then pure provider-owned retained semantics.

    All originals are supplied by the caller. In particular this path must not
    run a live EOF/resume validator against a later (or deleted) native home.
    """
    from . import backends
    try:
        provider=backends.participant_provider(outcome.get('native_identity') or {})
        kind=provider.authorship_proof_kind(outcome.get('native_identity') or {})
    except ValueError as error:
        raise q.IntegrityError('Authorship provider proof unsupported') from error
    if (metadata.get('version') != 1 or metadata.get('kind') != kind or row.get('proof_kind')!=kind
            or metadata.get('intent') != row['intent'] or metadata.get('outcome') != row['outcome']
            or process.get('task_ref') != (intent['task_ref'] if row['attempt'] == 0 else intent_reference)):
        raise q.IntegrityError('Authorship compact native identity changed')
    try:
        provider.validate_participant_process(outcome, process)
        return provider.validate_participant_proof(row,metadata,outcome,intent,workspace)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise q.IntegrityError('Authorship compact native identity changed: provider proof') from error


def participants(root, job, seal, *, source=None, historical=False, scope=None):
    from . import originals
    source = originals.node(root, job['step']) if source is None else source
    if source.inherited:
        return _inherited_participants(source, job, seal, historical=historical, scope=scope)
    ref = seal.get('native_authorship')
    if ref is None:
        return dict(complete=False, participants=[], reason='native_identity_unavailable')
    proof = q._read(root, ref)
    chain = execution.records(root, job['step'])
    if len(proof['attempts']) != len(chain):
        raise q.IntegrityError('Authorship omits a native attempt or context')
    found, complete, unisolated = set(), True, False
    from . import continuation
    for number, (row, record) in enumerate(zip(proof['attempts'], chain)):
        if row.get('outcome') is None:
            continuation.interruption(root, job, record)
            if (row.get('attempt') != number or row.get('status') != 'unsupported'
                    or row.get('intent') != q._ref(root, record / 'native-intent.json')
                    or row.get('interruption') != q._ref(root, record / 'interruption.json')
                    or (record / 'native-outcome.json').exists()):
                raise q.IntegrityError('Authorship changed its interrupted original')
            complete = False
            continue
        if (row['attempt'] != number or row['intent'] != q._ref(root, record / 'native-intent.json')
                or row['outcome'] != q._ref(root, record / 'native-outcome.json')):
            raise q.IntegrityError('Authorship differs from its original native attempt')
        if row['status'] != 'known':
            complete = False
            continue
        outcome = q._read(root, row['outcome'])
        from . import backends
        try: provider = backends.participant_provider(outcome.get('native_identity') or {})
        except ValueError:
            raise q.IntegrityError('Authorship has no complete native participant scope')
        if row.get('metadata') is not None:
            metadata = q._read(root, row['metadata'])
            if metadata['native_process'] != q._ref(root, record / 'native-process.json'):
                raise q.IntegrityError('Authorship native process changed')
            identity = _metadata_participant(row, metadata, outcome, q._read(root, row['intent']),
                q._read(root, metadata['native_process']), c.workspace(root, job['step']),
                c.record_ref(record / 'native-intent.json'))
        else:
            header = root / row['header']['path']
            q._check({**row['header'], 'path': str(header)})
            identity = provider.validate_participant_header(header.read_bytes(), outcome, c.workspace(root, job['step']))
        if row['participant'] != list(identity) or row['session']['thread_id'] != identity[1]:
            raise q.IntegrityError('Authorship participant identity changed')
        found.add(identity)
        unisolated |= (outcome.get('shared_inputs') or {}).get('enforcement') == 'mac_pi_host'
    expected = [list(row) for row in sorted(found)]
    if proof['participants'] != expected or proof['complete'] != (complete and bool(chain)):
        raise q.IntegrityError('Authorship completeness differs from its native originals')
    return _participant_status(proof, expected, unisolated, historical, scope)


def _participant_status(proof, expected, unisolated, historical, scope):
    # Check the sealed inventory as originally recorded before assessing whether
    # it can establish independence today. Keep known identities for overlap.
    if unisolated and scope is not None:
        scope.add('mac_pi_host')
    if unisolated and not historical:
        return dict(complete=False, participants=expected, reason='native_authorship_unisolated')
    return dict(complete=proof['complete'], participants=expected,
        reason=None if proof['complete'] else 'native_identity_unavailable')


def _inherited_attempt_inventory(source, proof, seal):
    """Check the entire supplied closure and sealed chain, not only listed rows.

    Pure: original membership, logical names and the seal are already acquired.
    The terminal output anchors the tail even if both a row and its manifest
    intent were omitted. No historical native session is reopened.
    """
    base = f'native-evidence/{source.step:03d}'
    rows = proof['attempts']
    expected = [base + (f'/continuations/{number:03d}' if number else '')
        for number in range(len(rows))]
    inventory = {entry['path'] for entry in source.entries
        if entry['origin_identity'] == source.origin_identity
        and entry['path'].endswith('/native-intent.json')
        and (entry['path'] == base + '/native-intent.json'
            or entry['path'].startswith(base + '/continuations/'))}
    if not rows or inventory != {path + '/native-intent.json' for path in expected}:
        raise q.IntegrityError('Inherited authorship omits a native attempt or context')
    execution_ref = seal.get('execution_ref')
    chain = execution_ref.get('chain') if isinstance(execution_ref, dict) else None
    if (execution_ref is not None and (not isinstance(chain, list) or len(chain) != len(rows)
            or execution_ref.get('attempt') != len(rows) - 1)
            or execution_ref is None and len(rows) != 1):
        raise q.IntegrityError('Inherited authorship differs from its sealed attempt inventory')
    root = Path(source.original_root)
    for number, (row, record) in enumerate(zip(rows, expected)):
        for field, name in (('intent', 'native-intent.json'), ('outcome', 'native-outcome.json'),
                ('interruption', 'interruption.json')):
            reference = row.get(field)
            if reference is None:
                continue
            if (reference.get('origin_identity', source.origin_identity) != source.origin_identity
                    or q.control_reference(root, reference) != dict(path=str(root / record / name))
                    or chain is not None and chain[number].get(name) != q.control_reference(root, reference)):
                raise q.IntegrityError('Inherited authorship differs from its exact attempt originals')
    if q.control_reference(root, seal['raw_ref'])['path'] != str(root / expected[-1] / 'science-output.json'):
        raise q.IntegrityError('Inherited authorship omitted its terminal attempt')


def _inherited_participants(source, job, seal, *, historical=False, scope=None):
    """Verify retained headers in the original workspace identity, without a home."""
    from . import originals
    ref = seal.get('native_authorship')
    if ref is None:
        return dict(complete=False, participants=[], reason='native_identity_unavailable')
    proof = c.read(originals.resolve_ref(source, ref))
    _inherited_attempt_inventory(source, proof, seal)
    found, complete, unisolated = set(), True, False
    first_digest = previous = previous_interruption = None
    for number, row in enumerate(proof['attempts']):
        intent_path = originals.resolve_ref(source, row['intent'])
        intent = c.read(intent_path)
        if row['attempt'] != number or intent['task_ref'] != seal['job_ref']:
            raise q.IntegrityError('Inherited authorship changed its original task or attempt')
        if number == 0:
            first_digest = q.control_reference(source.original_root,row['intent'])
        elif (intent.get('attempt') != number or intent.get('root_intent_ref') != first_digest
                or (intent.get('previous') or {}).get('native-intent.json') != previous
                or previous_interruption is not None and (intent.get('previous') or {}).get('interruption.json') != previous_interruption):
            raise q.IntegrityError('Inherited authorship omitted its original attempt chain')
        previous = q.control_reference(source.original_root,row['intent'])
        previous_interruption = None
        if row.get('outcome') is None:
            saved = c.read(originals.resolve_ref(source, row['interruption']))
            if (row.get('status') != 'unsupported' or saved.get('task_ref') != seal['job_ref']
                    or saved.get('intent_ref') != previous):
                raise q.IntegrityError('Inherited interrupted authorship changed')
            previous_interruption = q.control_reference(source.original_root,row['interruption'])
            complete = False
            continue
        outcome = c.read(originals.resolve_ref(source, row['outcome']))
        if row['status'] != 'known':
            complete = False
            continue
        from . import backends
        try: provider = backends.participant_provider(outcome.get('native_identity') or {})
        except ValueError:
            raise q.IntegrityError('Inherited native participant scope is incomplete')
        if row.get('metadata') is not None:
            metadata = c.read(originals.resolve_ref(source, row['metadata']))
            process_ref = metadata['native_process']
            if (process_ref.get('origin_identity', source.origin_identity) != source.origin_identity
                    or q.control_reference(source.original_root, process_ref) != dict(path=str(
                        Path(source.original_root) / Path(row['intent']['path']).parent / 'native-process.json'))):
                raise q.IntegrityError('Inherited authorship native process changed')
            process = c.read(originals.resolve_ref(source, process_ref))
            identity = _metadata_participant(row, metadata, outcome, intent, process,
                source.logical_workspace, q.control_reference(source.original_root, row['intent']))
        else:
            header = originals.resolve_ref(source, row['header'])
            identity = provider.validate_participant_header(header.read_bytes(), outcome, source.logical_workspace)
        if row['participant'] != list(identity) or row['session']['thread_id'] != identity[1]:
            raise q.IntegrityError('Inherited native participant changed')
        found.add(identity)
        unisolated |= (outcome.get('shared_inputs') or {}).get('enforcement') == 'mac_pi_host'
    expected = [list(row) for row in sorted(found)]
    if proof['participants'] != expected or proof['complete'] != (complete and bool(proof['attempts'])):
        raise q.IntegrityError('Inherited authorship completeness changed')
    return _participant_status(proof, expected, unisolated, historical, scope)


def validate_original(source, job, seal, payload, *, controls_only=False):
    """Retain an original review's historical meaning without granting a child call."""
    from . import originals
    if not job.get('formal_review'):
        if not controls_only:_inherited_participants(source, job, seal)
        return
    ref = seal.get('formal_review')
    if ref is None:
        raise q.IntegrityError('Original formal review lost its sealed qualification')
    context = originals.source_for_ref(source, job['formal_review'])
    request = c.read(originals.resolve_ref(context, job['formal_review']))
    proof = c.read(originals.resolve_ref(source, ref))
    subject = request['subject']
    producer = originals.dependency(context, subject['producer_step'],
        seal_ref=subject['producer_seal'])
    original_seal = c.read(originals.resolve_ref(producer, subject['producer_seal']))
    from . import execution_inputs
    execution_inputs._sealed_material(root=Path(producer.original_root), seal=original_seal,
        material=subject['material'], source=producer, controls_only=controls_only)
    if job.get('fork_source'):
        subject = dict(subject, producer_seal=dict(subject['producer_seal'], origin_identity=producer.origin_identity))
    if controls_only:
        expected = dict(version=1, review_step=job['step'], subject=subject, request=job['formal_review'],
            contract=request['contract'], authors=request['authors'], native_authorship=seal.get('native_authorship'),
            raw_ref=seal['raw_ref'], result_ref=seal['result_ref'], verdict=payload['verdict'])
        if any(proof.get(key) != value for key, value in expected.items()):
            raise q.IntegrityError('Original formal review changed its frozen subject or verdict')
        return
    scope = set()
    reviewer = _inherited_participants(source, job, seal, historical=True, scope=scope)
    host_root = source.storage_root.parents[1] if source.inherited else source.storage_root
    actual_authors = authors(host_root, subject['producer_step'], source=producer, historical=True,
        scope=scope, producer_facts=dict(owner=producer, seal=original_seal))
    expected = _review_proof(job, payload, seal, request, subject, actual_authors, reviewer,
        scope=scope, legacy='ineligibility' not in proof)
    if proof != expected:
        raise q.IntegrityError('Original formal review changed its subject, authors, or verdict')


def _author_source(owner, sources):
    """Use the supplied exact producer, including its original instance."""
    if sources is not None:
        for facts in sources:
            if facts['owner'] == owner:
                return facts
    facts = dict(owner=owner)
    if sources is not None:
        sources.append(facts)
    return facts


def authors(root, step, active=None, memo=None, *, source=None, historical=False, accepted_sources=None,
            scope=None, producer_facts=None):
    """Trace exact implementations and W continuation/consultation contributors."""
    active, memo = set() if active is None else active, {} if memo is None else memo
    from . import originals
    owner = originals.node(root, step) if source is None else originals.at_step(source, step)
    key = (originals.identity_key(owner.origin_identity), step, historical)
    if key in active:
        return dict(complete=False, participants=[], reason='authorship_cycle')
    if key in memo:
        return memo[key]
    context = owner if owner.inherited else None
    facts = _author_source(owner, accepted_sources) if producer_facts is None else producer_facts
    if 'job' not in facts:
        facts['job'] = originals.source_job(owner)
    if 'seal' not in facts:
        facts['seal'] = c.read(originals.source_record(owner, 'result-identity.json'))
    job, seal = facts['job'], facts['seal']
    own = (participants(root, job, seal, source=owner, historical=True, scope=scope) if historical else
        participants(root, job, seal, source=owner))
    # A sealed pass already owns its output and compiler acceptance. Only the
    # provenance of its Pi identities is ambiguous. Stop at a disqualifying one.
    if accepted_sources is not None and not own['complete']:
        return own
    inputs = {row['owner'].step: row for row in accepted_sources or ()
        if any(group['list_ref']['origin_identity'] == row['owner'].origin_identity
            and group['list_ref']['step'] == row['owner'].step for group in job['material_refs'])}
    job = handoff_state.material_inputs(originals.context_root(owner), job, sources=inputs, source=owner)
    if accepted_sources is not None:
        accepted_sources.extend(row for row in inputs.values() if row not in accepted_sources)
    people = {tuple(row) for row in own['participants']}
    complete = own['complete']
    source = seal.get('source_provenance')
    coverage = None
    if source is not None:
        proof = c.read(originals.resolve_ref(owner, source))
        coverage = proof.get('managed_input_coverage')
        if accepted_sources is None:
            q.validate_outputs(root, job, seal, source=context)
        if coverage is not None:
            complete = complete and all(row['complete'] for row in coverage)
        elif proof.get('missing_reason') is not None:
            complete = False  # Legacy/opaque call inputs have no trusted coverage.
    if not job.get('formal_review'):
        # Consultation advice and retained W work can shape a new subject even
        # without selected implementation bytes. Use the same direct-parent
        # originals, carrying their actual participant identities through the
        # existing authors traversal; role labels never establish independence.
        influence=[]
        if job['role']=='W' or job.get('purpose')=='worker_consultation':
            for reference in job.get('direct_originals',job.get('direct_refs',[])):
                origin=int(Path(reference['path']).parts[2])
                producer=originals.dependency(owner,origin)
                parent = _author_source(producer, accepted_sources)
                if 'job' not in parent:
                    parent['job'] = originals.source_job(producer)
                parent_job = parent['job']
                if (parent_job['role']=='W' or parent_job.get('purpose')=='worker_consultation'):
                    influence.append((origin,producer))
        for origin,producer in influence:
            contributor=authors(root,origin,{*active,key},memo,source=producer,
                historical=historical, accepted_sources=accepted_sources, scope=scope)
            complete=complete and contributor['complete']
            people.update(tuple(row) for row in contributor['participants'])
        contributions = list(job.get('selected_inputs', []))
        from . import execution_inputs
        if accepted_sources is None:
            execution_inputs.validate_seal(root, job, seal, source=context)
        compiled_originals = []
        for row in seal.get('compiled_implementations', []):
            compiler = (q._read(root, row['compiler'], source=context) if accepted_sources is not None else
                execution_inputs.verify_compilation(root, row['compiler'], material=row['material'],
                    client_binding=row.get('client_binding'), source=context, controls_only=True))
            compiled_originals.extend(item['original'] for item in compiler['inputs'])
            if compiler.get('author_input') is not None:
                compiled_originals.append(compiler['author_input'])
        # q.validate_outputs above verified this immutable accepted view. Only
        # actual input contributions join the existing traversal, not all parents.
        for value in coverage or []:
            if value['complete'] and 'input_sources' in value:
                declared = execution_inputs.managed_source_contributions(root, job,
                    q._read(root, value['accepted_ref'], source=context), source=context)
                contributions.extend(declared['contributions'])
        if originals.source_settings_for_job(owner, job=facts['job']).get('history_observer') is not None:
            from . import history
            observation = (history.validate_observation_original(owner, job, seal) if context is not None
                else history.read_observation(root, job, seal))
            declared = history.observer_input_sources(root, job, observation, source=context) if observation is not None else None
            complete = complete and declared is not None and declared['complete']
            if declared is not None:
                contributions.extend(declared['contributions'])
        for original in compiled_originals:
            producer = originals.dependency(owner, original['producer_step'], seal_ref=original['producer_seal'])
            parent = _author_source(producer, accepted_sources)
            if 'seal' not in parent:
                parent['seal'] = c.read(originals.resolve_ref(producer, original['producer_seal']))
            origin_seal = parent['seal']
            if accepted_sources is not None:
                # The accepted compiler already bound this input. Follow its exact
                # owner without asking the live compiler to reopen producer seals.
                matches = [row for row in execution_inputs._bound(job) if row['path'] == original['material_path']]
                if (original['instance_id'] != producer.origin_identity['goal_id']
                        or original['producer_seal']['path'] != f'native-evidence/{producer.step:03d}/result-identity.json'
                        or not matches or any(row != matches[0] for row in matches)
                        or matches[0]['size_bytes'] != original['size_bytes']):
                    raise q.IntegrityError('Compiled author input differs from its exact producer')
                material = matches[0]
            else:
                material = execution_inputs.resolve_native_original(
                    root, original, compiler_job=job, source=context, controls_only=True)
            contributions.append(dict(origin_step=original['producer_step'], origin_result_ref=origin_seal['result_ref'],
                material=material, producer_seal=original['producer_seal']))
        for selected in contributions:
            origin = selected['origin_step']
            producer = originals.dependency(owner, origin,
                seal_ref=selected.get('producer_seal'))
            parent = _author_source(producer, accepted_sources)
            if 'seal' not in parent:
                parent['seal'] = c.read(originals.source_record(producer, 'result-identity.json'))
            origin_seal = parent['seal']
            if (not any({key: value for key, value in row.items() if key != 'file_stat'} == selected['material']
                    for row in origin_seal['materials']) or selected['origin_result_ref'] != origin_seal['result_ref']):
                raise q.IntegrityError('Declared author contribution differs from its exact producer')
            contributor = authors(root, origin, {*active, key}, memo, source=producer,
                historical=historical, accepted_sources=accepted_sources, scope=scope)
            complete = complete and contributor['complete']
            people.update(tuple(row) for row in contributor['participants'])
    value = dict(complete=complete, participants=[list(row) for row in sorted(people)],
                 reason=None if complete else 'subject_authorship_unsupported')
    memo[key] = value
    return value


def _subject(root, selected):
    if len(selected) != 1:
        return None
    item = selected[0]
    step = item['origin_step']
    from . import originals
    source = originals.node(root, step)
    if not source.inherited:
        handoff_state.read_sealed(root, step)
    path = originals.source_record(source, 'result-identity.json')
    seal = c.read(path)
    if item['origin_result_ref'] != seal['result_ref']:
        raise q.IntegrityError('Formal review subject differs from its exact producer')
    from . import execution_inputs
    execution_inputs._sealed_material(root, seal, item['material'], source=source if source.inherited else None)
    ref = (originals.original_ref(source, f'native-evidence/{step:03d}/result-identity.json')
        if source.inherited else q._ref(root, path))
    return dict(producer_step=step, producer_seal=ref, material=item['material'])


def _request_original(root, reference, *, owner=None):
    """Carry a supplied owner's context through the unchanged request binding."""
    from . import originals
    parts = Path(reference['path']).parts
    if len(parts) < 3 or parts[0] != 'native-evidence' or not parts[1].isdigit():
        raise q.IntegrityError('Formal review request has no exact original requester')
    step = int(parts[1])
    if owner is not None:
        source = originals.at_step(originals.source_for_ref(owner, reference), step)
    elif reference.get('origin_identity') is not None:
        manifest = originals._manifest(root)
        if manifest is None:
            raise q.IntegrityError('Formal review request lost its original instance')
        source = originals._source(root, manifest, reference['origin_identity'], step)
    else:
        source = originals.node(root, step)
    return source, c.read(originals.resolve_ref(source, reference))


def _seal_original(root, step, reference, context=None, *, facts=None):
    from . import originals
    source = facts['owner'] if facts is not None else originals.node(root, step)
    if facts is not None:
        if source.step != step:
            raise q.IntegrityError('Formal review producer belongs to another logical node')
    elif reference.get('origin_identity') is not None:
        manifest = originals._manifest(root)
        source = originals._source(root, manifest, reference['origin_identity'], step)
    if (reference.get('origin_identity') is None and context is not None
            and source.origin_identity != context.origin_identity):
        # A nested request may refer to another origin only through an explicit
        # binding. Equal logical labels do not establish that relationship.
        raise q.IntegrityError('Formal review subject lacks its exact origin binding')
    plain = originals.original_ref(source, f'native-evidence/{step:03d}/result-identity.json')
    if reference.get('origin_identity') is None:
        plain.pop('origin_identity')
    if reference != plain:
        raise q.IntegrityError('Formal review seal differs from its exact original')
    return source, facts['seal'] if facts is not None else c.read(originals.resolve_ref(source, reference))


def _request_value(root, selected, job):
    current = contract(root, job)
    subject = _subject(root, selected)
    identity = authors(root, subject['producer_step']) if subject else dict(complete=False, participants=[])
    from . import backends
    backend = backends.selected(backends.role_settings(configuration_updates.for_job(root, job), job=job)).for_job(job)
    reason = ('formal_review_subject_missing_or_ambiguous' if subject is None else
              'subject_authorship_unsupported' if not identity['complete'] else
              'reviewer_identity_unsupported' if not backend.complete_authorship else None)
    return dict(contract=current, question=QUESTION, subject=subject,
                authors=identity, unresolved_selection=selected if subject is None else None, reason=reason)


def _failure_key(value):
    return {key:value[key] for key in ('contract','subject','authors','unresolved_selection','reason')}


def _bound_failure_key(root, value, *, source=None):
    """Compare an unchanged subject across local and inherited ref spellings.

    A plain historical seal belongs to its failure receipt's original owner.
    Preserve that identity when comparing with a fork's explicit origin binding;
    identical bytes from another producer must remain a different subject.
    """
    from . import originals
    key = _failure_key(value)
    subject = key['subject']
    if subject is None:
        return key
    step = subject['producer_step']
    owner = originals.node(root, step) if source is None else originals.at_step(source, step)
    seal = subject['producer_seal']
    owner = originals.source_for_ref(owner, seal)
    bound = dict(seal, origin_identity=owner.origin_identity)
    originals.resolve_ref(owner, bound)
    return dict(key, subject=dict(subject, producer_seal=bound))


def request_route(root, job, payload, parents):
    root = Path(root).resolve()
    seal_path = c.host_record(c.workspace(root, job['step'])) / 'result-identity.json'
    seal = c.read(c.regular(seal_path))
    from . import handoff_state
    selected = handoff_state.selected_materials(root, seal, sources={})
    value = dict(_request_value(root,selected, job), requester_rationale=payload['route_reason'])
    reason=value['reason']
    requester = dict(step=job['step'], seal=q._ref(root, seal_path))
    record = c.host_record(c.workspace(root, job['step']))
    if reason is not None:
        failure_key=_failure_key(value)
        ref = q._save(root, record / 'formal-review-unavailable.json', dict(requester=requester, failure=value,failure_key=failure_key))
        return ('A', sorted(set([*parents,job['step']])), 'Choose a scientific next action; formal review is unavailable: '+reason,
                dict(kind='formal_review_unavailable', unavailable=ref))
    from . import accepted_budget
    head=accepted_budget.read(root)
    ref = q._save(root, record / 'formal-review-request.json', dict(requester=requester,
        prefix=head['prefix'],breadth_snapshot=head['search_ref'],**value))
    return 'A', [value['subject']['producer_step']], value['question'], dict(kind='formal_review', request=ref)


def selected_compiler(root, reference, *, controls_only=False):
    """The exact review subject's compiler, without enumerating other code."""
    from . import execution_inputs
    context, request = _request_original(root, reference)
    subject = request['subject']
    producer, seal = _seal_original(root, subject['producer_step'], subject['producer_seal'], context)
    matches = [row for row in seal.get('compiled_implementations', []) if row['material'] == subject['material']]
    if not matches:return None
    if len(matches) != 1:
        raise q.IntegrityError('Reviewed compiler subject is ambiguous')
    execution_inputs._sealed_material(root, seal, subject['material'],
        source=producer if producer.inherited else None, controls_only=controls_only)
    row = matches[0]
    compiler = execution_inputs.verify_compilation(root, row['compiler'], material=subject['material'],
        client_binding=row.get('client_binding'), source=producer if producer.inherited else None,
        controls_only=controls_only)
    return row['compiler'], compiler


def input_binding(root, reference, *, sources=None, owner=None):
    """Exact material and producer metadata, retaining any supplied original owner."""
    context, request = _request_original(root, reference, owner=owner)
    return _input_binding(root, context, request, sources={} if sources is None else sources)


def _input_binding(root, context, request, *, sources):
    from . import originals, material_references
    subject = request['subject']
    producer, seal = _seal_original(root, subject['producer_step'], subject['producer_seal'], context,
        facts=sources.get(subject['producer_step']))
    facts = sources.setdefault(producer.step, dict(owner=producer, seal=seal))
    if 'job' not in facts:
        facts['job'] = originals.source_job(producer)
    requester = facts['job'] if producer == context else originals.source_job(context)
    settings = originals.source_settings_for_job(context, job=requester)
    expected_contract = settings.get('formal_review_policy', {}).get('contract')
    if request['contract'] != expected_contract or request['question'] != QUESTION:
        raise q.IntegrityError('Formal review inputs differ from the exact requested subject')
    from . import execution_inputs
    source = producer if producer.inherited else None
    execution_inputs._sealed_material(root, seal, subject['material'], source=source)
    selected = dict(label='Exact reviewed artifact', origin_step=subject['producer_step'],
        origin_result_ref=seal['result_ref'], material=subject['material'])
    materials=[subject['material']];scientific=[];steps=[]
    compiled=[row for row in seal.get('compiled_implementations',[]) if row['material']==subject['material']]
    if compiled:
        if len(compiled)!=1:raise q.IntegrityError('Reviewed compiler subject is ambiguous')
        from . import handoff_state
        owner = handoff_state.material_inputs(originals.context_root(producer), facts['job'],
            sources=sources, source=source)
        compiler=execution_inputs.verify_compilation(root,compiled[0]['compiler'],material=subject['material'],
            client_binding=compiled[0].get('client_binding'),source=source,producer_job=(producer, owner))
        if 'code_version' not in compiler and compiled[0].get('client_binding') is not None:
            author=compiler['author']
            originals.resolve_ref(originals.source_for_ref(producer,author),author)
            scientific=[dict(source=str(Path(producer.original_root)/author['path']),path='inputs/review/scientific-implementation.json',size_bytes=author['size_bytes'])]
            materials.extend(scientific)
        for item in compiler['inputs']:
            material=execution_inputs.resolve_native_original(root,item['original'],compiler_job=owner,source=source)
            if material not in materials:materials.append(material)
            steps.append(item['original']['producer_step'])
    selected = material_references.bind_selected([selected], sources=sources)
    return dict(materials=materials, selected=selected, material_sources=sources,
        request=request, context=context,
        compiler=(compiled[0]['compiler'], compiler) if compiled else None,
        **(dict(compiler_scientific_materials=scientific,scientific_source_steps=sorted(set(steps))) if compiled else {}),
        history=dict(prefix=request['prefix'],breadth_snapshot=request['breadth_snapshot'],inputs=[],view={}))


def unavailable(root, step):
    """Read a host failure against its exact sealed requester, never a model label."""
    from . import originals
    source = originals.node(root, step)
    relative = f'native-evidence/{step:03d}/formal-review-unavailable.json'
    if source.inherited:
        if not originals.has_original(source, relative):
            return None
        path = originals.resolve_ref(source, dict(path=relative))
    else:
        path = c.host_record(c.workspace(root, step)) / 'formal-review-unavailable.json'
        if not path.exists() and not path.is_symlink():
            return None
    value=c.read(c.regular(path))
    seal_ref = originals.original_ref(source, f'native-evidence/{step:03d}/result-identity.json')
    seal_ref.pop('origin_identity')
    if (value['requester']!=dict(step=step,seal=seal_ref)
            or value['failure_key']!={key:value['failure'][key] for key in
                ('contract','subject','authors','unresolved_selection','reason')}
            or value['failure']['reason'] is None):
        raise q.IntegrityError('Unavailable review differs from its sealed requester')
    return value


def unavailable_attempts(root, step, *, before_step=None):
    """Validate historical finite-correction originals; new routes never count these."""
    from . import originals
    source = originals.node(root, step)
    key = _bound_failure_key(root, unavailable(root, step)['failure_key'], source=source)
    stop = before_step if before_step is not None else step + 1
    return [prior.step for prior in originals.source_sequence(root, stop)
        if (value := unavailable(root, prior.step)) is not None
        and _bound_failure_key(root, value['failure_key'], source=prior) == key]


def choice_constraints(root, job, references=None):
    """Freeze existing failures, not a retry allowance or a second history store."""
    from . import backends
    backend=backends.selected(backends.role_settings(configuration_updates.for_job(root, job), job=job)).for_job(job)
    return _choice_constraints(root, job, backend, references)


def _choice_constraints(root, job, backend, references):
    if references is None:
        paths=sorted((Path(root)/'native-evidence').glob('*/formal-review-unavailable.json'),key=lambda path:int(path.parent.name))
        references=[q._ref(root,path) for path in paths if int(path.parent.name)<job['step']]
        from . import originals
        for source in originals.source_sequence(root, job['step']):
            if source.inherited and unavailable(root, source.step) is not None:
                references.append(originals.original_ref(source, f'native-evidence/{source.step:03d}/formal-review-unavailable.json'))
    for reference in references:
        value=q._read(root,reference)
        step=value['requester']['step']
        if (not 0<step<job['step'] or reference!=q._ref(root,c.host_record(c.workspace(root,step))/'formal-review-unavailable.json')
                or value!=unavailable(root,step)):
            raise q.IntegrityError('Review choice constraint lost its exact unavailable original')
    return dict(launcher_supported=backend.complete_authorship, unavailable=references)


def validate_choice(root, job, payload, *, inventory):
    """A known unavailable request is an output repair, never another A dispatch."""
    choices=job.get('formal_review_choices')
    if choices is None or payload.get('next_action')!='formal_review':
        return
    from .output_repair import OutputRepairRequired
    selected=c.selected_inputs(inventory)
    value=_request_value(root,selected,job)
    if value['subject'] is None:
        raise OutputRepairRequired('formal_review_unavailable',
            'Select exactly one resolvable scientific implementation for formal_review, or choose another scientific action. No review was dispatched; do not repeat experiments.')
    key = _bound_failure_key(root, value)
    for reference in choices['unavailable']:
        source, failure = _request_original(root, reference)
        if key == _bound_failure_key(root, failure['failure_key'], source=source):
            raise OutputRepairRequired('formal_review_unavailable',
                'Formal review of this exact subject and identity evidence is unavailable. Choose another scientific action or select a different exact subject in this same response. Rewording grants no qualification; do not repeat experiments.')


def public_choices(root, job):
    choices=job.get('formal_review_choices')
    if choices is None:
        return None
    rows=[];seen=set()
    for reference in choices['unavailable']:
        failure=q._read(root,reference)['failure'];subject=failure['subject']
        object_id=None
        if subject is not None:
            seal=q._read(root,subject['producer_seal'])
            materials=sorted(({key:value for key,value in row.items() if key!='file_stat'}
                for row in seal['materials']),key=lambda row:row['path'])
            if subject['material'] not in materials:
                raise q.IntegrityError('Unavailable subject differs from its producer original')
            from . import originals
            role=originals.source_job(originals.node(root, subject['producer_step']))['role']
            object_id=f'{role}{subject["producer_step"]:03d}-I{materials.index(subject["material"])+1:03d}'
        key=(object_id,failure['reason'])
        if key not in seen:
            seen.add(key);rows.append(dict(subject=object_id,reason=failure['reason']))
    return dict(launcher_supported=choices['launcher_supported'], unavailable=rows[:8],omitted_count=max(0,len(rows)-8),
        scope='Each restriction applies only while its exact subject, review contract and verified identity evidence remain unchanged.',
        enforcement='Control rejects unchanged unavailable requests before sealing, using same-session output repair. A different exact singleton may be selected in the same response; ordinary scientific actions retain their own checks.')


def bind_job(root, job, *, binding, settings):
    back = job.get('evidence_return') or {}
    if back.get('kind') != 'formal_review':
        return
    if job['role'] != 'A' or _contract_for_settings(root, settings) is None:
        raise q.IntegrityError('Formal review requires its explicit frozen operator contract')
    request, context = binding['request'], binding['context']
    requester = request['requester']
    if requester['step'] != context.step or requester['step'] >= job['step']:
        raise q.IntegrityError('Formal review request contract or requester changed')
    _seal_original(root, requester['step'], requester['seal'], context,
        facts=binding['material_sources'].get(requester['step']))
    job.update(purpose='formal_review', formal_review=back['request'])


def validate_job(root, job, *, sources=None):
    if not (job.get('formal_review') or (job.get('evidence_return') or {}).get('kind') == 'formal_review'
            or 'formal_review_choices' in job or job.get('formal_review_version') == 1):
        return None
    settings = configuration_updates.for_job(root, job)
    binding = input_binding(root, job['formal_review'], sources=sources) if job.get('formal_review') else None
    return validate_bound_job(root, job, binding=binding, settings=settings, base=settings)


def validate_bound_job(root, job, *, binding, settings, base):
    back = job.get('evidence_return') or {}
    if job.get('formal_review') or back.get('kind') == 'formal_review':
        if (binding is None or back.get('kind') != 'formal_review'
                or back['request'] != job.get('formal_review') or job.get('purpose') != 'formal_review'):
            raise q.IntegrityError('Formal review task differs from its frozen request')
        bind_job(root, dict(job), binding=binding, settings=settings)
        if (job['instruction']!=QUESTION or job['goal_text']!=settings['objective']
                or job['global_materials']!=c._global_materials(root,base=base) or job['direct_refs']
                or job['direct_materials']!=binding['materials'] or job.get('selected_inputs')!=binding['selected']
                or job['direct_entry_points'] or job['history']!=binding['history']
                or job.get('implementation_options')!=[] or job.get('implementation_options_omitted_count')!=0):
            raise q.IntegrityError('Formal review task differs from its exact subject and neutral input boundary')
        work=c.workspace(root,job['step'])
        if ((work/'inputs/history').exists() or (work/'inputs/history').is_symlink()
                or any((work/'inputs/parents').glob('*/conclusion.json'))):
            raise q.IntegrityError('Formal review retained default historical or requester conclusions')
    if 'formal_review_choices' in job:
        from . import backends
        backend = backends.selected(settings, job=job).for_job(job)
        saved = job['formal_review_choices']
        expected = _choice_constraints(root, job, backend, saved['unavailable'])
        if (saved.get('launcher_supported') is True and job.get('role') == 'A'
                and job.get('formal_review_version') == 1 and not job.get('formal_review')
                and job.get('purpose') != 'worker_consultation' and _legacy_pi_host(backend)):
            expected['launcher_supported'] = True
        if type(saved.get('launcher_supported')) is not bool or saved != expected:
            raise q.IntegrityError('Frozen formal review choice constraints changed')
    if job.get('formal_review_version') == 1 and binding is None and _contract_for_settings(root, settings) is None:
        raise q.IntegrityError('Formal review task lost its operator contract')
    return binding


def feedback(root, job):
    back=job.get('evidence_return') or {}
    if back.get('kind')=='formal_review_unavailable':
        failure=q._read(root,back['unavailable'])['failure']
        return dict(status='unavailable',reason=failure['reason'],
                    alternative_examples=['finish','wait'] if job.get('purpose')=='closeout' else ['revise_h','extract','continue_w','finish','wait'],
                    alternatives_scope='Examples only; each schema action retains its own capability, scientific-decision, budget and closeout checks.',
                    formal_review=dict(available=False,scope='Unchanged subject and identity evidence',
                        recovery='Select a different exact subject or supply the missing verifiable identity evidence.'),
                    instruction='Choose another scientific action. formal_review remains a conditional schema choice for a changed subject or identity; an unchanged request is rejected before sealing for same-session output repair, never another review or automatic A turn. Other scientific actions remain available under their own checks.')
    if back.get('kind')=='formal_review_return':
        proof=q._read(root,back['review'])
        return dict(status=proof['status'],verdict=proof['verdict'],independence=proof['independence'],
                    scope='This exact review only; no execution permission.')
    return None


def public(root, job):
    return public_from_binding(job, input_binding(root, job['formal_review']))


def public_from_binding(job, binding):
    request = binding['request']
    material = request['subject']['material']
    scientific = binding.get('compiler_scientific_materials', [])
    implementation = scientific[0]['path'] if scientific else None
    selected = binding.get('compiler')
    if selected is not None and 'code_version' in selected[1]:
        implementation = 'inputs/review/scientific-implementation.json'
    return dict(role='A', question=request['question'],
        review=dict(subject=material['path'], instruction=_contract()['instruction'],
                    **(dict(scientific_implementation=implementation,
                        scientific_inputs=[item['path'] for item in binding['materials']
                            if item!=material and item not in scientific],
                        implementation_relation='The readable implementation and scientific inputs are exact compiler originals for this selected subject; control retains and verifies the native package privately.') if implementation is not None else {}),
                    scope=_contract()['scope'],
                    claims='Test claims in the exact artifact against the original global objective and constraints; absent claims or evidence remain unknown.',
                    requester_context='Requester rationale and conclusions are not default inputs. Host audit originals remain retained; any on-demand file reads are not completely observed. This is not blinded review or access isolation.'),
        global_inputs=[row['path'] for row in job['global_materials']],
        final_response=list(schema()['properties']), outputs='artifacts/')


def _qualification(root, job, payload, seal, *, legacy=False):
    context, request = _request_original(root, job['formal_review'])
    sources = {}
    _input_binding(root, context, request, sources=sources)
    return _qualification_from_facts(root, job, payload, seal, request=request, sources=sources, legacy=legacy)


def _qualification_from_facts(root, job, payload, seal, *, request, sources, legacy):
    subject = request['subject']
    original = sources[subject['producer_step']]
    producer = original['owner']
    if job.get('fork_source'):
        subject = dict(subject, producer_seal=dict(subject['producer_seal'], origin_identity=producer.origin_identity))
    scope = set()
    recorded = authors(root, subject['producer_step'], source=producer, historical=True,
        scope=scope, producer_facts=original)
    reviewer = participants(root, job, seal, historical=True, scope=scope)
    return _review_proof(job, payload, seal, request, subject, recorded, reviewer, scope=scope, legacy=legacy)


def _review_proof(job, payload, seal, request, subject, recorded, reviewer, *, scope, legacy):
    """Validate original identities before applying today's eligibility to a new seal."""
    if request['authors'] != recorded:
        raise q.IntegrityError('Formal review contract or subject authors changed')
    restricted = not legacy and 'mac_pi_host' in scope
    independent = 'unknown' if restricted else review_rules.independence(
        [tuple(row) for row in recorded['participants']], [tuple(row) for row in reviewer['participants']],
        authors_complete=recorded['complete'], reviewers_complete=reviewer['complete'])
    return dict(version=1, review_step=job['step'], subject=subject, request=job['formal_review'],
        contract=request['contract'], authors=recorded, reviewer=reviewer,
        native_authorship=seal.get('native_authorship'), raw_ref=seal['raw_ref'], result_ref=seal['result_ref'],
        verdict=payload['verdict'], independence=independent,
        **(dict(ineligibility='native_authorship_unisolated') if restricted else {}),
        status='passed' if independent=='independent' and payload['verdict']=='pass' else 'not_qualified')


def seal_review(root, job, payload, seal):
    context, request = _request_original(root, job['formal_review'])
    sources = {}
    _input_binding(root, context, request, sources=sources)
    return seal_bound_review(root, job, payload, seal, binding=dict(request=request, material_sources=sources))


def seal_bound_review(root, job, payload, seal, *, binding):
    """New and interrupted publications use the same accepted subject once."""
    path = c.host_record(c.workspace(root, job['step'])) / 'formal-review.json'
    ref = q._ref(root, path) if path.exists() else None
    existing = q._read(root, ref) if ref is not None else None
    if ref is not None and not isinstance(existing, dict):
        raise q.IntegrityError('Formal review qualification differs from its sealed originals')
    proof = _qualification_from_facts(root, job, payload, seal, request=binding['request'],
        sources=binding['material_sources'], legacy=ref is not None and 'ineligibility' not in existing)
    if ref is None:
        return q._save(root, path, proof)
    if existing != proof:
        raise q.IntegrityError('Formal review qualification differs from its sealed originals')
    return ref


def _validate_review(root, job, payload, seal, ref):
    proof = q._read(root, ref) if ref is not None else None
    if proof is None or proof != _qualification(root, job, payload, seal, legacy='ineligibility' not in proof):
        raise q.IntegrityError('Formal review qualification differs from its sealed originals')


def validate_seal(root, job, payload, seal):
    if job.get('formal_review_version')==1 and 'native_authorship' not in seal:
        raise q.IntegrityError('Sealed task lost its native authorship original')
    if job.get('formal_review'):
        _validate_review(root, job, payload, seal, seal.get('formal_review'))
    elif 'native_authorship' in seal:
        participants(root, job, seal)


def return_route(root, job, parents):
    _, request = _request_original(root, job['formal_review'])
    seal = c.read(c.host_record(c.workspace(root, job['step'])) / 'result-identity.json')
    return 'A', sorted(set([*parents, request['requester']['step'], job['step']])), \
        'Use the exact formal review findings and limitations to choose the scientific next action.', \
        dict(kind='formal_review_return', review=seal['formal_review'])


def _reference_owner(root, step, reference, *, base, owners, context=None):
    """Select an exact source from facts already owned by this operation."""
    from . import originals
    identity = reference.get('origin_identity')
    if identity is None and context is not None:
        return originals.at_step(context, step)
    for owner in owners:
        if owner.step == step and (owner.origin_identity == identity if identity is not None else not owner.inherited):
            return owner
    if identity is None:
        return originals.node_from_base(root, step, base=base)
    local = dict(goal_id=base['goal_id'], settings_ref=dict(path=str(Path(root) / 'settings.json')))
    if identity == local:
        return originals.NodeSource(identity, step, str(root), Path(root))
    for owner in owners:
        if owner.inherited:
            return originals.at_step(originals.source_for_ref(owner, reference), step)
    manifest = originals._manifest(root)
    if manifest is None:
        raise q.IntegrityError('Formal review receipt lost its original instance')
    return originals._source(root, manifest, identity, step)


def _receipt_subject_origin(root, receipt, proof, *, base, context, owners):
    if 'origin_identity' not in receipt:
        return None
    from . import originals
    subject = proof['subject']
    if context.inherited:
        return originals.dependency(context, subject['producer_step'],
            seal_ref=subject['producer_seal']).origin_identity
    return _reference_owner(root, subject['producer_step'], {}, base=base,
        owners=owners).origin_identity


def _receipt_original(root, receipt, *, base, owners):
    """Read one receipt through its declared origin, without rereading settings."""
    from . import originals
    identity = receipt.get('origin_identity')
    if identity is None:
        proof = q._read(root, receipt)
        owner = _reference_owner(root, proof['review_step'], receipt, base=base, owners=owners)
    else:
        owner = next((row for row in owners if row.origin_identity == identity), None)
        if owner is None:
            owner = _reference_owner(root, 1, receipt, base=base, owners=owners)
        proof = q._read(root, receipt, source=owner)
        owner = originals.at_step(owner, proof['review_step'])
    return owner, proof


def subject_from_receipt_facts(receipt, *, proof, producer_origin):
    """Interpret a produced receipt without resolving or reopening its subject."""
    subject = copy.deepcopy(proof['subject'])
    if 'origin_identity' in receipt:
        subject['producer_seal'].setdefault('origin_identity', producer_origin)
    return subject


def receipt_facts(root, receipt, *, proof, owner, base, sources, requests):
    """Load only this selected review's remaining originals, each once."""
    root = Path(root).resolve()
    from . import originals
    owners = [facts['owner'] for facts in sources] + [row['owner'] for row in requests]
    context = originals.at_step(owner, proof['review_step'])
    selected = next((facts for facts in sources if facts['owner'] == context), None)
    if selected is None:
        selected = dict(owner=context)
        sources.append(selected)
    if 'job' not in selected:
        selected['job'] = originals.source_job(context)
    if 'seal' not in selected:
        with handoff_state.loading():
            if not context.inherited:
                handoff_state._accepted_marker(root, proof['review_step'], context)
            selected['seal'] = c.read(originals.source_record(context, 'result-identity.json'))
    job, seal = selected['job'], selected['seal']
    if 'accepted_result' not in selected:
        with handoff_state.loading():
            selected['accepted_result'] = c.read(originals.source_record(context, 'result.json'))
    reference = job['formal_review']
    request_owner = _reference_owner(root, context.step, reference,
        base=base, owners=[*owners, context], context=context)
    retained = next((row for row in requests
        if row['owner'].origin_identity == request_owner.origin_identity and row['reference'] == reference), None)
    if retained is None:
        retained = dict(owner=request_owner, reference=reference,
            value=q._read(root, reference, source=request_owner))
        requests.append(retained)
    if context.inherited:
        bound_receipt = dict(seal.get('formal_review') or {})
        bound_receipt.setdefault('origin_identity', context.origin_identity)
    else:
        bound_receipt = seal.get('formal_review')
    # Older Pi passes record only the session name, which was shared by the
    # mounted and unisolated providers. Resolve their scope at this read boundary.
    scope = set()
    if proof.get('version') == 1 and proof['status'] == 'passed':
        if any(kind == 'pi_native_session' for kind, _ in proof['reviewer']['participants']):
            if participants(root, job, seal, source=context, historical=True, scope=scope) != proof['reviewer']:
                raise q.IntegrityError('Pi reviewer lacks a complete native authorship proof')
        if any(kind == 'pi_native_session' for kind, _ in proof['authors']['participants']):
            subject = proof['subject']
            step = subject['producer_step']
            producer = (originals.dependency(context, step, seal_ref=subject['producer_seal'])
                if context.inherited else _reference_owner(root, step, subject['producer_seal'],
                    base=base, owners=owners))
            author_scope = retained.setdefault('author_scope', set())
            if authors(root, step, source=producer, memo=retained.setdefault('authors', {}),
                    historical=True, scope=author_scope, accepted_sources=sources) != proof['authors']:
                raise q.IntegrityError('Pi subject lacks a complete native authorship proof')
            scope.update(author_scope)
    if 'mac_pi_host' in scope:
        # A historical task may retain only the exact pass that was issued.
        # Check its request, selected subject and accepted verdict before
        # excluding it from current admission. No live session is consulted.
        request = retained['value']
        subject = request['subject']
        if job.get('fork_source'):
            original = dict(subject['producer_seal'])
            original.setdefault('origin_identity', request_owner.origin_identity)
            subject = dict(subject, producer_seal=original)
        expected = _review_proof(job, selected['accepted_result'], seal, request, subject,
            proof['authors'], proof['reviewer'], scope=scope, legacy=True)
        if expected != proof:
            raise q.IntegrityError('Historical formal review differs from its sealed originals')
    producer_origin = _receipt_subject_origin(root, receipt, proof,
        base=base, context=context, owners=[*owners, context])
    return dict(proof=proof, request=retained['value'], bound_receipt=bound_receipt,
        ineligibility='native_authorship_unisolated' if 'mac_pi_host' in scope else None,
        subject=subject_from_receipt_facts(receipt, proof=proof, producer_origin=producer_origin))


def eligible_review_from_facts(subject, receipt, *, facts):
    """Only a compatible historical pass can be excluded solely for host scope."""
    proof, request = facts['proof'], facts['request']
    if (facts['bound_receipt'] != receipt or facts['subject'] != subject
            or proof['contract'] != request['contract'] or proof['status'] != 'passed'):
        raise ValueError('Exact subject has no compatible independent sealed pass')
    return facts.get('ineligibility') is None


def require_review_from_facts(subject, receipt, *, facts):
    """Accept a produced exact sealed pass without reading any originals."""
    if not eligible_review_from_facts(subject, receipt, facts=facts):
        raise ValueError('Exact subject has no compatible independent sealed pass: ' + facts['ineligibility'])
    return receipt


def subject_for_receipt(root, receipt):
    """Independent query for a retained exact subject; original bytes stay intact."""
    root = Path(root).resolve()
    if 'origin_identity' not in receipt:
        return subject_from_receipt_facts(receipt, proof=q._read(root, receipt), producer_origin=None)
    base = c.settings(root)
    context, proof = _receipt_original(root, receipt, base=base, owners=[])
    producer_origin = None
    if 'origin_identity' in receipt:
        producer_origin = _receipt_subject_origin(root, receipt, proof, base=base,
            context=context, owners=[context])
    return subject_from_receipt_facts(receipt, proof=proof, producer_origin=producer_origin)


def require_review(root, subject, receipt):
    """Independent admission entrypoint for an explicit exact sealed receipt."""
    root = Path(root).resolve()
    base = c.settings(root)
    context, proof = _receipt_original(root, receipt, base=base, owners=[])
    facts = receipt_facts(root, receipt, proof=proof, owner=context, base=base, sources=[], requests=[])
    return require_review_from_facts(subject, receipt, facts=facts)
