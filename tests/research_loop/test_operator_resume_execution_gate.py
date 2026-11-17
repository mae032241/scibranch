"""Operator continuation keeps billing gaps separate from original-call safety.

These are source-owner/admission tests with an in-process external-interface
fixture. Native launch, real providers, solvers and scientific qualification
are outside their evidence layer.
"""
import json

import pytest

from execution_fixtures import DifferentExternalIdentity, execution_registry, remote_registry
from test_immediate_interrupt import accepted_scene, resume_options, stopped_original
from scidiscovery.research_loop import (accepted_budget, budget, continuation,
    contracts as c, execution, experiments as e, instance_control, native, runtime)


def _continue(root, record, target, monkeypatch):
    launched = []
    monkeypatch.setattr(runtime, 'start', lambda *args: launched.append(args))
    monkeypatch.setattr(native, 'wait_native', lambda *args, **kwargs: dict(status='fixture_continued'))
    assert continuation.start(root, 1, **resume_options(target)) == dict(status='fixture_continued')
    assert launched == [(root, 1, 1)]
    successor = record/'continuations/001'
    assert c.read(successor/'native-intent.json')['continuation_kind'] == 'operator_resume'
    return successor


def _configure(root):
    path = c.workspace(root, 1)/'work/execution.json'
    config = e.configure(root, 1, 'remote_execution:fixture',
        dict(max_seconds=2, outcome='unknown'), path)
    return path, config


def _payload(root):
    path = c.workspace(root, 1)/'work/mechanical-input.json'
    path.write_bytes(b'{"message":"remote-original"}\n')
    return e.LocalFileDescriptor(name='input', local_path=str(path),
        size_bytes=path.stat().st_size, media_type='application/json')


def test_missing_native_bill_after_operator_resume_allows_original_scope_admission(
        tmp_path, monkeypatch, remote_registry):
    root, record, target = stopped_original(tmp_path, monkeypatch)
    intent = c.read(record/'native-intent.json')
    stopped = c.read(record/'native-outcome.json')
    before = native.usage(root)
    originals = {path: path.read_bytes() for path in (
        record/'native-intent.json', record/'native-outcome.json', record/'interrupt.request')}
    assert not (record/'usage.json').exists()
    assert before['unknown_steps'] == [1]

    successor = _continue(root, record, target, monkeypatch)
    resumed = c.read(successor/'native-intent.json')
    after = accepted_budget.usage(root)
    assert resumed['task_ref'] == intent['task_ref']
    assert resumed['native_profile'] == intent['native_profile']
    assert resumed['budget_slice']['previous_tokens'] == stopped['budget_slice']['observed_tokens']
    assert resumed['budget_slice']['previous_seconds'] == stopped['budget_slice']['advance_seconds']
    assert after['observed_tokens'] == before['observed_tokens']
    assert after['accounting_basis'] == 'observed_lower_bound'
    assert after['unknown_steps'] == [1] and after['unknown_step_count'] > 0
    assert after['blocking_unknown_count'] == 0 and after['blocking_unknown_steps'] == []

    # configure publishes the real shared-budget review. The public dispatch
    # then passes the exact native-attempt, review and durable acceptance gates;
    # only the external implementation is the mechanical in-process fixture.
    _, config = _configure(root)
    review = c.read(budget._review_directory(root, c.read(root/'jobs/001.json'))/'review.json')
    assert review['pending'] is False and review['reason'] is None
    assert review['inflight_usage_unknown'] is True
    result = e.dispatch_descriptor(config, _payload(root))
    assert result['status'] == 'unknown'
    call = result['call_id']
    accepted = e.Records(config).accepted(call)
    assert accepted['native_attempt'] == config['native_attempt']
    assert accepted['native_attempt']['number'] == 1
    assert accepted['scope'] == config['scope']
    assert e.Records(config).external(call) == 'remote-'+call
    assert len(e.Records(config).calls()) == 1
    assert not (record/'usage.json').exists()
    assert native.usage(root)['unknown_steps'] == [1]
    assert {path: path.read_bytes() for path in originals} == originals


