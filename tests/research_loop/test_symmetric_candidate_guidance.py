"""New frozen guidance is delivered without changing execution or legacy tasks."""
import copy

import pytest

from scidiscovery.research_loop import contracts as c, controller, guidance, native, selection
from test_history_handoff import finish
from execution_fixtures import execution_registry

DOMAIN_SUFFIX=' Use exp run --mechanism LABEL [--script FILE]; exp lineage-status.'


def prepare(tmp_path,advice,*,portfolio=False):
    public=tmp_path/'public';public.mkdir()
    objective=public/'goal.md';objective.write_text('Compare candidate gains, losses and unknowns under the same original goal.')
    root=tmp_path/'instance'
    from scidiscovery.research_loop import search
    controller.prepare(root,objective,public,['never-call-a-model'],model='no-model',reasoning_effort='high',
        max_tokens=100000,max_seconds=600,max_steps=12,role_guidance=advice,search_policy=search.DEFAULT_POLICY,
        portfolio_policy=dict(review_after_cycles=3) if portfolio else None)
    finish(root,1,'H',[],action='experiment',search_choice=dict(scope='One named mechanism',
        commitments=[dict(label='P',minimal_test='A discriminating scientific question remains unresolved',existing_ref=None)],
        focus=dict(index=1,action='screen')))
    return root


def assigned_views(root):
    job=c.build_job(root,2,'W',[1]);worker_view=c.read(c.workspace(root,2)/'science-task.json')
    finish(root,2,'W',[1],stage_intent='decision',mechanism_findings=[dict(mechanism='h001.m1',basis='blocked',
        finding='This guidance fixture has no domain observation or experiment and cannot complete scientific screening.')])
    judge=c.build_job(root,3,'A',[1,2]);judge_view=c.read(c.workspace(root,3)/'science-task.json')
    return job,worker_view,judge,judge_view


@pytest.mark.parametrize('mode', ['default', 'builtin', 'domain', 'custom'])
def test_prepared_roles_deliver_their_frozen_guidance_once(tmp_path, mode):
    supplied = None
    if mode == 'custom':
        supplied = {role: 'Custom scientific instruction for '+role for role in 'HWAE'}
    elif mode != 'default':
        supplied = dict(guidance.ADVISORY_WORKER_FIRST)
        if mode == 'domain':
            supplied['W'] += DOMAIN_SUFFIX
    expected = supplied if mode in ('domain', 'custom') else guidance.WORKER_DELIVERY_OWNER
    root = prepare(tmp_path, supplied)
    worker, worker_view, judge, judge_view = assigned_views(root)
    if supplied is not None:
        assert c.settings(root)['role_guidance'] == expected
    for role, job, view in [('W', worker, worker_view), ('A', judge, judge_view)]:
        literal = expected[role]
        assert job['native_role_instruction'] == literal
        assert {'role_guidance', 'role_instruction'}.isdisjoint(view)
        prompt, instruction, _ = native.render_scientific_request(
            job, view, {}, backend_name='codex', instruction_transport='prompt')
        assert prompt.count(literal) == 1
        assert instruction.startswith(literal + '\n')
        assert (DOMAIN_SUFFIX in prompt) == (mode == 'domain' and role == 'W')
    assert 'delivery_selection' not in judge_view


def test_previously_frozen_native_literal_is_not_rewritten_by_new_defaults(tmp_path,monkeypatch):
    root=prepare(tmp_path,None)
    monkeypatch.setitem(guidance.WORKER_DELIVERY_OWNER,'W','Previously frozen Worker scientific instruction.')
    job=c.build_job(root,2,'W',[1])
    finish(root,2,'W',[1],stage_intent='decision',mechanism_findings=[dict(
        mechanism='h001.m1',basis='blocked',finding='A fixture observation remains missing; no experiment was run.')])
    files=[root/'settings.json',root/'jobs/002.json',c.workspace(root,2)/'science-task.json',c.host_record(c.workspace(root,2))/'result-identity.json']
    before={path:path.read_bytes() for path in files}
    monkeypatch.setitem(guidance.WORKER_DELIVERY_OWNER,'W','New defaults cannot retroactively change an accepted assignment.')
    assert c.build_job(root,2,'W',[1])==job
    c.validate(c.workspace(root,2))
    assert before=={path:path.read_bytes() for path in files}


@pytest.mark.parametrize('recommended',['old','new'])
def test_recommendation_does_not_require_proxy_lead_or_proven_target_optimality(recommended):
    candidates=[dict(id=cid,label=cid,evaluation_key='same-public-evaluation',metric=metric,direction='max',status='ok')
        for cid,metric in [('old',.9),('new',.8)]]
    records=[dict(step=1,role='W',recommendation=None,coverage='complete',candidates=candidates,
        current_candidate=dict(candidate_id='old'),actual_submission=None),
        dict(step=2,role='A',recommendation=recommended,coverage=None,candidates=[],current_candidate=None,actual_submission=None)]
    original=copy.deepcopy(records)
    view=selection.project(records)
    assert view['a_recommended']['candidate_id']==recommended
    assert 'target_best' not in view and records==original
    assert [row['id'] for row in view['candidate_facts']]==['old','new']
