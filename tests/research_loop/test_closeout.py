"""Closeout through real local fake science and isolated provider processes."""
import json
import os
import signal
import time
import subprocess
from pathlib import Path
import shutil
import sys

import pytest

from scidiscovery.research_loop import budget, contracts as c, controller, delivery, native, runtime
from test_delivery import FAKE_HARNESS, descriptor, delivery_policy, prepare_fixture, closeout_decision, accepted


FAKE_NATIVE = '''import json,os,pathlib,sys
args=sys.argv[1:];sys.stdin.read();work=pathlib.Path(os.environ['THIN_HWA_WORKSPACE']);role=os.environ['THIN_HWA_ROLE']
root=pathlib.Path(os.environ['THIN_HWA_JOB_MANIFEST']).parents[1]
payload=dict(summary='Finite '+role+' contribution',scientific_result='Original fake scientific observation',limitations=['Fake transport; no scientific qualification'],implementation_selection=None)
if role=='H':payload.update(next_action='experiment',route_reason='One original experiment',search_plan=None)
if role=='W':
 payload.update(stage_intent='review',mechanism_findings=None)
 source=work/'artifacts/train.py';source.write_text('def train(train_df,val_df): return None\\n')
 model=root/'runs/exact-model.bin';model.write_bytes(b'Exact snapshot, never host-unpickled')
 (root/'runs/results.jsonl').write_text(json.dumps(dict(run_id=1,ok=True,val_acc=.6,val_score=.6,model_path='/opt/exp/runs/exact-model.bin',script=str(source)))+'\\n')
if role=='A':
 task=json.loads((work/'science-task.json').read_text());assert task['closeout']['source_cutoff']==2
 payload.update(next_action='deliver',route_reason='A decides delivery within declared limits',candidate_recommendation='run-1',progress_assessment=None,search_review=None,decision_request=None,portfolio_review=None)
if isinstance(payload.get('candidate_recommendation'),str):payload['selection_explanation']=dict(criteria='Compare the declared public fixture evidence and retain its stated limitations.',criteria_change=dict(status='unchanged',prior_criteria=None,changes=None,evidence=None,accepted_tradeoffs=None))
pathlib.Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(payload))
print(json.dumps(dict(type='turn.completed',usage=dict(input_tokens=7,cached_input_tokens=2,output_tokens=3))),flush=True)
'''


def real_chain(tmp_path, *, max_steps=5, launcher_text=FAKE_NATIVE, pause_after_worker=False):
    if shutil.which('bwrap') is None:
        pytest.skip('Real provider namespace required')
    public = tmp_path / 'public';(public / 'harness').mkdir(parents=True)
    root = tmp_path / 'instance'
    for name in ('exp_cli.py', 'runner.py', 'train.csv', 'val.csv', 'meta.json'):
        path = public / 'harness' / name
        if name == 'exp_cli.py':
            path.write_text(FAKE_HARNESS)
        elif name == 'meta.json':
            c.write(path, dict(mode='ok', control_path=str(root / 'settings.json'), hidden_path=str(tmp_path / 'hidden.json')))
        else:
            path.write_text('Fixture public data only\n')
    c.write(tmp_path / 'hidden.json', dict(secret='Must never be visible to provider'))
    objective = public / 'objective.md';objective.write_text('Choose an exact candidate and deliver; scientific completion remains unasserted.')
    if pause_after_worker:launcher_text+="\nif role=='W':(root/'pause.request').touch()\n"
    launcher = tmp_path / 'native.py';launcher.write_text(launcher_text)
    nodes = {role:dict(max_observed_tokens=2000,max_seconds=60) for role in ('H','W','A','E')}
    controller.prepare(root,objective,public,[sys.executable,str(launcher)],max_tokens=100_000,max_seconds=300,max_steps=max_steps,
        model='no-model',reasoning_effort='high',search_policy=None,node_budget_policy=nodes,
        history_observer=dict(adapter=str(Path(__file__).resolve().parents[2]/'plugins/cov_execution/cov_execution/observer.py'),config=dict(runs='runs',evaluation_key='fixture-public')),
        delivery_policy=delivery_policy(descriptor(root,public)))
    (root/'runs').mkdir();(root/'submission').mkdir()
    return root


