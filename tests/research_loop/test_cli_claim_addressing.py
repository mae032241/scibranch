"""Claim recovery preserves acquired outcomes and canonical note identities."""
from contextlib import contextmanager
from pathlib import Path

import pytest

from execution_fixtures import execution_registry, remote_registry
from test_bridge_operation_receipts import _server as _receipt_server
from test_cli_one_line_registration import _w_config
from test_execution_fact_feedback import _server
from test_mutable_run_inputs import fixed_code, live_fragment, live_terminal_code
from test_research_note_operation import _claim_server
from scidiscovery.research_loop import contracts as c, experiments as e
from scidiscovery.research_loop import instance_owner, storage_policy as storage, submission_ledger
from scidiscovery.research_loop import worker_execution_bridge as bridge


@pytest.mark.parametrize('address',['C999','../invalid'])
def test_registration_unknown_seals_original_response_with_invalid_request_address(
        tmp_path,monkeypatch,execution_registry,address):
    response_calls=bridge._response_calls
    server=_receipt_server(tmp_path,monkeypatch)
    monkeypatch.setattr(bridge,'_response_calls',response_calls)
    invocations=[]
    def unavailable(*args,**kwargs):
        invocations.append(1)
        raise RuntimeError('Registration observation unavailable')
    monkeypatch.setattr(e,'publish_registration',unavailable)
    raw=bridge._encoded(dict(submission_ref='S001',arguments=[
        'register','--call-id',address,'--artifact','artifacts/model.bin']))
    bridge._handle(server,raw)
    response=c.read(server.directory/'response.json')
    assert response['result']['status']=='unknown'
    ledger=bridge._server_ledger(server)
    row=ledger.get(1,'S001')
    assert row is not None and row['state']=='unknown'
    assert row['response']==response['result']
    assert row['call_id'] is None and row['result_ref'] is None
    assert not (Path(server.configuration['record_dir']).parent/'worker-submissions').exists()
    bridge._handle(server,raw)
    replayed=c.read(server.directory/'response.json')
    assert replayed['code']==response['code']
    assert replayed['submission_ref']==response['submission_ref']
    assert replayed['request']==response['request']
    assert {key:value for key,value in replayed['result'].items() if key!='original_attempt'}==response['result']
    assert replayed['result'].get('original_attempt')==0
    assert bridge._recover_submission(server,['resume','--submission-ref','S001'])['result']['status']=='unknown'
    assert invocations==[1]
    assert e.Records(server.configuration).calls()==[]


@pytest.mark.parametrize('receipt',['before_ack','after_ack','sealed'])
def test_note_short_handle_freezes_canonical_call_through_claim_recovery(
        live_fragment,live_terminal_code,monkeypatch,receipt):
    root,job,record=live_fragment
    terminal=live_terminal_code();config=terminal['config']
    server=_claim_server(_server(root,job,record,config))
    ledger=bridge._server_ledger(server)
    call=terminal['accepted']['call_id']
    source=server.work/'work/short-note.txt';source.write_text('Original interpretation')
    arguments=['note','--call-id','C001','--note-id','short-note','--note-file',str(source)]
    raw=bridge._encoded(dict(submission_ref='S001',arguments=arguments))
    if receipt=='before_ack':
        class Crash(BaseException):pass
        record_response=ledger.record_response
        def crash(*args,**kwargs):raise Crash()
        monkeypatch.setattr(ledger,'record_response',crash)
        with pytest.raises(Crash):bridge._handle(server,raw)
        monkeypatch.setattr(ledger,'record_response',record_response)
        assert ledger.get(job['step'],'S001')['state']=='pending'
    elif receipt=='after_ack':
        class Crash(BaseException):pass
        publish=bridge._publish
        def crash_publish(path,data):
            if Path(path)==server.directory/'response.json':raise Crash()
            return publish(path,data)
        monkeypatch.setattr(bridge,'_publish',crash_publish)
        with pytest.raises(Crash):bridge._handle(server,raw)
        monkeypatch.setattr(bridge,'_publish',publish)
        assert not (server.directory/'response.json').exists()
        assert ledger.get(job['step'],'S001')['state']=='completed'
    else:
        bridge._handle(server,raw)
        assert c.read(server.directory/'response.json')['result']['status']=='research_note_recorded'
    source.unlink()
    def forbidden(*args,**kwargs):pytest.fail('Recovery reexecuted the original note')
    monkeypatch.setattr(bridge,'_execute',forbidden)
    # A later inventory can change what C001 would address today. The original
    # request and its canonical publication retain their original binding.
    original_calls=e.Records.calls
    extra=Path(config['record_dir'])/'calls'/'000-later-inventory-entry'
    extra.mkdir()
    monkeypatch.setattr(e.Records,'calls',lambda records:[extra,*original_calls(records)])
    bridge._handle(server,raw,retained=True)
    response=c.read(server.directory/'response.json')
    assert response['code']==0 and response['result']['call_id']==call
    assert response['request']['arguments']==arguments
    row=ledger.get(job['step'],'S001')
    assert row is not None and row['state']=='completed' and row['call_id']==call
    assert row['result_ref']['kind']=='note'
    assert [item['call_id'] for item in row['result_ref']['calls']]==[call]
    assert row['result_ref']['notes'][0]['call_id']==call
    assert not (Path(config['record_dir']).parent/'worker-submissions').exists()
    assert (server.work/response['result']['note']['original']).read_text()=='Original interpretation'
    public=server.work/response['result']['note']['record']
    public.chmod(0o600);public.write_text('{}')
    bridge._handle(server,raw,retained=True)
    assert c.read(server.directory/'response.json')['result']['status']=='integrity_error'


