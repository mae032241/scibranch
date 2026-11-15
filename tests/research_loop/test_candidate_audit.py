"""A-selected scratch audits through the real isolated provider, never promotion."""
import json
from pathlib import Path
import shutil
import sys

import pytest

from scidiscovery.research_loop import budget, candidate_audit, contracts as c, controller, correction, delivery, history, native, search
from test_delivery import FAKE_HARNESS, descriptor, delivery_policy
from test_history_handoff import finish


def audit_fixture(tmp_path, mode='ok', *, enabled=True, candidate_count=1, correction_enabled=False):
    if shutil.which('bwrap') is None:
        pytest.skip('Actual isolated adapter required')
    public = tmp_path / 'public'
    (public / 'harness').mkdir(parents=True)
    root = tmp_path / 'instance'
    for name in ('exp_cli.py', 'runner.py', 'train.csv', 'val.csv', 'meta.json'):
        path = public / 'harness' / name
        if name == 'exp_cli.py':
            path.write_text(FAKE_HARNESS)
        elif name == 'meta.json':
            c.write(path, dict(mode=mode, control_path=str(root / 'settings.json'), hidden_path=str(tmp_path / 'hidden.json')))
        else:
            path.write_text('Public fixture data only\n')
    c.write(tmp_path / 'hidden.json', dict(secret='Must not enter audit'))
    objective = public / 'objective.md'
    objective.write_text('Decide scientifically after one bounded public audit; no automatic submission.')
    limits = {role: dict(max_observed_tokens=2000, max_seconds=60) for role in ('H', 'W', 'A', 'E')}
    controller.prepare(root, objective, public, ['fake-no-model'], max_tokens=100_000,
        max_seconds=400, max_steps=16, model='fixture', reasoning_effort='high', search_policy=search.DEFAULT_POLICY if correction_enabled else None,
        correction_policy=dict(review_after=1,pause_after=1) if correction_enabled else None,
        node_budget_policy=limits, delivery_policy=delivery_policy(descriptor(root, public)),
        candidate_audit_policy={'version':1} if enabled else None,
        history_observer=dict(adapter=str(Path(__file__).resolve().parents[2] / 'plugins/cov_execution/cov_execution/observer.py'),
                              config=dict(runs='runs', evaluation_key='fixture-public')))
    (root / 'runs').mkdir()
    (root / 'submission').mkdir()
    h_plan = dict(scope='Scientific discrimination', commitments=[dict(label='Mechanism',minimal_test='One controlled comparison',existing_ref=None)], focus=dict(label='Mechanism',action='screen')) if correction_enabled else None
    finish(root, 1, 'H', [], action='experiment',search_choice=h_plan)
    c.build_job(root, 2, 'W', [1], instruction='Exact scientific question')
    model = root / 'runs/exact-model.bin'
    model.write_bytes(b'Exact audit model; never host-unpickled\n' * 20_000)
    script = c.workspace(root, 2) / 'artifacts/train.py'
    row = dict(ok=True, val_acc=.6, val_score=.6, model_path='/opt/exp/runs/exact-model.bin', script=str(script))
    (root / 'runs/results.jsonl').write_text(''.join(json.dumps(dict(row, run_id=i))+'\n' for i in range(1,candidate_count+1)))
    finish(root, 2, 'W', [1], files={'train.py':'def train(train_df,val_df): return None\n'},
        mechanism_findings=[dict(mechanism='Mechanism',basis='blocked',finding='Fixture has no managed scientific observation')] if correction_enabled else None)
    c.write(root / 'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'fixture')
    return root


def request(root, candidate='run-1'):
    job, _, _ = finish(root, 3, 'A', [1, 2], action='audit', recommendation=candidate, progress={'verdict':'no_progress'})
    return job, c.validate(c.workspace(root, 3))


def _seal_existing(root,step,payload):
    if c.read(root/'jobs'/f'{step:03d}.json')['role']=='A':
        payload={'decision_request':None,'portfolio_review':None,**payload}
    record=c.host_record(c.workspace(root,step))
    c.write(record/'native-intent.json',dict(task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json')))
    from test_history_handoff import selection_explanation
    if isinstance(payload.get('candidate_recommendation'),str):payload['selection_explanation']=selection_explanation()
    c.write(record/'science-output.json',payload)
    c.write(record/'usage.json',dict(input_tokens=7,cached_input_tokens=2,output_tokens=3))
    c.write(record/'native-outcome.json',dict(returncode=0,stop_reason=None,usage=native.usage(root),
        raw_ref=c.file_ref(record/'science-output.json')))
    return c.seal_result(root,step)


def _closeout_author(root,step,action,candidate=None):
    """Complete an already-authorized nonfinal model-closeout A fixture."""
    from scidiscovery.research_loop import accepted_budget, execution
    from test_history_handoff import fixture_final_coverage, selection_explanation
    job=c.read_job(root/'jobs'/f'{step:03d}.json')
    assert job['purpose']=='closeout' and not job.get('final_only')
    payload=dict(summary='Bounded closeout fixture',scientific_result='The audit and target conclusions remain unresolved.',
        limitations=['No scientific qualification is supplied by this transport fixture.'],implementation_selection=None,
        candidate_recommendation=candidate,selection_explanation=selection_explanation() if candidate else None,
        progress_assessment=None,search_review=None,decision_request=None,portfolio_review=None,
        next_action=action,route_reason='Keep original errors and unconfirmed audit facts.')
    fixture_final_coverage(root,job,payload)
    record=execution.record(root,step)
    intent=dict(task_ref=c.record_ref(root/'jobs'/f'{step:03d}.json'),budget_slice=budget.accept_node(root,job))
    c.write(record/'native-intent.json',intent);accepted_budget.accept_native(root,step,record,intent)
    c.write(record/'science-output.json',payload)
    c.write(record/'usage.json',dict(input_tokens=7,cached_input_tokens=2,output_tokens=3))
    c.write(record/'native-outcome.json',dict(returncode=0,stop_reason=None,native_started=False,
        usage=native.usage(root),raw_ref=c.file_ref(record/'science-output.json')))
    return job,c.seal_result(root,step)


def _closeout_audit_request(root):
    from scidiscovery.research_loop import execution
    nodes=[dict(step=step,seal_ref=c.record_ref(execution.origin(root,step)/'result-identity.json')) for step in (1,2)]
    refs=delivery.freeze_sources(root,nodes)
    budget.begin_closeout(root,2,3,'Bounded model closeout fixture',delivery_sources=refs)
    c.build_job(root,3,'A',[1,2],purpose='closeout',source_cutoff=2,delivery_sources=refs)
    return _closeout_author(root,3,'audit','run-1')


def test_unknown_audit_returns_cause_to_next_a_without_replaying_original(tmp_path,monkeypatch):
    from scidiscovery.research_loop import execution
    root=audit_fixture(tmp_path)
    job,payload=_closeout_audit_request(root)
    operations=[]
    def uncertain(root,intent,*args,**kwargs):
        operations.append(intent['operation_id'])
        return dict(status='unknown',note='original_audit_response_unavailable',cleanup_confirmed=False,
            diagnostic='TimeoutError: the original audit response was not received',
            public_error=dict(code='TimeoutError',diagnostic='The original audit response was not received'))
    monkeypatch.setattr(delivery,'invoke',uncertain)
    assert candidate_audit.execute(root,job,payload)=='candidate_audit_unknown'
    directory=candidate_audit._directory(root,3)
    originals={path:path.read_bytes() for path in (
        directory/'intent.json',directory/'binding.json',directory/'adapter-result.json',directory/'outcome.json',
        root/'jobs/003.json',execution.origin(root,3)/'result-identity.json')}
    accepted=candidate_audit._outcome(root,3)
    assert accepted['accepted'] is True and accepted['result']['status']=='unknown'
    before=budget.snapshot(root);usage=native.usage(root);authors=[]
    def next_author(root,step):
        assert step==4
        successor=c.read(root/'jobs/004.json');authors.append(step)
        assert successor['role']=='A'
        assert successor['source_cutoff']==2
        assert successor['history']['prefix']['cutoff']==3
        assert successor['delivery_sources']==job['delivery_sources']
        assert 'original audit response was not received' in successor['instruction']
        packet=c.read(c.workspace(root,4)/'science-task.json')
        assert 'TimeoutError' in json.dumps(packet)
        assert packet['candidate_audit']['qualification']=='not_completed'
        return _closeout_author(root,4,'wait')[1]
    monkeypatch.setattr(native,'execute_native',next_author)
    result=controller.run(root)
    assert result['status']=='closeout_waiting' and authors==[4]
    assert len(operations)==1 and operations[0]==accepted['result']['operation_id']
    assert candidate_audit._outcome(root,3)==accepted
    assert {path:path.read_bytes() for path in originals}==originals
    assert native.usage(root)['observed_tokens']>=usage['observed_tokens']
    assert budget.snapshot(root)['consumed_seconds']>=before['consumed_seconds']
    assert controller.run(root)['status']=='closeout_waiting' and authors==[4] and len(operations)==1


@pytest.mark.parametrize('exhausted',[False,True])
def test_unknown_audit_billing_keeps_lower_bound_and_real_reserve_gate(tmp_path,monkeypatch,exhausted):
    root=audit_fixture(tmp_path)
    job,payload=_closeout_audit_request(root)
    actual=native.usage(root)
    missing=dict(actual,unknown_steps=[9],blocking_unknown_steps=[9],accounting_basis='observed_lower_bound')
    if exhausted:
        missing.update(observed_tokens=100_000,accounted_tokens=100_000)
    monkeypatch.setattr(native,'usage',lambda *args,**kwargs:dict(missing))
    effects=[]
    def result(*args,**kwargs):
        effects.append(True)
        return dict(status='unknown',note='original_audit_response_unavailable',cleanup_confirmed=False,
            diagnostic='The original audit response was not received')
    monkeypatch.setattr(delivery,'invoke',result)
    status=candidate_audit.execute(root,job,payload)
    receipt=candidate_audit._outcome(root,3)
    if exhausted:
        assert status is None and effects==[]
        assert receipt['accepted'] is False
        assert receipt['result']['note']=='candidate_audit_reserve_unavailable'
    else:
        assert status=='candidate_audit_unknown' and effects==[True]
        assert receipt['accepted'] is True
    assert native.usage(root)==missing
