"""Explicit context policy uses current occupancy, without scanning native logs."""
import tomllib

import pytest

from scidiscovery.research_loop import (
    accepted_budget, budget, budget_notice as notice, checkpoint, configuration_form,
    contracts as c, controller, protocol, research_config,
)
from execution_fixtures import execution_registry  # noqa: F401  (autouse local_execution registry)


def observation(started, used, *, current=True, status='last_reported', coverage='live'):
    return dict(context_windows=dict(coverage=coverage,windows_started=started,reason=None),
        context=dict(status=status,current_window=current,total_tokens=used,model_context_window=1000,
            observed_at=123.0,ratio=used/1000 if used is not None else None))


@pytest.mark.parametrize('maximum,started,used,reason,near',[
    (1,1,899,None,False),(1,1,900,None,True),(1,1,1000,None,True),
    (1,2,0,None,False),(1,2,700,None,False),(1,2,701,'worker_context_review_due',False),
    (2,1,950,None,True),(2,2,950,None,True),(2,3,700,None,False),
    (2,3,701,'worker_context_review_due',False),
])
def test_exact_first_90_and_post_compaction_strict_70_boundaries(maximum,started,used,reason,near):
    value=observation(started,used)
    result=notice.worker_context_status(maximum,value,version=2)
    assert result['reason']==reason and result['near'] is near
    assert notice.worker_context_reason(maximum,value,version=2)==reason
    assert notice.worker_context_near(maximum,value,version=2) is near


@pytest.mark.parametrize('changed',[
    dict(current_window=False),dict(status='unavailable'),dict(total_tokens=None),
    dict(model_context_window=None),dict(observed_at=None),
])
def test_missing_or_stale_current_occupancy_cannot_infer_70_from_window_count(changed):
    value=observation(2,999);value['context'].update(changed)
    assert notice.worker_context_status(1,value,version=2)==dict(reason=None,near=False,ratio=None)
    assert notice.worker_context_reason(1,dict(context_windows=dict(coverage='unknown',windows_started=4)),version=2) is None


def context_scene(tmp_path, *, maximum=1, version=None, context='same_session'):
    public=tmp_path/'public';public.mkdir()
    goal=public/'goal.md';goal.write_text('Retain scientific work across native context compaction.')
    root=tmp_path/'instance'
    policy=dict(context=context,max_context_windows=maximum)
    if version is not None:policy['context_handoff_version']=version
    launcher=tmp_path/'codex';launcher.write_text('#!/bin/sh\nexit 99\n');launcher.chmod(0o755)
    options=dict(native_options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False),
        model='fixture',reasoning_effort='high',max_tokens=100_000,max_seconds=1000,max_steps=8,search_policy=None,
        worker_fragment_policy=policy,node_budget_policy={role:dict(max_observed_tokens=10000,max_seconds=600) for role in 'HWAE'},
        resume_policy=dict(max_attempts=1,protocol='codex_exec_resume',usage_scope='turn',output_repair=True,
            output_only=True,native_home=str(tmp_path/'native-home')))
    controller.prepare(root,goal,public,[str(launcher)],**options)
    job=c.build_job(root,1,'W',[])
    c.write(root/'host-started.json',budget.clock_stamp());budget.transition(root,'advance','context fixture')
    anchor=budget.accept_node(root,job);intent=dict(task_ref=c.record_ref(root/'jobs/001.json'),budget_slice=anchor)
    head=accepted_budget.read(root);limits=budget.snapshot(root)
    shared=accepted_budget.usage_from_facts(head,job_rows=accepted_budget.load_usage_rows(head),current_native=None)
    facts=dict(settings=c.settings(root),head=head,shared=shared,stamp=budget.clock_stamp(),task=intent['task_ref'],
        scope=protocol.stage_scope(root,job),final_return=None,closeout_preparation_seconds=None,
        native_attempt=dict(number=0,execution_key=intent['task_ref']))
    return root,job,intent,limits,facts


@pytest.mark.parametrize('started,used,reason,progress',[
    (1,900,None,True),(2,700,None,False),(2,701,'worker_context_review_due',True),
])
def test_real_hint_and_review_publish_same_context_fact(tmp_path,started,used,reason,progress):
    root,job,intent,limits,facts=context_scene(tmp_path)
    value=observation(started,used)
    budget.write_node_hint(root,job,intent,limits,dict(input_tokens=2,cached_input_tokens=1,output_tokens=1),
        facts=facts,observed=True,context_observation=value)
    review=c.read(budget._review_directory(root,job)/'review.json')
    hint=c.read(c.workspace(root,1)/'work/budget-status.json')
    assert review['reason']==reason and review['pending'] is (reason is not None)
    assert ('progress' in hint.get('closeout_notices',{})) is progress
    if started==1:
        assert hint['target_state']=='near'
        assert hint['closeout_notices']['progress']['text']==notice.WORKER_CONTEXT_90_TEXT
    assert hint['worker_context_windows']['context_handoff_version']==2
    assert hint['worker_context_windows']['complete_windows']==1
    # Context deferral cannot hide the existing shared-reserve admission gate.
    exhausted=dict(limits,seconds_remaining=0)
    budget.publish_review(root,job,intent,exhausted,dict(input_tokens=2,output_tokens=1),
        facts=facts,observed=True,context_observation=observation(2,200))
    assert c.read(budget._review_directory(root,job)/'review.json')['reason']=='reserve_reached'