def native_diagnostics(root):
    names={'native.stderr','runner.stderr','native-outcome.json'}
    paths=sorted(path for path in (root/'native-evidence').rglob('*') if path.is_file() and path.name in names)
    details={}
    for path in paths[:12]:
        if path.name=='native-outcome.json':
            outcome=c.read(path)
            value={key:outcome[key] for key in ('returncode','stop_reason','native_started','cleanup_confirmed','error','note') if key in outcome}
        else:
            value=path.read_bytes()[-4096:].decode(errors='replace')
        if value:details[path.relative_to(root).as_posix()]=value
    print(json.dumps(details,ensure_ascii=False,indent=2))
    return 'Bounded native diagnostics are in captured stdout'


@pytest.mark.process_e2e
def test_audit_only_launch_window_and_malformed_phase_are_unknown(tmp_path):
    root, _, nodes = prepare_fixture(tmp_path)
    refs = delivery.freeze_sources(root, nodes)
    _, _, binding = closeout_decision(root, refs)
    submit = accepted(root, binding)
    child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(.1)'], start_new_session=True)
    identity = runtime.process_identity(child.pid, binding['operation_id'])
    budget.action_process(root, submit, 'audit', identity)
    child.wait()
    assert budget.execution_blocked(root, ignore_operation=binding['operation_id'])
    with pytest.raises(RuntimeError, match='unresolved execution'):
        accepted(root, binding, 'confirm')
    # A final-phase identity is required, and malformed metadata is never death proof.
    budget.action_process(root, submit, 'promote', identity)
    path = root/'host-delivery/action-processes'/ (submit['action_id']+'-promote.json')
    valid = path.read_bytes()
    fact = c.read(path);fact['identity']['task_ref']='wrong'
    c.write(path, fact)
    assert budget.execution_blocked(root, ignore_operation=binding['operation_id'])
    path.write_bytes(valid)
    assert not budget.execution_blocked(root, ignore_operation=binding['operation_id'])
    confirm = accepted(root, binding, 'confirm')
    budget.action_outcome(root, confirm, dict(status='confirmed', operation_id=binding['operation_id'],
        candidate_id=binding['candidate_id'], artifact_ref=binding['source']['objects']['artifact'],
        note='Same exact target verified', cleanup_confirmed=True))
    assert not budget.execution_blocked(root)
    budget.inactive(root, 'query_finished')
    assert budget.snapshot(root)['clock_phase']=='paused'
    assert budget.amend(root, max_tokens=110_000, authorization_note='External test operator')['consumption']=='retained'
    assert budget.closeout_state(root)['actions'][0]['outcome'] is None


@pytest.mark.process_e2e
def test_exhausted_total_tokens_blocks_zero_model_delivery(tmp_path, monkeypatch):
    root, _, nodes = prepare_fixture(tmp_path)
    refs = delivery.freeze_sources(root, nodes)
    _, _, binding = closeout_decision(root, refs)
    before = {p.name:p.read_bytes() for p in (root/'control-ledger').glob('*.json')}
    monkeypatch.setattr(native, 'usage', lambda _:dict(observed_tokens=100_000, unknown_steps=[]))
    with pytest.raises(budget.NodeBudgetUnavailable, match='closeout_budget_unavailable'):
        accepted(root, binding)
    assert {p.name:p.read_bytes() for p in (root/'control-ledger').glob('*.json')}==before


@pytest.mark.process_e2e
def test_export_only_does_not_seal_retained_success_or_write_status_cache(tmp_path, monkeypatch):
    root=real_chain(tmp_path)
    job=c.build_job(root,1,'H',[])
    record=c.host_record(c.workspace(root,1))
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'advance','Retained original')
    c.write(record/'native-intent.json',dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),budget_slice=budget.accept_node(root,job)))
    from scidiscovery.research_loop import accepted_budget
    accepted_budget.accept_native(root, 1, record, c.read(record/'native-intent.json'))
    native.run_native(root,1)  # Native success alone is not a science seal.
    original={str(p):p.read_bytes() for p in record.rglob('*') if p.is_file()}
    monkeypatch.setattr(c,'seal_result',lambda *a:pytest.fail('Pure export never seals'))
    monkeypatch.setattr(native,'execute_native',lambda *a:pytest.fail('Pure export never launches'))
    result=controller.closeout(root,export_only=True)
    assert result['status']=='exported_unsubmitted' and result['source_cutoff']==0
    assert not (record/'result-identity.json').exists()
    assert all(Path(path).read_bytes()==data for path,data in original.items())
    from scidiscovery.research_loop.cli import status
    before={str(p):p.read_bytes() for p in root.rglob('*') if p.is_file()}
    assert status(root)['closeout']['source_cutoff']==0
    assert before=={str(p):p.read_bytes() for p in root.rglob('*') if p.is_file()}