def test_unknown_managed_call_after_operator_resume_preserves_original_and_allows_independent_run(
        tmp_path, monkeypatch, remote_registry, capsys):
    root, record, target = accepted_scene(tmp_path, monkeypatch)
    _, original_config = _configure(root)
    payload = _payload(root)
    first = e.dispatch_descriptor(original_config, payload)
    assert first['status'] == 'unknown'
    call = first['call_id']
    records = e.Records(original_config)
    accepted = records.accepted(call)
    external = records.external(call)
    assert accepted['native_attempt']['number'] == 0 and external == 'remote-'+call
    originals = {path: path.read_bytes() for path in (
        records.directory(call)/'accepted.json', records.directory(call)/'submission.json',
        record/'experiment-config.json',
        root/'host-runtime/experiment-control/001/interfaces/000.json')}

    assert instance_control.request_interrupt(root, **target)['status'] == 'interrupt_requested'
    monkeypatch.setattr(native.subprocess, 'Popen',
        lambda *args, **kwargs: pytest.fail('unexpected native launch'))
    with pytest.raises(RuntimeError, match='before native submission'):
        native.run_native(root, 1)
    _continue(root, record, target, monkeypatch)
    path, config = _configure(root)
    assert config['native_attempt']['number'] == 1
    assert config['scope'] == original_config['scope']
    assert config['record_dir'] == original_config['record_dir']
    assert e.original_configuration(config, call) == original_config

    queried = []
    prepared_calls=[];submitted_calls=[]
    prepare=DifferentExternalIdentity.prepare
    submit=DifferentExternalIdentity.submit
    status_details=DifferentExternalIdentity.status_details
    def unknown_original(adapter, reference):
        if reference==call:
            assert adapter.config['native_attempt'] == accepted['native_attempt']
            assert adapter.records.external(reference) == external
            queried.append((reference, external))
            return dict(state='unknown', call_id=reference)
        assert adapter.config['native_attempt']==config['native_attempt']
        return status_details(adapter,reference)
    def prepare_independent(adapter,descriptor,**options):
        assert descriptor.name!=call
        assert adapter.config['native_attempt']==config['native_attempt']
        prepared_calls.append(descriptor.name)
        return prepare(adapter,descriptor,**options)
    def submit_independent(adapter,descriptor):
        assert descriptor.name!=call
        assert adapter.config['native_attempt']==config['native_attempt']
        submitted_calls.append(descriptor.name)
        return submit(adapter,descriptor)
    monkeypatch.setattr(DifferentExternalIdentity, 'status_details', unknown_original)
    monkeypatch.setattr(DifferentExternalIdentity,'prepare',prepare_independent)
    monkeypatch.setattr(DifferentExternalIdentity,'submit',submit_independent)

    assert e.main(['--config', str(path), 'query', '--call-id', call]) == 0
    assert json.loads(capsys.readouterr().out)['call_id'] == call
    assert e.main(['--config', str(path), 'reconcile', '--call-id', call]) == 2
    reconciled = json.loads(capsys.readouterr().out)
    assert reconciled['status'] == 'unknown' and reconciled['call_id'] == call
    assert prepared_calls==submitted_calls==[]
    # An explicit new run owns its new identity and the resumed attempt. It
    # leaves the earlier uncertain original available for same-call queries.
    independent=e.dispatch_descriptor(config,payload)
    new_call=independent['call_id']
    assert independent['status']=='unknown' and new_call!=call
    assert prepared_calls==submitted_calls==[new_call]
    assert e.Records(config).accepted(new_call)['native_attempt']==config['native_attempt']
    assert e.Records(config).external(new_call)=='remote-'+new_call
    assert e.main(['--config',str(path),'query','--call-id',call])==0
    assert json.loads(capsys.readouterr().out)['call_id']==call
    assert queried and all(row == (call, external) for row in queried)
    assert {item.name for item in e.Records(config).calls()} == {call,new_call}
    assert prepared_calls==submitted_calls==[new_call]
    assert e.Records(config).accepted(call) == accepted
    assert e.Records(config).external(call) == external
    assert not (records.directory(call)/'execution-observation.json').exists()
    assert {path: path.read_bytes() for path in originals} == originals
    assert len(execution.records(root, 1)) == 2


