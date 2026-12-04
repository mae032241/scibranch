"""Pi interface completion; deterministic peers are not scientific evidence.

Process nodes run the production durable runner outside pytest, never cleanup a
native group in the pytest process. No provider, installation or live model.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

import pytest

from scidiscovery.research_loop import (accepted_prefix, budget, continuation,
    contracts as c, delivery_review, execution, experiment_client,
    native, native_recovery, research_config, shared_input_views as views)
from scidiscovery.research_loop import pi_backend as pi, pi_namespace, pi_sessions, pi_transport
from test_pi_backend_v2 import (AUX, FAKE_RPC, FINAL, OPTIONS, PROFILE, STAMP, TOKENS,
    USAGE, adapter, collect_separately, configure_installed_pi_fixture, installed_pi_fixture,
    loopback, message, options, require_namespace, settings)

RESUME = dict(protocol='pi_rpc_v1', usage_scope='turn', max_attempts=1,
    output_repair=True, output_only=True, execution_wake=False)


def original(tmp_path, rows=None, *, profile=PROFILE):
    home, work = tmp_path/'home', tmp_path/'workspace'
    (home/'sessions').mkdir(parents=True); work.mkdir()
    path = home/'sessions/pi-session.jsonl'
    header = dict(type='session', version=3, id='exact-session', timestamp=STAMP, cwd=str(work))
    rows = rows if rows is not None else [
        dict(type='message', id='user', parentId=None, timestamp=STAMP,
            message=dict(role='user', content='Original task', timestamp=0)),
        dict(type='message', id='msg', parentId='user', timestamp=STAMP,
            message=dict(message(), provider=profile['model'].split('/', 1)[0],
                model=profile['model'].split('/', 1)[1], thinkingLevel=profile['reasoning_effort']))]
    data = ''.join(json.dumps(row)+'\n' for row in [header, *rows]).encode()
    path.write_bytes(data)
    info = path.stat()
    session = dict(backend='pi', home=str(home), workspace=str(work), path=str(path),
        thread_id='exact-session', profile=dict(profile), header=json.dumps(header)+'\n',
        identity=[info.st_dev, info.st_ino], size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    return home, work, path, session


@pytest.mark.parametrize('role', list('HWAE'))
@pytest.mark.parametrize('formal', [False, True])
def test_ordinary_roles_and_owner_response_schemas_use_one_pi_request(tmp_path, role, formal):
    backend = adapter()
    backend.project_skills(tmp_path, settings(), dict(role=role, formal_review=formal))
    home, work = tmp_path/'home', tmp_path/'workspace'
    backend.bind_attempt(home, work)
    backend.launch(PROFILE, work, None, None, 'Original role contract')
    schema = dict(type='object', properties={'owner_field': {'const': role}}, required=['owner_field'])
    prompt = 'Original role contract\nOriginal task, scope, permissions and budget'
    request = backend.request(prompt, profile=PROFILE, work=work, schema=None,
        formal_review=formal, response_schema=schema).decode()
    assert request.count(prompt) == 1
    assert request.count(json.dumps(schema, separators=(',', ':'))) == 1
    assert backend.complete_authorship is True and backend.authorship_scope({}) is False
    with pytest.raises(ValueError):
        backend.request(prompt, profile=dict(PROFILE, model='fixture/other'), work=work,
            schema=None, response_schema=schema)


@pytest.mark.parametrize('role', list('HWAE'))
def test_pi_same_context_reuses_only_the_delivered_role_rules_and_schema(tmp_path, role):
    from scidiscovery.research_loop.guidance import REQUEST_CONVENTIONS

    home, work, path, session = original(tmp_path)
    backend = adapter()
    backend.validate_resume_session(session, work, home)
    backend.bind_attempt(home, work, session)
    backend.launch(PROFILE, work, None, None, '')
    job = dict(role=role, step=1, native_role_instruction='Original role instruction',
        role_purpose_instruction='Original response rule')
    schema_heading = 'Current required final response JSON Schema:'

    def request(intent, *, current=job, retained=None, verified=None):
        delivery = {}
        prompt, instruction, schema = native.render_scientific_request(current, {}, intent,
            backend_name='pi', instruction_transport='prompt', retained_pi_response=retained,
            resume_session_accepted=verified, response_delivery=delivery)
        wire = backend.request(prompt, profile=PROFILE, work=work, schema=None, response_schema=schema,
            response_schema_retained=delivery['pi_schema_retained']).decode()
        return wire, instruction, schema, delivery['request_pi_response_binding']

    fresh, _, fresh_schema, binding = request({})
    unverified_wire = backend.request('Unverified resume', profile=PROFILE, work=work, schema=None,
        response_schema=fresh_schema, response_schema_retained=True).decode()
    assert schema_heading in unverified_wire
    outcome = dict(native_backend='pi', native_started=True, terminal_observed=True,
        thread_id=session['thread_id'], native_identity=dict(session=session),
        request_pi_response_binding=dict(binding, session_ctime_ns=path.stat().st_ctime_ns))
    retained = backend.retained_response_binding(session, outcome)
    assert retained == outcome['request_pi_response_binding']
    resume = dict(context_mode='same_context', session=session)
    compact, instruction, schema, current_binding = request(resume, retained=retained, verified=True)
    assert instruction == '' and schema == fresh_schema and current_binding == binding
    assert compact.startswith('Continue from the existing task')
    assert 'Return only one JSON object' in compact
    repeated = ['Original role instruction', REQUEST_CONVENTIONS, 'Original response rule', schema_heading]
    if role == 'W': repeated.append(c.W_STANDING_RULES)
    for wire in (fresh, request(resume)[0], request(resume, retained=retained, verified=False)[0],
            request(dict(resume, context_mode='new_context'), retained=retained, verified=True)[0]):
        assert all(part in wire for part in repeated)
    assert all(part not in compact for part in repeated)

    repair = dict(resume, output_repair=dict(code='invalid_json', diagnostic='Invalid original JSON.'))
    repaired, _, repair_schema, _ = request(repair, retained=retained, verified=True)
    assert repair_schema == fresh_schema and schema_heading in repaired
    assert native.OUTPUT_REPAIR_INSTRUCTION in repaired and 'Original response rule' in repaired
    assert 'Original role instruction' not in repaired

    changed_rules = dict(job, role_purpose_instruction='Updated response rule')
    updated, _, updated_schema, _ = request(resume, current=changed_rules, retained=retained, verified=True)
    assert 'Updated response rule' in updated and 'Original response rule' not in updated
    assert updated_schema == fresh_schema and schema_heading not in updated
    if role == 'W':
        changed_schema = dict(job, optional_worker_summary=True)
        updated, _, updated_schema, _ = request(resume, current=changed_schema, retained=retained, verified=True)
        assert updated_schema != fresh_schema and schema_heading in updated
        assert json.dumps(updated_schema, separators=(',', ':')) in updated
        assert schema_heading in backend.request('Updated schema', profile=PROFILE, work=work, schema=None,
            response_schema=updated_schema, response_schema_retained=True).decode()
        _, author_instruction, _ = native.render_scientific_request(job, {}, resume, backend_name='pi',
            instruction_transport='prompt', retained_pi_response=retained, resume_session_accepted=True,
            author=dict(facts='author-closeout-facts.json', limits={}))
        assert native.AUTHOR_INSTRUCTION in author_instruction
    changed_base = dict(job, native_role_instruction='Updated role instruction')
    updated, _, _, _ = request(resume, current=changed_base, retained=retained, verified=True)
    assert 'Updated role instruction' in updated and schema_heading in updated


def test_pi_retained_response_binding_requires_delivered_unchanged_session(tmp_path):
    home, work, path, session = original(tmp_path)
    backend = adapter()
    outcome = dict(native_backend='pi', native_started=True, native_activity_observed=True,
        thread_id=session['thread_id'], native_identity=dict(session=session), request_pi_response_binding=dict(
            instruction='a'*64, schema='b'*64, session_ctime_ns=path.stat().st_ctime_ns))
    assert backend.retained_response_binding(session, outcome) is None
    backend.validate_resume_session(session, work, home)
    assert backend.retained_response_binding(session, outcome) is not None
    for damage in (dict(native_started=False), dict(native_activity_observed=False), dict(thread_id='another'),
            dict(technical_diagnostic=dict(original_call_state='not_submitted')),
            dict(native_identity=dict(session=dict(session, size_bytes=1))), dict(request_pi_response_binding=None)):
        assert backend.retained_response_binding(session, dict(outcome, **damage)) is None
    path.write_bytes(path.read_bytes().replace(b'Original task', b'Replaced task'))
    backend.validate_resume_session(session, work, home)
    assert backend.retained_response_binding(session, outcome) is None


@pytest.mark.parametrize('damage', [None, 'different_prompt', 'edited_context'])
def test_pi_response_receipt_requires_exact_persisted_request(tmp_path, damage):
    home, work = tmp_path/'home', tmp_path/'workspace'
    work.mkdir()
    backend = adapter()
    backend.bind_attempt(home, work)
    backend.launch(PROFILE, work, None, None, '')
    meter = backend.meter(home, work)
    request = backend.request('Owner request', profile=PROFILE, work=work, schema=None,
        response_schema=dict(type='object')).decode()
    rows = [dict(type='session', version=3, id='exact-session', timestamp=STAMP, cwd=str(work)),
        dict(type='message', id='user', parentId=None, timestamp=STAMP,
            message=dict(role='user', content='Other request' if damage=='different_prompt' else request, timestamp=0)),
        dict(type='message', id='msg', parentId='user', timestamp=STAMP, message=message())]
    if damage == 'edited_context':
        rows.append(dict(type='context_edit', id='edit', parentId='msg', timestamp=STAMP))
    meter.path.write_text(''.join(json.dumps(row)+'\n' for row in rows))
    meter.terminal()
    binding = dict(instruction='a'*64, schema='b'*64, rules='c'*64)
    receipt = backend.response_binding_receipt(binding)
    if damage is None:
        assert receipt == dict(binding, session_ctime_ns=meter.path.stat().st_ctime_ns)
    else:
        assert receipt is None


@pytest.mark.parametrize('kind,used,role,field,choices', [
    ('delivery_review', 0, 'A', 'next_action', ['deliver', 'finish', 'resume_research', 'continue_w']),
    ('delivery_review', 1, 'A', 'next_action', ['deliver', 'finish', 'resume_research']),
    ('delivery_correction', 1, 'W', 'stage_intent', ['continue', 'handoff', 'decision']),
])
def test_v3_pi_request_keeps_current_delivery_schema_and_remaining_shared_budget(
        tmp_path, monkeypatch, kind, used, role, field, choices):
    # Frozen phase/balance rendering only, not a review verdict or execution
    # allocation. The shared owner, not Pi, narrows correction and final routes.
    job = dict(step=3, role=role, research_strategy_version=3,
        evidence_return=delivery_review.make(kind, 2, used))
    status = dict(shared_seconds_remaining=11, shared_observed_tokens_remaining=19)
    remaining = dict(remaining_observed_tokens=7, remaining_active_seconds=5,
        previous_consumed_observed_tokens=44, mode='soft_targets')
    originals = copy.deepcopy((job, status, remaining))
    prompt, instruction, schema = native.render_scientific_request(job, {}, {},
        backend_name='pi', instruction_transport='prompt', budget_status=status, remaining=remaining)
    assert schema['properties'][field]['enum'] == choices
    if kind == 'delivery_correction':
        assert schema['properties']['search_plan'] == dict(type='null')
        assert 'consultation_question' not in c.response_instructions(job)['stage_response']
    backend = adapter(); work = tmp_path/'workspace'
    backend.bind_attempt(tmp_path/'home', work)
    backend.launch(PROFILE, work, None, None, instruction)
    def forbidden(*a, **kw): pytest.fail('Request consumer reacquired control or launched a process')
    with monkeypatch.context() as guarded:
        for name in ('stat', 'open', 'resolve'): guarded.setattr(Path, name, forbidden)
        guarded.setattr(c, 'read', forbidden)
        guarded.setattr(subprocess, 'Popen', forbidden)
        request = backend.request(prompt, profile=PROFILE, work=work, schema=None,
            response_schema=schema).decode()
    assert request.count(prompt) == 1
    for value in (schema, status, remaining):
        assert request.count(json.dumps(value, ensure_ascii=False, separators=(',', ':'))) == 1
    assert (job, status, remaining) == originals
    assert backend.complete_authorship is True


@pytest.mark.parametrize('question', [None, '', ' \t', 'What limitation remains in the exact retained observation?'])
def test_v3_pi_review_question_uses_current_acceptance_without_rewriting_original(tmp_path, question):
    from scidiscovery.research_loop.output_repair import OutputRepairRequired
    job = dict(role='W', research_strategy_version=3)
    payload = dict(summary='Mechanical consultation', scientific_result='No scientific qualification.',
        limitations=['Source contract fixture only.'], stage_intent='review')
    if question is not None: payload['consultation_question'] = question
    raw = (' \n' + json.dumps(payload) + '\n\t').encode()
    path = tmp_path/'science-output.json'; path.write_bytes(raw)
    if question is None or not question.strip():
        with pytest.raises(OutputRepairRequired, match='consultation_question'):
            c.science_payload(path, 'W', **c.response_options(job))
    else:
        assert c.science_payload(path, 'W', **c.response_options(job)) == payload
    assert path.read_bytes() == raw


@pytest.mark.parametrize('workspace', ['read-only', 'workspace-write'])
def test_explicit_pi_configuration_accepts_roles_resume_and_retains_current_defaults(tmp_path, workspace):
    value = options(tmp_path, native_options=dict(OPTIONS, workspace=workspace), resume_policy=dict(RESUME),
        role_profiles={r: {'reasoning_effort': 'low'} for r in 'HWAE'},
        worker_profiles={'unused': {'model': 'fixture/another-exact-model'}},
        worker_fragment_policy={'context': 'same_session'})
    before = copy.deepcopy(value)
    normalized = research_config.normalize(value)
    assert value == before
    assert normalized['native_options']['workspace'] == workspace
    assert normalized['resume_policy'] == RESUME
    assert normalized['worker_fragment_policy'] == {
        'context': 'same_session', 'max_context_windows': 1, 'context_handoff_version': 2}
    assert normalized['experiment_mode'] == 'external'  # Explicit fixture scope, not provider cadence.
    assert adapter().default_experiment_mode() == 'local'
    assert pi.DEFAULT_RESUME_POLICY['protocol'] == 'pi_rpc_v1'
    assert pi.DEFAULT_RESUME_POLICY['output_repair'] is True
    assert before['search_policy'] is None
    assert 'search_policy' in value and 'search_policy' in normalized
    assert normalized['search_policy'] == value['search_policy'] == before['search_policy']


@pytest.mark.parametrize('bad', [dict(protocol='other'), dict(usage_scope='session'),
    dict(max_attempts=0), dict(max_attempts=True), dict(max_attempts=3),
    dict(native_home='/auth-redirect'), dict(output_only='true'), dict(unknown=True)])
def test_invalid_resume_protocol_and_auth_redirect_refuse_without_effects(monkeypatch, bad):
    def forbidden(*a, **kw):pytest.fail('Invalid declarations acquired mutable state')
    monkeypatch.setattr(Path, 'open', forbidden); monkeypatch.setattr(Path, 'stat', forbidden)
    monkeypatch.setattr(Path, 'resolve', forbidden); monkeypatch.setattr(subprocess, 'Popen', forbidden)
    with pytest.raises(ValueError):pi.Pi.validate_declaration(settings(resume_policy={**RESUME, **bad}))


def test_isolated_session_home_never_changes_inherited_home_or_pi_auth():
    env = dict(HOME='/original/home', PI_CODING_AGENT_DIR='/original/agent', OTHER='retained')
    before = dict(env); backend = adapter()
    backend.apply_home(env, Path('/private/framework/session-home'), isolated=True)
    assert env == before
    assert backend.actual_home(env, Path('/workspace'), Path('/private/framework/session-home'), isolated=True) == Path('/private/framework/session-home')


def test_new_pi_default_resume_grants_shared_finite_recovery_without_changing_frozen_policy(monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, 'which', lambda executable: '/explicit/native/pi')
    selected = adapter().default_resume_policy()
    assert selected['launcher'] == ['/explicit/native/pi']
    expected = dict(pi.DEFAULT_RESUME_POLICY, automatic_recovery=native_recovery.policy({}))
    assert selected['policy'] == expected
    assert selected['policy']['automatic_recovery']['max_retries'] == 8
    assert selected['policy']['automatic_recovery']['max_attempts'] == 8
    pi.validate_resume_policy(selected['policy'])
    assert 'native_home' not in selected['policy']
    frozen = dict(RESUME)
    pi.validate_resume_policy(frozen)
    assert frozen == RESUME and 'automatic_recovery' not in frozen


def test_observed_session_identity_and_session_event_are_exact_pure_projections(tmp_path, monkeypatch):
    backend = adapter(); home, work = tmp_path/'home', tmp_path/'workspace'
    backend.bind_attempt(home, work); backend.launch(PROFILE, work, None, None, 'scope')
    meter = backend.meter(home, work)
    assert backend.identity(meter, None)['path'] is None
    assert backend.identity(meter, None)['session'] is None
    path = home/'sessions/pi-session.jsonl'
    header = dict(type='session', version=3, id='exact-session', timestamp=STAMP, cwd=str(work))
    path.write_text(json.dumps(header)+'\n'+json.dumps(dict(type='message', id='msg',
        parentId=None, timestamp=STAMP, message=message()))+'\n')
    backend.poll_observation(meter)
    assert backend.identity(meter, 'exact-session')['session'] is None
    backend.finish_observation(meter, required=False)
    identity = backend.identity(meter, 'exact-session')
    binding = identity['session']
    assert binding['path'] == str(path) and binding['sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    event = dict(type='pi.session_bound', thread_id='exact-session', path=str(path),
        workspace=str(work), profile=dict(PROFILE))
    backend.validate_resume_session(binding, work, home)
    def forbidden(*a, **kw):pytest.fail('Pure identity/session validator reopened original facts')
    monkeypatch.setattr(Path, 'open', forbidden); monkeypatch.setattr(Path, 'stat', forbidden)
    monkeypatch.setattr(Path, 'resolve', forbidden); monkeypatch.setattr(os, 'open', forbidden)
    assert backend.identity(meter, 'exact-session') == identity
    backend.validate_session_event(event, 'exact-session')
    for key, value in [('path', '/different'), ('workspace', '/different'), ('thread_id', 'different'),
            ('profile', dict(PROFILE, model='fixture/different'))]:
        with pytest.raises(ValueError):backend.validate_session_event({**event, key: value}, 'exact-session')


def test_prelaunch_identity_is_not_a_planned_session_original(tmp_path):
    backend = adapter(); home, work = tmp_path/'home', tmp_path/'workspace'
    backend.bind_attempt(home, work); backend.launch(PROFILE, work, None, None, 'scope')
    meter = backend.meter(home, work)
    outcome = dict(stop_reason='shared_input_view_unsupported', native_started=False,
        returncode=None, terminal_observed=False, native_activity_observed=False, thread_id=None,
        native_thread_event=None, native_failure=None, cleanup=None, native_identity=backend.identity(meter, None),
        native_stream=dict(size_bytes=0), metering=meter.snapshot(), shared_inputs=dict(enforcement='not_started'))
    assert native_recovery.never_started(outcome)
    assert not native_recovery.never_started(dict(outcome, native_started=True))
    assert not native_recovery.never_started(dict(outcome, native_identity={'path': str(meter.path)}))
    for kind in ('resume', 'automatic_recovery', 'technical_restart'):
        assert backend.recovery_capability(kind)['status'] == 'supported'
    for kind in ('format_fallback', 'arbitrary_replay'):
        assert backend.recovery_capability(kind)['status'] == 'unsupported'


def failed_controlled_exit(tmp_path, *, diagnostic='fetch failed'):
    """One settled failed native turn and its exact pure lifecycle receipt."""
    from scidiscovery.research_loop import pi_observation
    backend = adapter(); home, work = tmp_path/'home', tmp_path/'workspace'
    backend.bind_attempt(home, work)
    args = backend.launch(PROFILE, work, None, None, 'Original scope')
    meter = backend.meter(home, work)
    meter.observation.prompt_hash = 'b' * 64
    proof = backend._observation_proof
    policy = pi_transport.resource_policy()
    argv = [*args[4:], '--extension', proof['extension']]
    backend._launch_evidence = dict(kind='pi_cli_closed_resources_v1', launcher=argv[0],
        resource_policy=policy, resources=[], observer=dict(proof), source_readonly=True,
        observer_source=dict(version=1, path=proof['extension'], sha256='a'*64, size_bytes=1))
    backend.event(dict(type='session', version=3, id='exact-session', timestamp=STAMP, cwd=str(work)))
    failure = backend.event(dict(type='message_end', message=dict(message(reason='error'),
        errorMessage=diagnostic)))['failure']
    settled = backend.event(dict(type='agent_settled', aborted=False))
    assert settled.get('failed') is True
    assert not settled.get('completed') and 'result_text' not in settled
    assert backend.authorship_scope({}) is False
    start = dict(type=pi_observation.BOUND, nonce=proof['nonce'], path=proof['path'],
        workspace=proof['workspace'], session_id='exact-session')
    receipt = dict(type=pi_transport.CONTROLLED_EXIT, version=1, argv=argv,
        session_id='exact-session', path=proof['path'], workspace=str(work), profile=dict(PROFILE),
        resource_policy=policy, resources=[], observer_start=start,
        observer_command=pi_observation.command_proof(proof['extension']),
        prompt_sha256=meter.observation.prompt_hash, disposition='started',
        settled=dict(type='agent_settled', aborted=False), idle=True, stdin_closed=True,
        stdout_eof=True, drained=True, pending_commands=0, returncode=0)
    return backend, meter, receipt, failure


@pytest.mark.parametrize('diagnostic,category', [('fetch failed', 'temporary'),
    ('401: {"type":"invalid_api_key"}', 'permanent'), ('unqualified native diagnostic', 'unknown')])
def test_settled_failed_controlled_exit_keeps_failure_without_completion_or_authorship(
        tmp_path, monkeypatch, diagnostic, category):
    backend, meter, receipt, failure = failed_controlled_exit(tmp_path, diagnostic=diagnostic)
    original = copy.deepcopy(receipt)
    def forbidden(*args, **kwargs): pytest.fail('Lifecycle consumer reacquired originals or launched work')
    monkeypatch.setattr(Path, 'open', forbidden)
    monkeypatch.setattr(Path, 'stat', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    assert backend.event(receipt) == {}
    assert backend._controlled_exit == original and receipt == original
    assert meter.observation.fault is None
    assert backend.engine.final is None and backend.engine.failures == [failure]
    assert backend.combine_failures([failure])['category'] == category
    assert backend.identity(meter, 'exact-session')['participant_scope'] == 'unsupported'


@pytest.mark.parametrize('change', [dict(returncode=1), dict(prompt_sha256='c'*64),
    dict(session_id='different'), dict(profile=dict(PROFILE, model='fixture/different')),
    dict(drained=False), dict(settled=dict(type='agent_settled', aborted=True))])
def test_failed_controlled_exit_still_rejects_changed_identity_or_unverified_lifecycle(tmp_path, change):
    backend, meter, receipt, _ = failed_controlled_exit(tmp_path)
    event = backend.event(dict(receipt, **change))
    assert event['failed'] and event['failure']['category'] == 'unknown'
    assert meter.observation.fault == 'pi_authorship_exit_invalid'
    assert backend._controlled_exit is None and 'completed' not in event


def test_failed_controlled_exit_cannot_be_accepted_twice(tmp_path):
    backend, meter, receipt, _ = failed_controlled_exit(tmp_path)
    assert backend.event(receipt) == {}
    assert backend.event(receipt)['failure']['category'] == 'unknown'
    assert meter.observation.fault == 'pi_authorship_exit_invalid'


@pytest.mark.parametrize('content', ['Original task', [dict(type='text', text='Original task')]])
def test_resume_user_message_accepts_text_and_text_blocks_without_summary(content):
    pi_sessions.validate_message(dict(role='user', content=content, timestamp=0), PROFILE)


@pytest.mark.parametrize('role', ['compactionSummary', 'branchSummary'])
def test_resume_summary_message_accepts_string_summary(role):
    pi_sessions.validate_message(dict(role=role, summary='Original summary', timestamp=0), PROFILE)


@pytest.mark.parametrize('role', ['compactionSummary', 'branchSummary'])
@pytest.mark.parametrize('fields', [{}, dict(summary=None), dict(summary=1)])
def test_resume_summary_message_rejects_missing_or_non_string_summary(role, fields):
    with pytest.raises(ValueError, match='Pi resume summary invalid'):
        pi_sessions.validate_message(dict(role=role, timestamp=0, **fields), PROFILE)


@pytest.mark.parametrize('fields', [dict(role='user'), dict(role='user', content=None),
    dict(role='user', content=[dict(type='text', text=1)]), dict(role='unknown', content='Original task')])
def test_resume_user_content_and_unknown_role_still_reject_with_summary(fields):
    with pytest.raises(ValueError):
        pi_sessions.validate_message(dict(timestamp=0, summary='Not a content substitute', **fields), PROFILE)


def test_resume_uses_owner_original_once_and_bills_only_appended_tail_and_shutdown(tmp_path, monkeypatch):
    home, work, path, session = original(tmp_path)
    historical = path.read_bytes()
    backend = adapter(resume_policy=dict(RESUME))
    backend.validate_resume_session(session, work, home)
    monkeypatch.setattr(pi_sessions, 'load_resume_original', lambda *a, **k: pytest.fail('Consumer reacquired owner original'))
    backend.bind_attempt(home, work, session)
    args = backend.launch(PROFILE, work, None, None, 'same scope')
    args, position = backend.resume(args, PROFILE, work, None, None, session)
    assert position is None and json.loads(args[4]) == session
    assert args[args.index('--session')+1] == str(path)
    meter = backend.meter(home, work, session, context_state=dict(coverage='unknown', windows_started=1))
    assert meter.snapshot()['tokens'] == dict(input_tokens=0, cached_input_tokens=0, output_tokens=0)
    msg = message(stamp=2)
    with path.open('ab') as stream:
        for row in [dict(type='message', id='msg2', parentId='msg', timestamp=STAMP, message=msg),
                dict(type='usage', id='shutdown', parentId='msg2', timestamp=STAMP, kind='future-operation', usage=AUX)]:
            stream.write((json.dumps(row)+'\n').encode())
    backend.engine.usage.add(USAGE, identity=pi_sessions.message_identity(msg))
    observed = backend.finish_observation(meter, required=False)
    assert observed['coverage'] == 'terminal' and observed['tokens'] == TOKENS
    assert observed['baseline_offset'] == len(historical)
    assert observed['context_windows']['windows_started'] == 1
    assert path.read_bytes().startswith(historical)


@pytest.mark.parametrize('model_id', ['nested/model:exacto', 'model:high', 'model[1m]'])
def test_literal_model_launch_resume_and_session_receipt_preserve_full_identity(tmp_path, monkeypatch, model_id):
    profile = dict(PROFILE, model='fixture/' + model_id)
    home, work, path, session = original(tmp_path, profile=profile)
    backend = adapter(model=profile['model'], resume_policy=dict(RESUME))
    backend.validate_resume_session(session, work, home)
    backend.bind_attempt(home, work, session)
    args = backend.launch(profile, work, None, None, 'same scope')
    args, position = backend.resume(args, profile, work, None, None, session)
    assert position is None and json.loads(args[4]) == session
    assert args[args.index('--model') + 1] == model_id
    assert args[args.index('--thinking') + 1] == 'high'
    child, provider, actual_id, thinking, actual_path, skills = pi_transport._arguments(args[5:])
    assert (provider, actual_id, thinking, actual_path, skills) == ('fixture', model_id, 'high', str(path), ())
    event = dict(type='pi.session_bound', thread_id=session['thread_id'], path=str(path),
        workspace=str(work), profile=dict(profile))
    def forbidden(*a, **kw): pytest.fail('Identity consumer reacquired original or native state')
    for name in ('open', 'stat', 'resolve'): monkeypatch.setattr(Path, name, forbidden)
    monkeypatch.setattr(os, 'open', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    backend.validate_session_event(event, session['thread_id'])
    substituted = dict(profile, model='fixture/model')
    with pytest.raises(ValueError):
        backend.resume(args, substituted, work, None, None, session)
    with pytest.raises(ValueError):
        backend.validate_session_event(dict(event, profile=substituted), session['thread_id'])


@pytest.mark.parametrize('fault', ['version2', 'wrong_cwd', 'wrong_id', 'wrong_path', 'symlink', 'hardlink'])
def test_resume_preserves_stable_native_binding_and_safe_path(tmp_path, fault):
    home, work, path, session = original(tmp_path)
    if fault == 'symlink':
        other = home/'other'; path.rename(other); path.symlink_to(other)
    elif fault == 'hardlink':os.link(path, home/'outside-link')
    elif fault == 'wrong_path':session['path'] = str(home/'different.jsonl')
    else:
        header, body = path.read_bytes().split(b'\n', 1)
        header = json.loads(header)
        if fault == 'version2':header['version'] = 2
        elif fault == 'wrong_cwd':header['cwd'] = str(tmp_path/'different')
        else:header['id'] = 'different'
        path.write_bytes((json.dumps(header)+'\n').encode()+body)
    with pytest.raises(ValueError):adapter().validate_resume_session(session, work, home)


@pytest.mark.parametrize('change', ['append', 'rewrite', 'replace', 'native_body'])
def test_mutable_resume_admits_append_rewrite_and_atomic_replacement_without_historical_reads(
        tmp_path, monkeypatch, change):
    home, work, path, session = original(tmp_path)
    retained = copy.deepcopy(session)
    data = path.read_bytes()
    if change == 'append':data += (json.dumps(dict(type='usage', id='late', parentId='msg', timestamp=STAMP, usage=AUX))+'\n').encode()
    elif change == 'rewrite':data = data.replace(b'Original task', b'Changed native task')
    elif change == 'native_body':data = data.split(b'\n', 1)[0]+b'\n{SDK-owned context}'
    data += b' ' * 32768
    if change == 'replace':
        other = home/'replacement'; other.write_bytes(data); other.replace(path)
    else:path.write_bytes(data)
    acquire = pi_sessions.open_original
    reads = []
    class HeaderAndAnchor:
        def __enter__(self):self.stream = acquire(home, path); return self
        def __exit__(self, *args):self.stream.close()
        def __getattr__(self, name):return getattr(self.stream, name)
        def read(self, count):
            assert count <= pi_sessions.ANCHOR_BYTES
            data = self.stream.read(count); reads.append(len(data)); return data
        def readline(self, count):
            data = self.stream.readline(count); reads.append(len(data)); return data
    monkeypatch.setattr(pi_sessions, 'open_original', lambda *a: HeaderAndAnchor())
    monkeypatch.setattr(pi_sessions, 'original_records', lambda *a: pytest.fail('Historical body scanned'))
    backend = adapter(resume_policy=dict(RESUME))
    assert backend.validate_resume_session(session, work, home) == retained
    loaded = backend._resume_original
    assert loaded['info'].st_size == len(data) and loaded['digest'] is None and loaded['seen'] == set()
    pi_sessions.recheck_prefix(loaded)
    pi_sessions.recheck_prefix(loaded, phase='native_setup')
    assert sum(reads) < len(data) and session == retained


def test_resume_uses_current_eof_without_rebilling_old_or_unattributed_usage(tmp_path):
    home, work, path, session = original(tmp_path)
    prior = pi_sessions.SessionUsage(home, work); prior.profile = dict(PROFILE)
    charged = prior.terminal()['tokens']
    with path.open('ab') as stream:
        stream.write((json.dumps(dict(type='usage', id='unowned', parentId='msg', timestamp=STAMP, usage=AUX))+'\n').encode())
    current_eof = path.stat().st_size
    loaded = pi_sessions.load_resume_original(session, work, home)
    meter = pi_sessions.SessionUsage(home, work, session, resume_original=loaded)
    assert meter.snapshot()['baseline_offset'] == current_eof > session['size_bytes']
    with path.open('ab') as stream:
        stream.write((json.dumps(dict(type='message', id='next', parentId='unowned', timestamp=STAMP,
            message=message(stamp=2)))+'\n').encode())
    observed = meter.terminal()
    assert observed['tokens'] == pi_sessions.usage_tokens(USAGE)
    assert observed['coverage'] == 'unknown' and observed['reason'] == 'pi_resume_unattributed_history'
    assert observed['has_observation'] and prior.snapshot()['tokens'] == charged
    assert observed['session_binding']['thread_id'] == session['thread_id']
    assert 'sha256' not in observed['session_binding']
    next_original = pi_sessions.load_resume_original(observed['session_binding'], work, home)
    assert next_original['info'].st_size == path.stat().st_size


def test_missing_usage_still_retains_reusable_session_identity(tmp_path):
    home, work, path, session = original(tmp_path)
    loaded = pi_sessions.load_resume_original(session, work, home)
    meter = pi_sessions.SessionUsage(home, work, session, resume_original=loaded)
    observed = meter.terminal()
    assert observed['coverage'] == 'unknown' and not observed['has_observation']
    binding = observed['session_binding']
    assert binding['thread_id'] == session['thread_id'] and 'sha256' not in binding
    backend = adapter(resume_policy=dict(RESUME))
    backend.validate_resume_session(binding, work, home)
    backend.bind_attempt(home, work, binding)
    args = backend.launch(PROFILE, work, None, None, 'same task')
    backend.resume(args, PROFILE, work, None, None, binding)


@pytest.mark.parametrize('setup', [False, True])
def test_resumed_observer_uses_existing_native_baseline_without_historical_entries(tmp_path, setup):
    from scidiscovery.research_loop import pi_observation
    home, work, path, session = original(tmp_path)
    backend = adapter(resume_policy=dict(RESUME))
    backend.validate_resume_session(session, work, home)
    backend.bind_attempt(home, work, session)
    backend.launch(PROFILE, work, None, None, 'same task')
    meter = backend.meter(home, work, session)
    observer = meter.observation
    observer.prompt_hash = hashlib.sha256(b'next prompt').hexdigest()
    observer.bind(dict(type=pi_observation.BOUND, **{k: backend._observation_proof[k]
        for k in ('nonce', 'path', 'workspace')}, session_id=session['thread_id']))
    with path.open('ab') as stream:
        if setup:
            stream.write((json.dumps(dict(type='model_change', id='setup', parentId='msg',
                timestamp=STAMP, provider='fixture', modelId='exact-model'))+'\n').encode())
        for row in [dict(type='message', id='next-user', parentId='setup' if setup else 'msg', timestamp=STAMP,
                message=dict(role='user', content='next prompt', timestamp=1)),
                dict(type='message', id='next-assistant', parentId='next-user', timestamp=STAMP,
                    message=message(stamp=2))]:
            stream.write((json.dumps(row)+'\n').encode())
    meter.poll()
    event = dict(kind='turn_end', session_id=session['thread_id'], path=str(path), workspace=str(work),
        leaf='next-assistant', turn_id='next-user', prompt_hash=observer.prompt_hash,
        baseline_leaf='setup' if setup else 'msg', baseline_count=3 if setup else 2,
        compaction_id=None, pre_cursor=None,
        assistant_id='next-assistant', status='completed', context=None, observed_at=1)
    observer.accept(event)
    assert meter.original_leaf == 'msg' and meter.original_count == 2
    assert observer.entries['next-user']['index'] == (4 if setup else 3)
    assert observer.entries['next-assistant']['index'] == (5 if setup else 4)
    assert meter.seen == {'next-user', 'next-assistant'} | ({'setup'} if setup else set())
    observer.accept(dict(event, kind='terminal', assistant_id=None, status=None, observed_at=2))
    with pytest.raises(ValueError, match='authorship_delivery_incomplete'):observer.controlled_facts()


def test_live_poll_cannot_reuse_previous_terminal_coverage_or_full_proof(tmp_path, monkeypatch):
    home, work, path, session = original(tmp_path)
    meter = pi_sessions.SessionUsage(home, work); meter.profile = dict(PROFILE)
    terminal = meter.terminal()
    assert terminal['coverage'] == 'terminal' and terminal['session_binding'] == session
    def forbidden():pytest.fail('Live poll performed a stopped-writer rehash')
    monkeypatch.setattr(meter, '_verify_stopped_original', forbidden)
    live = meter.poll()
    assert live['coverage'] == 'live' and live['session_binding'] is None
    assert not meter.finished and live['tokens'] == terminal['tokens']


def test_resumed_tail_keeps_parent_chain_checks_after_its_historical_boundary(tmp_path):
    home, work, path, session = original(tmp_path)
    loaded = pi_sessions.load_resume_original(session, work, home)
    meter = pi_sessions.SessionUsage(home, work, session, resume_original=loaded)
    with path.open('ab') as stream:
        for row in [dict(type='message', id='next', parentId='msg', timestamp=STAMP,
                message=message(stamp=2)), dict(type='usage', id='orphan', parentId='unrelated',
                timestamp=STAMP, usage=AUX)]:
            stream.write((json.dumps(row)+'\n').encode())
    observed = meter.terminal()
    assert observed['reason'] == 'pi_session_usage_invalid'
    assert observed['tokens'] == pi_sessions.usage_tokens(USAGE)
    assert observed['session_binding']['thread_id'] == session['thread_id']


@pytest.mark.parametrize('resumed', [False, True])
@pytest.mark.parametrize('append_before_ack', [False, True])
def test_native_history_rewrite_acknowledges_bound_metadata_as_unknown_without_forged_identity(
        tmp_path, resumed, append_before_ack):
    import time
    from scidiscovery.research_loop import budget_notice, pi_observation
    home, work, path, session = original(tmp_path)
    backend = adapter(resume_policy=dict(RESUME))
    if resumed:
        backend.validate_resume_session(session, work, home); backend.bind_attempt(home, work, session)
    else:
        data = path.read_bytes(); path.unlink()
        backend.bind_attempt(home, work); path.write_bytes(data)
    backend.launch(PROFILE, work, None, None, 'same task')
    meter = backend.meter(home, work, session if resumed else None,
        context_state=dict(coverage='unknown', windows_started=4))
    observer = meter.observation; observer.prompt_hash = 'a'*64
    observer.configure(1, required=True)
    observer.bind(dict(type=pi_observation.BOUND, **{k: backend._observation_proof[k]
        for k in ('nonce', 'path', 'workspace')}, session_id=session['thread_id']))
    published = []; backend.bind_metadata_callback(meter, published.append)
    with path.open('ab') as stream:
        stream.write((json.dumps(dict(type='message', id='previous-billed', parentId='msg',
            timestamp=STAMP, message=message(stamp=2)))+'\n').encode())
    before = meter.poll()['tokens']
    assert before == {key: value*(1 if resumed else 2)
        for key, value in pi_sessions.usage_tokens(USAGE).items()}
    header = path.read_bytes().split(b'\n', 1)[0]
    replacement = path.with_suffix('.replacement')
    replacement.write_bytes(header+b'\n'+(json.dumps(dict(type='usage', id='replacement-leaf',
        parentId=None, timestamp=STAMP, usage=AUX))+'\n').encode())
    replacement.replace(path)
    def append_response():
        with path.open('ab') as stream:
            stream.write((json.dumps(dict(type='message', id='after-rewrite', parentId='replacement-leaf',
                timestamp=STAMP, message=message(stamp=3)))+'\n').encode())
    if append_before_ack:
        meter.poll()  # Detect/skip rewritten history before its next boundary.
        append_response()
    event = dict(kind='context', session_id=session['thread_id'], path=str(path), workspace=str(work),
        leaf='replacement-leaf', turn_id='current-user', prompt_hash=observer.prompt_hash,
        baseline_leaf='rewritten-baseline', baseline_count=1, compaction_id=None, pre_cursor=None,
        assistant_id=None, status=None, context=None, observed_at=1)
    with pytest.raises(ValueError, match='source_or_scope_invalid'):
        observer.accept(dict(event, session_id='different'))
    for sequence, kind in enumerate(('context', 'terminal'), 1):
        if sequence == 2:
            for changed in (dict(session_id='different'), dict(path=str(home/'different')),
                    dict(workspace=str(home))):
                with pytest.raises(ValueError, match='source_or_scope_invalid'):
                    observer.accept(dict(event, **changed))
            if not append_before_ack:append_response()
            event = dict(event, leaf='after-rewrite')
        value = c.read(observer.path)
        value.update(sequence=sequence, pending=True, pending_started_at=time.monotonic(),
            event=dict(event, kind=kind, observed_at=sequence))
        budget_notice._publish_metadata(observer.path, value)
        observer.poll()
        assert observer.fault is None and observer.acknowledged == sequence and not observer.pending
    observer.finish()
    assert observer.terminal_seen and meter.runtime_history_gap and observer.fault is None
    assert all(value['context_windows']['coverage'] == 'unknown' for value in published)
    assert observer.snapshot()['context_windows']['windows_started'] == 4
    assert observer.responses == {} and observer.turn is None
    observed = meter.terminal()
    assert observed['session_binding']['thread_id'] == session['thread_id'] and meter.fault is None
    assert observed['tokens'] == {key: value+pi_sessions.usage_tokens(USAGE)[key] for key, value in before.items()}
    assert meter.seen == {'previous-billed', 'after-rewrite'} | (set() if resumed else {'user', 'msg'})


@pytest.mark.parametrize('resumed', [False, True])
def test_optional_full_history_proof_does_not_gate_mutable_resume(tmp_path, resumed):
    rows = [dict(type='message', id='user', parentId=None, timestamp=STAMP,
        message=dict(role='user', content='Original task'+'x'*8192, timestamp=0)),
        dict(type='message', id='msg', parentId='user', timestamp=STAMP,
            message=message('padding outside the tail anchor'+'y'*8192))]
    home, work, path, session = original(tmp_path, rows)
    loaded = pi_sessions.load_resume_original(session, work, home) if resumed else None
    meter = pi_sessions.SessionUsage(home, work, session if resumed else None, resume_original=loaded)
    meter.profile = dict(PROFILE); meter.poll()
    previous = path.read_bytes()
    changed = previous.replace(b'Original task', b'Changed! task')
    assert len(previous) == len(changed) and previous[-4096:] == changed[-4096:]
    path.write_bytes(changed+(json.dumps(dict(type='usage', id='late', parentId='msg',
        timestamp=STAMP, usage=AUX))+'\n').encode())
    observed = meter.terminal()
    assert observed['tokens'] == (pi_sessions.usage_tokens(AUX) if resumed else TOKENS)
    assert observed['coverage'] == ('terminal' if resumed else 'unknown')
    binding = observed['session_binding']
    assert binding['thread_id'] == session['thread_id'] and 'sha256' not in binding
    adapter().validate_resume_session(binding, work, home)


@pytest.mark.parametrize('setup', [('model_change',), ('thinking_level_change',),
    ('model_change', 'thinking_level_change')])
def test_resume_sdk_setup_stays_in_current_invocation_tail(tmp_path, setup):
    home, work, path, session = original(tmp_path)
    loaded = pi_sessions.load_resume_original(session, work, home)
    parent = 'msg'
    with path.open('ab') as stream:
        for kind in setup:
            row = dict(type=kind, id=kind, parentId=parent, timestamp=STAMP)
            row.update(dict(provider='fixture', modelId='exact-model') if kind == 'model_change'
                else dict(thinkingLevel='high'))
            stream.write((json.dumps(row)+'\n').encode()); parent = kind
    pi_sessions.recheck_prefix(loaded, phase='native_setup')
    meter = pi_sessions.SessionUsage(home, work, session, resume_original=loaded)
    observed = meter.poll()
    assert observed['baseline_offset'] == session['size_bytes']
    assert set(setup) <= meter.seen and observed['offset'] == path.stat().st_size
    with path.open('ab') as stream:
        for row in [dict(type='message', id='msg2', parentId=parent, timestamp=STAMP,
                message=message(stamp=2)), dict(type='usage', id='shutdown', parentId='msg2', timestamp=STAMP, usage=AUX)]:
            stream.write((json.dumps(row)+'\n').encode())
    observed = meter.terminal()
    assert observed['coverage'] == 'terminal' and observed['tokens'] == TOKENS
    assert 'sha256' not in observed['session_binding']


@pytest.mark.parametrize('mismatch', ['workspace', 'model', 'thread', 'path'])
def test_resume_transport_refuses_wrong_binding_before_spawning_or_prompting(tmp_path, monkeypatch, mismatch):
    home, work, path, session = original(tmp_path)
    monkeypatch.chdir(work)
    if mismatch == 'workspace':session['workspace'] = str(tmp_path/'different')
    elif mismatch == 'model':session['profile'] = dict(PROFILE, model='fixture/different')
    elif mismatch == 'path':session['path'] = str(home/'different')
    else:session['thread_id'] = 'different'
    argv = ['--resource-policy', json.dumps(pi_transport.resource_policy()),
        '--resume-proof', json.dumps(session), '--', 'never-spawn', '--mode', 'rpc',
        *pi.RESOURCE_FLAGS, '--tools', 'read,bash,edit,write,grep,find,ls',
        '--session', str(path), '--session-dir', str(path.parent), '--provider', 'fixture',
        '--model', 'exact-model', '--thinking', 'high']
    events = []
    def forbidden(*a, **kw):pytest.fail('Invalid binding reached another native process/prompt')
    assert pi_transport.run(argv, 'Same original scope', events.append, popen=forbidden) == 1
    expected = dict(type='pi_transport_fault')
    if mismatch in {'model', 'path'}:expected['code'] = 'resume_model_or_path_changed'
    assert events == [expected]


@pytest.mark.parametrize('mismatch', ['model', 'thinking', 'thread', 'path', 'pending'])
def test_resume_rpc_initial_state_must_match_before_model_set_or_prompt(mismatch):
    binding = pi_transport.Binding('fixture', 'exact-model', 'high', '/private/session', 'same scope',
        expected_session='exact-session')
    state = dict(model=dict(provider='fixture', id='exact-model', api='fixture'), thinkingLevel='high',
        sessionId='exact-session', sessionFile='/private/session', isStreaming=False,
        isCompacting=False, pendingMessageCount=0)
    if mismatch == 'model':state['model']['id'] = 'different'
    elif mismatch == 'thinking':state['thinkingLevel'] = 'low'
    elif mismatch == 'thread':state['sessionId'] = 'different'
    elif mismatch == 'path':state['sessionFile'] = '/different'
    else:state['pendingMessageCount'] = 1
    command = binding.start()
    with pytest.raises(pi_transport.TransportFault):
        binding.response(dict(type='response', id=command['id'], command='get_state', success=True, data=state))
    assert binding.prompt_sent is False and binding.number == 1


@pytest.mark.parametrize('category', ['permanent', 'unknown'])
def test_existing_native_recovery_veto_and_consumed_counters_are_not_reset(category):
    limits = native_recovery.policy(dict(enabled=True, max_continues=1, max_retries=1))
    used = dict(continues=1, retries=1, wait_seconds=17.)
    outcome = dict(terminal_observed=False, native_failure=dict(category=category, not_accepted=False),
        cleanup='observed_group_cleaned', stop_reason='native_failure_event', thread_id='exact-session')
    decided = native_recovery.decision(outcome, limits, used, session_available=True, activity_observed=True)
    assert decided['action'] == 'stop' and decided['counters'] == used
    for retryable in ('temporary', 'incomplete'):
        decided = native_recovery.decision(dict(outcome, native_failure=dict(category=retryable)),
            limits, used, session_available=True, activity_observed=True)
        assert decided['action'] == 'stop' and decided['counters'] == used


def alias_facts(tmp_path, monkeypatch):
    root = tmp_path/'instance'; work = root/'project/nodes/001'
    (work/'work').mkdir(parents=True); (work/'artifacts').mkdir(); (work/'experiments').mkdir()
    (work/'.git').mkdir(); (work/'.git/config').write_text('metadata original')
    task = work/'science-task.json'; task.write_text('task original')
    outside = tmp_path/'untracked-original'; outside.write_text('external original')
    scientific = tmp_path/'scientific-original'; scientific.write_text('scientific original')
    os.link(outside, work/'artifacts/external-alias')
    os.link(scientific, work/'artifacts/scientific-alias')
    os.link(task, work/'work/task-alias')
    os.link(work/'.git/config', work/'work/metadata-alias')
    (work/'work/ordinary').write_text('writable')
    job = dict(role='H', formal_review={'fixture': True})
    sources = dict(root=root, work=work, target=work, job=job, material_paths={},
        native=dict(record=None, intent={}, records=()), policy=None, author=None, wake=[], review_code=[])
    monkeypatch.setattr(accepted_prefix, 'input_rows', lambda job: [])
    monkeypatch.setattr(experiment_client, '_input_rows', lambda job: [])
    facts = views.load_pi_mount_facts(root, job, work, source_facts=sources, selected_code=[],
        mounts=[(scientific, work/'work/scientific')], protected_paths=[task])
    return root, work, facts, (outside, scientific)


def test_pi_workspace_inventory_protects_task_metadata_science_and_untracked_external_aliases(tmp_path, monkeypatch):
    root, work, facts, _ = alias_facts(tmp_path, monkeypatch)
    mappings = facts['mappings']
    for name in ('artifacts/external-alias', 'artifacts/scientific-alias', 'work/task-alias', 'work/metadata-alias', '.git'):
        assert str(work/name) in mappings
    assert str(work/'work/ordinary') not in mappings
    assert mappings[str(work/'artifacts/scientific-alias')] == work/'artifacts/scientific-alias'
    args = views.mount_arguments_from_facts(facts)
    assert '--bind' not in args  # An output-like path never defeats an explicit original.


def test_pi_workspace_inventory_rejects_hardlink_count_change_at_final_boundary(tmp_path, monkeypatch):
    original_walk = views._Inventory.walk; calls = {}
    work = tmp_path/'instance/project/nodes/001'
    def changed(inventory, path):
        yield from original_walk(inventory, path)
        if path == work:
            calls['rechecked'] = True
            os.link(work/'artifacts/external-alias', tmp_path/'late-external-alias')
    monkeypatch.setattr(views._Inventory, 'walk', changed)
    from scidiscovery.research_loop.experiments import UnsupportedExecution
    with pytest.raises(UnsupportedExecution, match='workspace alias changed'):
        alias_facts(tmp_path, monkeypatch)
    assert calls['rechecked']


@pytest.mark.process_e2e
@pytest.mark.parametrize('conclusion_exists', [False, True])
def test_actual_pi_workspace_write_preserves_immutable_aliases_and_chmod_denial(tmp_path, monkeypatch, conclusion_exists):
    program = require_namespace()
    root, work, mounts, external = alias_facts(tmp_path, monkeypatch)
    conclusion = work/'conclusion.json'
    if conclusion_exists:conclusion.write_text('framework conclusion original')
    assert conclusion.exists() is conclusion_exists
    sessions = root/'native-homes/001/sessions'; sessions.mkdir(parents=True)
    auth = tmp_path/'agent'; auth.mkdir()
    runtime = tuple((p, p) for p in dict.fromkeys((Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(),
        Path(sys.executable).resolve())) if any(p.is_relative_to(t) for t in pi_namespace.TEMPORARY))
    facts = dict(root=root, work=work, sessions=sessions, auth=auth, runtime=runtime, readonly=False)
    probe = '''import pathlib,sys
work=pathlib.Path(sys.argv[1])
assert (work/'conclusion.json').exists() == (sys.argv[2]=='yes')
for name in ('conclusion.json','science-task.json','.git/config','artifacts/external-alias','artifacts/scientific-alias','work/task-alias','work/metadata-alias','work/scientific'):
 p=work/name
 for action in (lambda:p.write_text('ILLEGAL'),lambda:p.chmod(0o600)):
  try:action()
  except OSError:pass
  else:raise AssertionError('original mutation allowed: '+name)
for name in ('science-result.schema.json','author-closeout-facts.json'):
 p=work/name
 assert not p.exists()
 for action in (lambda:p.write_text('ILLEGAL'),lambda:p.mkdir()):
  try:action()
  except OSError:pass
  else:raise AssertionError('absent control creation allowed: '+name)
 assert not p.exists()
(work/'work/ordinary').write_text('changed')
(work/'work/new-code.py').write_text('generated code')
(work/'artifacts/new-output').write_text('new output')
(work/'experiments/new-science').mkdir()
(work/'experiments/new-science/report').write_text('scientific report')
print('workspace-write-ok')
'''
    result = subprocess.run([program, *pi_namespace.arguments_from_facts(facts),
        *views.mount_arguments_from_facts(mounts), '--remount-ro', str(root), '--chdir', str(work),
        '--', str(Path(sys.executable).resolve()), '-c', probe, str(work), 'yes' if conclusion_exists else 'no'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    assert result.stdout == b'workspace-write-ok\n'
    assert (work/'work/ordinary').read_text() == 'changed'
    assert (work/'artifacts/new-output').read_text() == 'new output'
    assert (work/'work/new-code.py').read_text() == 'generated code'
    assert (work/'experiments/new-science/report').read_text() == 'scientific report'
    assert conclusion.exists() is conclusion_exists
    if conclusion_exists:assert conclusion.read_text() == 'framework conclusion original'
    for name in ('science-result.schema.json', 'author-closeout-facts.json'):
        assert not (work/name).exists()  # No bwrap-created fake host publication.
    assert [p.read_text() for p in external] == ['external original', 'scientific original']


# Reuse the Phase-1 actual peer, not a result fixture or an inline runner. Only
# session append semantics and first/second final text differ in this peer.
RESUME_RPC = FAKE_RPC.replace('assert not path.exists()', 'resumed=path.exists()').replace(
    "def append(v):\n with path.open('ab') as f:",
    "def append(v):\n if v['type']=='session' and resumed:return\n"
    " if v['type']!='session':\n"
    "  v=dict(v,id=v['id']+('-2' if resumed else '-1'),parentId=(v['parentId']+('-2' if resumed else '-1') if v['parentId'] else ('setup-thinking-2' if resumed and v['type']=='message' else 'shutdown-1' if resumed else None)))\n"
    " with path.open('ab') as f:").replace(
    "final=os.environ['PI_FIXTURE_FINAL']",
    "final=os.environ['PI_FIXTURE_FINAL'] if resumed else os.environ.get('PI_INTERFACE_INITIAL','{malformed')").replace(
    "timestamp=1,\n   thinkingLevel", "timestamp=2 if resumed else 1,\n   thinkingLevel").replace(
    "(auth/'commands.json').write_text(json.dumps(commands))",
    "(auth/('commands-2.json' if resumed else 'commands-1.json')).write_text(json.dumps(commands))").replace(
    "(auth/'session-original.bin').write_bytes(path.read_bytes())",
    "(auth/('session-2.bin' if resumed else 'session-1.bin')).write_bytes(path.read_bytes())").replace(
    "for line in sys.stdin.buffer:",
    "if resumed:append(dict(type='model_change',id='setup-model',parentId=None,timestamp=stamp,provider='fixture',modelId='exact-model'))\n"
    "for line in sys.stdin.buffer:").replace(
    "elif kind=='set_thinking_level':assert cmd['level']=='high'",
    "elif kind=='set_thinking_level':\n"
    "  assert cmd['level']=='high'\n"
    "  if resumed:append(dict(type='thinking_level_change',id='setup-thinking',parentId='setup-model',timestamp=stamp,thinkingLevel='high'))")


def prepare_resumable(tmp_path, monkeypatch, peer=RESUME_RPC, *, automatic=False):
    require_namespace()
    agent = tmp_path/'fixture-agent'; agent.mkdir()
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent))
    monkeypatch.setenv('PI_FIXTURE_FINAL', FINAL)
    monkeypatch.setenv('PI_FIXTURE_ORIGINAL_HOME', os.environ['HOME'])
    monkeypatch.delenv('PI_FIXTURE_FAULT', raising=False)
    launcher = tmp_path/'fake-pi'; launcher.write_text(peer); launcher.chmod(0o700)
    values = options(tmp_path, launcher=[str(launcher)], max_steps=3, resume_policy=dict(RESUME),
        node_budget_policy={r: dict(max_observed_tokens=1000, max_seconds=25) for r in 'HWAE'})
    if automatic:
        values['resume_policy']['automatic_recovery'] = dict(enabled=True, max_continues=1,
            max_retries=1, initial_backoff_seconds=0, max_backoff_seconds=0, max_wait_seconds=0,
            jitter_fraction=0)
    values['public_root'].mkdir(); values['objective'].write_text('Original bounded H task')
    research_config.prepare(**values)
    root = values['root']; c.build_job(root, 1, 'H', [])
    c.write(root/'host-started.json', budget.clock_stamp()); budget.transition(root, 'advance', 'pi_interface_fixture')
    return root, agent


@pytest.mark.process_e2e
def test_accepted_output_repair_continues_exact_private_session_scope_and_tail_only_billing(tmp_path, monkeypatch):
    root, agent = prepare_resumable(tmp_path, monkeypatch)
    original_job = (root/'jobs/001.json').read_bytes()
    result = collect_separately(root)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    first = execution.origin(root, 1); second = first/'continuations/001'
    first_outcome, outcome = c.read(first/'native-outcome.json'), c.read(second/'native-outcome.json')
    intent = c.read(second/'native-intent.json')
    assert intent['continuation_kind'] == 'repair' and intent['output_repair']['source_attempt'] == 0
    assert 'work_repair' not in intent and intent['task_ref'] == {'path': str(root/'jobs/001.json')}
    assert intent['session'] == first_outcome['native_identity']['session']
    assert intent['budget_slice']['previous_tokens'] == TOKENS['input_tokens'] + TOKENS['output_tokens']
    assert c.read(first/'usage.json') == c.read(second/'usage.json') == TOKENS
    assert first_outcome['thread_id'] == outcome['thread_id'] == 'exact-session'
    assert first_outcome['native_identity']['path'] == outcome['native_identity']['path']
    assert outcome['metering']['baseline_offset'] == len((agent/'session-1.bin').read_bytes())
    assert outcome['metering']['coverage'] == 'terminal' and outcome['stop_reason'] is None
    first_bytes = (agent/'session-1.bin').read_bytes()
    second_bytes = (agent/'session-2.bin').read_bytes()
    assert second_bytes.startswith(first_bytes)
    tail = [json.loads(line) for line in second_bytes[len(first_bytes):].splitlines()]
    assert [row['type'] for row in tail[:2]] == ['model_change', 'thinking_level_change']
    assert tail[0]['parentId'] == 'shutdown-1' and tail[1]['parentId'] == tail[0]['id']
    assert {'setup-model-2', 'setup-thinking-2'} <= {row['id'] for row in tail}
    repaired, = [row['message']['content'] for row in tail if row.get('message', {}).get('role') == 'user']
    assert native.OUTPUT_REPAIR_INSTRUCTION in repaired
    assert 'Current required final response JSON Schema:' in repaired
    assert c.read(root/'jobs/001.json')['native_role_instruction'] not in repaired
    assert first_outcome['native_identity']['session']['size_bytes'] == len(first_bytes)
    assert (first/'science-output.json').read_bytes() == b'{malformed'
    assert (second/'science-output.json').read_bytes() == FINAL.encode()
    assert (root/'jobs/001.json').read_bytes() == original_job
    for number in (1, 2):assert c.read(agent/f'commands-{number}.json').count('prompt') == 1
    assert (first/'result-identity.json').is_file()


@pytest.mark.process_e2e
def test_failed_pi_rpc_settlement_resumes_original_session_and_retains_consumed_budget(tmp_path, monkeypatch):
    from scidiscovery.research_loop import pi_observation
    peer = RESUME_RPC.replace(
        "thinkingLevel='high',content=[dict(type='text',text=final)],stopReason='stop',usage=usage)",
        "thinkingLevel='high',content=[dict(type='text',text=final)] if resumed else [],"
        "stopReason='stop' if resumed else 'error',usage=usage,"
        "**({} if resumed else dict(errorMessage='fetch failed')))")
    command = pi_observation.command_proof('__fixture_extension__')
    peer = peer.replace('  inventory=[]',
        '  inventory=[' + repr(command) + ']\n'
        "  inventory[0]['sourceInfo']['path']=option('--extension')")
    startup = """extension=pathlib.Path(option('--extension'))