@pytest.mark.parametrize('version',[2])
def test_explicit_export_form_roundtrip_preserves_context_version(tmp_path,version):
    root,job,_,_,_=context_scene(tmp_path,version=version)
    selected=c.settings(root)
    assert selected['worker_fragment_policy']['context_handoff_version']==version
    document=research_config.to_document(root,selected)
    assert document['policies']['worker_context_handoff_version']==version
    encoded=configuration_form.export_toml(configuration_form.imported(document,base=root))
    options=research_config.from_document(tomllib.loads(encoded),base=root)
    assert options['worker_fragment_policy']==selected['worker_fragment_policy']
    restored=research_config.validate_update(root,document)
    assert restored['worker_fragment_policy']==selected['worker_fragment_policy']


@pytest.mark.parametrize('used,allowed',[(700,True),(701,False)])
def test_actual_fragment_guard_uses_current_70_instead_of_started_count(tmp_path,monkeypatch,used,allowed):
    from unittest.mock import patch
    from scidiscovery.research_loop import continuation, execution, profiles, runtime
    from test_adaptive_a_budget import _publish_synthetic
    root,job,_,_,_=context_scene(tmp_path,context='new_context')
    record=c.host_record(c.workspace(root,1));output=record/'science-output.json';write=c.write
    def scientific(path,value):
        if path==output:value=dict(value,stage_intent='continue')
        return write(path,value)
    anchor=budget.accept_node(root,job)
    intent=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),budget_slice=anchor,
        **profiles.binding(c.settings(root,job),job))
    c.write(record/'native-intent.json',intent);accepted_budget.accept_native(root,1,record,intent)
    with patch.object(c,'write',scientific):
        _,intent,_,outcome=_publish_synthetic(root,job,tokens=30,intent=intent,record=record)
    from test_direct_public_collect import stopped_attempt
    _,processes=stopped_attempt(root,job,record,monkeypatch)
    # Continuation additionally requires this boot and a parent receipt; keep
    # the stopped-process producer's exact task identities and bridge outcome.
    for name,value in processes.items():
        value.update(boot_id=intent['budget_slice']['boot_id'],ppid=1)
        c.write(record/name,value)
    c.write(record/'bridge-outcome.json',dict(process=processes['bridge-process.json'],cleanup='observed_group_cleaned'))
    outcome=c.read(record/'native-outcome.json')
    outcome.update(terminal_observed=True,native_backend='codex',
        metering=dict(outcome['metering'],**observation(2,used)))
    c.write(record/'native-outcome.json',outcome)
    c.write(record/'usage-observation.json',outcome['metering'])
    inventory=c.accept_current_inventory(root,1)
    launched=[]
    monkeypatch.setattr(runtime,'start',lambda *args,**kwargs:launched.append((args,kwargs)))
    if not allowed:
        # Simulate a stale low-occupancy live projection: the original terminal
        # context guard must still refuse, without a provider/model invocation.
        monkeypatch.setattr(continuation,'fragment_review',lambda *args,**kwargs:
            dict(requested=False,enforced=True,reason=None))
        with pytest.raises(continuation.ResumeUnavailable) as refused:
            continuation.fragment_start(root,1,inventory=inventory)
        assert refused.value.review_reason=='worker_context_review_due'
        assert not launched and len(execution.records(root,1))==1
    else:
        accepted=continuation.fragment_start(root,1,inventory=inventory)
        assert accepted['attempt']==1 and accepted['continuation_kind']=='fragment'
        assert accepted['budget_slice']['previous_tokens']==30
        assert len(launched)==1 and len(execution.records(root,1))==2


@pytest.mark.parametrize('reason',[
    'worker_context_review_due','worker_context_observation_unknown','worker_progress_review_due'])
