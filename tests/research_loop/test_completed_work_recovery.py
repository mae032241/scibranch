"""Completed transport can leave a precisely identified scientific delivery gap."""
import pytest

from scidiscovery.research_loop import (contracts as c, continuation, execution,
    experiment_client, experiments, native, native_recovery)

from test_composed_execution_results import case, composed_registry
from test_history_handoff import finish


def test_completed_delivery_and_incomplete_native_share_original_continue_allowance():
    limits=native_recovery.policy(dict(max_continues=1))
    used=native_recovery.counters([dict(automatic_recovery=dict(action='continue',wait_seconds=0.))])
    assert native_recovery.work_decision(limits,used,session_available=True)['reason']=='automatic_recovery_continue_limit'
    used=native_recovery.counters([])
    fresh=native_recovery.work_decision(limits,used,session_available=False)
    assert fresh['action']=='continue' and fresh['startup_retry'] is True
    assert native_recovery.work_decision(limits,used,session_available=True)['action']=='continue'


def test_native_wait_expired_unknown_without_same_outcome_remains_unknown(tmp_path,monkeypatch):
    record=tmp_path/'record';record.mkdir()
    other=tmp_path/'other-record';other.mkdir()
    c.write(other/'native-outcome.json',dict(returncode=0,terminal_observed=True))
    monkeypatch.setattr(execution,'record',lambda *_:record)
    clock=[0.];monkeypatch.setattr(native.time,'monotonic',lambda:clock[0])
    def state(*_):
        clock[0]=6.
        return 'unknown'
    monkeypatch.setattr(native.runtime,'node_state',state)
    starts=[];seals=[]
    monkeypatch.setattr(native.runtime,'start',lambda *args:starts.append(args))
    monkeypatch.setattr(continuation,'seal_or_repair',lambda *args:seals.append(args))
    with pytest.raises(RuntimeError,match='unknown; preserved without replay'):
        native.wait_native(tmp_path,1)
    assert starts==[] and seals==[] and not (record/'native-outcome.json').exists()


def test_original_call_configuration_uses_exact_accepted_record_reference(tmp_path,monkeypatch):
    from types import SimpleNamespace
    root=tmp_path/'instance';record=root/'native-evidence/002'
    record.mkdir(parents=True)
    (root/'jobs').mkdir()
    c.write(root/'jobs/002.json',dict(role='W',step=2))
    c.write(root/'jobs/003.json',dict(role='W',step=3))
    c.write(record/'native-intent.json',dict(task_ref=c.record_ref(root/'jobs/002.json')))
    (record/'continuations/001').mkdir(parents=True)
    c.write(record/'continuations/001/native-intent.json',dict(attempt=1,task_ref=c.record_ref(root/'jobs/002.json')))
    original_attempt=dict(number=0,execution_key=c.record_ref(root/'jobs/002.json'))
    current=dict(scope=dict(step=2),record_dir=str(root/'records'),execution_interface=dict(version=1),
        native_attempt=dict(number=1,execution_key=c.record_ref(record/'continuations/001/native-intent.json')))
    accepted=dict(native_attempt=original_attempt,interface=current['execution_interface'])
    original=dict(current,native_attempt=original_attempt)
    projection=root/'host-runtime/experiment-control/002/interfaces/000.json'
    projection.parent.mkdir(parents=True)
    c.write(projection,original)
    monkeypatch.setattr(experiments,'Records',lambda *_:SimpleNamespace(accepted=lambda _:accepted))
    monkeypatch.setattr(experiment_client,'root_for_configuration',lambda *_:root)
    monkeypatch.setattr(execution,'accepted_intents',lambda *_:iter([(record,{})]))
    assert experiments.original_configuration(current,'first-original')==original
    accepted['native_attempt']=dict(number=0,execution_key=c.record_ref(root/'jobs/003.json'))
    with pytest.raises(experiments.IntegrityError,match='exact accepted intent'):
        experiments.original_configuration(current,'first-original')
    accepted['native_attempt']=dict(number=0,execution_key='1'*64)
    with pytest.raises(experiments.IntegrityError,match='exact accepted intent'):
        experiments.original_configuration(current,'first-original')


