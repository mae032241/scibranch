"""Backend-neutral native stop facts survive the owner, recovery and UI seams."""
import json
from pathlib import Path
import time

import pytest

from scidiscovery.research_loop import (accepted_budget, backends, budget, contracts as c, controller, execution, native,
    native_recovery, native_usage, ui_errors, ui_saved_status)
from test_actionable_control_errors import completed_node, snapshot, summary
from test_composed_execution_results import composed_registry
from test_execution_authority import prepare
from test_instance_ui import session
from test_native_transport_stall import _scene, _transport_guard


DIAGNOSTIC=dict(phase='context_report',code='turn_identity_changed',
    original_call_state='unknown',thread_bound=True,turn_bound=False)


def test_native_diagnostic_stays_typed_and_private_fields_never_become_ui_text():
    source=dict(DIAGNOSTIC,exception='/private/auth token',thread_id='private-original-id',
        next_action='resubmit everything',tools=['private tool output'])
    for backend in (backends.Codex,backends.Protocol):
        event=backend.event(None,dict(type='transport.diagnostic',diagnostic=source))
        assert event['transport_diagnostic']['next_action']=='reconcile_original_without_replay'
        public=ui_errors.native_stop_problem(event['transport_diagnostic']).markup()
        assert 'context_report' in public and 'turn_identity_changed' in public
        assert '状态未知' in public and '不要重新提交' in public
        assert 'private' not in public and 'resubmit everything' not in public
    for key,value in [('phase',[]),('code','private failure'),('original_call_state',{}),
            ('thread_bound',1),('turn_bound',None)]:
        assert native_usage.transport_diagnostic(dict(DIAGNOSTIC,**{key:value})) is None


def test_unknown_call_diagnosis_blocks_recovery_even_without_observed_activity():
    failure=dict(category='temporary',retry_after_seconds=None,not_accepted=True)
    outcome=dict(technical_diagnostic=DIAGNOSTIC,native_failure=failure,terminal_observed=False,
        stop_reason='native_failure_event',cleanup='observed_group_cleaned',thread_id=None)
    limits=native_recovery.policy({})
    used=dict(continues=0,retries=0,wait_seconds=0.)
    decision=native_recovery.decision(outcome,limits,used,session_available=False,activity_observed=False)
    assert decision['action']=='stop'
    assert decision['reason']=='automatic_recovery_original_call_unknown'
    assert decision['counters']==used
    assert not native_recovery.recoverable_source(outcome)
    assert not native_recovery.never_started(outcome)


def test_qualified_untyped_rejection_retains_existing_bounded_retry():
    outcome=dict(native_failure=dict(category='temporary',retry_after_seconds=None,not_accepted=True),
        terminal_observed=False,stop_reason='native_failure_event',
        cleanup='observed_group_cleaned',thread_id=None)
    limits=native_recovery.policy({})
    used=dict(continues=0,retries=0,wait_seconds=0.)
    decision=native_recovery.decision(outcome,limits,used,session_available=False,activity_observed=False)
    assert decision['action']=='retry' and decision['startup_retry'] is True
    assert decision['counters']==used
    assert decision['delay_seconds']==limits['initial_backoff_seconds']
    exhausted=dict(used,retries=limits['max_retries'])
    assert native_recovery.decision(outcome,limits,exhausted,session_available=False)['action']=='stop'


def test_saved_stop_and_attention_use_loaded_facts_without_reading_private_stream(tmp_path,monkeypatch):
    root,key=prepare(tmp_path,enabled=False)
    ui,cookie=session(root,key)
    record=root/'native-evidence/004'
    outcome=completed_node(returncode=1,terminal_observed=False,stop_reason='native_metadata_unavailable',
        technical_diagnostic=DIAGNOSTIC,budget_slice=dict(advance_seconds=7.25,observed_tokens=23))
    c.write(record/'native-outcome.json',outcome)
    original=(record/'native-outcome.json').read_bytes()
    # The new projection must not invoke legacy native-stream reconciliation.
    monkeypatch.setattr(c,'native_outcome',lambda *args:pytest.fail('reopened private native stream'))
    node=ui_saved_status._node(root,4,dict(role='W'))
    assert node['budget_report']==outcome['budget_slice']
    assert node['technical_diagnostic']['budgets_preserved'] is True
    assert node['technical_diagnostic']['original_records']==[
        'native-intent.json','native-outcome.json']
    rendered=str(ui._attention(ui._browser(cookie),False,snapshot(node),summary(node)))
    assert 'context_report' in rendered and 'turn_identity_changed' in rendered
    assert '不要重新提交' in rendered and '已用预算保留' in rendered
    assert '<details open>' in rendered
    assert (record/'native-outcome.json').read_bytes()==original
    ui.translation.close()


