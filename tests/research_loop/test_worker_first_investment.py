"""Live original-call effort reaches the existing advice and hook publishers."""
import pytest

from scidiscovery.research_loop import accepted_budget, budget, budget_notice, contracts as c, controller, experiments, protocol, search, supervision
from current_strategy_fixtures import current_policy


def scene(tmp_path,mode=None,*,policy=None):
    public=tmp_path/'public';public.mkdir()
    goal=public/'goal.md';goal.write_text('Explore the public observations and retain uncertainties.')
    root=tmp_path/'instance'
    chosen=(supervision.policy() if mode is None and policy is None else
        current_policy(mode=mode,max_automatic_reviews=1)
        if policy is None else supervision.policy(policy))
    controller.prepare(root,goal,public,['never-launched'],native_backend='protocol',
        model='fixture',reasoning_effort='high',max_tokens=100_000,max_seconds=120,max_steps=6,
        **({} if mode is None and policy is None else dict(supervision_policy=chosen)))
    job=c.build_job(root,1,'W',[])
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'advance','deterministic investment advice')
    anchor=budget.accept_node(root,job)
    intent=dict(task_ref=c.record_ref(root/'jobs/001.json'),**(dict(budget_slice=anchor) if anchor is not None else {}),
        search_slice=search.accept(root,job))
    limits=budget.snapshot(root)
    head=accepted_budget.read(root)
    assert head['search']['supervision']['policy']==chosen
    shared=accepted_budget.usage_from_facts(head,
        job_rows=accepted_budget.load_usage_rows(head),current_native=None)
    scope=protocol.stage_scope(root,job)
    facts=dict(settings=c.settings(root),head=head,shared=shared,stamp=budget.clock_stamp(),
        task=intent['task_ref'],scope=scope,final_return=None,closeout_preparation_seconds=None,
        native_attempt=dict(number=0,execution_key=intent['task_ref']))
    live=dict(version=1,scope=scope,total_calls=4,by_mechanism={'w001.first':4},
        direction='w001.first',consecutive_calls=4,predecessors=[],last_original_call_id='original-4')
    return root,job,intent,limits,facts,live


def publish(root,job,intent,limits,facts):
    published=budget.publish_review(root,job,intent,limits,
        dict(input_tokens=2,cached_input_tokens=1,output_tokens=1),facts=facts,observed=True)
    budget.write_node_hint(root,job,intent,limits,
        dict(input_tokens=2,cached_input_tokens=1,output_tokens=1),facts=facts,observed=True)
    work=c.workspace(root,1)
    path=work/'work/budget-status.json'
    assert path.stat().st_size<=4096
    return work,c.read(path),published


@pytest.mark.parametrize('mode',['off','notice','review'])
def test_live_call_modes_project_effort_without_authorizing_early_reflection(tmp_path,mode):
    root,job,intent,limits,facts,live=scene(tmp_path,mode)
    facts['research_investment']=live
    work,hint,published=publish(root,job,intent,limits,facts)
    review=c.read(budget._review_directory(root,job)/'review.json')
    assert published['research_investment']['total_calls']==4
    assert published['research_investment']['coverage']=='live'
    assert published['research_investment']['mode']==mode
    assert 'research_investment' not in hint
    assert review['pending'] is False
    assert 'direction_review' not in hint
    assert facts['head']['search']['supervision']['investment']['total_calls']==0
    assert live['total_calls']==4


def test_missing_live_projection_is_an_explicit_lower_bound_not_zero_progress(tmp_path):
    root,job,intent,limits,facts,live=scene(tmp_path,'notice')
    facts['research_investment']=None
    work,hint,published=publish(root,job,intent,limits,facts)
    assert published['research_investment']['coverage']=='accepted_lower_bound'
    assert published['research_investment']['due'] is None
    assert 'research_investment' not in hint
    assert 'direction_review' not in hint
    assert budget_notice.hook_output(work,0) is None