@pytest.mark.process_e2e
@pytest.mark.parametrize('stage_intent,next_role',[
    ('handoff','W'),('revise_h','H'),('review','A'),('extract','E'),('continue','A'),
])
def test_unknown_original_can_seal_every_worker_handoff_without_replay(
        tmp_path,monkeypatch,composed_registry,stage_intent,next_role):
    from scidiscovery.research_loop import budget, checkpoint, controller
    root,job,config,_,call=case(tmp_path,dict(collect=False,query_state='unknown'))
    record=execution.record(root,2)
    calls=experiments.Records(config)
    original_files=[calls.directory(call)/'accepted.json',calls.directory(call)/'submission.json',
        record/'native-intent.json',record/'experiment-config.json']
    originals={path:path.read_bytes() for path in original_files}
    # Exercise the real seal after a successful stopped native writer. Only
    # fragment admission classification and the authored fixture are injected;
    # identity, managed observations, checkpoint and publication stay real.
    with monkeypatch.context() as patch:
        patch.setattr(c,'seal_result',lambda *args,**kwargs:None)
        finish(root,2,'W',[1],preserve_native_intent=True,stage_intent=stage_intent)
    monkeypatch.setattr(checkpoint,'enabled_for_policy',lambda job,**kwargs:job['role']=='W')
    monkeypatch.setattr(continuation,'fragment_review',lambda *args:dict(
        requested=stage_intent=='continue',enforced=stage_intent=='continue',
        reason='worker_progress_review_due' if stage_intent=='continue' else None))
    monkeypatch.setattr(native.runtime,'start',lambda *args:pytest.fail('Handoff replayed a native turn'))
    inventory=c.accept_current_inventory(root,2)
    before=native.usage(root);clock=budget.snapshot(root)
    assert inventory.managed_calls[0]['call_id']==call
    assert inventory.managed_calls[0]['status']=='unknown'
    result=continuation.seal_or_repair(root,2,inventory=inventory)
    assert result['stage_intent']==stage_intent
    assert checkpoint.stage_end(root,job,record)['reason']==(
        'worker_progress_review_due' if stage_intent=='continue' else 'worker_'+stage_intent)
    seal=c.read(record/'result-identity.json')
    observation=c.read(root/seal['observations']['path'])
    retained=observation['managed_calls'][0]
    assert retained['call_id']==call and retained['status']=='unknown'
    assert retained['completed'] is None and retained['terminal'] is None
    route=controller._route(root,2,'W',result,job,None,2)
    assert route.role==next_role
    c.build_job(root,3,route.role,route.parents,instruction=route.instruction,
        evidence_return=route.evidence_return)
    packet=c.read(c.workspace(root,3)/'science-task.json')
    assert call in str(packet)
    assert {path:path.read_bytes() for path in originals}==originals
    assert len(calls.calls())==1 and not (calls.directory(call)/'execution-observation.json').exists()
    assert len(execution.records(root,2))==1
    assert native.usage(root)['observed_tokens']>=before['observed_tokens']
    assert budget.snapshot(root)['consumed_seconds']>=clock['consumed_seconds']