@pytest.mark.process_e2e
def test_owner_retains_neutral_process_diagnosis_usage_and_same_original(tmp_path,monkeypatch):
    root,record=_scene(tmp_path,monkeypatch,'closed')
    # Admit this exact prepared job through the real publisher while retaining
    # the original intent; acceptance does not recreate its source file.
    intent=c.read(record/'native-intent.json')
    accepted_budget.accept_native(root,1,record,intent)
    # Reuse the existing deterministic protocol-launch fixture and real owner;
    # the backend publishes a small diagnosis instead of private stderr prose.
    launcher=tmp_path/'launcher.py'
    launcher.write_text('import json,sys\njson.loads(sys.stdin.read())\n'+
        '\n'.join('print('+repr(json.dumps(event))+',flush=True)' for event in [
            dict(type='session',session_id='fixture-original'),
            dict(type='usage',usage=dict(input_tokens=19,cached_input_tokens=2,output_tokens=4)),
            dict(type='transport.diagnostic',diagnostic=DIAGNOSTIC)])+
        '\nraise SystemExit(7)\n')
    original=(record/'native-intent.json').read_bytes()
    with _transport_guard(),pytest.raises(RuntimeError,match='not a verified terminal result'):
        native.run_native(root,1)
    outcome=c.read(record/'native-outcome.json')
    assert outcome['returncode']==7 and outcome['terminal_observed'] is False
    assert outcome['thread_id']=='fixture-original'
    assert outcome['technical_diagnostic']==native_usage.transport_diagnostic(DIAGNOSTIC)
    assert c.read(record/'usage.json')==dict(input_tokens=19,cached_input_tokens=2,output_tokens=4)
    assert outcome['metering']['coverage']=='unknown'
    assert outcome['budget_slice']['advance_seconds']>=0
    assert outcome['budget_slice']['observed_tokens']==23
    assert (record/'native-intent.json').read_bytes()==original
    assert not (record/'continuations').exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('reported',[False,True])
def test_running_wall_cutoff_cleans_exact_original_before_protected_final(tmp_path,monkeypatch,reported):
    from scidiscovery.research_loop import continuation, runtime
    prepare_original=controller.prepare
    launcher_source="""import json,os,sys,time
json.loads(sys.stdin.read())
if os.environ['THIN_HWA_ROLE']!='A':
 if REPORTED:print(json.dumps(dict(type='usage',usage=dict(input_tokens=19,cached_input_tokens=2,output_tokens=4))),flush=True)
 time.sleep(60)
else:
 print(json.dumps(dict(type='session',session_id='fixture-protected-final')),flush=True)
 payload=dict(summary='Retained interrupted original',scientific_result='Original work stopped at the research wall cutoff.',limitations=['No verified scientific output from the interrupted original.'],implementation_selection=None,candidate_recommendation=None,next_action='finish',route_reason='No qualified scientific delivery.',final_coverage=[])
 print(json.dumps(dict(type='result',result=payload)),flush=True)
 print(json.dumps(dict(type='completed',usage=dict(input_tokens=11,cached_input_tokens=0,output_tokens=3))),flush=True)
"""
    def prepare_wall(*args,**kwargs):
        stamp=budget.clock_stamp()
        kwargs['wall_deadline']=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+5.)
        Path(args[3][1]).write_text('REPORTED='+repr(reported)+'\n'+launcher_source)
        return prepare_original(*args,**kwargs)
    with monkeypatch.context() as preparation:
        preparation.setattr(controller,'prepare',prepare_wall)
        root,record=_scene(tmp_path,monkeypatch,'blocked')
    original=(record/'native-intent.json').read_bytes()
    started=time.monotonic()
    with _transport_guard(),pytest.raises(RuntimeError,match='not a verified terminal result'):
        native.run_native(root,1)
    assert time.monotonic()-started<12.
    outcome=c.read(record/'native-outcome.json')
    assert budget.cleaned_wall_stop(c.settings(root),c.read(root/'jobs/001.json'),outcome)
    assert outcome['terminal_observed'] is False and outcome['metering']['coverage']=='unknown'
    assert not runtime.process_matches(c.read(record/'native-process.json'),execution.identity(root,1))
    assert (record/'native-intent.json').read_bytes()==original
    if reported:assert c.read(record/'usage.json')==dict(input_tokens=19,cached_input_tokens=2,output_tokens=4)
    def no_recovery(*args,**kwargs):pytest.fail('Cleaned wall stop must precede automatic recovery')
    with monkeypatch.context() as stopped:
        stopped.setattr(continuation,'automatic_decision',no_recovery)
        with pytest.raises(budget.NodeBudgetUnavailable,match='wall_limit'):
            native.wait_native(root,1)
    stopped=budget.stopped_report_original(root,1)
    assert stopped['step']==1 and not (record/'result-identity.json').exists()
    with _transport_guard():
        result=controller._start_budget_closeout(root,0,1,'H','wall_limit')
    assert result.get('reason')!='original_execution_unresolved',result
    assert c.read(root/'jobs/002.json')['final_only'] is True
    final_outcome=c.read(execution.record(root,2)/'native-outcome.json')
    assert final_outcome['native_started'] is True and final_outcome['final_a_completion']
    assert len(execution.records(root,1))==1 and not (record/'continuations').exists()


