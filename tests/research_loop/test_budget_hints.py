"""Compact dynamic advice preserves original accounting, notices and author time."""
import json
import math

import pytest

from scidiscovery.research_loop import accepted_budget, budget, budget_notice, contracts as c, controller, delivery_review, execution, experiments, feedback, native, protocol
from test_history_handoff import finish
from test_node_budget import instance, policy, target
from test_soft_node_budget import start_clock
from execution_fixtures import execution_registry  # noqa: F401  (autouse local_execution registry)


@pytest.fixture
def advice(tmp_path, monkeypatch):
    def make(*, node=True, delivery=False, node_tokens=100, role='H',
            role_targets=None, thinking_target=None, max_tokens=1000, max_seconds=120,
            fragment_policy=None, wall=False, default_search=False, review_limit=None, rework_policy=None):
        public=tmp_path/'public';public.mkdir();objective=public/'objective.md';objective.write_text('Bounded scientific question.')
        root=tmp_path/'instance'
        reserve=(dict(closeout_a=dict(max_observed_tokens=10,max_seconds=1),inflight_tokens=5,
            cleanup_seconds=2,submit_seconds=0,confirm_seconds=0,adapter=None) if delivery else None)
        fragment_options=(dict(native_backend='codex',
            native_options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False),
            resume_policy=dict(
            max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',output_repair=True,
            automatic_recovery=dict(enabled=False))) if fragment_policy is not None else {})
        launcher=['never-launch']
        if fragment_policy is not None:
            executable=tmp_path/'codex'
            executable.write_text('#!/bin/sh\nexit 97\n')
            executable.chmod(0o700)
            launcher=[str(executable)]
        review_policy=(dict(rework_enabled=True,max_resume_research=review_limit)
            if review_limit is not None else rework_policy)
        controller.prepare(root,objective,public,launcher,max_tokens=max_tokens,max_seconds=max_seconds,max_steps=6,
            model='fixture',reasoning_effort='high',node_budget_mode='soft',
            **(dict(research_strategy_version=3,delivery_review_policy=review_policy)
                if review_policy is not None else {}),
            **({} if default_search else dict(search_policy=None)),
            wall_deadline=(dict(boot_id=budget.clock_stamp()['boot_id'],
                at_boottime=budget.clock_stamp()['at_boottime']+120.) if wall else None),
            node_budget_policy=(role_targets or policy(tokens=node_tokens,seconds=30)) if node else None,delivery_policy=reserve,
            role_budget_policy=dict(version=1,min_w_share=.65,max_thinking_share=.35,
                thinking_node_target_tokens=thinking_target) if thinking_target is not None else None,
            worker_fragment_policy=fragment_policy,**fragment_options)
        if review_limit is None:
            job=c.build_job(root,1,role,[])
            start_clock(root,'advisory fixture')
        else:
            start_clock(root,'advisory fixture')
            finish(root,1,'W',[],stage_intent='decision')
            job=c.build_job(root,2,role,[1],evidence_return=delivery_review.make('delivery_review',1,0))
        step=job['step']
        anchor=budget.accept_node(root,job)
        intent=dict(task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'),**(dict(budget_slice=anchor) if anchor else {}))
        accepted_budget.accept_native(root,step,execution.origin(root,step),intent)
        limits=budget.snapshot(root)
        if anchor:limits['advance_seconds']=anchor['advance_seconds']+5
        limits['seconds_remaining']=100. if max_seconds is not None else None
        head=accepted_budget.read(root)
        shared=accepted_budget.usage_from_facts(head,
            job_rows=accepted_budget.load_usage_rows(head),current_native=dict(
                record=head['current_native']['record'],
                meter=dict(input_tokens=20,cached_input_tokens=19,output_tokens=5),
                metering=None,outcome_present=False,interrupted=False))
        shared.update(observed_tokens=25,accounted_tokens=25,unknown_steps=[])
        facts=dict(settings=c.settings(root),head=head,shared=shared,stamp=budget.clock_stamp(),
            task=intent['task_ref'],scope=protocol.stage_scope(root,job),
            final_return=None,closeout_preparation_seconds=None,
            native_attempt=dict(number=0,execution_key=intent['task_ref']))
        publications=[]
        original_publish=budget.publish_review
        def publish_review(*args,**kwargs):
            publications.append(True)
            return original_publish(*args,**kwargs)
        monkeypatch.setattr(budget,'publish_review',publish_review)
        for name in ('snapshot','node_admission','accept_node'):
            monkeypatch.setattr(budget,name,lambda *a,**kw:pytest.fail('Advice must use the supplied observation, never reenter admission'))
        def publish(meter=None,*,observed=True,author_limits=None,context_observation=None):
            path=c.workspace(root,job['step'])/'work/budget-status.json'
            budget.write_node_hint(root,job,intent,limits,meter or dict(input_tokens=20,cached_input_tokens=19,output_tokens=5),
                facts=facts,observed=observed,author_limits=author_limits,context_observation=context_observation)
            assert path.stat().st_size<=4096
            hint=c.read(path)
            assert not set(hint).intersection({'mode','targets','active_seconds','observed_tokens_lower_bound',
                'metering','input_accounting','reporting_delay_unmeasured','per_request_admission',
                'shared_remaining_basis','reserve_scope','unknown_usage','instruction'})
            assert ('final_response_allowance' in hint) == (facts['final_return'] is not None)
            if 'notice_keys' in hint:assert next(iter(hint))=='notice_keys'
            if 'closeout_notices' not in hint:assert 'notice_keys' not in hint
            return hint
        return root,job,intent,limits,shared,publications,publish
    return make



@pytest.mark.parametrize('context',[False,True])
def test_ordinary_worker_status_is_small_dynamic_advice(advice,context):
    fragment=(dict(context='same_session',max_context_windows=1,context_handoff_version=2)
        if context else None)
    root,_,_,_,_,_,publish=advice(role='W',fragment_policy=fragment)
    observation=(dict(context_windows=dict(coverage='live',windows_started=1),
        context=dict(status='last_reported',total_tokens=17,model_context_window=100,
            current_window=True,observed_at=123.)) if context else None)
    hint=publish(context_observation=observation)
    path=c.workspace(root,1)/'work/budget-status.json'
    assert path.stat().st_size<=1024+32  # Include the prior-attempt token counter.
    assert 'closeout_notices' not in hint and 'notice_keys' not in hint
    assert ('worker_context' in hint) is context and ('worker_context_windows' in hint) is context
    assert hint['node_soft_target']==dict(observed_tokens=25,previous_observed_tokens=0,input_tokens=20,
        cached_input_tokens=19,output_tokens=5,target_tokens=100,active_seconds=5.,target_seconds=30)
    assert hint['shared_active_seconds_remaining']==100.
    if context:
        assert hint['worker_context']['total_tokens']==17
        assert hint['worker_context']['model_context_window']==100
    assert feedback.budget_hint(c.workspace(root,1))['status']=='observed_advice'


@pytest.mark.parametrize('breakdown,valid',[
    ({},True),
    (dict(input_tokens=20,cached_input_tokens=19,output_tokens=5),True),
    (dict(previous_observed_tokens=0,input_tokens=20,cached_input_tokens=19,output_tokens=5),True),
    (dict(previous_observed_tokens=10,input_tokens=10,cached_input_tokens=9,output_tokens=5),True),
    (dict(previous_observed_tokens=-1,input_tokens=20,cached_input_tokens=19,output_tokens=5),False),
    (dict(previous_observed_tokens=True,input_tokens=20,cached_input_tokens=19,output_tokens=5),False),
    (dict(previous_observed_tokens=1.5,input_tokens=20,cached_input_tokens=19,output_tokens=5),False),
    (dict(input_tokens=20,cached_input_tokens=21,output_tokens=5),False),
    (dict(input_tokens=20,cached_input_tokens=-1,output_tokens=5),False),
    (dict(input_tokens=True,cached_input_tokens=0,output_tokens=5),False),
    (dict(input_tokens=20),False)])
def test_feedback_retains_legacy_and_separate_token_fields_only_when_valid(breakdown,valid):
    target=dict(observed_tokens=25,target_tokens=100,active_seconds=5.,target_seconds=30,**breakdown)
    assert feedback.valid_node_soft_target(target) is valid


@pytest.mark.parametrize('due',[False,None,True])
def test_investment_detail_is_only_published_when_due(advice,monkeypatch,due):
    root,_,_,_,_,_,publish=advice(role='W')
    original=budget.publish_review
    detail=dict(mode='notice',due=due,total_calls=1,coverage='live')
    def with_detail(*args,**kwargs):
        return dict(original(*args,**kwargs),research_investment=detail)
    monkeypatch.setattr(budget,'publish_review',with_detail)
    hint=publish()
    assert ('research_investment' in hint) is (due is True)
    assert 'closeout_notices' not in hint and 'notice_keys' not in hint
    assert feedback.budget_hint(c.workspace(root,1))['status']=='observed_advice'

def test_explicit_worker_targets_are_frozen_consistently_in_advice(advice):
    targets={role:dict(max_seconds=5400,max_observed_tokens=5_000_000) for role in 'HWAE'}
    root,job,intent,limits,_,_,publish=advice(role='W',role_targets=targets,
        default_search=True,max_tokens=10_000_000,max_seconds=10_800)
    limits['advance_seconds']=intent['budget_slice']['advance_seconds']+1000
    limits['seconds_remaining']=9000.
    hint=publish(dict(input_tokens=2_500_000,cached_input_tokens=0,output_tokens=0))
    assert job['search']['limits']['max_w_seconds']==5400
    assert job['search']['limits']['max_w_observed_tokens']==5_000_000
    assert budget.node_limits(root,job)==intent['budget_slice']['limits']==targets['W']
    assert hint['target_state']=='within'
    assert 'notice_keys' not in hint and 'closeout_notices' not in hint
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['targets'] is None and review['pending'] is False


@pytest.mark.parametrize('charged,expected',[(100,900),(950,50)])
def test_soft_advice_uses_actual_shared_balance(advice,charged,expected):
    root,_,_,_,shared,published,publish=advice(delivery=True)
    frozen=c.settings(root)
    assert budget.delivery_reserve(frozen)==dict(tokens=0,seconds=0.,steps=0)
    settings=(root/'settings.json').read_bytes();shared.update(observed_tokens=charged,accounted_tokens=charged)
    hint=publish()
    assert hint['target_kind']=='soft_target' and hint['current_work_boundary']=='node_slice'
    assert hint['scope']==budget_notice.SCOPE
    assert hint['current_work_observed_tokens_remaining_upper_bound']==expected
    assert hint['current_work_active_seconds_available']==100
    assert 'final_response_allowance' not in hint
    assert hint['inflight_usage_unknown'] is True
    assert published==[True] and (root/'settings.json').read_bytes()==settings


def test_unreported_continuation_keeps_previous_consumption_and_unknown(advice):
    root,_,intent,_,shared,_,publish=advice()
    # This projection receives the prior consumption from an accepted anchor;
    # ownership/no-refund validation is independently covered by node tests.
    intent['budget_slice']['previous_tokens']=30
    shared.update(observed_tokens=30,accounted_tokens=30,unknown_steps=[1])
    hint=publish(dict(input_tokens=0,cached_input_tokens=0,output_tokens=0),observed=False)
    assert hint['inflight_usage_unknown'] is True
    assert hint['current_work_observed_tokens_remaining_upper_bound']==970
    assert hint['shared_observed_tokens_remaining_upper_bound']==970
    target=hint['node_soft_target']
    assert target['previous_observed_tokens']==30
    assert target['observed_tokens']==target['previous_observed_tokens']+target['input_tokens']+target['output_tokens']
    assert feedback.budget_hint(c.workspace(root,1))['node_soft_target']==target
    assert c.read(root/'host-runtime/experiment-control/001/review.json')['observed_tokens_lower_bound']==30


def test_unlimited_shared_time_keeps_full_budget_feedback(advice):
    targets={role:dict(max_observed_tokens=100,max_seconds=30) for role in 'HWAE'}
    root,_,_,_,_,_,publish=advice(role='W',max_seconds=None,role_targets=targets)
    hint=publish()
    result=feedback.budget_hint(c.workspace(root,1))
    assert result['status']=='observed_advice'
    assert result['shared_active_seconds_remaining'] is None
    assert result['current_work_active_seconds_available'] is None
    assert result['node_soft_target']==hint['node_soft_target']
    assert result['node_soft_target']['observed_tokens']==25
    assert result['node_soft_target']['previous_observed_tokens']==0


def test_soft_target_remains_advisory_and_shared_balance_is_not_a_fresh_grant(advice):
    root,_,_,_,shared,published,publish=advice()
    frozen=c.settings(root)
    assert budget.delivery_reserve(frozen)==dict(tokens=0,seconds=0.,steps=0)
    shared.update(observed_tokens=250,accounted_tokens=250)
    hint=publish(dict(input_tokens=200,cached_input_tokens=190,output_tokens=50))
    assert hint['target_state']=='reached'
    assert hint['current_work_observed_tokens_remaining_upper_bound']==750
    assert published==[True]


def test_a_node_target_with_r15_shared_balance_does_not_end_research(advice):
    root,job,intent,limits,shared,_,publish=advice(role='A',node_tokens=300_000,
        max_tokens=5_000_000,max_seconds=10_800)
    shared.update(observed_tokens=3_145_974,accounted_tokens=3_145_974)
    limits['seconds_remaining']=9341.
    meter=dict(input_tokens=300_000,cached_input_tokens=0,output_tokens=1)
    hint=publish(meter)
    assert hint['target_state']=='reached'
    assert hint['shared_observed_tokens_remaining_upper_bound']==1_854_026
    assert hint['shared_active_seconds_remaining']==9341.
    assert set(hint['closeout_notices'])=={'token'}
    assert hint['closeout_notices']['token']['cause']=='node'
    assert budget.stop_node(root,job,intent,limits,meter) is None


def test_a_shared_token_exhaustion_preserves_advice_and_separate_final_authority(advice):
    _,_,_,_,shared,_,publish=advice(role='A')
    shared.update(observed_tokens=1000,accounted_tokens=1000)
    hint=publish()
    assert hint['shared_observed_tokens_remaining_upper_bound']==0
    assert hint['current_work_observed_tokens_remaining_upper_bound']==0
    assert hint['reserve_state']=='reached'
    assert hint['closeout_notices']['token']['cause']=='shared'


def test_author_advice_uses_verified_attempt_allowance_not_reused_w_cap(advice):
    root,_,intent,_,shared,_,publish=advice(node_tokens=200)
    frozen=c.settings(root)
    assert budget.delivery_reserve(frozen)==dict(tokens=0,seconds=0.,steps=0)
    assert intent['budget_slice']['limits']['max_observed_tokens']==200
    intent.update(continuation_kind='author_closeout')
    intent['budget_slice'].update(previous_tokens=123,previous_seconds=2.)
    shared.update(observed_tokens=133,accounted_tokens=133,unknown_steps=[1])
    hint=publish(dict(input_tokens=7,cached_input_tokens=6,output_tokens=3),
        author_limits=dict(max_observed_tokens=20,max_seconds=8))
    assert hint['current_work_boundary']=='author_permit'
    assert hint['target_kind']=='soft_target' and hint['target_state']=='within'
    assert hint['shared_observed_tokens_remaining_upper_bound']==867  # All reported prior usage remains consumed.
    assert hint['current_work_observed_tokens_remaining_upper_bound']==867
    assert hint['current_work_active_seconds_available']==3


def test_unlimited_shared_time_keeps_finite_author_closeout_time_advice(advice):
    root,_,intent,_,shared,_,publish=advice(max_seconds=None,node_tokens=200)
    intent.update(continuation_kind='author_closeout')
    intent['budget_slice'].update(previous_tokens=123,previous_seconds=2.)
    shared.update(observed_tokens=133,accounted_tokens=133)
    hint=publish(dict(input_tokens=7,cached_input_tokens=6,output_tokens=3),
        author_limits=dict(max_observed_tokens=20,max_seconds=8))
    assert hint['shared_active_seconds_remaining'] is None
    assert hint['current_work_active_seconds_available']==3
    result=feedback.budget_hint(c.workspace(root,1))
    assert result['status']=='observed_advice'
    assert result['shared_active_seconds_remaining'] is None
    assert result['current_work_active_seconds_available']==3
    path=c.workspace(root,1)/'work/budget-status.json'
    corrupted=dict(hint,shared_active_seconds_remaining=100.,current_work_active_seconds_available=None)
    path.chmod(0o600);c.write(path,corrupted)
    assert feedback.budget_hint(c.workspace(root,1))['status']=='unavailable'
    invalid=dict(hint,current_work_active_seconds_available=-1.)
    path.chmod(0o600);c.write(path,invalid)
    assert feedback.budget_hint(c.workspace(root,1))['status']=='unavailable'


def test_missing_author_allowance_is_unavailable_and_never_shows_original_w_cap(advice):
    _,_,intent,_,_,_,publish=advice()
    intent.update(continuation_kind='author_closeout')
    hint=publish()
    assert hint['current_work_boundary']=='unavailable' and hint['target_kind']=='unavailable'
    assert hint['current_work_observed_tokens_remaining_upper_bound'] is None
    assert hint['current_work_active_seconds_available'] is None


def test_author_balance_preserves_actual_shared_usage_past_soft_targets(advice):
    _,_,intent,_,shared,_,publish=advice()
    intent.update(continuation_kind='author_closeout')
    intent['budget_slice'].update(previous_tokens=95,previous_seconds=2.)
    shared.update(observed_tokens=105,accounted_tokens=105)
    hint=publish(dict(input_tokens=7,cached_input_tokens=6,output_tokens=3),
        author_limits=dict(max_observed_tokens=20,max_seconds=8))
    assert hint['current_work_observed_tokens_remaining_upper_bound']==895
    assert hint['target_state']=='within' and hint['current_work_boundary']=='author_permit'


def test_no_node_policy_does_not_invent_a_node_allowance(advice):
    _,_,_,_,_,_,publish=advice(node=False)
    hint=publish()
    assert hint['target_kind']=='unavailable' and hint['current_work_boundary']=='shared_only'
    assert hint['current_work_observed_tokens_remaining_upper_bound']==975


def test_one_large_report_reaches_soft_target_without_claiming_pre_request_cap(advice):
    root,job,intent,limits,shared,_,publish=advice()
    meter=dict(input_tokens=500,cached_input_tokens=490,output_tokens=5)
    shared.update(observed_tokens=505,accounted_tokens=505)
    hint=publish(meter)
    assert hint['target_state']=='reached' and hint['current_work_observed_tokens_remaining_upper_bound']==495
    assert hint['inflight_usage_unknown'] is True
    assert budget.stop_node(root,job,intent,limits,meter) is None


def test_current_publisher_adds_stable_notice_from_loaded_budget_risk(advice):
    _,_,_,_,shared,_,publish=advice()
    assert 'closeout_notices' not in publish(observed=False)
    target=publish(dict(input_tokens=100,cached_input_tokens=90,output_tokens=0))
    assert set(target['closeout_notices'])=={'token'}
    assert target['closeout_notices']['token']['cause']=='node'
    assert 'notice_keys' not in target
    repeated=publish(dict(input_tokens=101,cached_input_tokens=90,output_tokens=0))
    assert repeated['closeout_notices']==target['closeout_notices']
    shared.update(observed_tokens=1000,accounted_tokens=1000,unknown_steps=[1])
    exhausted=publish(observed=False)
    assert exhausted['closeout_notices']['token']['cause']=='shared'
    assert exhausted['inflight_usage_unknown'] is True
    assert exhausted['notification_channel']==dict(status='unavailable',reason='not_preflighted')


def test_feedback_soft_target_delivery_uses_actual_current_receipt(advice):
    root,_,_,_,shared,_,publish=advice(role='W')
    hint=publish(dict(input_tokens=100,cached_input_tokens=0,output_tokens=0))
    assert hint['notice_keys']=='token-node'
    work=c.workspace(root,1)
    first=feedback.budget_hint(work)
    assert first['closeout_notices']==hint['closeout_notices']
    assert 'soft_target_notice_consumed' not in first
    assert budget_notice.hook_output(work,0) is not None
    consumed=feedback.budget_hint(work)
    assert consumed['soft_target_notice_consumed'] is True
    assert 'closeout_notices' not in consumed
    shared.update(observed_tokens=900,accounted_tokens=900)
    warning=publish(dict(input_tokens=101,cached_input_tokens=0,output_tokens=0))
    assert warning['notice_keys']=='token-shared-risk'
    reported=feedback.budget_hint(work)
    assert reported['closeout_notices']==warning['closeout_notices']
    assert reported['closeout_notices']['token']['cause']=='shared'
    assert 'soft_target_notice_consumed' not in reported
    shared.update(observed_tokens=1000,accounted_tokens=1000)
    exhausted=publish(dict(input_tokens=101,cached_input_tokens=0,output_tokens=0))
    assert exhausted['notice_keys']=='token-shared-exhausted'
    invalid=dict(warning,target_state='within',closeout_notices=dict(future=dict(cause='shared',text='Unknown advice')))
    temporary=work/'work/.budget-status-invalid.tmp'
    temporary.write_text(json.dumps(invalid))
    temporary.replace(work/'work/budget-status.json')
    unavailable=feedback.budget_hint(work)
    assert unavailable['notice_status']=='unavailable'
    assert unavailable['status']=='observed_advice'
    assert 'soft_target_notice_consumed' not in unavailable


@pytest.mark.parametrize('first_exhausted',['token','time'])
def test_worker_receipts_keep_each_actual_shared_exhaustion_deliverable(advice,first_exhausted):
    root,_,intent,limits,shared,_,publish=advice(role='W',wall=True)
    limits['advance_seconds']=intent['budget_slice']['advance_seconds']+24.
    meter=dict(input_tokens=80,cached_input_tokens=0,output_tokens=0)
    first=publish(meter)
    assert first['notice_keys']=='time-node-near token-node-near'
    work=c.workspace(root,1)
    for dimension in ('time','token'):
        assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==first['closeout_notices'][dimension]['text']
    assert budget_notice.hook_output(work,1) is None

    if first_exhausted=='token':shared.update(observed_tokens=1000,accounted_tokens=1000)
    else:limits['seconds_remaining']=0.
    one=publish(meter)
    other='time' if first_exhausted=='token' else 'token'
    keys=budget_notice.typed_notice_keys(one,one['closeout_notices'])
    assert keys[first_exhausted]==first_exhausted+'-shared-exhausted'
    assert keys[other]==other+'-node-near'
    assert one['closeout_notices'][first_exhausted]['cause']=='shared'
    assert one['closeout_notices'][other]==first['closeout_notices'][other]
    assert budget_notice.hook_output(work,2)['hookSpecificOutput']['additionalContext']==one['closeout_notices'][first_exhausted]['text']
    assert budget_notice.hook_output(work,3) is None
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['pending'] is True and review['reason']=='reserve_reached'

    if other=='time':limits['seconds_remaining']=.1*limits['max_seconds']
    else:shared.update(observed_tokens=900,accounted_tokens=900)
    warning=publish(meter)
    keys=budget_notice.typed_notice_keys(warning,warning['closeout_notices'])
    assert keys[first_exhausted]==first_exhausted+'-shared-exhausted'
    assert keys[other]==other+'-shared-risk'
    expected=(budget_notice.worker_shared_time_near_text(limits['seconds_remaining'], worker_delivery_owner=True) if other=='time'
        else budget_notice.WORKER_SHARED_TOKEN_NEAR_TEXT)
    assert warning['closeout_notices'][other]==dict(cause='shared',text=expected)
    assert len(warning['closeout_notices'][other]['text'].encode('utf-8'))<=budget_notice.MAX_NOTICE_BYTES
    assert budget_notice.hook_output(work,4)['hookSpecificOutput']['additionalContext']==expected
    assert budget_notice.hook_output(work,5) is None
    repeated=publish(meter)
    assert repeated['notice_keys']==warning['notice_keys']
    assert budget_notice.hook_output(work,6) is None

    if other=='time':limits['seconds_remaining']=0.
    else:shared.update(observed_tokens=1000,accounted_tokens=1000)
    both=publish(meter)
    assert both['notice_keys']=='time-shared-exhausted token-shared-exhausted'
    assert both['closeout_notices'][other]['text']!=warning['closeout_notices'][other]['text']
    assert budget_notice.hook_output(work,7)['hookSpecificOutput']['additionalContext']==both['closeout_notices'][other]['text']
    assert budget_notice.hook_output(work,8) is None


@pytest.mark.parametrize('detail_kind',['direction_review','research_investment'])
def test_oversize_optional_details_preserve_receipts_and_later_escalation(advice,monkeypatch,detail_kind):
    root,_,_,_,shared,_,publish=advice(role='W')
    detail=(dict(review_kind='ordinary_reflection',detail='x'*32)
        if detail_kind=='direction_review' else dict(mode='notice',due=True,detail='x'*32))
    original=budget.publish_review
    def with_detail(*args,**kwargs):
        return dict(original(*args,**kwargs),**{detail_kind:detail})
    monkeypatch.setattr(budget,'publish_review',with_detail)
    meter=dict(input_tokens=100,cached_input_tokens=0,output_tokens=0)
    first=publish(meter)
    assert 'token-node' in first['notice_keys'].split()
    work=c.workspace(root,1)
    for _ in first['closeout_notices']:
        assert budget_notice.hook_output(work,0) is not None
    assert budget_notice.hook_output(work,1) is None

    detail['detail']='x'*10_000
    shared.update(observed_tokens=26,accounted_tokens=26)
    trimmed=publish(meter)
    assert trimmed['notice_keys']==first['notice_keys']
    assert 'detail' not in trimmed[detail_kind]
    assert trimmed['shared_observed_tokens_remaining_upper_bound']==974
    assert budget_notice.read_hint(work)==trimmed['closeout_notices']
    assert budget_notice.hook_output(work,2) is None
    reported=feedback.budget_hint(work)
    assert reported['status']=='observed_advice'
    if detail_kind=='research_investment':
        assert reported['soft_target_notice_consumed'] is True

    shared.update(observed_tokens=1000,accounted_tokens=1000)
    exhausted=publish(meter)
    assert 'token-shared-exhausted' in exhausted['notice_keys'].split()
    assert budget_notice.hook_output(work,3)['hookSpecificOutput']['additionalContext']==exhausted['closeout_notices']['token']['text']
    assert budget_notice.hook_output(work,4) is None


@pytest.mark.parametrize('role','HAE')
def test_notices_follow_actual_published_risk_without_treating_unknown_as_exhausted(advice,role):
    _,_,_,_,shared,_,publish=advice(role=role)
    unknown=publish(observed=False)
    within=publish()
    assert unknown['inflight_usage_unknown'] is within['inflight_usage_unknown'] is True
    assert unknown['target_state']==within['target_state']=='within'
    assert 'closeout_notices' not in unknown and 'closeout_notices' not in within
    for tokens,state in ((80,'near'),(100,'reached')):
        hint=publish(dict(input_tokens=tokens,cached_input_tokens=0,output_tokens=0))
        assert hint['target_state']==state and hint['reserve_state']=='within'
        assert hint['closeout_notices']['token']['cause']=='node'
    shared.update(observed_tokens=1000,accounted_tokens=1000,unknown_steps=[1])
    exhausted=publish(observed=False)
    assert exhausted['target_state']=='within' and exhausted['reserve_state']=='reached'
    assert exhausted['inflight_usage_unknown'] is True
    assert exhausted['closeout_notices']['token']['cause']=='shared'


@pytest.mark.parametrize('tokens,state,alert',[(79,'within',False),(80,'near',True),(99,'near',True),(100,'reached',True)])
def test_node_risk_starts_at_eighty_percent_without_changing_soft_targets(advice,tokens,state,alert):
    root,job,intent,limits,_,_,publish=advice(role='E')
    meter=dict(input_tokens=tokens,output_tokens=0,cached_input_tokens=0)
    hint=publish(meter)
    assert hint['target_state']==state and intent['budget_slice']['limits']==dict(max_observed_tokens=100,max_seconds=30)
    assert ('closeout_notices' in hint) is alert
    if alert:
        assert set(hint['closeout_notices'])=={'token'}
        assert hint['closeout_notices']['token']['cause']=='node'
        assert budget_notice.published_notices(hint)==hint['closeout_notices']
    assert budget.stop_node(root,job,intent,limits,meter) is None


@pytest.mark.parametrize('elapsed,alert',[(23.99,False),(24.,True)])
def test_node_time_risk_uses_the_existing_eighty_percent_target(advice,elapsed,alert):
    _,_,intent,limits,_,_,publish=advice(role='E')
    limits['advance_seconds']=intent['budget_slice']['advance_seconds']+elapsed
    hint=publish()
    assert ('closeout_notices' in hint) is alert
    if alert:assert set(hint['closeout_notices'])=={'time'}
    assert intent['budget_slice']['limits']==dict(max_observed_tokens=100,max_seconds=30)


@pytest.mark.parametrize('role,threshold',[('H',340)])
def test_followup_risk_uses_existing_role_suggestions_without_reserving_them(advice,role,threshold):
    targets={key:dict(max_observed_tokens=value,max_seconds=30) for key,value in dict(H=100,W=300,A=200,E=100).items()}
    root,_,_,_,shared,_,publish=advice(role=role,role_targets=targets,thinking_target=40)
    frozen=(root/'settings.json').read_bytes()
    shared.update(observed_tokens=1000-threshold-1,accounted_tokens=1000-threshold-1)
    before=publish()
    assert before['target_state']=='within' and 'closeout_notices' not in before
    shared.update(observed_tokens=1000-threshold,accounted_tokens=1000-threshold)
    hint=publish()
    assert hint['target_state']=='within' and hint['closeout_notices']['token']['cause']=='shared'
    assert set(hint['closeout_notices'])=={'token'}
    assert hint['shared_observed_tokens_remaining_upper_bound']==threshold
    assert hint['current_work_observed_tokens_remaining_upper_bound']==threshold
    assert budget_notice.published_notices(hint)==hint['closeout_notices']
    assert (root/'settings.json').read_bytes()==frozen


@pytest.mark.parametrize('shared_seconds',[100.,11.999])
def test_ordinary_worker_soft_targets_are_visible_without_new_admission_stop(advice,shared_seconds):
    root,job,intent,limits,shared,_,publish=advice(role='W')
    original=json.dumps(intent,sort_keys=True)
    limits['advance_seconds']=intent['budget_slice']['advance_seconds']+3000
    limits['seconds_remaining']=shared_seconds
    shared.update(observed_tokens=885,accounted_tokens=885)
    meter=dict(input_tokens=200,cached_input_tokens=0,output_tokens=1)
    hint=publish(meter)
    assert hint['target_kind']=='soft_target'
    assert hint['current_work_boundary']=='node_slice' and hint['target_state']=='reached'
    assert set(hint['closeout_notices'])=={'token','time'}
    assert all(notice['cause']=='node' for notice in hint['closeout_notices'].values())
    assert hint['current_work_active_seconds_available']==shared_seconds
    assert budget_notice.published_notices(hint)==hint['closeout_notices']
    assert budget.stop_node(root,job,intent,limits,meter) is None
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['pending'] is False and review['reason'] is None
    assert review['targets'] is None
    assert json.dumps(intent,sort_keys=True)==original  # Immutable accounting anchor remains intact.


@pytest.mark.parametrize('charged,alert',[(889,False),(899,False),(900,True),(1000,True)])
def test_ordinary_worker_global_token_reminder_uses_cumulative_configured_total(advice,charged,alert):
    root,_,_,_,shared,_,publish=advice(role='W')
    shared.update(observed_tokens=charged,accounted_tokens=charged)
    hint=publish(dict(input_tokens=20,cached_input_tokens=19,output_tokens=1))
    assert hint['target_kind']=='soft_target' and hint['target_state']=='within'
    assert hint['shared_observed_tokens_remaining_upper_bound']==1000-charged
    assert ('closeout_notices' in hint) is alert
    if alert:
        notice=hint['closeout_notices']['token']
        assert notice['cause']=='shared'
        assert set(hint['closeout_notices'])=={'token'}
        assert budget_notice.published_notices(hint)==hint['closeout_notices']
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['pending'] is (charged==1000)


def test_ordinary_worker_global_token_reminder_keeps_unknown_usage_as_lower_bound(advice):
    _,_,_,_,shared,_,publish=advice(role='W')
    shared.update(observed_tokens=900,accounted_tokens=900,unknown_steps=[1])
    hint=publish(dict(input_tokens=0,cached_input_tokens=0,output_tokens=0),observed=False)
    assert hint['shared_observed_tokens_remaining_upper_bound']==100
    assert hint['inflight_usage_unknown'] is True
    assert hint['closeout_notices']['token']['cause']=='shared'


def test_ordinary_worker_unlimited_global_tokens_have_no_near_total_notice(advice):
    _,_,_,_,shared,_,publish=advice(role='W',max_tokens=None)
    shared.update(observed_tokens=10000,accounted_tokens=10000)
    hint=publish(dict(input_tokens=20,cached_input_tokens=0,output_tokens=1))
    assert hint['shared_observed_tokens_remaining_upper_bound'] is None
    assert 'closeout_notices' not in hint


def test_ordinary_worker_shared_exhaustion_remains_pending(advice):
    root,_,_,_,shared,_,publish=advice(role='W')
    shared.update(observed_tokens=1000,accounted_tokens=1000)
    hint=publish()
    assert hint['closeout_notices']['token']['cause']=='shared'
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['pending'] is True and review['reason']=='reserve_reached'


@pytest.mark.parametrize('started,occupancy,state,reason',[
    (1,25,'within',None),(1,90,'near',None),
    (2,70,'within',None),(2,71,'reached','worker_context_review_due')])
def test_ordinary_worker_hint_uses_context_occupancy_after_legacy_targets(advice,started,occupancy,state,reason):
    root,_,intent,limits,_,_,publish=advice(role='W',fragment_policy=dict(
        context='same_session',max_context_windows=1,context_handoff_version=2))
    original=json.dumps(intent,sort_keys=True)
    limits['advance_seconds']=intent['budget_slice']['advance_seconds']+3000
    observation=dict(context_windows=dict(coverage='live',windows_started=started),
        context=dict(status='last_reported',total_tokens=occupancy,model_context_window=100,
            current_window=True,observed_at=123.))
    hint=publish(dict(input_tokens=200,cached_input_tokens=0,output_tokens=1),
        context_observation=observation)
    assert hint['target_kind']=='soft_target'
    assert hint['target_state']=='reached'  # Soft target advice is independent of context handoff.
    assert set(hint.get('closeout_notices',{}))==({'time','token','progress'} if state!='within' else {'time','token'})
    if state!='within':
        assert hint['closeout_notices']['progress']['text']==(
            budget_notice.WORKER_CONTEXT_90_TEXT if state=='near' else budget_notice.WORKER_CONTEXT_TEXT)
        assert budget_notice.published_notices(hint)==hint['closeout_notices']
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['pending'] is (reason is not None) and review['reason']==reason
    assert review['targets'] is None and json.dumps(intent,sort_keys=True)==original


@pytest.mark.parametrize('seconds,alert',[(12.,False),(11.999,True),(0.,True),(-1.,True)])
def test_shared_time_risk_is_strictly_below_ten_percent(advice,seconds,alert):
    _,_,_,limits,_,_,publish=advice(role='A')
    limits['seconds_remaining']=seconds
    hint=publish()
    assert hint['target_state']=='within' and hint['shared_active_seconds_remaining']==seconds
    assert hint['current_work_active_seconds_available']==max(0.,seconds)
    assert hint['reserve_state']==('reached' if seconds<=0 else 'within')
    assert ('closeout_notices' in hint) is alert
    if alert:
        assert set(hint['closeout_notices'])=={'time'}
        assert hint['closeout_notices']['time']['cause']=='shared'
        assert budget_notice.published_notices(hint)==hint['closeout_notices']


@pytest.mark.parametrize('first_dimension',['token','time','both'])
def test_producer_keeps_token_and_time_risks_independent_through_resume(advice,first_dimension):
    root,_,_,limits,_,_,publish=advice(role='A')
    if first_dimension in {'time','both'}:limits['seconds_remaining']=11.
    meter=dict(input_tokens=80 if first_dimension in {'token','both'} else 25,cached_input_tokens=0,output_tokens=0)
    first=publish(meter)
    expected={'time','token'} if first_dimension=='both' else {first_dimension}
    assert set(first['closeout_notices'])==expected
    selected='time' if first_dimension=='both' else first_dimension
    work=c.workspace(root,1)
    assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==first['closeout_notices'][selected]['text']
    if first_dimension!='both':assert budget_notice.hook_output(work,1) is None
    limits['seconds_remaining']=0.
    both=publish(dict(input_tokens=100,cached_input_tokens=0,output_tokens=0))
    assert set(both['closeout_notices'])=={'time','token'}
    remaining='token' if selected=='time' else 'time'
    output=budget_notice.hook_output(work,2)['hookSpecificOutput']['additionalContext']
    assert output==both['closeout_notices'][remaining]['text']
    for attempt in (0,1,2,999):assert budget_notice.hook_output(work,attempt) is None


@pytest.mark.parametrize('first_dimension',['time','token'])
def test_other_dimension_exhaustion_does_not_retrigger_advice_or_change_its_scope(advice,first_dimension):
    root,_,intent,limits,shared,_,publish=advice(role='A')
    meter=dict(input_tokens=25,cached_input_tokens=0,output_tokens=0)
    if first_dimension=='time':limits['seconds_remaining']=11.
    else:meter['input_tokens']=80
    first=publish(meter)
    assert set(first['closeout_notices'])=={first_dimension}
    work=c.workspace(root,1)
    assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==first['closeout_notices'][first_dimension]['text']

    if first_dimension=='time':limits['seconds_remaining']=0.
    else:shared.update(observed_tokens=1000,accounted_tokens=1000)
    exhausted=publish(meter)
    assert set(exhausted['closeout_notices'])=={first_dimension}
    assert exhausted['closeout_notices'][first_dimension]['cause']=='shared'
    assert budget_notice.hook_output(work,1) is None

    # Exhaustion in one dimension cannot invent a trigger in the other.
    # Its later node risk still returns advice within the same frozen A scope.
    if first_dimension=='time':meter['input_tokens']=80
    else:limits['advance_seconds']=intent['budget_slice']['advance_seconds']+24.
    both=publish(meter)
    remaining='token' if first_dimension=='time' else 'time'
    assert set(both['closeout_notices'])=={'time','token'}
    assert both['closeout_notices'][remaining]['cause']=='node'
    text=budget_notice.hook_output(work,2)['hookSpecificOutput']['additionalContext']
    assert text==both['closeout_notices'][remaining]['text']
    assert budget_notice.hook_output(work,3) is None


def test_republishing_lower_shared_balance_does_not_reset_consumption(advice):
    _,_,_,_,shared,_,publish=advice()
    shared.update(observed_tokens=900,accounted_tokens=900)
    first=publish(dict(input_tokens=80,cached_input_tokens=70,output_tokens=0))
    shared.update(observed_tokens=950,accounted_tokens=950)
    second=publish(dict(input_tokens=5,cached_input_tokens=0,output_tokens=0))
    assert first['shared_observed_tokens_remaining_upper_bound']==100
    assert second['shared_observed_tokens_remaining_upper_bound']==50
    assert second['current_work_observed_tokens_remaining_upper_bound']==50
    assert second['inflight_usage_unknown'] is True  # Local reset is no shared refund.


def test_negative_node_time_is_rejected_without_replacing_the_last_hint(advice):
    root,_,intent,limits,_,_,publish=advice()
    publish()
    path=c.workspace(root,1)/'work/budget-status.json'
    original=path.read_bytes()
    limits['advance_seconds']=intent['budget_slice']['advance_seconds']-1
    with pytest.raises(ValueError,match='Node consumption cannot move backwards'):
        publish()
    assert path.read_bytes()==original


@pytest.mark.parametrize('detail_bytes,trimmed',[(768,False),(10_000,True)])
def test_multi_notice_budget_hint_fits_both_readers(advice,monkeypatch,detail_bytes,trimmed):
    from scidiscovery.research_loop import feedback

    root,_,_,limits,shared,_,publish=advice(role='W',wall=True,fragment_policy=dict(
        context='same_session',max_context_windows=1,context_handoff_version=2))
    previous=publish()
    direction=dict(review_kind='ordinary_reflection',mechanism_ref='mechanism-001',
        reason='independent_reflection',detail='x'*detail_bytes)
    investment=dict(mode='notice',due=True,total_calls=32,consecutive_calls=16,
        mechanism_ref='mechanism-001',coverage='live')
    original=budget.publish_review
    def with_detail(*args,**kwargs):
        return dict(original(*args,**kwargs),direction_review=direction,
            research_investment=investment,investment_notice=True)
    monkeypatch.setattr(budget,'publish_review',with_detail)
    shared.update(observed_tokens=900,accounted_tokens=900)
    limits['seconds_remaining']=1.
    observation=dict(context_windows=dict(coverage='live',windows_started=2),
        context=dict(status='last_reported',total_tokens=71,model_context_window=100,
            current_window=True,observed_at=123.))
    hint=publish(context_observation=observation)
    work=c.workspace(root,1)
    assert set(hint['closeout_notices'])=={'time','token','progress','review','investment'}
    assert budget_notice.read_hint(work)==hint['closeout_notices']
    reported=feedback.budget_hint(work)
    assert reported['status']=='observed_advice'
    for field in ('shared_observed_tokens_remaining_upper_bound','shared_active_seconds_remaining',
            'current_work_observed_tokens_remaining_upper_bound','current_work_active_seconds_available',
            'target_state','reserve_state'):
        assert reported[field]==hint[field]
    assert hint['shared_observed_tokens_remaining_upper_bound']==100
    assert hint['shared_active_seconds_remaining']==1.
    assert hint['shared_observed_tokens_remaining_upper_bound']!=previous['shared_observed_tokens_remaining_upper_bound']
    if trimmed:
        assert hint['direction_review']==dict(review_kind='ordinary_reflection')
        assert hint['research_investment']==dict(mode='notice',due=True)
    else:
        assert hint['direction_review']==direction
        assert hint['research_investment']==investment
        assert (work/'work/budget-status.json').stat().st_size<=4096


@pytest.mark.process_e2e
@pytest.mark.parametrize('role','HWAE')
def test_soft_native_stdin_has_budget_advice_and_prelaunch_hint(tmp_path,role):
    root=instance(tmp_path,limits=policy())
    launcher=tmp_path/'native.py'
    code=launcher.read_text().replace('args=sys.argv[1:];sys.stdin.read()',
        'args=sys.argv[1:];prompt=sys.stdin.read()')
    code=code.replace("task=json.loads((work/'science-task.json').read_text())",
        "(work/'work/prompt.txt').write_text(prompt)\n"
        "hint=json.loads((work/'work/budget-status.json').read_text())\n"
        "(work/'work/prelaunch-budget-hint.json').write_text(json.dumps(hint))\n"
        "assert hint['inflight_usage_unknown'] is True and 'instruction' not in hint\n"
        "task=json.loads((work/'science-task.json').read_text())")
    # This transport fixture needs a complete W finding and ordinary A advice.
    code=code.replace("stage_intent='review'", "stage_intent='decision'")
    code=code.replace("next_action='finish'", "next_action='continue_w'")
    launcher.write_text(code)
    step=target(root,role);c.build_job(root,step,role,[1] if step==2 else [])
    previous=native.usage(root)
    reserve=budget.delivery_reserve(c.settings(root))
    start_clock(root,'soft native stdin fixture');native.execute_native(root,step)
    prompt=(c.workspace(root,step)/'work/prompt.txt').read_text()
    budgets=[json.JSONDecoder().raw_decode(line)[0] for line in prompt.splitlines() if line.startswith('{')]
    shared=next(value for value in budgets if 'shared_observed_tokens_remaining' in value)
    ordinary=shared['exploration']
    local=c.read(c.workspace(root,step)/'work/prelaunch-budget-hint.json')
    assert ordinary['observed_tokens_remaining_upper_bound']==100_000-previous['accounted_tokens']-reserve['tokens']
    assert 0<ordinary['active_seconds_available']<=120-reserve['seconds']
    assert shared['shared_observed_tokens_remaining']==ordinary['observed_tokens_remaining_upper_bound']
    assert shared['node_budget']==c.read(execution.origin(root,step)/'native-intent.json')['budget_slice']['limits']
    if role=='W':
        assert local['target_kind']=='soft_target'
    assert local['shared_observed_tokens_remaining_upper_bound']==ordinary['observed_tokens_remaining_upper_bound']
    assert 'final_response_allowance' not in local
    assert local['inflight_usage_unknown'] is True
    assert ordinary['token_usage_unknown']  # This current native task has no outcome or usage before submission.
    assert 'unknown_usage' not in ordinary
    assert 'work/budget-status.json' not in prompt
    assert c.read(execution.record(root,step)/'native-outcome.json')['stop_reason'] is None


@pytest.mark.parametrize('wall,role,remaining,repair,expected',[
    (True,'W',12.,False,True), (True,'W',12.01,False,True),
    (True,'W',11.99,False,True), (False,'W',12.,False,False),
    (False,'W',11.99,False,False), (True,'A',12.,False,False),
    (False,'A',12.,False,False), (True,'A',11.99,False,True),
    (True,'W',12.,True,False),
])
def test_inclusive_ten_percent_time_advice_is_only_for_wall_ordinary_w(
        advice,wall,role,remaining,repair,expected):
    _,_,intent,limits,_,_,publish=advice(role=role,wall=wall)
    limits['seconds_remaining']=remaining
    if repair:intent['output_repair']=True
    hint=publish()
    alert=hint.get('closeout_notices',{}).get('time')
    assert (alert is not None) is expected
    if alert and role=='W':
        text=(budget_notice.worker_shared_time_near_text(remaining, worker_delivery_owner=True) if remaining<=12.
            else budget_notice.worker_shared_time_early_text(remaining))
        assert alert==dict(cause='shared',text=text)
        assert f'~{int(remaining)}s left' in alert['text']
        assert len(alert['text'].encode('utf-8'))<=budget_notice.MAX_NOTICE_BYTES
        assert budget_notice.published_notices(hint)['time']==alert


def test_review_projects_exact_research_cutoff_separately_from_balance_advice(advice):
    root,_,_,limits,_,_,publish=advice(role='W',wall=True)
    frozen=c.settings(root)['wall_deadline']
    limits['seconds_remaining']=1.
    publish()
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['research_wall_deadline']==frozen
    assert review['deadline_boottime']<frozen['at_boottime']
    config=dict(scope=review['scope'],native_attempt=review['native_attempt'],
        admission=dict(version=experiments.ADMISSION_VERSION,mode='soft',
            directory=str(root/'host-runtime/experiment-control/001'),stage_anchor=review['stage_anchor']))
    assert experiments.review_feedback(config)['research_wall_deadline']==frozen
    limits['seconds_remaining']=0.
    publish()
    assert c.read(root/'host-runtime/experiment-control/001/review.json')['research_wall_deadline']==frozen


def test_execution_balance_uses_original_shared_grant_before_delivery_reserve(advice,monkeypatch):
    root,_,intent,limits,_,_,publish=advice(role='W')
    intent['budget_slice']['shared_limits']['max_seconds']=70.
    limits.update(consumed_seconds=50.,seconds_remaining=50.)
    monkeypatch.setattr(budget,'delivery_reserve',lambda settings:dict(tokens=0,seconds=7.,steps=0))
    hint=publish()
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    observation=review['research_budget_observation']
    assert observation['eligible'] is True
    assert observation['deadline']['boot_id']==review['boot_id']
    assert observation['deadline']['at_boottime']-review['deadline_boottime']==pytest.approx(7.)
    assert review['valid_until_boottime']-10.+20.==pytest.approx(observation['deadline']['at_boottime'])
    # Existing advice projects the observed shared balance minus reserve;
    # execution separately retains the smaller original grant ceiling.
    assert hint['current_work_active_seconds_available']==43.
    assert 'research_budget_observation' not in hint
    config=dict(default_timeout_seconds=9,scope=review['scope'],native_attempt=review['native_attempt'],
        admission=dict(version=experiments.ADMISSION_VERSION,mode='soft',
            directory=str(root/'host-runtime/experiment-control/001'),stage_anchor=review['stage_anchor']))
    facts=experiments.review_status(config)
    assert experiments._execution_budget_deadline(config,facts)==observation['deadline']
    assert '_research_budget_observation' not in experiments.review_feedback(config)
    legacy={key:value for key,value in config.items() if key!='default_timeout_seconds'}
    assert '_research_budget_observation' not in experiments.review_status(legacy)
    assert 'research_wall_deadline' not in review


@pytest.mark.parametrize('scope',['ordinary','other_role','author','closeout','final_only','final_report'])
def test_private_execution_budget_observation_keeps_nonresearch_permissions(advice,scope):
    root,job,intent,_,_,_,publish=advice(role='W')
    if scope=='other_role':job['role']='A'
    elif scope=='author':intent['continuation_kind']='author_closeout'
    elif scope=='closeout':job['purpose']='closeout'
    elif scope in {'final_only','final_report'}:job[scope]=True
    publish()
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    observation=review['research_budget_observation']
    assert observation['eligible'] is (scope=='ordinary')
    assert (observation['deadline'] is not None) is (scope=='ordinary')


def test_verified_unlimited_execution_budget_does_not_invent_a_research_cutoff(advice):
    root,_,_,limits,_,_,publish=advice(role='W',max_seconds=None)
    limits['seconds_remaining']=None
    publish()
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert review['research_budget_observation']==dict(eligible=True,deadline=None)
    assert review['deadline_boottime'] is None


@pytest.mark.parametrize('scope',['absent','other_role','author','final_return','closeout','final_only','final_report','other_boot'])
def test_review_does_not_project_a_research_cutoff_outside_its_scope(advice,monkeypatch,scope):
    root,job,intent,_,_,_,publish=advice(role='W',wall=scope!='absent')
    if scope=='other_role':job['role']='A'
    elif scope=='author':intent['continuation_kind']='author_closeout'
    elif scope=='closeout':job['purpose']='closeout'
    elif scope in {'final_only','final_report'}:job[scope]=True
    if scope in {'other_boot','final_return'}:
        original=budget.publish_review
        def scoped(*args,**kwargs):
            facts=dict(kwargs['facts'])
            if scope=='other_boot':facts['stamp']=dict(facts['stamp'],boot_id='other-boot')
            else:facts['final_return']={}
            return original(*args,**dict(kwargs,facts=facts))
        monkeypatch.setattr(budget,'publish_review',scoped)
    publish()
    review=c.read(root/'host-runtime/experiment-control/001/review.json')
    assert 'research_wall_deadline' not in review


def test_reached_reserve_adds_advice_without_ending_accepted_work(advice,monkeypatch):
    root,job,intent,limits,shared,_,publish=advice()
    monkeypatch.setattr(budget,'delivery_reserve',lambda settings:dict(tokens=100,seconds=0.,steps=0))
    shared.update(observed_tokens=899,accounted_tokens=899)
    before=publish()
    shared.update(observed_tokens=900,accounted_tokens=900)
    reached=publish()
    assert before['reserve_state']=='within' and reached['reserve_state']=='reached'
    assert 'instruction' not in reached and 'instruction' not in before
    assert reached['shared_observed_tokens_remaining_upper_bound']==100
    assert reached['target_state']=='within'
    assert reached['closeout_notices']==before['closeout_notices']
    assert budget.stop_node(root,job,intent,limits,dict(input_tokens=20,cached_input_tokens=19,output_tokens=5)) is None


@pytest.mark.parametrize('seconds,expected',[(30.01,None),(30.,'time-shared-early'),
    (29.99,'time-shared-early'),(12.01,'time-shared-early'),(12.,'time-shared-risk')])
def test_wall_worker_shared_time_early_boundary(advice,seconds,expected):
    _,_,_,limits,_,_,publish=advice(role='W',wall=True)
    limits['seconds_remaining']=seconds
    hint=publish()
    assert hint.get('notice_keys')==expected
    if expected=='time-shared-early':
        text=hint['closeout_notices']['time']['text']
        assert text==budget_notice.worker_shared_time_early_text(seconds)
        assert f'~{int(seconds)}s left' in text
        assert 'A' not in text and 'handoff' not in text and 'reviewer' not in text
        assert len(text.encode())<=budget_notice.MAX_NOTICE_BYTES


@pytest.mark.parametrize('resume_used',[None,0],ids=['unfrozen','initial'])
def test_wall_worker_delivery_owner_initial_rework_uses_two_stage_time_warnings(advice,resume_used):
    root,job,_,limits,_,_,publish=advice(role='W',wall=True,
        rework_policy=dict(rework_enabled=True,max_resume_research=2))
    job['worker_delivery_owner']=True
    if resume_used is None:
        job.pop('delivery_review_state',None)
    else:
        job['delivery_review_state']=dict(version=1,lineage_known=True,
            resume_research_used=resume_used,max_resume_research=2)
        assert delivery_review.validate_state(job) is not None
    seen_keys=set()
    for seconds,key in ((42.01,None),(42.,'time-shared-early'),(41.99,'time-shared-early'),
            (30.01,'time-shared-early'),(30.,'time-shared-risk'),(29.99,'time-shared-risk'),
            (18.,'time-shared-risk'),(12.,'time-shared-risk'),(0.,'time-shared-exhausted')):
        limits['seconds_remaining']=seconds
        hint=publish()
        assert hint.get('notice_keys')==key
        if key is None:
            assert budget_notice.hook_output(c.workspace(root,1),0) is None
            continue
        alert=hint['closeout_notices']['time']
        text=alert['text']
        assert alert['cause']=='shared'
        assert 'A' not in text and all(word not in text.lower() for word in ('handoff','reviewer','rework'))
        assert len(text.encode('utf-8'))<=budget_notice.MAX_NOTICE_BYTES
        assert budget_notice.published_notices(hint)==hint['closeout_notices']
        if key=='time-shared-early':
            assert text.startswith('Shared time <=35%')
            assert text==budget_notice.worker_shared_time_early_text(seconds,percent=35)
        elif key=='time-shared-risk':
            assert text.startswith('Shared time <=25%')
            assert text==budget_notice.worker_shared_time_near_text(seconds,worker_delivery_owner=True,percent=25)
        if key not in seen_keys:
            seen_keys.add(key)
            assert budget_notice.hook_output(c.workspace(root,1),0)['hookSpecificOutput']['additionalContext']==text
            assert budget_notice.hook_output(c.workspace(root,1),1) is None
        else:
            assert budget_notice.hook_output(c.workspace(root,1),0) is None
    assert seen_keys=={'time-shared-early','time-shared-risk','time-shared-exhausted'}


@pytest.mark.parametrize('enabled,maximum,resume_used,owner',[
    (False,2,None,True),(False,2,0,True),
    (True,2,1,True),(True,2,2,True),(True,1,1,True),
    (True,0,None,True),(True,0,0,True),
    (True,2,0,False),
],ids=['disabled-unfrozen','disabled-frozen','resumed-rework','slots-used','single-slot-used',
    'zero-unfrozen','zero-frozen','non-owner'])
def test_wall_worker_without_initial_owner_rework_keeps_ten_percent_risk(
        advice,enabled,maximum,resume_used,owner):
    _,job,_,limits,_,_,publish=advice(role='W',wall=True,
        rework_policy=dict(rework_enabled=enabled,max_resume_research=maximum))
    job['worker_delivery_owner']=owner
    if resume_used is None:
        job.pop('delivery_review_state',None)
    else:
        job['delivery_review_state']=dict(version=1,lineage_known=True,
            resume_research_used=resume_used,max_resume_research=maximum)
        assert delivery_review.validate_state(job) is not None
    for seconds,key in ((42.,None),(36.,None),(30.01,None),(30.,'time-shared-early'),(18.,'time-shared-early'),
            (12.01,'time-shared-early'),(12.,'time-shared-risk'),(11.99,'time-shared-risk'),
            (0.,'time-shared-exhausted')):
        limits['seconds_remaining']=seconds
        hint=publish()
        assert hint.get('notice_keys')==key
        if key is None:
            continue
        text=hint['closeout_notices']['time']['text']
        assert len(text.encode('utf-8'))<=budget_notice.MAX_NOTICE_BYTES
        if key=='time-shared-early':
            assert text.startswith('Shared time <=25%')
            assert text==budget_notice.worker_shared_time_early_text(seconds,percent=25)
        elif key=='time-shared-risk':
            assert text.startswith('Shared time <=10%')
            assert text==budget_notice.worker_shared_time_near_text(seconds,worker_delivery_owner=owner)


def test_wall_worker_early_notice_does_not_consume_later_shared_warnings(advice):
    root,_,_,limits,_,_,publish=advice(role='W',wall=True)
    for seconds,key in ((29.99,'time-shared-early'),(12.,'time-shared-risk'),
            (0.,'time-shared-exhausted')):
        limits['seconds_remaining']=seconds
        hint=publish()
        assert hint['notice_keys']==key
        text=hint['closeout_notices']['time']['text']
        assert budget_notice.hook_output(c.workspace(root,1),0)['hookSpecificOutput']['additionalContext']==text
        assert budget_notice.hook_output(c.workspace(root,1),1) is None


@pytest.mark.parametrize('role,purpose,total,target,expected',[
    ('H','worker_consultation',3600.,900.,216.),
    ('A','worker_consultation',3600.,900.,216.),
    ('A','worker_consultation',3600.,120.,120.),
    ('H','worker_consultation',3600.,1200.,216.),
    ('A','worker_consultation',10800.,1200.,300.),
    ('H','worker_consultation',120.,100.,60.),
    ('A','worker_consultation',120.,30.,30.),
    ('A','worker_consultation',None,1200.,300.),
    ('E','worker_consultation',3600.,1200.,1200.),
    ('W',None,3600.,1200.,1200.),
    ('H',None,3600.,1200.,1200.),
    ('A',None,3600.,1200.,1200.)])
def test_consultation_soft_time_target_is_independent_of_frozen_slice(
        advice,role,purpose,total,target,expected):
    targets={r:dict(max_seconds=target,max_observed_tokens=100) for r in 'HWAE'}
    root,job,intent,limits,_,_,publish=advice(role=role,role_targets=targets,max_seconds=total)
    if purpose:job['purpose']=purpose
    before=json.dumps(intent,sort_keys=True)
    hint=publish()
    assert hint['node_soft_target']['target_seconds']==expected
    assert hint['node_soft_target']['target_tokens']==100
    assert json.dumps(intent,sort_keys=True)==before
    assert intent['budget_slice']['limits']['max_seconds']==target
    if expected<target:
        limits['advance_seconds']=intent['budget_slice']['advance_seconds']+expected
        reached=publish()
        assert reached['target_state']=='reached'
        assert 'Return bounded advice' in reached['closeout_notices']['time']['text']
        review=c.read(root/'host-runtime/experiment-control/001/review.json')
        assert review['targets']['max_seconds']==expected
        assert json.dumps(intent,sort_keys=True)==before


@pytest.mark.parametrize('role,purpose,target,expected', [
    ('H','worker_consultation',900.,216.),
    ('A','worker_consultation',900.,216.),
    ('H','worker_consultation',120.,120.),
    ('A','worker_consultation',120.,120.),
    ('W','worker_consultation',900.,900.),
    ('A',None,900.,900.),
    ('A','delivery_review',900.,900.),
    ('H',None,900.,900.),
])
def test_consultation_soft_limits_is_a_pure_advisory_projection(role,purpose,target,expected):
    job = dict(role=role, purpose=purpose)
    targets = dict(max_seconds=target, max_observed_tokens=1000)
    projected = budget.consultation_soft_limits(job, targets, max_seconds=3600.)
    assert projected == dict(max_seconds=expected, max_observed_tokens=1000)
    assert targets == dict(max_seconds=target, max_observed_tokens=1000)
    assert (projected is targets) == (target == expected)
    assert budget.consultation_soft_limits(job, None, max_seconds=3600.) is None
    assert budget.consultation_soft_limits(job, dict(max_seconds=None), max_seconds=3600.) == dict(max_seconds=None)


@pytest.mark.parametrize('total,target,expected', [
    (120.,1200.,120.),
    (3600.,1200.,540.),
    (10800.,2400.,1620.),
    (14400.,2400.,1800.),
    (None,2400.,1800.),
    (3600.,120.,120.),
    (3600.,540.,540.),
])
def test_delivery_review_soft_limits_preserve_original_targets_and_job(total,target,expected):
    job = dict(role='A', step=2, evidence_return=delivery_review.make('delivery_review',1,0))
    targets = dict(max_seconds=target, max_observed_tokens=1000)
    original_job = json.dumps(job,sort_keys=True)
    projected = budget.delivery_review_soft_limits(job,targets,max_seconds=total)
    assert projected == dict(max_seconds=expected,max_observed_tokens=1000)
    assert targets == dict(max_seconds=target,max_observed_tokens=1000)
    assert (projected is targets) == (target == expected)
    assert json.dumps(job,sort_keys=True) == original_job


@pytest.mark.parametrize('total,target,start_remaining,rework_seconds,corrections_used,resume_used,max_resume,expected', [
    (3600.,1200.,1080.,600.,0,0,2,420.),
    (6300.,2400.,1575.,630.,0,0,2,885.),
    (10800.,2400.,1000.,1080.,0,0,2,400.),
    (10800.,2400.,900.,1080.,0,0,2,300.),
    (10800.,2400.,900.,1080.,1,0,2,840.),
    (10800.,2400.,900.,600.,0,2,2,840.),
    (3600.,1200.,700.,600.,0,0,2,60.),
    (3600.,1200.,300.,600.,0,0,2,60.),
    (3600.,1200.,300.,600.,1,0,2,240.),
    (3600.,1200.,100.,600.,0,0,2,40.),
    (3600.,1200.,30.,600.,0,0,2,0.),
    (3600.,1200.,3000.,600.,0,0,2,540.),
],ids=['3600-open-headroom','6300-open-headroom','10800-correction-only-1000',
    '10800-correction-only-900','10800-late-window-all-closed',
    '10800-late-slots-closed','3600-tight-rework-60-floor','3600-tight-correction-60-floor',
    '3600-correction-used-margin','3600-all-closed-margin','3600-below-margin','3600-abundant-headroom'])
def test_delivery_review_soft_limits_clamp_to_frozen_window_and_rework_headroom(
        total,target,start_remaining,rework_seconds,corrections_used,resume_used,max_resume,expected):
    job = dict(role='A',step=2,evidence_return=delivery_review.make('delivery_review',1,corrections_used),
        delivery_review_state=dict(version=1,lineage_known=True,
            resume_research_used=resume_used,max_resume_research=max_resume,
            window=dict(seconds_remaining=start_remaining,total_seconds=total,
                rework_seconds=rework_seconds)))
    targets = dict(max_seconds=target,max_observed_tokens=1000)
    original_job = json.dumps(job,sort_keys=True)
    projected = budget.delivery_review_soft_limits(job,targets,max_seconds=total)
    assert projected == dict(max_seconds=expected,max_observed_tokens=1000)
    assert targets == dict(max_seconds=target,max_observed_tokens=1000)
    assert json.dumps(job,sort_keys=True) == original_job


@pytest.mark.parametrize('job', [
    dict(role='H'),
    dict(role='W'),
    dict(role='A'),
    dict(role='E'),
    dict(role='A',purpose='delivery_review'),
    dict(role='A',purpose='worker_consultation'),
    dict(role='A',formal_review=True),
    dict(role='A',final_only=True),
    dict(role='W',step=2,evidence_return=delivery_review.make('delivery_correction',1,1)),
])
def test_delivery_review_soft_limits_require_the_exact_delivery_review_scope(job):
    targets = dict(max_seconds=1200.,max_observed_tokens=1000)
    assert budget.delivery_review_soft_limits(job,targets,max_seconds=3600.) is targets


@pytest.mark.parametrize('targets', [None, {}, dict(max_seconds=None)])
def test_delivery_review_soft_limits_do_not_invent_a_finite_target(targets):
    job = dict(role='A',step=2,evidence_return=delivery_review.make('delivery_review',1,0))
    assert budget.delivery_review_soft_limits(job,targets,max_seconds=3600.) is targets


@pytest.mark.parametrize('role,total,target,expected', [
    ('H',120.,1200.,60.),
    ('A',3600.,1200.,216.),
    ('H',10800.,1200.,300.),
    ('A',None,1200.,300.),
    ('A',3600.,120.,120.),
])
def test_advisory_soft_limits_preserve_consultation_targets(role,total,target,expected):
    job = dict(role=role,purpose='worker_consultation')
    targets = dict(max_seconds=target,max_observed_tokens=1000)
    assert budget.advisory_soft_limits(job,targets,max_seconds=total) == dict(
        max_seconds=expected,max_observed_tokens=1000)
    assert targets == dict(max_seconds=target,max_observed_tokens=1000)


def test_advisory_soft_limits_apply_delivery_review_without_changing_consultation_helper():
    job = dict(role='A',step=2,evidence_return=delivery_review.make('delivery_review',1,0))
    targets = dict(max_seconds=1200.,max_observed_tokens=1000)
    assert budget.consultation_soft_limits(job,targets,max_seconds=3600.) is targets
    assert budget.advisory_soft_limits(job,targets,max_seconds=3600.) == dict(
        max_seconds=540.,max_observed_tokens=1000)
    assert targets == dict(max_seconds=1200.,max_observed_tokens=1000)
    assert budget.advisory_soft_limits(job,None,max_seconds=3600.) is None
    unlimited = dict(max_seconds=None,max_observed_tokens=1000)
    assert budget.advisory_soft_limits(job,unlimited,max_seconds=3600.) is unlimited


@pytest.mark.process_e2e
@pytest.mark.parametrize('role', ['H', 'A'])
def test_consultation_native_startup_matches_runtime_soft_target_without_changing_anchor(tmp_path,role):
    root = instance(tmp_path, limits=policy(seconds=900), max_seconds=3600)
    launcher = tmp_path/'native.py'
    code = launcher.read_text().replace('args=sys.argv[1:];sys.stdin.read()',
        'args=sys.argv[1:];prompt=sys.stdin.read()')
    code = code.replace("task=json.loads((work/'science-task.json').read_text())",
        "(work/'work/prompt.txt').write_text(prompt)\n"
        "hint=json.loads((work/'work/budget-status.json').read_text())\n"
        "(work/'work/prelaunch-budget-hint.json').write_text(json.dumps(hint))\n"
        "task=json.loads((work/'science-task.json').read_text())")
    code = code.replace("stage_intent='decision',consultation_question=None",
        f"stage_intent={'revise_h' if role == 'H' else 'review'!r},consultation_question='Provide bounded advice.'")
    code = code.replace("next_action='finish'", f"next_action={'wait' if role == 'H' else 'continue_w'!r}")
    launcher.write_text(code)
    c.build_job(root,1,'W',[])
    start_clock(root,'consultation startup fixture')
    native.execute_native(root,1)
    job = c.build_job(root,2,role,[1],purpose='worker_consultation',evidence_return=dict(role='W',step=1))
    native.execute_native(root,2)
    assert job['purpose'] == 'worker_consultation'
    work = c.workspace(root,2)
    prompt = (work/'work/prompt.txt').read_text()
    payloads = [json.JSONDecoder().raw_decode(line)[0] for line in prompt.splitlines() if line.startswith('{')]
    status = next(value for value in payloads if 'shared_observed_tokens_remaining' in value)
    hint = c.read(work/'work/prelaunch-budget-hint.json')
    intent = c.read(execution.origin(root,2)/'native-intent.json')
    assert status['node_budget']['max_seconds'] == 216.0
    assert hint['node_soft_target']['target_seconds'] == status['node_budget']['max_seconds']
    assert intent['budget_slice']['limits']['max_seconds'] == 900
    assert budget.node_limits(root,job)['max_seconds'] == 900


@pytest.mark.process_e2e
def test_delivery_review_native_startup_matches_runtime_soft_target_without_changing_anchor(tmp_path):
    root = instance(tmp_path, limits=policy(seconds=900), max_seconds=3600)
    launcher = tmp_path/'native.py'
    code = launcher.read_text().replace('args=sys.argv[1:];sys.stdin.read()',
        'args=sys.argv[1:];prompt=sys.stdin.read()')
    code = code.replace("task=json.loads((work/'science-task.json').read_text())",
        "(work/'work/prompt.txt').write_text(prompt)\n"
        "hint=json.loads((work/'work/budget-status.json').read_text())\n"
        "(work/'work/prelaunch-budget-hint.json').write_text(json.dumps(hint))\n"
        "task=json.loads((work/'science-task.json').read_text())")
    launcher.write_text(code)
    c.build_job(root,1,'W',[])
    start_clock(root,'delivery review startup fixture')
    native.execute_native(root,1)
    job = c.build_job(root,2,'A',[1],evidence_return=delivery_review.make('delivery_review',1,0))
    native.execute_native(root,2)
    assert delivery_review.scope(job) == 'delivery_review'
    work = c.workspace(root,2)
    prompt = (work/'work/prompt.txt').read_text()
    payloads = [json.JSONDecoder().raw_decode(line)[0] for line in prompt.splitlines() if line.startswith('{')]
    status = next(value for value in payloads if 'shared_observed_tokens_remaining' in value)
    hint = c.read(work/'work/prelaunch-budget-hint.json')
    intent = c.read(execution.origin(root,2)/'native-intent.json')
    assert status['node_budget']['max_seconds'] == 540.0
    assert hint['node_soft_target']['target_seconds'] == status['node_budget']['max_seconds']
    assert intent['budget_slice']['limits']['max_seconds'] == 900
    assert budget.node_limits(root,job)['max_seconds'] == 900


@pytest.mark.parametrize('total,stages',[
    (4800.,[(899.,'time-shared-early'),(339.,'time-shared-early'),
        (239.,'time-rework-closed'),(120.01,'time-rework-closed'),
        (120.,'time-shared-risk-closed')]),
    (1200.,[(899.,'time-shared-early'),(239.,'time-rework-closed'),
        (120.,'time-shared-risk-closed')]),
    (600.,[(120.,'time-rework-closed'),(60.,'time-shared-risk-closed')]),
    (None,[(899.,'time-shared-early'),(239.,'time-rework-closed'),
        (120.,'time-shared-risk-closed')])])
def test_delivery_review_time_warning_escalates_to_stop_probe_countdown(advice,total,stages):
    root,job,_,limits,_,_,publish=advice(role='A',max_seconds=total)
    # Preserve this fixture's accepted task anchor; only its loaded advice scope changes.
    job['step']=2
    (c.workspace(root,2)/'work').mkdir(parents=True)
    job['evidence_return']=delivery_review.make('delivery_review',1,0)
    job['delivery_review_state']=dict(version=1,lineage_known=True,resume_research_used=0,
        max_resume_research=2,window=dict(seconds_remaining=1000.,total_seconds=total,rework_seconds=900.))
    delivered = set()
    for seconds,key in [*stages,(0.,'time-shared-exhausted')]:
        limits['seconds_remaining']=seconds
        hint=publish()
        assert hint['notice_keys']==key
        text=hint['closeout_notices']['time']['text']
        assert len(text.encode())<=budget_notice.MAX_NOTICE_BYTES
        if key=='time-shared-risk-closed':
            assert f'Time budget risk (~{int(seconds)}s left).' in text
            assert 'Stop new probes' in text
            assert 'deliver or finish JSON now' in text
        elif key=='time-rework-closed':
            assert text.startswith('Rework window closed. A: finish independent probes')
            assert 'Time budget risk' not in text and 'Stop new probes' not in text
            assert 'compare eligible candidates from originals' in text
        elif key=='time-shared-exhausted':
            assert text.startswith('Time budget risk. A: conclude from originals; '
                'exact deliver or reject all with finish.')
            assert 'Stop new probes' not in text
        else:
            assert 'Stop new probes' not in text
        if key in {'time-rework-closed','time-shared-risk-closed','time-shared-exhausted'}:
            assert 'continue_w' not in text and 'resume_research' not in text
        assert budget_notice.published_notices(hint)==hint['closeout_notices']
        output=budget_notice.hook_output(c.workspace(root,2),0)
        if key in delivered:
            assert output is None
        else:
            assert output['hookSpecificOutput']['additionalContext']==text
            delivered.add(key)
            assert (c.workspace(root,2)/'work'/('.budget-notice-'+key)).is_file()
        assert budget_notice.hook_output(c.workspace(root,2),1) is None
    assert delivered=={key for _,key in [*stages,(0.,'time-shared-exhausted')]}


@pytest.mark.parametrize('review_limit,remaining,early_key,action',[
    (2,9000.,None,'Return via resume_research/continue_w'),
    (2,750.,'time-shared-early','Return via continue_w'),
    (0,9000.,None,'from originals via deliver or finish'),
],ids=['open','resume-closed','limit-closed'])
def test_delivery_review_projected_node_target_fires_after_shared_window_advice(
        advice,review_limit,remaining,early_key,action):
    targets={role:dict(max_seconds=2400.,max_observed_tokens=100) for role in 'HWAE'}
    root,job,intent,limits,_,_,publish=advice(role='A',role_targets=targets,
        max_seconds=10800.,review_limit=review_limit)
    limits['seconds_remaining']=remaining
    work=c.workspace(root,2)
    frozen_files={path:path.read_bytes() for path in (root/'jobs/002.json',work/'science-task.json')}
    frozen_intent=json.dumps(intent,sort_keys=True)
    anchor=intent['budget_slice']
    assert budget.node_limits(root,job)==anchor['limits']==targets['A']

    early=publish()
    assert early.get('notice_keys')==early_key
    if early_key:
        assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==early['closeout_notices']['time']['text']

    for duration,state in ((1296.,'near'),(1620.,'reached')):
        # Round the sum up by one float step so cancellation preserves the threshold.
        limits['advance_seconds']=math.nextafter(anchor['advance_seconds']+duration,math.inf)
        hint=publish()
        assert hint['target_state']==state
        assert hint['node_soft_target']['target_seconds']==1620.
        assert hint['node_soft_target']['active_seconds']==pytest.approx(duration)
        if state=='near':
            assert hint.get('notice_keys')==early_key
            assert budget_notice.hook_output(work,0) is None
            assert not (work/'work/.budget-notice-time-node').exists()
        else:
            assert hint['notice_keys']=='time-node'
            alert=hint['closeout_notices']['time']
            assert alert['cause']=='node'
            assert alert['text'].startswith('Time soft target (1620s/1620s). A: stop routine probes; decide now')
            assert action in alert['text']
            assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==alert['text']
            assert budget_notice.hook_output(work,1) is None

    assert all(path.read_bytes()==original for path,original in frozen_files.items())
    assert json.dumps(intent,sort_keys=True)==frozen_intent
    assert budget.node_limits(root,job)==anchor['limits']==targets['A']


def test_delivery_review_node_notice_respects_frozen_window_after_live_budget_extension(advice):
    targets={role:dict(max_seconds=1200.,max_observed_tokens=100) for role in 'HWAE'}
    root,job,intent,limits,_,_,publish=advice(role='A',role_targets=targets,max_seconds=3600.,review_limit=2)
    # Freeze the review with 300s remaining (continue_w open, resume_research closed),
    # then simulate a live budget extension to 900s during the attempt.
    job['delivery_review_state']['window']['seconds_remaining']=300.
    assert delivery_review.rework_reason(job) is None
    assert delivery_review.rework_reason(job,action='resume_research')=='delivery_review_rework_window'
    limits['seconds_remaining']=900.
    limits['advance_seconds']=math.nextafter(intent['budget_slice']['advance_seconds']+540.,math.inf)
    hint=publish()
    assert hint['notice_keys']=='time-node'
    assert hint['node_soft_target']['target_seconds']==60.
    text=hint['closeout_notices']['time']['text']
    assert 'Return via continue_w' in text and 'No resume_research.' in text
    assert 'resume_research/' not in text
    # Also verify a fully closed frozen window stays closed after a live budget extension.
    job['delivery_review_state']['window']['seconds_remaining']=100.
    assert delivery_review.rework_reason(job)=='delivery_review_rework_window'
    hint_closed=publish()
    assert hint_closed['notice_keys']=='time-node'
    assert hint_closed['node_soft_target']['target_seconds']==40.
    closed_text=hint_closed['closeout_notices']['time']['text']
    assert 'from originals via deliver or finish. No rework; permissions hold.' in closed_text
    assert 'continue_w' not in closed_text and 'resume_research' not in closed_text


def test_delivery_review_shared_risk_receipts_preserve_each_rework_transition(tmp_path):
    job=dict(role='A',step=2)
    work=tmp_path/'workspace'
    (work/'work').mkdir(parents=True)
    job['evidence_return']=delivery_review.make('delivery_review',1,0)
    job['delivery_review_state']=delivery_review.freeze_state(job,sources={},
        selected=dict(rework_enabled=True,min_rework_seconds=0,rework_fraction=.07),
        limits=dict(max_seconds=10000,seconds_remaining=10000.))
    assert job['delivery_review_state']['window']['rework_seconds']==pytest.approx(700.)
    delivered=[]
    for seconds,key in ((999.,'time-shared-risk'),
            (699.,'time-shared-risk-resume-closed'),
            (499.,'time-shared-risk-closed'),(0.,'time-shared-exhausted')):
        rework_refusal=delivery_review.rework_reason(job,seconds_remaining=seconds)
        resume_refusal=delivery_review.rework_reason(job,seconds_remaining=seconds,action='resume_research')
        notice=budget_notice.closeout_notice(job,{},dimension='time',target_reached=False,
            shared_reached=seconds<=0,shared_risk=seconds>0,shared_remaining=seconds,
            shared_expired=seconds<=0,shared_exhausted=seconds<=0,
            delivery_rework_closed=rework_refusal is not None,
            delivery_resume_closed=resume_refusal is not None,
            delivery_rework_time_closed=rework_refusal=='delivery_review_rework_window')
        hint=dict(scope=budget_notice.SCOPE,updated_at_unix=1.,inflight_usage_unknown=True,
            closeout_notices=dict(time=notice),
            notice_keys=budget_notice.notice_key('time',notice,shared_exhausted=seconds<=0))
        c.write(work/'work/budget-status.json',hint)
        assert hint['notice_keys']==key
        text=hint['closeout_notices']['time']['text']
        assert budget_notice.published_notices(hint)==hint['closeout_notices']
        assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==text
        assert budget_notice.hook_output(work,1) is None
        assert (work/'work'/('.budget-notice-'+key)).is_file()
        delivered.append(text)
    assert 'deliver/finish or bounded return JSON now' in delivered[0]
    assert 'No resume_research' in delivered[1] and 'one bounded continue_w JSON now' in delivered[1]
    assert 'deliver or finish JSON now' in delivered[2] and 'No rework/extra FINAL' in delivered[2]
    assert 'exact deliver or reject all with finish' in delivered[3]
    assert len(set(delivered))==4


def test_write_node_hint_atomically_replaces_without_fsync(advice,monkeypatch):
    root,job,_,_,_,_,publish=advice(role='W')
    hint_path=c.workspace(root,job['step'])/'work/budget-status.json'
    real_fsync=budget.os.fsync
    replace=budget.os.replace
    replacements=[]
    hint_fsyncs=[]

    def checked_fsync(fd):
        target=budget.os.readlink(f'/proc/self/fd/{fd}')
        if '.budget-hint-' in target or target.endswith('/budget-status.json'):
            hint_fsyncs.append(target)
        return real_fsync(fd)

    def checked_replace(src,dst,**kwargs):
        if dst=='budget-status.json':
            replacements.append(src)
        return replace(src,dst,**kwargs)

    monkeypatch.setattr(budget.os,'fsync',checked_fsync)
    monkeypatch.setattr(budget.os,'replace',checked_replace)
    hint=publish()
    assert hint['scope']==budget_notice.SCOPE
    assert hint_fsyncs==[]
    assert len(replacements)==1
    assert hint_path.is_file() and (hint_path.stat().st_mode & 0o777)==0o400
