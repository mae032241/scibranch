"""Selected A supervision survives fork admission, publication, and recovery."""
import copy

import pytest

from scidiscovery.research_loop import (accepted_budget, accepted_prefix, budget, contracts as c,
    controller, fork_runtime, fork_service, fork_sources, native, runtime, supervision)
from current_strategy_fixtures import current_policy
from test_history_handoff import finish


@pytest.fixture
def selected_supervision(tmp_path,request):
    automatic=getattr(request,'param',False)
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md'
    objective.write_text('Retain the selected assessment question and its explicit scientific limitations.')
    parent=tmp_path/'parent'
    controller.prepare(parent,objective,public,['fixture-never-launch'],max_tokens=100 if automatic else 1000,
        max_seconds=60,max_steps=6,model='fixture',reasoning_effort='high',
        supervision_policy=current_policy(mode='review',require_fresh_input=not automatic),
        source_restrictions=[dict(source=str(objective),restriction='clear')])
    finish(parent,1,'H',[],action='analyze',search_choice=dict(scope='A bounded target-condition question',
        commitments=[dict(label='Retained fixture mechanism',minimal_test='A target-condition observation',existing_ref=None)],
        focus=dict(index=None,action='screen')))
    finish(parent,2,'W',[1],stage_intent='review' if automatic else 'handoff')
    facts=controller._supervision_facts(parent,c.settings(parent))
    frozen=supervision.request(facts['summary'],budget_fraction=facts['budget_fraction'],
        automatic=automatic,budget_facts=facts['budget_facts'])
    selected=c.build_job(parent,3,'A',[1,2],instruction='Assess the retained target-condition question.',
        evidence_return=dict(role='W',step=2) if automatic else None,supervision_request=frozen)
    with controller._writer(parent):
        pass
    child=tmp_path/'child'
    allowance=dict(max_tokens=600,max_seconds=40,max_steps=3)
    preview=fork_service.preview(parent,3,child,budget=allowance)
    assert preview['status']=='fork_preview_ready',preview
    fork_service.create(parent,3,child,budget=allowance,
        expected_preview_id=preview['preview_id'],operation_id='selected-supervision')
    return parent,child,selected,frozen


def test_selected_scope_survives_copy_bootstrap_and_unaccepted_job_crash_window(selected_supervision,monkeypatch):
    parent,child,selected,frozen=selected_supervision
    original=(parent/'jobs/003.json').read_bytes()
    boot=fork_runtime.bootstrap(child)
    assert boot['route']['supervision_request']==frozen
    assert fork_sources.selected_task(child)['job']['supervision_request']==frozen
    assert accepted_budget.read(child)['current_job'] is None
    def crash_before_acceptance(*args,**kwargs):
        raise RuntimeError('fixture crash after selected job publication, before accepted current_job')
    with monkeypatch.context() as patch:
        patch.setattr(accepted_budget,'accept_job_from_facts',crash_before_acceptance)
        with pytest.raises(RuntimeError,match='fixture crash'):
            fork_runtime.build_selected_job(child,3)
    assert (child/'jobs/003.json').exists()
    assert accepted_budget.read(child)['current_job'] is None
    route=boot['route']
    child_job=child/'jobs/003.json'
    changed_job=c.read(child_job)
    changed_job['supervision_request']['budget_scope']['tokens']+=1
    c.write(child_job,changed_job)
    # The interrupted file is still a draft. First acceptance republishes the
    # selected original rather than granting authority to that edited draft.
    resumed=fork_runtime.build_selected_job(child,3)
    assert resumed['supervision_request']==frozen
    head=accepted_budget.read(child)
    raw=c.read_accepted_job(child,3,head=head)
    checked=controller._check_job(child,c.settings(child),3,route['role'],route['parents'],
        route['instruction'],route['evidence_return'],route['correction_request'],
        route['author_correction'],route['supervision_request'],head=head,raw=raw)
    assert checked['supervision_request']==frozen and checked['fork_source']
    changed=copy.deepcopy(frozen);changed['automatic']=True
    with pytest.raises(ValueError,match='exact bootstrap route'):
        controller._check_job(child,c.settings(child),3,route['role'],route['parents'],
            route['instruction'],route['evidence_return'],route['correction_request'],
            route['author_correction'],changed,head=head,raw=raw)
    retained_bytes=child_job.read_bytes()
    changed_job=c.read(child_job)
    changed_job['supervision_request']['budget_scope']['tokens']+=1
    c.write(child_job,changed_job)
    with pytest.raises(ValueError,match='Accepted scientific task seal changed'):
        fork_runtime.build_selected_job(child,3)
    assert accepted_budget.read(child)['current_job']['step']==3
    child_job.write_bytes(retained_bytes)
    resumed=fork_runtime.build_selected_job(child,3)
    assert resumed['supervision_request']==frozen
    assert accepted_budget.read(child)['current_job']['step']==3
    assert (parent/'jobs/003.json').read_bytes()==original
    assert not (child/'native-evidence/003/native-intent.json').exists()