def test_explicit_export_without_adapter_keeps_empty_prefix_without_science(tmp_path, monkeypatch):
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Original objective')
    root=tmp_path/'instance'
    policy=delivery_policy(None);policy.update(submit_seconds=0,confirm_seconds=0)
    controller.prepare(root,objective,public,['fake-no-model'],max_tokens=100_000,max_seconds=300,max_steps=5,
        model='fixture-no-model',reasoning_effort='high',
        node_budget_policy={role:dict(max_observed_tokens=2000,max_seconds=60) for role in ('H','W','A','E')},
        delivery_policy=policy,search_policy=None)
    monkeypatch.setattr(native,'execute_native',lambda *a:pytest.fail('No adapter only exports'))
    monkeypatch.setattr(delivery,'freeze_sources',lambda *a:pytest.fail('No adapter has no provider resolver'))
    monkeypatch.setattr(delivery,'catalogue_sources',lambda *a,**k:pytest.fail('Pure export never resolves candidates'))
    monkeypatch.setattr(delivery,'invoke',lambda *a,**k:pytest.fail('Pure export never invokes external delivery'))
    assert c.settings(root)['final_a_completion_policy']==dict(version=1)
    result=controller.closeout(root,export_only=True)
    assert result['status']=='exported_unsubmitted' and result['source_cutoff']==0 and result['last_step'] is None
    assert not budget.closeout_state(root)['actions'] and not list((root/'jobs').glob('*.json'))
    assert budget.final_a_barrier(root) is None


def test_resolver_cleanup_unknown_keeps_advance_and_blocks_amendment(tmp_path, monkeypatch):
    root=real_chain(tmp_path)
    now=[100.]
    monkeypatch.setattr(budget.time,'time',lambda:now[0])
    monkeypatch.setattr(budget.time,'clock_gettime',lambda _:now[0])
    c.write(root/'host-started.json',budget.clock_stamp())
    budget.transition(root,'advance','Bounded resolver')
    begin=budget.begin_closeout(root,0,1,'delivery_cleanup_unknown',export_only=True)
    assert budget.execution_blocked(root) and not budget.closeout_state(root)['actions']
    now[0]=110.
    assert controller.closeout(root,export_only=True)['status']=='exported_unsubmitted'
    assert budget.snapshot(root)['clock_phase']=='advance'
    assert budget.snapshot(root)['advance_seconds']==10.
    before={p.name:p.read_bytes() for p in (root/'control-ledger').glob('*.json')}
    with pytest.raises(RuntimeError,match='unknown original execution'):
        budget.amend(root,max_seconds=400,authorization_note='External operator; unknown work remains')
    assert before=={p.name:p.read_bytes() for p in (root/'control-ledger').glob('*.json')}
    assert budget.closeout_state(root)['begin']==begin