@pytest.mark.parametrize('recovered', [False, True])
def test_interrupted_author_ui_target_reenters_accepted_scope_without_widening(
        tmp_path, monkeypatch, remote_registry, recovered):
    from scidiscovery.research_loop import author_closeout, controller, profiles, ui_saved_status
    from scidiscovery.research_loop.native_usage import stream_binding
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Recover bounded author originals.')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,['fixture-never-launch'],max_tokens=1000,
        max_seconds=200,max_steps=10,model='fixture',reasoning_effort='high',search_policy=None,
        node_budget_mode='soft',node_budget_policy={role:dict(max_observed_tokens=500,max_seconds=60)
            for role in 'HWAE'})
    c.write(root/'host-started.json',budget.clock_stamp());budget.transition(root,'advance','author fixture')
    job=c.build_job(root,1,'W',[])
    settings=c.settings(root,job)
    record=execution.origin(root,1)
    c.write(record/'science-result.schema.json',c.result_schema('W',settings['handoff_protocol'],
        **c.response_options(job)))
    first=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        **profiles.binding(settings,job),budget_slice=budget.accept_node(root,job))
    accepted_budget.accept_native(root,1,record,first)
    config=e.configure(root,1,'remote_execution:fixture',{},c.workspace(root,1)/'work/execution.json')
    e.dispatch(config,c.workspace(root,1)/'inputs/global/objective.md',mechanism=dict(
        declarations=[dict(mechanism_ref='w001.m1',action='declare',question='Mechanical retained original.')],
        mechanism_ref='w001.m1',experiment_question=dict(question='Mechanical retained original.',
            change_criterion='Retain its exact unknown call identity.')))
    meter=dict(input_tokens=10,cached_input_tokens=0,output_tokens=5)
    c.write(record/'usage.json',meter)
    (record/'native.jsonl').write_text('{"type":"turn.failed","error":{"code":"token_limit"}}\n')
    for offset,name in enumerate(('runner-process.json','native-process.json')):
        pid=999999990+offset
        c.write(record/name,dict(task_ref=execution.identity(root,1),boot_id=budget.clock_stamp()['boot_id'],
            pid=pid,start_ticks=1,pgid=pid,sid=pid,ppid=1))
    c.write(record/'native-outcome.json',dict(returncode=-15,stop_reason='token_limit',
        native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
        native_stream=stream_binding(record/'native.jsonl'),
        budget_slice=dict(budget.node_report(root,job,first,meter),usage_observed=True),
        execution_processes={name:c.record_ref(record/name) for name in ('runner-process.json','native-process.json')},
        usage=dict(unknown_steps=[]),metering=dict(coverage='terminal')))
    monkeypatch.setattr(runtime,'start',lambda *args:None)
    author_closeout.start(root,1,max_tokens=30,max_seconds=5,
        authorization_note='Explicit bounded fixture author',wait_fn=lambda *args:None)
    source=record/'continuations/001'
    original=c.read(source/'native-intent.json')
    if recovered:
        c.write(source/'native-outcome.json',dict(returncode=1,stop_reason='native_failure_event',
            native_started=True,terminal_observed=False,cleanup='observed_group_cleaned',
            budget_slice=dict(budget.node_report(root,job,original,meter),usage_observed=True),
            usage=dict(unknown_steps=[]),metering=dict(coverage='terminal')))
        c.write(source/'usage.json',meter)
        continuation._reenter_locked(root,1,explicit=True,expected_attempt=1,
            native_intent_ref=c.record_ref(source/'native-intent.json'),new_context=True)
        source=record/'continuations/002'
        original=c.read(source/'native-intent.json')
    attempt=original['attempt']
    target=dict(step=1,expected_attempt=attempt,native_intent_ref=c.record_ref(source/'native-intent.json'))
    instance_control.request_interrupt(root,**target)
    # The real runner handles an operator interrupt before provider submission.
    monkeypatch.setattr(native.subprocess,'Popen',lambda *args,**kw:pytest.fail('provider launch'))
    with pytest.raises(RuntimeError,match='before native submission'):
        native.run_native(root,1,attempt)
    shown=ui_saved_status._node(root,1,job)
    assert shown['operator_resume_target']==dict(step=1,attempt=attempt,native_intent_ref=target['native_intent_ref'])
    originals={path:path.read_bytes() for path in (source/'native-intent.json',source/'native-outcome.json',source/'interrupt.request')}
    launched=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launched.append(args))
    monkeypatch.setattr(native,'wait_native',lambda *args,**kw:dict(status='fixture_continued'))
    assert continuation.start(root,1,**resume_options(target,new_context=True))==dict(status='fixture_continued')
    successor=record/f'continuations/{attempt+1:03d}'
    resumed=c.read(successor/'native-intent.json')
    assert resumed['continuation_kind']=='reentry'
    assert resumed['author_closeout']==original['author_closeout']
    for key in continuation._AUTHOR_SCOPE_FIELDS:
        assert resumed.get(key)==original.get(key)
    assert resumed['scope_source_ref']==(original.get('scope_source_ref') or target['native_intent_ref'])
    assert resumed['budget_slice']['previous_tokens']>=original['budget_slice']['previous_tokens']
    assert author_closeout.author_intent(resumed)
    assert launched==[(root,1,attempt+1)]
    assert {path:path.read_bytes() for path in originals}==originals
    continuation.start(root,1,**resume_options(target,new_context=True))
    assert launched==[(root,1,attempt+1)]