@pytest.mark.parametrize('total,consecutive',[(0,0),(3,3),(8,3),(4,4),(8,8)])
@pytest.mark.parametrize('fraction',[.099,.10,.30])
def test_default_notice_requires_same_mechanism_calls_and_cooldown(tmp_path,total,consecutive,fraction):
    root,job,intent,limits,facts,live=scene(tmp_path)
    assert supervision.DEFAULT_POLICY['mode']=='notice'
    assert supervision.ADAPTIVE_REFLECTION_POLICY['mode']=='review'
    assert facts['settings']['supervision_policy']==supervision.DEFAULT_POLICY
    live.update(total_calls=total,consecutive_calls=consecutive,
        by_mechanism={'w001.first':consecutive,'w001.other':total-consecutive})
    facts['research_investment']=live
    facts['shared']=dict(observed_tokens=int(fraction*100_000),
        accounted_tokens=int(fraction*100_000),unknown_steps=[])
    work,hint,published=publish(root,job,intent,limits,facts)
    expected=consecutive>=supervision.DEFAULT_POLICY['consecutive_calls'] and fraction>=.10
    assert published['investment_notice'] is expected
    assert published['research_investment']['due'] is expected
    assert published['research_investment']['total_calls']==total
    assert published['research_investment']['consecutive_calls']==consecutive
    assert facts['head']['search']['supervision']['adaptive']['receipts']==0
    review=c.read(budget._review_directory(root,job)/'review.json')
    assert review['reason'] is None and review['pending'] is False
    admission=dict(version=experiments.ADMISSION_VERSION,mode='soft',
        directory=str(budget._review_directory(root,job)),stage_anchor=intent['task_ref'])
    config=dict(admission=admission,scope=review['scope'],native_attempt=review['native_attempt'])
    gate=experiments.review_status(config)
    assert gate['requested'] is False and gate['reason'] is None and gate['enforced'] is False
    assert 'direction_review' not in hint
    if expected:
        assert hint['research_investment']['due'] is True
        assert budget_notice.published_notices(hint)==hint['closeout_notices']
        assert hint['closeout_notices']==dict(investment=budget_notice.worker_investment_notice())
        assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==budget_notice.WORKER_INVESTMENT_TEXT
        assert budget_notice.hook_output(work,1) is None
    else:
        assert 'research_investment' not in hint
        assert budget_notice.hook_output(work,0) is None


def test_notice_does_not_use_stale_threshold_after_switching_mechanisms(tmp_path):
    root,job,intent,limits,facts,live=scene(tmp_path)
    state=facts['head']['search']['supervision']
    for number in range(4):
        state=supervision.add_investment(state,dict(original_call_id=f'prior-{number}',
            mechanism_ref='w000.prior'))
    facts['head']['search']['supervision']=state
    assert 'consecutive_calls' in state['pending_due']
    live.update(total_calls=1,consecutive_calls=1,by_mechanism={'w001.first':1})
    facts['research_investment']=live
    facts['shared']=dict(observed_tokens=30_000,accounted_tokens=30_000,unknown_steps=[])
    _,hint,published=publish(root,job,intent,limits,facts)
    assert published['research_investment']['total_calls']==5
    assert published['research_investment']['consecutive_calls']==1
    assert published['investment_notice'] is False
    assert 'research_investment' not in hint


def test_explicit_operational_review_reaches_existing_safe_gate_on_long_worker(tmp_path):
    root,job,intent,limits,facts,live=scene(tmp_path,'review',
        policy=current_policy(mode='review',require_fresh_input=False))
    # Producer-owned shared consumption reaches the checkpoint before a managed
    # call has completed. Missing live call data stays an explicit lower bound.
    facts['shared']=dict(observed_tokens=30_000,accounted_tokens=30_000,unknown_steps=[])
    facts['research_investment']=None
    work,hint,_=publish(root,job,intent,limits,facts)
    review=c.read(budget._review_directory(root,job)/'review.json')
    assert review['pending'] and review['reason']=='worker_direction_review_due'
    assert review['direction_review']==hint['direction_review']
    assert hint['direction_review']['review_kind']=='ordinary_reflection'
    assert hint['direction_review']['reasons']==['operational_no_new_experiment']
    assert hint['direction_review']['budget_fraction']==.3
    assert hint['research_investment']['total_calls']==0
    assert hint['research_investment']['coverage']=='accepted_lower_bound'
    assert hint['closeout_notices']['review']==dict(cause='node',text=budget_notice.WORKER_REFLECTION_TEXT)
    assert budget_notice.hook_output(work,0)['hookSpecificOutput']['additionalContext']==budget_notice.WORKER_REFLECTION_TEXT
    assert budget_notice.hook_output(work,1) is None


def test_default_fresh_input_rule_does_not_treat_live_calls_as_completed_receipts(tmp_path):
    root,job,intent,limits,facts,live=scene(tmp_path,'review',
        policy=current_policy(mode='review'))
    facts['shared']=dict(observed_tokens=100,accounted_tokens=100,unknown_steps=[])
    facts['research_investment']=live
    work,hint,published=publish(root,job,intent,limits,facts)
    review=c.read(budget._review_directory(root,job)/'review.json')
    assert published['research_investment']['total_calls']==4
    assert published['research_investment']['due'] is False
    assert published['research_investment']['suppression_reason']=='no_new_review_input'
    assert 'research_investment' not in hint
    assert 'direction_review' not in hint
    assert review['pending'] is False
    facts['shared']=dict(observed_tokens=20_000,accounted_tokens=20_000,unknown_steps=[])
    work,hint,_=publish(root,job,intent,limits,facts)
    assert 'direction_review' not in hint
    assert c.read(budget._review_directory(root,job)/'review.json')['pending'] is False