@pytest.mark.parametrize('intent',['continue','handoff','review'])
def test_review_refusal_output_validation_and_route_match_actual_stage_intent(tmp_path,reason,intent):
    from scidiscovery.research_loop import managed_wait
    from test_worker_e_consultation import QUESTION, publish
    root,job,_,_,_=context_scene(tmp_path)
    hint=managed_wait.handoff({},dict(status='review_required',accepted=False,reason=reason),'run')
    assert hint['action']=='finalize_response'
    result=publish(root,job,stage_intent=intent,
        consultation_question=QUESTION if intent=='review' else None,
        ending=reason if intent=='continue' else 'worker_'+intent)
    original=(root/'native-evidence/001/science-output.json').read_bytes()
    route=controller._route(root,1,'W',result,job,None,None)
    expected='A' if intent=='review' or intent=='continue' and reason=='worker_progress_review_due' else 'W'
    assert route.role==expected and route.current_w==1
    if intent=='review':
        assert route.evidence_return==dict(role='W',step=1) and QUESTION in route.instruction
    else:
        assert route.evidence_return is None
        if expected=='A':assert 'core scientific direction' in route.instruction
        else:assert 'previous W' in route.instruction
    assert (root/'native-evidence/001/science-output.json').read_bytes()==original


@pytest.mark.parametrize('reason',[
    'worker_context_review_due','worker_context_observation_unknown','worker_progress_review_due'])
def test_refusal_does_not_supply_a_missing_worker_review_question(tmp_path,reason):
    from scidiscovery.research_loop import managed_wait
    from scidiscovery.research_loop.output_repair import OutputRepairRequired
    from test_worker_e_consultation import publish
    root,job,_,_,_=context_scene(tmp_path)
    hint=managed_wait.handoff({},dict(status='review_required',accepted=False,reason=reason),'run')
    assert 'consultation_question' not in hint or hint['consultation_question'] is None
    with pytest.raises(OutputRepairRequired,match='consultation_question'):
        publish(root,job,stage_intent='review',consultation_question=None,ending='worker_review')
    assert not (root/'native-evidence/001/result-identity.json').exists()


def test_real_context_review_seals_continuing_worker_then_routes_to_new_worker(tmp_path,monkeypatch):
    from unittest.mock import patch
    from scidiscovery.research_loop import continuation, execution, handoff_state, profiles, runtime
    from test_adaptive_a_budget import _publish_synthetic
    from test_direct_public_collect import stopped_attempt
    root,job,_,_,_=context_scene(tmp_path,context='new_context')
    record=c.host_record(c.workspace(root,1));output=record/'science-output.json';write=c.write
    def scientific(path,value):
        if path==output:value=dict(value,stage_intent='continue',consultation_question=None)
        return write(path,value)
    anchor=budget.accept_node(root,job)
    intent=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),budget_slice=anchor,
        **profiles.binding(c.settings(root,job),job))
    c.write(record/'native-intent.json',intent);accepted_budget.accept_native(root,1,record,intent)
    with patch.object(c,'write',scientific):
        _publish_synthetic(root,job,tokens=30,intent=intent,record=record)
    _,processes=stopped_attempt(root,job,record,monkeypatch)
    for name,value in processes.items():
        value.update(boot_id=intent['budget_slice']['boot_id'],ppid=1)
        c.write(record/name,value)
    c.write(record/'bridge-outcome.json',dict(process=processes['bridge-process.json'],cleanup='observed_group_cleaned'))
    outcome=c.read(record/'native-outcome.json')
    outcome.update(terminal_observed=True,native_backend='codex',
        metering=dict(outcome['metering'],**observation(2,701)))
    c.write(record/'native-outcome.json',outcome)
    c.write(record/'usage-observation.json',outcome['metering'])
    originals={path:path.read_bytes() for path in (root/'jobs/001.json',record/'native-intent.json',output)}
    assert not (record/'stage-end.json').exists()
    assert not (record/'result-identity.json').exists()
    monkeypatch.setattr(runtime,'start',lambda *args,**kwargs:pytest.fail('Due context must seal without launching another native turn'))
    inventory=c.accept_current_inventory(root,1)
    continuation.seal_or_repair(root,1,inventory=inventory)
    review=c.read(budget._review_directory(root,job)/'review.json')
    assert review['pending'] and review['reason']=='worker_context_review_due'
    assert review['stage_anchor']==intent['task_ref']
    assert review['native_attempt']==dict(number=0,execution_key=execution.identity(root,1))
    assert checkpoint.stage_end(root,job,record)['reason']=='worker_context_review_due'
    result=handoff_state.read_sealed(root,1)
    assert result['stage_intent']=='continue' and result['consultation_question'] is None
    route=controller._route(root,1,'W',result,job,None,None)
    assert route.role=='W' and route.current_w==1 and route.evidence_return is None
    assert 'previous W' in route.instruction
    assert len(execution.records(root,1))==1
    assert all(path.read_bytes()==original for path,original in originals.items())