@pytest.mark.parametrize('scope',['delivery_review','delivery_correction'])
def test_interrupted_v3_delivery_missing_session_reenters_exact_scope(tmp_path,monkeypatch,scope):
    from scidiscovery.research_loop import controller, delivery_review, profiles
    from test_delivery_review_strategy import current_instance
    from test_history_handoff import finish
    import quota_recovery_peer as peer
    peer.install(monkeypatch)
    prepare=controller.prepare
    launcher=tmp_path/'mechanical-peer';launcher.write_text('#!/bin/sh\nexit 0\n');launcher.chmod(0o700)
    def declared(root,objective,public,args,**options):
        return prepare(root,objective,public,[str(launcher)],native_backend='protocol',
            resume_policy=peer.POLICY,**options)
    monkeypatch.setattr(controller,'prepare',declared)
    root=current_instance(tmp_path)
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'advance','delivery interruption fixture')
    finish(root,1,'W',[],stage_intent='decision')
    job=c.build_job(root,2,'A',[1],evidence_return=delivery_review.make('delivery_review',1,0))
    if scope=='delivery_correction':
        finish(root,2,'A',[1],action='continue_w')
        job=c.build_job(root,3,'W',[2],evidence_return=delivery_review.make('delivery_correction',2,1))
    step=job['step'];settings=c.settings(root,job);record=execution.origin(root,step)
    c.write(record/'science-result.schema.json',c.result_schema(job['role'],settings['handoff_protocol'],
        **c.response_options(job)))
    intent=dict(step=step,task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'),
        operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
        **profiles.binding(settings,job),budget_slice=budget.accept_node(root,job))
    accepted_budget.accept_native(root,step,record,intent)
    target=dict(step=step,expected_attempt=0,native_intent_ref=c.record_ref(record/'native-intent.json'))
    assert instance_control.request_interrupt(root,**target)['status']=='interrupt_requested'
    monkeypatch.setattr(native.subprocess,'Popen',lambda *args,**kw:pytest.fail('provider launch'))
    with pytest.raises(RuntimeError,match='before native submission'):
        native.run_native(root,step)
    stopped=c.native_outcome(record)
    assert stopped.get('native_identity',{}).get('session') is None
    originals={path:path.read_bytes() for path in (root/'jobs'/f'{step:03d}.json',
        record/'native-intent.json',record/'native-outcome.json',record/'interrupt.request')}
    launched=[]
    monkeypatch.setattr(runtime,'start',lambda *args:launched.append(args))
    monkeypatch.setattr(native,'wait_native',lambda *args,**kw:{})
    continuation.start(root,step,**resume_options(target))
    resumed=c.read(record/'continuations/001/native-intent.json')
    assert resumed['continuation_kind']=='reentry' and resumed['context_mode']=='new_context'
    assert resumed['recovery_new_context'] is False
    assert resumed['task_ref']==intent['task_ref'] and resumed['native_profile']==intent['native_profile']
    assert c.read(root/'jobs'/f'{step:03d}.json')['evidence_return']==job['evidence_return']
    assert delivery_review.scope(job)==scope
    assert resumed['budget_slice']['previous_tokens']==stopped['budget_slice']['observed_tokens']
    assert resumed['budget_slice']['previous_seconds']==stopped['budget_slice']['advance_seconds']
    continuation.start(root,step,**resume_options(target))
    assert launched==[(root,step,1)]
    assert {path:path.read_bytes() for path in originals}==originals