@pytest.mark.parametrize('field',['supervision_policy','supervision_budget_basis'])
def test_selected_policy_and_initial_budget_basis_cannot_change_before_admission(selected_supervision,field):
    _,child,_,_=selected_supervision
    settings=c.settings(child)
    assert settings['supervision_budget_basis']==dict(max_tokens=1000,max_seconds=60)
    changed=copy.deepcopy(settings)
    if field=='supervision_policy':
        changed[field]['consecutive_calls']=5
    else:
        changed[field]['max_tokens']=600
    originals={path:path.read_bytes() for path in (child/'settings.json',child/accepted_budget.HEAD)}
    with pytest.raises(ValueError,match='Fork selected task configuration changed: '+field):
        fork_runtime.preflight_selected_settings(child,changed,head=accepted_budget.read(child),step=3)
    assert all(path.read_bytes()==value for path,value in originals.items())
    assert not (child/'jobs/003.json').exists()


@pytest.mark.parametrize('selected_supervision',[True],indirect=True)
def test_selected_automatic_a_seals_using_its_original_request_and_charges_local_usage_once(selected_supervision):
    parent,child,selected,frozen=selected_supervision
    assert selected['purpose']=='worker_consultation'
    assert frozen['automatic'] is True and frozen['budget_scope']['tokens']==20
    original_job=(parent/'jobs/003.json').read_bytes()
    replay=fork_runtime.build_selected_job(child,3)
    assert replay['supervision_request']==frozen
    assert accepted_budget.usage(child)['accounted_tokens']==0
    facts=controller._supervision_facts(child,c.settings(child))
    local=facts['budget_facts']
    validation=dict(job=replay,source_w=facts['summary']['last_w'])
    with pytest.raises(ValueError,match='original shared budget scope'):
        supervision.validate_adaptive_request(facts['summary'],frozen,budget_facts=local,**validation)
    wrong_limits=dict(local,limits=dict(local['limits'],tokens=600))
    with pytest.raises(ValueError,match='original shared budget scope'):
        supervision.validate_adaptive_request(facts['summary'],frozen,budget_facts=wrong_limits,
            inherited_admission=True,**validation)

    _,_,record=finish(child,3,'A',[1,2])

    assert (record/'result-identity.json').is_file()
    facts=controller._supervision_facts(child,c.settings(child))
    state=facts['summary']['supervision']
    assert state['adaptive']['last_completion']['tokens']==10
    assert state['adaptive']['last_completion']['limits']==frozen['budget_scope']['limits']
    assert facts['budget_facts']['tokens']==10
    assert state['automatic_reviews']==1 and state['adaptive']['automatic_cost']['tokens']==10
    c.seal_result(child,3)
    assert controller._supervision_facts(child,c.settings(child))['summary']['supervision']==state
    assert (parent/'jobs/003.json').read_bytes()==original_job


@pytest.mark.parametrize('selected_supervision',[True],indirect=True)
@pytest.mark.parametrize('phase',['snapshot','marker','ledger','legacy_pending','legacy_snapshot'])
def test_selected_automatic_a_recovers_interrupted_publication(selected_supervision,phase,monkeypatch):
    _,child,_,_=selected_supervision
    fork_runtime.build_selected_job(child,3)
    record=child/'native-evidence/003'
    snapshot=record/'breadth-snapshot.json'
    marker=record/'result-identity.json'
    pending=child/accepted_prefix.PENDING
    write=c.write
    interruption_path=snapshot if phase=='snapshot' else marker

    class InterruptedPublication(Exception):
        pass

    def interrupt(*args,**kwargs):
        raise InterruptedPublication

    def guarded_write(path,value):
        if phase!='ledger' and path==interruption_path:
            interrupt()
        write(path,value)

    with controller._writer(child):
        c.write(child/'host-started.json',budget.clock_stamp())
        budget.transition(child,'advance','fixture_first_seal')
        with monkeypatch.context() as patch:
            patch.setattr(c,'write',guarded_write)
            if phase=='ledger':
                patch.setattr(accepted_prefix,'commit_node_from_facts',interrupt)
            with pytest.raises(InterruptedPublication):
                finish(child,3,'A',[1,2])
        head=accepted_budget.read(child)
        assert head.current_job['status']=='terminal'
        assert marker.exists()==(phase=='ledger')
        assert snapshot.exists()==(phase!='snapshot')
        prepared=c.read(pending)
        staged=prepared['search_delta']['summary']['supervision']
        assert staged['adaptive']['last_completion']['seconds']>0
        if phase=='legacy_pending':
            for field in ('terminal_job','previous_search_ref','prepared_seal'):
                del prepared[field]
            c.write(pending,prepared)
        elif phase=='legacy_snapshot':
            pending.unlink()
        retained={path:path.read_bytes() for path in (record/'native-intent.json',
            record/'native-outcome.json',record/'science-output.json',marker) if path.exists()}
        if snapshot.exists() and phase!='legacy_snapshot':
            retained[snapshot]=snapshot.read_bytes()
        budget.transition(child,'paused','fixture_interruption')

    def refuse_launch(*args,**kwargs):
        pytest.fail('Recovery requires only the retained terminal original')

    monkeypatch.setattr(native,'execute_native',refuse_launch)
    monkeypatch.setattr(runtime,'start',refuse_launch)
    result=controller.run(child)
    assert result['status']=='paused' and result['last_step']==3,result
    assert all(path.read_bytes()==value for path,value in retained.items())
    assert not pending.exists()
    published=c.read(snapshot)['supervision']
    if phase!='legacy_snapshot':
        assert published==staged
    head=accepted_budget.read(child)
    assert head['search']['supervision']==published
    assert published['automatic_reviews']==1 and published['adaptive']['automatic_cost']['tokens']==10
    assert accepted_budget.usage(child,head=head)['accounted_tokens']==10
    c.seal_result(child,3)
    assert accepted_budget.read(child)['search']['supervision']==published