@pytest.mark.process_e2e
@pytest.mark.parametrize('stage_intent,next_role',[
    ('handoff','W'),('revise_h','H'),('review','A'),('extract','E'),
])
def test_first_seal_query_failure_retains_cause_and_hands_off_without_wait_loop(
        tmp_path,monkeypatch,composed_registry,stage_intent,next_role):
    import errno
    import os
    from scidiscovery.research_loop import checkpoint, controller
    root,job,config,_,call=case(tmp_path,dict(collect=False,query_state='unknown'))
    record=execution.record(root,2)
    with monkeypatch.context() as patch:
        patch.setattr(c,'seal_result',lambda *args,**kwargs:None)
        finish(root,2,'W',[1],preserve_native_intent=True,stage_intent=stage_intent)
    monkeypatch.setattr(checkpoint,'enabled_for_policy',lambda job,**kwargs:job['role']=='W')
    inventory=c.accept_current_inventory(root,2)
    adapter=experiments.load(config);queries=[]
    def failed(adapter,reference):
        queries.append(reference)
        raise OSError(errno.EIO,'Synthetic original status query failed')
    monkeypatch.setattr(type(adapter),'status_details',failed)
    monkeypatch.setattr(native.runtime,'start',lambda *args:pytest.fail('Initial query error replayed a native turn'))
    result=continuation.seal_or_repair(root,2,inventory=inventory)
    assert queries==[call] and result['stage_intent']==stage_intent
    assert not (record/'execution-wait.json').exists()
    ended=checkpoint.stage_end(root,job,record)
    assert ended['reason']=='managed_execution_operation_failed'
    assert ended['public_error']['call_id']==call and ended['public_error']['code']=='OSError'
    diagnostic=ended['public_error']['diagnostic']
    assert 'OSError' in diagnostic and ('EIO' in diagnostic or 'Errno 5' in diagnostic)
    assert os.strerror(errno.EIO) in diagnostic
    assert 'Synthetic original status query failed' not in diagnostic
    seal=c.read(record/'result-identity.json')
    assert seal['control_outcome']['execution_wait_error']==ended['public_error']
    route=controller._route(root,2,'W',result,job,None,2)
    assert route.role==next_role
    c.build_job(root,3,route.role,route.parents,instruction=route.instruction,evidence_return=route.evidence_return)
    packet=c.read(c.workspace(root,3)/'science-task.json')
    assert 'OSError' in str(packet) and call in str(packet)
    assert len(experiments.Records(config).calls())==1 and len(execution.records(root,2))==1


@pytest.mark.process_e2e
@pytest.mark.parametrize('cold_reentry',[False,True])
def test_accepted_stage_ending_never_queries_original_again_during_seal(
        tmp_path,monkeypatch,composed_registry,cold_reentry):
    from scidiscovery.research_loop import checkpoint
    root,job,config,_,call=case(tmp_path,dict(collect=False,query_state='unknown'))
    record=execution.record(root,2)
    with monkeypatch.context() as patch:
        patch.setattr(c,'seal_result',lambda *args,**kwargs:None)
        finish(root,2,'W',[1],preserve_native_intent=True,stage_intent='review')
    monkeypatch.setattr(checkpoint,'enabled_for_policy',lambda job,**kwargs:job['role']=='W')
    inventory=c.accept_current_inventory(root,2)
    adapter=experiments.load(config);queries=[]
    def once(adapter,reference):
        assert not queries,'The frozen stage ending queried its original again'
        queries.append(reference)
        return dict(state='unknown',call_id=reference)
    monkeypatch.setattr(type(adapter),'status_details',once)
    monkeypatch.setattr(continuation,'fragment_review',lambda *args:dict(requested=False,enforced=False,reason=None))
    if cold_reentry:
        with monkeypatch.context() as patch:
            def interrupted(*args,**kwargs):raise RuntimeError('Fixture crash after the accepted stage ending')
            patch.setattr(c,'seal_result_from_inventory',interrupted)
            with pytest.raises(RuntimeError,match='Fixture crash'):
                continuation.seal_or_repair(root,2,inventory=inventory)
        original=(record/'stage-end.json').read_bytes()
        assert not (record/'result-identity.json').exists()
        inventory=c.accept_current_inventory(root,2)
        assert inventory.stage_end['reason']=='worker_review'
    else:original=None
    result=continuation.seal_or_repair(root,2,inventory=inventory)
    assert queries==[call] and result['stage_intent']=='review'
    assert checkpoint.stage_end(root,job,record)['reason']=='worker_review'
    if original is not None:assert (record/'stage-end.json').read_bytes()==original
    seal=c.read(record/'result-identity.json')
    fact=c.read(root/seal['observations']['path'])['managed_calls'][0]
    assert fact['call_id']==call and fact['status']=='unknown'
    assert len(experiments.Records(config).calls())==1 and len(execution.records(root,2))==1