@pytest.mark.parametrize('command',['memo','fetch'])
def test_direct_mutation_api_binds_effect_context_before_active_attempt_gate(
        tmp_path,monkeypatch,execution_registry,command):
    _,config,_=_w_config(tmp_path)
    events=[]
    @contextmanager
    def context(name):
        events.append('enter '+name)
        try:yield
        finally:events.append('exit '+name)
    monkeypatch.setattr(instance_owner,'lease_for_configuration',lambda _:context('owner'))
    monkeypatch.setattr(c,'record_writer',lambda _:context('writer'))
    monkeypatch.setattr(storage,'bind',lambda *args:context('storage'))
    def ended(config,**kwargs):
        assert events==['enter owner','enter writer','enter storage']
        assert kwargs==({'existing_outputs':True} if command=='memo' else {})
        raise e.UnsupportedExecution('Exact attempt already ended')
    monkeypatch.setattr(e,'_require_new_execution',ended)
    with pytest.raises(e.UnsupportedExecution,match='already ended'):
        if command=='memo':e.publish_memo(config,kind='next',text='Preserve original')
        else:e.fetch_container_file(config,object(),'/remote/source',tmp_path/'destination')
    assert events==['enter owner','enter writer','enter storage',
        'exit storage','exit writer','exit owner']
    assert not Path(config['record_dir']).exists()


def test_register_outside_current_task_returns_caller_error_not_integrity_error(tmp_path, monkeypatch, execution_registry):
    _, config, _ = _w_config(tmp_path)
    with pytest.raises(e.CallerError) as exc:
        e.publish_registration(config, call_id='0001-other-step-call', artifact='artifacts/model.bin')
    assert exc.value.error == 'call_outside_current_task'
    server = _receipt_server(tmp_path, monkeypatch)
    raw = bridge._encoded(dict(submission_ref='S002', arguments=[
        'register', '--call-id', '0001-other-step-call', '--artifact', 'artifacts/model.bin']))
    bridge._handle(server, raw)
    response = c.read(server.directory / 'response.json')
    assert response['code'] == 2
    assert response['result']['status'] == 'caller_error'
    assert response['result']['error'] == 'call_outside_current_task'


def test_collect_short_handle_verification_freezes_canonical_call_id(live_fragment, live_terminal_code, monkeypatch):
    root, job, record = live_fragment
    terminal = live_terminal_code()
    config = terminal['config']
    call = terminal['accepted']['call_id']
    calls = [bridge._call_evidence(config, call)]
    response = dict(code=0, result=dict(status='collected', call_id=call, outputs=[]))
    original_calls = e.Records.calls
    extra = Path(config['record_dir']) / 'calls' / '000-earlier-sorted-call'
    extra.mkdir()
    monkeypatch.setattr(e.Records, 'calls', lambda records: [extra, *original_calls(records)])
    # Must verify against the frozen canonical call_id without raising IntegrityError
    # even though C001 would now point to '000-earlier-sorted-call'.
    bridge._verify_calls(config, calls, arguments=['collect', '--call-id', 'C001'], response=response)


def test_pending_run_later_terminal_does_not_hide_latest_caller_error(live_fragment,live_terminal_code,monkeypatch):
    root,job,record=live_fragment
    terminal=live_terminal_code();config=terminal['config'];call=terminal['accepted']['call_id']
    server=_claim_server(_server(root,job,record,config))
    server.root=root
    server.ledger_path=submission_ledger.ledger_path(root)
    server.ledger=submission_ledger.SubmissionLedger(server.ledger_path)
    assert (record/'experiment-config.json').exists()
    execute=bridge._execute
    monkeypatch.setattr(bridge,'_execute',lambda *args,**kwargs:dict(code=2,
        result=dict(status='unknown',accepted=True,call_id=call)))
    bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=[
        'run','--script',terminal['accepted']['source_script']])))
    assert c.read(server.directory/'response.json')['result']['status']=='unknown'
    row=server.ledger.get(job['step'],'S001')
    assert row is not None and row['state']=='unknown' and row['call_id']==call
    assert row['result_ref']['kind']=='calls'
    assert len(row['result_ref']['calls'])==1 and row['result_ref']['calls'][0]['observation'] is None
    assert not (Path(config['record_dir']).parent/'worker-submissions').exists()
    assert not (root/'host-runtime/worker-submissions').exists()
    monkeypatch.setattr(bridge,'_execute',execute)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S002',arguments=['compile'])))
    assert c.read(server.directory/'response.json')['result']['status']=='caller_error'
    assert bridge.terminal_caller_error(root,job,record) is None
    collected=bridge._execute(server,['collect','--call-id',call])
    assert collected['code']==0 and (terminal['directory']/'execution-observation.json').exists()
    result=bridge.terminal_caller_error(root,job,record)
    assert result is not None and result['arguments']==['compile']