@pytest.mark.process_e2e
def test_running_wall_continuation_retains_predecessor_cost_for_protected_final(
        tmp_path,monkeypatch,composed_registry):
    import test_managed_execution_wait as wait_fixture
    from scidiscovery.research_loop import experiments as e
    source=wait_fixture.LAUNCHER
    marker=" else:\n  assert (app_server or fresh_wake"
    assert marker in source
    monkeypatch.setattr(wait_fixture,'LAUNCHER',source.replace(marker,
        " else:\n  time.sleep(60)\n  assert (app_server or fresh_wake",1))
    stamp=budget.clock_stamp()
    deadline=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+8.)
    root,_=wait_fixture.standard_instance(tmp_path,monkeypatch,adaptive_batches=1,wall_deadline=deadline)
    config,call=wait_fixture.stop_at_waiting(root)
    e.load(config).complete(call)
    origin=execution.origin(root,1)
    first_originals={path:path.read_bytes() for path in (
        origin/'native-intent.json',origin/'native-outcome.json',origin/'science-output.json')}
    with _transport_guard(20):result=controller.run(root)
    assert result.get('reason')!='original_execution_unresolved',result
    chain=execution.records(root,1)
    assert len(chain)==2
    last=c.read(chain[-1]/'native-intent.json')
    assert last['continuation_kind']=='execution_wake'
    outcome=c.read(chain[-1]/'native-outcome.json')
    assert budget.cleaned_wall_stop(c.settings(root),c.read(root/'jobs/001.json'),outcome)
    assert outcome['metering']['coverage']=='unknown' and outcome['terminal_observed'] is False
    stopped=budget.stopped_report_original(root,1)
    assert any(name.startswith('continuations/001/') for name in stopped['records'])
    assert c.read(root/'jobs/002.json')['final_only'] is True
    assert c.read(execution.record(root,2)/'native-outcome.json')['final_a_completion']
    assert len(e.Records(config).calls())==1
    assert {path:path.read_bytes() for path in first_originals}==first_originals
    consumption=budget._attempt_consumption
    def changed_predecessor(*args,**kwargs):
        tokens,seconds=consumption(*args,**kwargs)
        return tokens+1,seconds
    monkeypatch.setattr(budget,'_attempt_consumption',changed_predecessor)
    with pytest.raises(ValueError,match='consumed original budget'):
        budget._validate_stopped_report(root,stopped)


@pytest.mark.process_e2e
@pytest.mark.parametrize('unknown',[False,True])
def test_stopped_recovery_wait_routes_only_known_original_to_final(tmp_path,monkeypatch,composed_registry,unknown):
    """An exact same-call terminal diagnosis can close the wait without replay."""
    import test_managed_execution_wait as fixture
    source=fixture.LAUNCHER
    failure=("if role=='W':\n"
        " send(dict(method='turn/completed',params=dict(threadId=thread,turn=dict(id='turn-one',items=[],status='failed',"
        "error=dict(message='temporary capacity failure',codexErrorInfo='serverOverloaded')))))\n"
        " raise SystemExit(7)\n")
    if unknown:
        source=source.replace("if not rpc_failure:send(",
            "if role=='W':\n  send(dict(id=message['id'],error=dict(code=-32000,message='temporaryFailure: capacity_exceeded')))\n"
            "  raise SystemExit(7)\n if not rpc_failure:send(")
    else:
        source=source.replace("if role=='W':\n task=",failure+"if role=='W':\n task=")
    monkeypatch.setattr(fixture,'LAUNCHER',source)
    stamp=budget.clock_stamp()
    cutoff=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+8.)
    root,_=fixture.standard_instance(tmp_path,monkeypatch,wall_deadline=cutoff,recovery_backoff=30)
    with _transport_guard(35):
        result=controller.run(root)
    record=execution.origin(root,1)
    outcome=c.read(record/'native-outcome.json')
    assert not (record/'result-identity.json').exists()
    assert len(execution.records(root,1))==1
    if unknown:
        assert outcome['technical_diagnostic']['original_call_state']=='unknown'
        assert budget.closeout_state(root)['begin'] is None
        assert not (root/'jobs/002.json').exists()
    else:
        saved=c.read(record/'automatic-recovery.json')
        assert saved['status']=='stopped' and saved['limitation']=='wall_limit',result
        begin=budget.closeout_state(root)['begin']
        stopped=begin['stopped_original']
        assert begin['mode']=='final' and stopped['continuation_stop']['reason']=='wall_limit'
        assert stopped['records']['automatic-recovery.json']==c.record_ref(record/'automatic-recovery.json')
        assert c.read(root/'jobs/002.json')['final_only'] is True
        assert budget._validate_stopped_report(root,stopped)==stopped