nonce=extension.name[len('.scid-pi-observation-'):-len('.ts')]
assert len(nonce)==64
start=dict(type='pi_observer_start',nonce=nonce,path=str(path),workspace=str(work),session_id='exact-session')
emit(dict(type='extension_ui_request',id='fixture-observer-start',method='notify',message=json.dumps(start),notifyType='info'))
"""
    peer = peer.replace('for line in sys.stdin.buffer:', startup + 'for line in sys.stdin.buffer:')
    root, agent = prepare_resumable(tmp_path, monkeypatch, peer, automatic=True)
    originals = {path: path.read_bytes() for path in (root/'settings.json', root/'jobs/001.json')}
    collector = """import json,sys
from pathlib import Path
from scidiscovery.research_loop import controller
root=Path(sys.argv[1])
with controller._writer(root), controller._inactive_on_error(root):
 result=controller._native_call(root,1,launch=True)
print(json.dumps(result))
"""
    monkeypatch.setattr(sys.modules[collect_separately.__module__], 'COLLECTOR', collector)
    result = collect_separately(root)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    first = execution.origin(root, 1); second = first/'continuations/001'
    assert execution.records(root, 1) == [first, second]
    stopped, completed = c.read(first/'native-outcome.json'), c.read(second/'native-outcome.json')
    assert stopped['returncode'] == 0 and stopped['terminal_observed'] is False
    assert stopped['cleanup'] == 'observed_group_cleaned' and stopped['stop_reason'] == 'native_failure_event'
    assert stopped['native_failure']['category'] == 'temporary'
    assert stopped['native_failure']['codes'] == ['connection_error']
    assert stopped['native_failure']['not_accepted'] is False
    assert stopped['native_identity']['participant_scope'] == 'unsupported'
    assert 'pi_authorship_exit_invalid' not in json.dumps(stopped['metering'])
    stream = [json.loads(line) for line in (first/'native.jsonl').read_text().splitlines()]
    assert stream[-1]['type'] == pi_transport.CONTROLLED_EXIT
    assert stream[-1]['settled'] == dict(type='agent_settled', aborted=False)
    assert any(row['type'] == 'message_end' and row['message'].get('errorMessage') == 'fetch failed'
        and row['message']['content'] == [] for row in stream)
    assert not (first/'science-output.json').exists() and not (first/'result.pending.json').exists()
    resumed = c.read(second/'native-intent.json')
    assert resumed['continuation_kind'] == 'automatic_recovery'
    assert resumed['automatic_recovery']['action'] == 'retry'
    assert resumed['automatic_recovery']['counters'] == dict(continues=0, retries=0, wait_seconds=0.)
    assert resumed['session'] == stopped['native_identity']['session']
    assert resumed['previous'] == execution.proof(first)
    assert resumed['budget_slice']['previous_tokens'] == TOKENS['input_tokens'] + TOKENS['output_tokens']
    assert c.read(first/'usage.json') == c.read(second/'usage.json') == TOKENS
    assert completed['thread_id'] == stopped['thread_id'] == 'exact-session'
    assert completed['terminal_observed'] is True and completed['stop_reason'] is None
    assert (second/'science-output.json').read_bytes() == FINAL.encode()
    fresh_bytes = (agent/'session-1.bin').read_bytes()
    resumed_bytes = (agent/'session-2.bin').read_bytes()
    assert resumed_bytes.startswith(fresh_bytes)
    tail = [json.loads(line) for line in resumed_bytes[len(fresh_bytes):].splitlines()]
    resumed_prompt, = [row['message']['content'] for row in tail if row.get('message', {}).get('role') == 'user']
    assert stopped['request_pi_response_binding']['instruction'] == completed['request_pi_response_binding']['instruction']
    assert c.read(root/'jobs/001.json')['native_role_instruction'] not in resumed_prompt
    assert 'Current required final response JSON Schema:' not in resumed_prompt
    assert all(path.read_bytes() == data for path, data in originals.items())
    for number in (1, 2):assert c.read(agent/f'commands-{number}.json').count('prompt') == 1


@pytest.mark.process_e2e
@pytest.mark.parametrize('failure', ['permanent', 'unknown', 'unsettled'])
def test_accepted_failed_original_never_adds_prompt_or_resets_consumed_budget(tmp_path, monkeypatch, failure):
    peer = RESUME_RPC
    if failure in {'permanent', 'unknown'}:
        diagnostic = '401: {"type":"invalid_api_key"}' if failure == 'permanent' else 'unqualified provider prose'
        peer = peer.replace("stopReason='stop',usage=usage)",
            "stopReason='error',errorMessage="+repr(diagnostic)+",usage=usage)")
    root, agent = prepare_resumable(tmp_path, monkeypatch, peer, automatic=True)
    if failure == 'unsettled':monkeypatch.setenv('PI_FIXTURE_FAULT', 'missing_settlement')
    original_job = (root/'jobs/001.json').read_bytes()
    result = collect_separately(root)
    assert result.returncode != 0
    record = execution.origin(root, 1); outcome = c.read(record/'native-outcome.json')
    assert outcome['native_started'] and outcome['cleanup'] == 'observed_group_cleaned'
    assert outcome['metering']['coverage'] == 'unknown'
    assert c.read(record/'usage.json') == TOKENS
    assert c.read(agent/'commands-1.json').count('prompt') == 1
    assert not (agent/'commands-2.json').exists()
    assert not (record/'continuations/001/native-intent.json').exists()
    assert not (record/'result-identity.json').exists()
    assert (root/'jobs/001.json').read_bytes() == original_job
    if failure in {'permanent', 'unknown'}:
        assert outcome['native_failure']['category'] == failure


def retain_installed_repair_diagnostics(root, log_dir, collector_stderr):
    """Local ignored engineering logs only, never accepted science evidence."""
    if not log_dir:
        return None
    destination = Path(log_dir)/'installed-pi-output-repair-diagnostics'
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    limit = 1024 * 1024
    manifest = dict(scope='Selected synthetic installed-Pi engineering diagnostics; not scientific evidence',
        max_record_bytes=limit, records=[])
    first = execution.origin(root, 1)
    names = ('native-outcome.json', 'native-intent.json', 'runner-process.json',
        'native-process.json', 'usage.json', 'usage-observation.json', 'native.jsonl',
        'science-output.json', 'native.stderr', 'shared-input-launch-diagnostic.json')
    selected = [(record/name, Path(label)/name)
        for record, label in ((first, 'attempt-000'), (first/'continuations/001', 'attempt-001'))
        for name in names]
    session = Path('native-homes/001/sessions/pi-session.jsonl')
    selected.append((root/session, session))

    def publish(row, relative, data):
        if len(data) > limit:
            row['status'] = 'too_large'
            return
        target = destination/relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(data)
        row.update(status='copied', size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())

    # No discovery, recursive copies, auth/runtime configuration or fallback
    # session lookup. Missing originals get manifest entries, not fake files.
    def capture(source, relative):
        row = dict(source=source.relative_to(root).as_posix(), diagnostic=relative.as_posix())
        manifest['records'].append(row)
        # A repeated capture must not leave an old copy for a now-missing original.
        (destination/relative).unlink(missing_ok=True)
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    row['status'] = 'not_regular'
                    return None
                if info.st_size > limit:
                    row['status'] = 'too_large'
                    return None
                data = stream.read(limit + 1)
        except FileNotFoundError:
            row['status'] = 'missing'
        except OSError as error:
            row.update(status='read_error', error_type=type(error).__name__, errno=error.errno)
        else:
            publish(row, relative, data)
            return data if row['status'] == 'copied' else None
        return None

    metadata = {'attempt-000': None, 'attempt-001': None}
    for source, relative in selected:
        data = capture(source, relative)
        if source.name != 'native.jsonl' or data is None:
            continue
        # Acquire the nonce only from this already-bounded exact stream. Never
        # follow a transcript/config/source pointer or search the session home.
        try:
            rows = [json.loads(line) for line in data.splitlines()]
            frames = [row for row in rows if isinstance(row, dict)
                and row.get('type') == 'pi_observer_bound']
        except (ValueError, UnicodeError, RecursionError):
            continue
        if (len(frames) == 1 and frames[0].get('path') == str(root/session)
                and isinstance(frames[0].get('nonce'), str)
                and re.fullmatch(r'[0-9a-f]{64}', frames[0]['nonce'])):
            metadata[relative.parent.as_posix()] = (root/session).parent / (
                '.pi-observation-' + frames[0]['nonce'] + '.json')
    for label, path in metadata.items():
        for name, original in (
                ('metadata-delivery.json', path),
                ('metadata-delivery-diagnostic.json', path.with_suffix('.diagnostic.json') if path else None)):
            relative = Path(label)/name
            if original is not None:
                capture(original, relative)
            else:
                (destination/relative).unlink(missing_ok=True)
                manifest['records'].append(dict(source='exact observer binding unavailable',
                    diagnostic=relative.as_posix(), status='binding_unavailable'))
    row = dict(source='collector stderr (captured pipe)', diagnostic='collector.stderr')
    manifest['records'].append(row)
    (destination/'collector.stderr').unlink(missing_ok=True)
    if collector_stderr is None:
        row['status'] = 'missing'
    else:
        data = collector_stderr.encode('utf-8') if isinstance(collector_stderr, str) else collector_stderr
        publish(row, Path('collector.stderr'), data)
    (destination/'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n', encoding='utf-8')
    return destination


@pytest.mark.process_e2e
def test_installed_pi_output_repair_resumes_actual_session_append_only_and_bills_tail_once(tmp_path, monkeypatch, record_property):
    # The installed fixture deliberately clears non-allowlisted environment.
    diagnostic_log_dir = os.environ.get('SCID_TEST_LOG_DIR')
    launcher, agent = installed_pi_fixture(tmp_path, monkeypatch, record_property)
    malformed = ' \n```json\n{坏}\n```\n\t'
    repaired = FINAL.replace('Mechanical transport only', 'Mechanical transport only — 修复')
    node_limits = {r: dict(max_observed_tokens=1000, max_seconds=25) for r in 'HWAE'}
    values = options(tmp_path, launcher=[launcher], max_steps=3,
        resume_policy=dict(RESUME), node_budget_policy=node_limits)
    values['public_root'].mkdir(); values['objective'].write_text('Original bounded H task')
    with loopback((malformed, repaired)) as (url, requests, errors):
        configure_installed_pi_fixture(agent, url)
        # Public preparation freezes the installed launcher and explicit policy;
        # no fake peer, injected acceptance, inline runner or resume fallback.
        research_config.prepare(**values)
        root = values['root']; c.build_job(root, 1, 'H', [])
        c.write(root/'host-started.json', budget.clock_stamp())
        budget.transition(root, 'advance', 'installed_pi_session_repair_fixture')
        work = c.workspace(root, 1)
        originals = {path: path.read_bytes() for path in (root/'jobs/001.json',
            root/'settings.json', work/'science-task.json')}
        collector_stderr = None
        try:
            result = collect_separately(root)
            collector_stderr = result.stderr
        except subprocess.TimeoutExpired as error:
            collector_stderr = error.stderr
            raise
        finally:
            diagnostics = retain_installed_repair_diagnostics(root, diagnostic_log_dir, collector_stderr)
            if diagnostics is not None:
                record_property('pi_repair_diagnostics', str(diagnostics))
        assert result.returncode == 0, result.stderr.decode(errors='replace')
        assert len(requests) == 2 and errors == []
    # Check again after bounded server shutdown: no late POST is hidden by an
    # early count, and the finite response sequence cannot serve a third turn.
    assert len(requests) == 2 and errors == []
    first = execution.origin(root, 1); second = first/'continuations/001'
    assert list(execution.records(root, 1)) == [first, second]
    assert not (first/'continuations/002/native-intent.json').exists()
    first_outcome, outcome = c.read(first/'native-outcome.json'), c.read(second/'native-outcome.json')
    first_intent, intent = c.read(first/'native-intent.json'), c.read(second/'native-intent.json')
    session = first_outcome['native_identity']['session']
    final_session = outcome['native_identity']['session']
    path = root/'native-homes/001/sessions/pi-session.jsonl'
    assert session['path'] == final_session['path'] == str(path)
    assert session['home'] == final_session['home'] == str(root/'native-homes/001')
    assert session['workspace'] == final_session['workspace'] == str(work)
    assert session['profile'] == final_session['profile'] == PROFILE
    thread = session['thread_id']
    assert isinstance(thread, str) and thread and thread != 'exact-session'
    assert first_outcome['thread_id'] == outcome['thread_id'] == final_session['thread_id'] == thread
    assert first_outcome['native_identity']['session_id'] == outcome['native_identity']['session_id'] == thread
    assert intent['session'] == session
    data = path.read_bytes(); info = path.stat()
    prefix, tail = data[:session['size_bytes']], data[session['size_bytes']:]
    assert tail and prefix.endswith(b'\n') and tail.endswith(b'\n')
    assert session['identity'] == final_session['identity'] == [info.st_dev, info.st_ino]
    assert hashlib.sha256(prefix).hexdigest() == session['sha256']
    assert len(prefix) == session['size_bytes'] < final_session['size_bytes'] == len(data)
    assert data.split(b'\n', 1)[0].decode()+'\n' == session['header'] == final_session['header']
    header = json.loads(session['header'])
    assert header['type'] == 'session' and header['id'] == thread and header['cwd'] == str(work)
    debit = dict(input_tokens=17, cached_input_tokens=7, output_tokens=5)
    native_user_entry_ids = []
    for number, (record, receipt, body, portion) in enumerate(((first, first_outcome, malformed, prefix),
            (second, outcome, repaired, tail))):
        assert receipt['native_started'] and receipt['returncode'] == 0
        assert receipt['stop_reason'] is None and receipt['native_failure'] is None
        assert receipt['cleanup'] == 'observed_group_cleaned' and receipt['terminal_observed']
        assert receipt['native_backend'] == 'pi'
        if number == 0:
            assert receipt['native_identity']['participant_scope'] == pi.PARTICIPANT_SCOPE
            assert receipt['native_identity']['controlled']['kind'] == pi.PARTICIPANT_PROOF
        else:
            # Incremental resume preserves the actor and billing baseline; it
            # does not acquire a verified whole-history authorship digest.
            assert receipt['native_identity']['participant_scope'] == 'unsupported'
            assert 'controlled' not in receipt['native_identity']
            assert 'sha256' not in receipt['native_identity']['session']
            with pytest.raises(ValueError, match='pi_controlled_native_proof_invalid'):
                adapter().acquire_participant_session(receipt, intent, work)
        assert receipt['metering']['coverage'] == 'terminal'
        assert receipt['metering']['tokens'] == c.read(record/'usage.json') == debit
        assert receipt['metering']['reporting_delay_unmeasured'] is False
        assert receipt['metering']['inflight_usage_unknown'] is False
        assert receipt['metering']['baseline_offset'] == (0 if number == 0 else len(prefix))
        assert receipt['metering']['observation_capabilities']['native_calls']['status'] == 'unsupported'
        assert (record/'science-output.json').read_bytes() == body.encode('utf-8')
        assert c.file_ref(record/'science-output.json') == receipt['raw_ref']
        assert (record/'runner-process.json').is_file() and (record/'native-process.json').is_file()
        rows = [json.loads(row) for row in portion.split(b'\n') if row]
        assert sum(row.get('type') == 'session' for row in rows) == (1 if number == 0 else 0)
        messages = [row['message'] for row in rows if row.get('type') == 'message']
        # Each accepted attempt adds exactly one prompt and one final, not a
        # synthetic transcript or a replay of the first accepted prompt.
        users_in_tail = [row for row in rows if row.get('type') == 'message'
            and row['message']['role'] == 'user']
        assert len(users_in_tail) == 1
        native_user_entry_id = users_in_tail[0]['id']
        assert isinstance(native_user_entry_id, str) and native_user_entry_id
        # The controlled observer reports this attempt's persisted native user
        # entry, never an RPC request ID, tool call or reused prior-turn ID.
        assert receipt['metering']['turn_id'] == native_user_entry_id
        assert native_user_entry_id not in native_user_entry_ids
        native_user_entry_ids.append(native_user_entry_id)
        assistants = [msg for msg in messages if msg['role'] == 'assistant']
        assert len(assistants) == 1 and assistants[0]['stopReason'] == 'stop'
        assert ''.join(block['text'] for block in assistants[0]['content'] if block['type'] == 'text') == body
        assert pi_sessions.usage_tokens(assistants[0]['usage']) == debit
        stream = [json.loads(row) for row in (record/'native.jsonl').read_bytes().split(b'\n') if row]
        assert sum(row['type'] == 'agent_start' for row in stream) == 1
        assert sum(row['type'] == 'agent_settled' and row.get('aborted') is False for row in stream) == 1
        assert not any(row['type'].startswith('tool_execution_') for row in stream)
        finals = [row['message'] for row in stream if row['type'] == 'message_end'
            and row.get('message', {}).get('role') == 'assistant']
        assert len(finals) == 1
        assert ''.join(block['text'] for block in finals[0]['content'] if block['type'] == 'text') == body
    assert intent['attempt'] == 1 and intent['continuation_kind'] == 'repair'
    assert not any(key in intent for key in ('work_repair', 'execution_wake', 'automatic_recovery', 'context_mode'))
    assert intent['task_ref'] == first_intent['task_ref'] == {'path': str(root/'jobs/001.json')}
    assert intent['root_intent_ref'] == c.record_ref(first/'native-intent.json')
    assert intent['previous'] == execution.proof(first)
    assert intent['output_repair'] == continuation.output_request(root, 1, first,
        inventory=None, source_attempt=0, verify_task=False)
    assert intent['output_repair']['source_attempt'] == 0
    assert intent['output_repair']['raw_ref'] == first_outcome['raw_ref']
    assert intent['output_repair']['outcome_ref'] == c.record_ref(first/'native-outcome.json')
    # Initial acceptance has no predecessor; only continuations retain a
    # previous-debit slice. Do not invent a zero-valued field in that original.
    assert 'previous_tokens' not in first_intent['budget_slice']
    assert 'previous_seconds' not in first_intent['budget_slice']
    assert intent['budget_slice']['previous_tokens'] == 22
    assert intent['budget_slice']['previous_seconds'] >= first_outcome['budget_slice']['advance_seconds'] > 0
    assert outcome['budget_slice']['advance_seconds'] >= intent['budget_slice']['previous_seconds']
    assert intent['budget_slice']['limits'] == first_intent['budget_slice']['limits']
    assert intent['budget_slice']['limits']['max_observed_tokens'] == 1000
    assert intent['budget_slice']['limits']['max_seconds'] == 25
    assert first_outcome['budget_slice']['observed_tokens'] == 22
    assert outcome['budget_slice']['observed_tokens'] == 44
    total = native.usage(root)
    assert total['observed_tokens'] == total['accounted_tokens'] == 44
    assert total['unknown_steps'] == []
    # The real SDK must have loaded the bad assistant message, not started a
    # fresh conversation with a fixture session ID or a copied result.
    def wire_text(content):
        return content if isinstance(content, str) else ''.join(block['text'] for block in content if block['type'] == 'text')
    assert [msg for msg in requests[0]['messages'] if msg['role'] == 'assistant'] == []
    assert [wire_text(msg['content']) for msg in requests[1]['messages'] if msg['role'] == 'assistant'] == [malformed]
    users = [[wire_text(msg['content']) for msg in request['messages'] if msg['role'] == 'user'] for request in requests]
    assert len(users[0]) == 1 and len(users[1]) == 2 and users[1][0] == users[0][0]
    assert native.OUTPUT_REPAIR_INSTRUCTION in users[1][1]
    assert '"previous_consumed_observed_tokens":22' in users[1][1]
    prepared = c.read(root/'settings.json')
    assert {key: prepared['resume_policy'][key] for key in RESUME} == RESUME
    assert prepared['native_capabilities']['native_launcher_contract'] is None
    assert prepared['native_capabilities']['complete_native_authorship'] is True
    assert pi.DEFAULT_RESUME_POLICY['output_only'] is True and adapter().complete_authorship is True
    assert (first/'result-identity.json').is_file()
    c.validate(work)
    for original_path, body in originals.items():assert original_path.read_bytes() == body
    assert path.read_bytes() == data


@pytest.mark.process_e2e
def test_actual_rpc_repeated_temporary_failure_resumes_twice_then_completes(tmp_path, monkeypatch):
    from scidiscovery.research_loop import research_config
    import test_pi_backend_v2 as pi_fixture
    require_namespace()
    agent = tmp_path/'fixture-agent'; agent.mkdir()
    monkeypatch.delenv('PI_FIXTURE_FAULT', raising=False)
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent))
    monkeypatch.setenv('PI_FIXTURE_FINAL', FINAL)
    monkeypatch.setenv('PI_FIXTURE_ORIGINAL_HOME', os.environ['HOME'])
    source = FAKE_RPC.replace('assert not path.exists()', '''attempt_file=pathlib.Path(os.environ['PI_CODING_AGENT_DIR'])/'attempt-count'
attempt=int(attempt_file.read_text()) if attempt_file.exists() else 0
attempt_file.write_text(str(attempt+1))
resumed=path.exists()
historical_parent=json.loads(path.read_bytes().splitlines()[-1])['id'] if resumed else None''')
    source = source.replace("def append(v):\n with path.open('ab')", """def append(v):
 if v['type']=='session':
  if resumed:return
 else:
  v['id']+='-'+str(attempt)
  v['parentId']=v['parentId']+'-'+str(attempt) if v['parentId'] is not None else historical_parent
 with path.open('ab')""")
    source = source.replace("stopReason='stop',usage=usage)", "stopReason='error' if attempt<2 else 'stop',usage=usage)")
    source = source.replace("  append(dict(type='message',id='msg'", "  if attempt<2:msg['errorMessage']='fetch failed'\n  append(dict(type='message',id='msg'")
    launcher = tmp_path/'fake-pi'; launcher.write_text(source); launcher.chmod(0o700)
    automatic = native_recovery.policy(dict(max_attempts=3, initial_backoff_seconds=0, max_backoff_seconds=0))
    values = options(tmp_path, launcher=[str(launcher)], max_steps=3,
        resume_policy=dict(RESUME, automatic_recovery=automatic))
    values['public_root'].mkdir(); values['objective'].write_text('Synthetic repeated native transport failures')
    research_config.prepare(**values)
    root = values['root']; c.build_job(root, 1, 'H', [])
    c.write(root/'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'synthetic-repeated-temporary-failure')
    # Use the production controller consumer in the separate owner process;
    # native.execute_native deliberately returns a typed scheduling request.
    monkeypatch.setattr(pi_fixture, 'COLLECTOR', '''import json,sys
from pathlib import Path
from scidiscovery.research_loop import controller
root=Path(sys.argv[1])
with controller._writer(root):
 result=controller._native_call(root,1,launch=True)
print(json.dumps(result))
''')
    result = collect_separately(root)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    first = execution.origin(root, 1)
    records = [first, first/'continuations/001', first/'continuations/002']
    outcomes = [c.read(record/'native-outcome.json') for record in records]
    assert (agent/'attempt-count').read_text() == '3'
    assert budget.used_steps(root) == 3
    assert [outcome['native_failure']['category'] for outcome in outcomes[:2]] == ['temporary', 'temporary']
    assert outcomes[2]['terminal_observed'] and outcomes[2]['stop_reason'] is None
    assert len({outcome['thread_id'] for outcome in outcomes}) == 1
    assert all(c.read(record/'usage.json') == TOKENS for record in records)
    for index, record in enumerate(records[1:]):
        request = c.read(record/'native-intent.json')['automatic_recovery']
        assert request['action'] == 'retry' and not request['startup_retry']
        assert request['counters']['retries'] == index
    assert (records[-1]/'science-output.json').read_bytes() == FINAL.encode()
    assert (first/'result-identity.json').is_file()


@pytest.mark.process_e2e
@pytest.mark.parametrize('change', ['timestamp', 'thread', 'workspace'])
def test_rpc_transport_accepts_mutable_header_replacement_but_keeps_stable_identity(tmp_path, change):
    home, work, path, session = original(tmp_path)
    peer = tmp_path/'rpc-peer.py'
    peer.write_text('''#!/usr/bin/env python3
import json,pathlib,sys
path=pathlib.Path(sys.argv[sys.argv.index('--session')+1]); commands=[]
def emit(value):print(json.dumps(value),flush=True)
state=dict(model=dict(provider='fixture',id='exact-model',api='fixture'),thinkingLevel='high',
 isStreaming=False,isCompacting=False,pendingMessageCount=0,sessionFile=str(path),sessionId='exact-session')
for line in sys.stdin:
 command=json.loads(line); kind=command['type']; commands.append(kind); data=None
 if kind=='get_state':data=state
 elif kind=='set_model':data=state['model']
 elif kind=='get_commands':data=dict(commands=[])
 elif kind=='get_session_stats':data=dict()
 elif kind=='prompt':data=dict(disposition='started')
 emit(dict(type='response',id=command['id'],command=kind,success=True,**(dict(data=data) if data is not None else {})))
 if kind=='prompt':
  emit(dict(type='agent_settled',aborted=False))
header,body=path.read_bytes().split(b'\\n',1); header=json.loads(header)
change=sys.argv[1]
if change=='timestamp':header['timestamp']='2026-02-01T00:00:00Z'
elif change=='thread':header['id']='different'
else:header['cwd']=str(path.parent)
replacement=path.with_suffix('.replacement'); replacement.write_bytes((json.dumps(header)+'\\n').encode()+body); replacement.replace(path)
pathlib.Path('commands.json').write_text(json.dumps(commands))
'''.replace('change=sys.argv[1]', 'change='+repr(change)))
    peer.chmod(0o700)
    argv = ['--resource-policy', json.dumps(pi_transport.resource_policy()), '--resume-proof', json.dumps(session),
        '--', str(peer), '--mode', 'rpc', *pi.RESOURCE_FLAGS,
        '--tools', 'read,bash,edit,write,grep,find,ls', '--session', str(path), '--session-dir', str(path.parent),
        '--provider', 'fixture', '--model', 'exact-model', '--thinking', 'high']
    driver = '''import json,sys
from scidiscovery.research_loop import pi_transport
events=[]
code=pi_transport.run(json.loads(sys.argv[1]),'same task',events.append)
print(json.dumps(dict(code=code,events=events)))
'''
    env = dict(os.environ)
    env['PYTHONPATH'] = str(Path(c.__file__).resolve().parents[2])+os.pathsep+env.get('PYTHONPATH', '')
    result = subprocess.run([sys.executable, '-c', driver, json.dumps(argv)], cwd=work, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    observed = json.loads(result.stdout)
    assert observed['code'] == (0 if change == 'timestamp' else 1)
    assert any(row['type'] == 'pi_transport_fault' for row in observed['events']) == (change != 'timestamp')
    assert json.loads((work/'commands.json').read_text()).count('prompt') == 1