@pytest.mark.parametrize('caller_error,file_error',[(True,False),(False,True),(True,True)])
@pytest.mark.parametrize('prior_unknown',[False,True])
def test_unknown_partial_delivery_retains_separate_real_errors(
        tmp_path,monkeypatch,caller_error,file_error,prior_unknown):
    from types import SimpleNamespace
    from scidiscovery.research_loop import worker_delivery
    job=dict(role='W',step=2,search=dict(focus=dict(action='screen'),
        coverage_obligation=[dict(mechanism_ref='m1')]))
    correction=dict(mechanism_ref='m1',diagnostic='Missing required input argument') if caller_error else None
    failure=dict(mechanism_ref='m1',call_id='failed-original',diagnostic='PermissionError (EACCES)',
        log='work/retained-experiments/failed-original/outputs/stderr.txt') if file_error else None
    facts=dict(capacity=False,unknown=[] if prior_unknown else [dict(accepted='unknown-original')],
        prior_unknown=prior_unknown,evidence=[],file_correction=failure)
    inventory=SimpleNamespace(caller_correction=correction,file_correction=failure)
    monkeypatch.setattr(worker_delivery,'validate',lambda *args,**kwargs:facts)
    record=tmp_path/'record';record.mkdir();c.write(record/worker_delivery.FACT_NAME,facts)
    science=dict(stage_intent='review',mechanism_findings=None)
    result=worker_delivery.assessment(tmp_path,job,science,record,inventory=inventory)
    assert result['status']=='partial' and result['reason']=='original_execution_unknown'
    assert result.get('caller_correction')==correction
    assert result.get('file_correction')==failure
    assert result['missing']==['m1']
    assert worker_delivery.require_delivery(tmp_path,job,science,record,inventory=inventory)==result


@pytest.mark.parametrize('legacy_receipts',[False,True])
@pytest.mark.parametrize('changed',[None,'accepted','saved-receipt','saved-output'])
def test_frozen_unknown_delivery_accepts_later_same_call_receipts_without_replacing_originals(
        tmp_path,monkeypatch,legacy_receipts,changed):
    from copy import deepcopy
    from types import SimpleNamespace
    from scidiscovery.research_loop import history, worker_delivery
    root=tmp_path/'instance';record=root/'native-evidence/002';record.mkdir(parents=True)
    raw=record/'science-output.json';c.write(raw,dict(stage_intent='review'))
    job=dict(role='W',step=2,search=dict(focus=dict(action='screen'),breadth=dict(mechanisms=[])))
    task=dict(path=str(root/'jobs/002.json'))
    accepted=dict(path='accepted.json',snapshot='accepted.original',size_bytes=10)
    saved=dict(accepted=accepted,completed=None,terminal=None,originals=[],outputs=[])
    if legacy_receipts:
        saved.update(completed=dict(path='completed.json',snapshot='completed.original'),
            terminal=dict(path='terminal.json',snapshot='terminal.original'),
            originals=[dict(path='stdout.txt',snapshot='stdout.original')],
            outputs=[dict(path='result.csv',snapshot='result.original')])
    facts=dict(version=1,binding=dict(job_ref=task,raw_ref=c.file_ref(raw),source_attempt=0),
        evidence=[],unknown=[saved],prior_unknown=False,capacity=False)
    c.write(record/worker_delivery.FACT_NAME,facts)
    frozen=(record/worker_delivery.FACT_NAME).read_bytes()
    current=dict(deepcopy(saved),call_id='same-original',status='known_failed',mechanism_binding=None,
        completed=saved['completed'] or dict(path='completed.json',snapshot='completed.original'),
        terminal=saved['terminal'] or dict(path='terminal.json',snapshot='terminal.original'),
        observation=dict(path='execution-observation.json',snapshot='new-terminal-observation'),
        originals=deepcopy(saved['originals']),outputs=deepcopy(saved['outputs']))
    if changed=='accepted':current['accepted']=dict(current['accepted'],size_bytes=11)
    elif changed=='saved-receipt' and legacy_receipts:current['terminal']=dict(path='different-terminal')
    elif changed=='saved-output' and legacy_receipts:current['outputs']=[dict(path='different-result')]
    monkeypatch.setattr(history,'managed_calls',lambda *args,**kwargs:[current])
    inventory=SimpleNamespace(attempt=0,task_ref=task,file_correction=None)
    should_refuse=changed=='accepted' or legacy_receipts and changed is not None
    if should_refuse:
        with pytest.raises(history.ObserverIntegrityError,match='exact current or frozen observation'):
            worker_delivery._validate(root,job,record,inventory=inventory)
    else:
        result=worker_delivery._validate(root,job,record,inventory=inventory)
        assert result['unknown']==[saved]
        assert result['evidence']==[]
    assert (record/worker_delivery.FACT_NAME).read_bytes()==frozen