@pytest.mark.process_e2e
def test_dead_promote_leader_with_live_child_blocks_confirm_admission(tmp_path):
    root, _, nodes=prepare_fixture(tmp_path)
    refs=delivery.freeze_sources(root,nodes)
    _, _, binding=closeout_decision(root,refs)
    submit=accepted(root,binding)
    release=tmp_path/'release-leader'
    code=('import pathlib,subprocess,sys,time; '
          'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(20)"]); '
          'print(p.pid,flush=True); '
          'release=pathlib.Path(sys.argv[1]); '
          'exec("while not release.exists(): time.sleep(.01)")')
    leader=subprocess.Popen([sys.executable,'-c',code,str(release)],start_new_session=True,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    child_id=None
    try:
        child_pid=int(leader.stdout.readline())
        child_id=runtime.process_identity(child_pid,binding['operation_id'])
        identity=runtime.process_identity(leader.pid,binding['operation_id'])
        budget.action_process(root,submit,'promote',identity)
        release.touch();leader.wait(timeout=3)
        assert not runtime.process_matches(identity,binding['operation_id'])
        assert runtime.process_matches(child_id,binding['operation_id'])
        assert budget.execution_blocked(root,ignore_operation=binding['operation_id'])
        before=len(budget.closeout_state(root)['actions'])
        with pytest.raises(RuntimeError,match='unresolved execution'):
            accepted(root,binding,'confirm')
        assert len(budget.closeout_state(root)['actions'])==before
    finally:
        if child_id is not None and runtime.process_matches(child_id,binding['operation_id']):
            os.kill(child_id['pid'],signal.SIGKILL)  # Exact owned fixture PID, never a stale group.
        release.touch()
        if leader.poll() is None:leader.kill();leader.wait()
        leader.stdout.close();leader.stderr.close()
        if child_id is not None:
            deadline=time.monotonic()+3
            while runtime.process_matches(child_id,binding['operation_id']) and time.monotonic()<deadline:
                time.sleep(.01)
            try:os.waitpid(child_id['pid'],os.WNOHANG)
            except ChildProcessError:pass


def closed_advice_chain(tmp_path, *, configure=None):
    """Accepted missing advice between two real, deterministically sealed W nodes."""
    from scidiscovery.research_loop import accepted_budget
    from test_consultation_continuity import _failed_optional_advice, _optional_close_facts
    from test_history_handoff import finish
    root, settings, job, record, worker = _failed_optional_advice(tmp_path, 'A')
    assert controller._unavailable_consultation_route(root, settings, 1, worker,
        job=job, record=record, **_optional_close_facts(root, record),
        reason='automatic_recovery_attempt_limit')
    receipt = accepted_budget.unavailable_consultation(root, head=accepted_budget.read(root))
    route = receipt['route']['route']
    if configure is not None:
        configure(root)
    c.build_job(root, 3, 'W', route['parents'], instruction=route['instruction'])
    finish(root, 3, 'W', route['parents'], files=({'train.py':'def train(train_df, val_df): return None\n'}
        if configure is not None else None))
    c.write(root/'host-started.json', budget.clock_stamp())
    return root


def test_unavailable_advice_keeps_initial_final_history_and_resume_cursor(tmp_path, monkeypatch):
    from scidiscovery.research_loop import backends, history
    from test_final_a_completion_contract import complete
    root = closed_advice_chain(tmp_path)
    sources = history.source_sequence(root, 4)
    assert [job['step'] for job, _, _, _ in sources] == [1, 3]
    refs = [dict(step=job['step'], seal_ref=seal) for job, _, _, seal in sources]
    route = controller._route(root, 3, 'W', c.read(root/'native-evidence/003/result.json'),
        c.read(root/'jobs/003.json'), None, 3)
    cursor = dict(controller._route_payload(route), source_refs=refs)
    begin = budget.begin_closeout(root, 3, 4, 'fixture shared budget exhausted',
        final_only=True, resume_cursor=cursor)
    calls = []
    def final_return(actual_root, step, attempt=0):
        assert actual_root == root and attempt == 0
        calls.append(step)
        job = c.read(root/'jobs'/f'{step:03d}.json')
        record = c.host_record(c.workspace(root, step))
        _, outcome = complete(root, job, c.read(record/'native-intent.json'))
        backend = backends.selected(c.settings(root, job))
        outcome['native_backend'] = backend.name
        outcome['metering']['source'] = backend.terminal_source
        c.write(record/'usage-observation.json', outcome['metering'])
        c.write(record/'native-outcome.json', outcome)
    monkeypatch.setattr(runtime, 'start', final_return)
    result = controller.run(root)
    assert result['status'] == 'final_a_completed', result
    assert calls == [4]
    final_job = c.read(root/'jobs/004.json')
    assert final_job['final_only'] and final_job['final_report']['source_cutoff'] == 3
    assert final_job['direct_refs'][0]['path'] == 'inputs/parents/003/conclusion.json'
    budget.amend(root, max_tokens=20000, authorization_note='Explicitly restore the retained route')
    budget.resume_final(root, begin, 5)
    assert budget.scientific_steps(root, 5) == [1, 3]
    assert [job['step'] for job, _, _, _ in history.source_sequence(root, 5)] == [1, 3]


def test_cli_export_keeps_science_after_unavailable_advice(tmp_path, capsys):
    from scidiscovery.research_loop import cli
    root = closed_advice_chain(tmp_path)
    assert cli.main(['closeout', '--root', str(root), '--export-only']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'exported_unsubmitted'
    assert result['source_cutoff'] == 3
    assert result['last_step'] == 3
    assert not (root/'native-evidence/002/result-identity.json').exists()


def test_direct_delivery_catalogue_keeps_members_after_unavailable_advice(tmp_path, monkeypatch):
    from scidiscovery.research_loop import configuration_updates as updates
    from test_configuration_updates import candidate_original, delivery_declaration, delivery_observer
    from test_direct_delivery_final import publish
    declaration = delivery_declaration(tmp_path)
    def configure(root):
        document = updates.status(root)['configuration']
        document['delivery'] = declaration
        document['policies']['history_observer'] = delivery_observer()
        updates.submit(root, document)
        candidate_original(root, 3)
    root = closed_advice_chain(tmp_path, configure=configure)
    route = controller._route(root, 3, 'W', c.read(root/'native-evidence/003/result.json'),
        c.read(root/'jobs/003.json'), None, 3)
    job = c.build_job(root, 4, 'A', route.parents, instruction=route.instruction,
        evidence_return=route.evidence_return)
    publish(root, job, action='deliver', recommendation='run-1')
    monkeypatch.setattr(controller, '_run_closeout', lambda actual_root: budget.closeout_state(actual_root)['begin'])
    begin = controller._terminal_route(root, updates.current(root), 4,
        c.read(root/'native-evidence/004/result.json'), 'A', source_job=job)
    assert begin['mode'] == 'model' and begin['authorization_step'] == 4
    assert [row['step'] for row in begin['delivery_sources']['source_nodes']] == [1, 3, 4]


def test_manual_export_crosses_only_final_gap_bound_to_accepted_resume(tmp_path):
    from scidiscovery.research_loop import history
    from test_direct_delivery_final import publish
    root = closed_advice_chain(tmp_path)
    sources = history.source_sequence(root, 4)
    route = controller._route(root, 3, 'W', c.read(root/'native-evidence/003/result.json'),
        c.read(root/'jobs/003.json'), None, 3)
    refs = [dict(step=job['step'], seal_ref=seal) for job, _, _, seal in sources]
    cursor = dict(controller._route_payload(route), source_refs=refs)
    begin = budget.begin_closeout(root, 3, 4, 'fixture final boundary',
        final_only=True, resume_cursor=cursor)
    c.build_job(root, 4, 'A', [3], final_report=dict(source_cutoff=3, stopped_original=None))
    budget.amend(root, max_tokens=20000, authorization_note='Restore the exact retained route')
    budget.resume_final(root, begin, 5)
    job = c.build_job(root, 5, 'A', route.parents, instruction=route.instruction,
        evidence_return=route.evidence_return)
    publish(root, job)
    assert not (root/'native-evidence/004/result-identity.json').exists()
    assert budget.scientific_steps(root, 6) == [1, 3, 5]
    result = controller.closeout(root, export_only=True)
    assert result['status'] == 'exported_unsubmitted'
    assert result['source_cutoff'] == 5


def test_unsealed_ordinary_gap_still_blocks_closeout_and_cursor(tmp_path):
    from scidiscovery.research_loop import history
    from test_configuration_updates import instance
    from test_history_handoff import finish
    root = instance(tmp_path)
    finish(root, 1, 'W', [])
    c.build_job(root, 2, 'A', [1])
    # Missing ordinary science is included, never treated as optional advice.
    assert budget.scientific_steps(root, 3) == [1, 2]
    with pytest.raises((FileNotFoundError, ValueError)):
        history.source_sequence(root, 3)
    events, _ = budget._events(root)
    cursor = dict(role='A', parents=[1], instruction='Retain original gap', evidence_return=None,
        correction_request=None, author_correction=None,
        source_refs=[dict(step=1, seal_ref=c.record_ref(root/'native-evidence/001/result-identity.json'))])
    with pytest.raises(ValueError, match='exact declared sequence'):
        budget.require_cursor_eligibility(root, cursor, 3, events)
    result = controller.closeout(root, export_only=True)
    assert result['source_cutoff'] == 1
