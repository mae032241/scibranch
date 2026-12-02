"""Historical call IDs cannot become current-task execution receipt proofs."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import contracts as c, experiments as e, submission_ledger
from scidiscovery.research_loop import worker_execution_bridge as bridge


CALL_COMMANDS=('query','lookup','collect','cancel','reconcile','retire')


@pytest.fixture
def server(tmp_path,monkeypatch):
    config=dict(record_dir=str(tmp_path/'current-records'),
        scope=dict(step=6,role='W'),native_attempt=dict(number=0,execution_key='current'))
    directory=tmp_path/'work/experiment';directory.mkdir(parents=True)
    ledger_path=tmp_path/'submission-ledger.sqlite'
    server=SimpleNamespace(work=tmp_path,directory=directory,ledger_path=ledger_path,configuration=config,
        client=dict(step=6,attempt=0),diagnostic=tmp_path/'bridge-diagnostic.json')
    monkeypatch.setattr(bridge,'_configuration',lambda server:config)
    return server


def _request(arguments,reference='S001'):
    return bridge._encoded(dict(submission_ref=reference,arguments=arguments))


@pytest.mark.parametrize('command,historical,inline',[
    ('query',False,False),('lookup',True,True),('collect',True,False),
    ('cancel',False,True),('reconcile',False,False),('retire',True,True),
])
def test_call_outside_current_task_is_cached_caller_error(server,tmp_path,monkeypatch,historical,command,inline):
    old='old-W002-call'
    historical_files={}
    if historical:
        directory=tmp_path/'older-records/calls'/old;directory.mkdir(parents=True)
        c.write(directory/'accepted.json',dict(call_id=old,scope=dict(step=2,role='W')))
        c.write(directory/'execution-observation.json',dict(call_id=old,status='known_success'))
        output=directory/'outer_predictions.npz';output.write_bytes(b'exact historical output')
        historical_files={path:path.read_bytes() for path in (
            directory/'accepted.json',directory/'execution-observation.json',output)}
    executions=[]
    def execute(*args,**kwargs):
        executions.append(args)
        pytest.fail('An out-of-task call operation must not invoke execution or a provider')
    monkeypatch.setattr(bridge,'_execute',execute)
    parses=[];parse=bridge._request_consumption
    def parse_request(arguments):
        parses.append(arguments)
        return parse(arguments)
    monkeypatch.setattr(bridge,'_request_consumption',parse_request)
    raw=_request([command,*([f'--call-id={old}'] if inline else ['--call-id',old])])

    bridge._handle(server,raw)

    response=c.read(server.directory/'response.json');result=response['result']
    assert response['code']==2 and result['status']=='caller_error'
    assert result['accepted'] is False and result['error']=='call_outside_current_task'
    assert result['handoff']['action']=='correct_request'
    assert result['handoff']['reason']=='execution_not_accepted'
    assert 'state' not in result and 'call_id' not in result
    assert str(tmp_path) not in json.dumps(result)
    ledger=submission_ledger.SubmissionLedger(server.ledger_path)
    original_row=ledger.get(6,'S001')
    assert original_row is not None and original_row['state']=='caller_error'
    assert original_row['call_id'] is None and original_row['result_ref'] is None
    assert not (tmp_path/'worker-submissions').exists()
    assert server.diagnostic.exists()
    published=(server.directory/'response.json').read_bytes()

    bridge._handle(server,raw)

    assert (server.directory/'response.json').read_bytes()==published
    assert ledger.get(6,'S001')==original_row
    assert len(parses)==1 and executions==[]
    assert all(path.read_bytes()==value for path,value in historical_files.items())
    assert e.Records(server.configuration).calls()==[]


@pytest.mark.parametrize('command',CALL_COMMANDS)
def test_request_id_without_current_original_does_not_create_a_proof(server,command):
    request=dict(arguments=[command,'--call-id','old-W002-call'])
    response=dict(code=2,result=dict(status='caller_error',note='Use the current task.'))
    assert bridge._response_calls(server,request,response,set())==[]


@pytest.mark.parametrize('options',[
    [],['--call-id'],['--call-id','old-W002-call','--metadata'],
    ['--call-id','old-W002-call','--','script-tail'],['--call-id',None],
])
def test_invalid_call_arguments_are_parser_caller_errors(server,monkeypatch,options):
    # All six commands register the same required --call-id parser option.
    command='collect'
    monkeypatch.setattr(bridge,'_execute',lambda *args,**kwargs:pytest.fail('Invalid call arguments cannot execute'))

    bridge._handle(server,_request([command,*options]))

    response=c.read(server.directory/'response.json');result=response['result']
    assert response['code']==2 and result['status']=='caller_error'
    assert result['accepted'] is False and result['error']=='invalid_arguments'
    assert result['handoff']['action']=='correct_request'
    row=submission_ledger.SubmissionLedger(server.ledger_path).get(6,'S001')
    assert row is not None and row['state']=='caller_error'
    assert row['call_id'] is None and row['result_ref'] is None
    assert not (server.ledger_path.parent/'worker-submissions').exists()
    assert server.diagnostic.exists()
    assert str(server.diagnostic.parent) not in json.dumps(result)


@pytest.mark.parametrize('command',CALL_COMMANDS)
def test_scope_uses_the_parser_selected_call_id(server,monkeypatch,command):
    call_id='current-accepted-call';_accepted(server,call_id)
    monkeypatch.setattr(bridge,'_execute',lambda *args,**kwargs:pytest.fail('The final selected call is outside this task'))

    bridge._handle(server,_request([command,'--call-id',call_id,'--call-id=old-W002-call']))

    result=c.read(server.directory/'response.json')['result']
    assert result['status']=='caller_error' and result['error']=='call_outside_current_task'
    assert result['handoff']['action']=='correct_request'
    row=submission_ledger.SubmissionLedger(server.ledger_path).get(6,'S001')
    assert row is not None and row['state']=='caller_error'
    assert row['call_id'] is None and row['result_ref'] is None
    assert not (server.ledger_path.parent/'worker-submissions').exists()


def _accepted(server,call_id):
    directory=Path(server.configuration['record_dir'])/'calls'/call_id
    directory.mkdir(parents=True)
    script=directory/'script.py';script.write_text('print("original")\n')
    accepted=dict(call_id=call_id,scope=server.configuration['scope'],
        parent=dict(candidate_id=None),interface={},script=e.proof(script),snapshot_files=[])
    c.write(directory/'accepted.json',accepted)
    return directory,accepted


@pytest.mark.parametrize('command',CALL_COMMANDS)
def test_current_corrupt_original_is_not_a_scope_caller_error(server,monkeypatch,command):
    call_id='current-accepted-call';directory,_=_accepted(server,call_id)
    (directory/'accepted.json').write_bytes(b'{')
    executions=[]
    def execute(server,arguments,**kwargs):
        executions.append(arguments)
        e.Records(server.configuration).accepted(call_id)
        pytest.fail('Corrupt originals cannot reach an execution provider')
    monkeypatch.setattr(bridge,'_execute',execute)

    bridge._handle(server,_request([command,f'--call-id={call_id}']))

    response=c.read(server.directory/'response.json');result=response['result']
    assert response['code']==3 and result['status']=='integrity_error'
    assert result.get('error')!='call_outside_current_task' and result.get('accepted') is not False
    assert executions==[[command,f'--call-id={call_id}']]
    assert (directory/'accepted.json').read_bytes()==b'{'


@pytest.mark.parametrize('command',CALL_COMMANDS)
def test_changed_current_accepted_original_remains_integrity_error(server,monkeypatch,command):
    call_id='current-accepted-call';directory,accepted=_accepted(server,call_id)
    raw=_request([command,'--call-id',call_id])
    ledger=submission_ledger.SubmissionLedger(server.ledger_path)
    config_sha256=submission_ledger.canonical_sha256(server.configuration)
    created,_=ledger.reserve(6,'S001',attempt=0,command=command,request_bytes=raw,config_sha256=config_sha256)
    assert created
    original_row=ledger.record_response(6,'S001',state='unknown',response_code=2,
        response_json=submission_ledger._dumps_json(dict(status='unknown',accepted=True,call_id=call_id)),
        call_id=call_id,
        result_ref=dict(kind='calls',calls=[bridge._call_evidence(server.configuration,call_id)]))
    c.write(directory/'accepted.json',dict(accepted,scope=dict(step=2,role='W')))
    monkeypatch.setattr(bridge,'_execute',lambda *args,**kwargs:pytest.fail('A retained claim must not execute again'))

    bridge._handle(server,raw)

    response=c.read(server.directory/'response.json')
    assert response['code']==3 and response['result']['status']=='integrity_error'
    assert ledger.get(6,'S001')==original_row
    assert not (server.ledger_path.parent/'worker-submissions').exists()


@pytest.mark.parametrize('command',CALL_COMMANDS)
def test_current_accepted_unknown_stays_unknown_and_is_not_reexecuted(server,monkeypatch,command):
    call_id='current-accepted-call';_accepted(server,call_id)
    # This fixture has no scientific output/control split; the real receipt and
    # original-byte validators still own acceptance and script integrity.
    monkeypatch.setattr(e,'_observation_file_roles',lambda *args,**kwargs:([],set()))
    executions=[]
    def execute(server,arguments,**kwargs):
        executions.append(arguments)
        return dict(code=2,result=dict(status='unknown',accepted=True,call_id=call_id))
    monkeypatch.setattr(bridge,'_execute',execute)
    raw=_request([command,'--call-id',call_id])

    bridge._handle(server,raw)
    assert c.read(server.directory/'response.json')['result']['status']=='unknown'
    bridge._handle(server,raw)

    result=c.read(server.directory/'response.json')['result']
    assert result['status']=='unknown' and result['call_id']==call_id
    assert len(executions)==1


@pytest.mark.parametrize('command',CALL_COMMANDS)
def test_retained_unfinished_call_claim_stays_unknown(server,monkeypatch,command):
    monkeypatch.setattr(bridge,'_execute',lambda *args,**kwargs:pytest.fail('Retained requests cannot execute'))
    raw=_request([command,'--call-id','old-W002-call'])

    bridge._handle(server,raw,retained=True)

    result=c.read(server.directory/'response.json')['result']
    assert result['status']=='unknown'
    row=submission_ledger.SubmissionLedger(server.ledger_path).get(6,'S001')
    assert row is not None and row['state']=='unknown'
    assert row['call_id'] is None and row['result_ref'] is None
    assert not (server.ledger_path.parent/'worker-submissions').exists()


@pytest.fixture
def unknown_preparation(server,monkeypatch):
    call_id='unresolved-preparation-call';executions=[]
    server.configuration['execution_interface']=dict(executor='fixture:command')
    def execute(server,arguments,**kwargs):
        executions.append(arguments)
        assert arguments[0]=='run'
        kwargs['ledger_context'].bind_call(call_id)
        return dict(code=2,result=dict(status='unknown',call_id=call_id))
    monkeypatch.setattr(bridge,'_execute',execute)
    raw=_request(['run','--script','work/script.py'])
    return SimpleNamespace(call_id=call_id,raw=raw,executions=executions)


def test_unaccepted_unknown_preparation_retains_original_call_and_does_not_reexecute(server,unknown_preparation):
    scene=unknown_preparation

    bridge._handle(server,scene.raw)
    first=c.read(server.directory/'response.json')['result']
    bridge._handle(server,scene.raw)

    result=c.read(server.directory/'response.json')['result']
    assert first['status']==result['status']=='unknown'
    assert first['call_id']==result['call_id']==scene.call_id
    row=submission_ledger.SubmissionLedger(server.ledger_path).get(6,'S001')
    assert row is not None and row['state']=='unknown' and row['call_id']==scene.call_id
    assert row['result_ref']==dict(kind='bound_call',call_id=scene.call_id,
        submission_ref='S001',origin_attempt=0)
    assert not (server.ledger_path.parent/'worker-submissions').exists()
    assert len(scene.executions)==1 and e.Records(server.configuration).calls()==[]


def test_new_query_preserves_an_unknown_bound_preparation(server,unknown_preparation,monkeypatch):
    scene=unknown_preparation
    bridge._handle(server,scene.raw)
    ledger=submission_ledger.SubmissionLedger(server.ledger_path)
    original_row=ledger.get(6,'S001')
    assert original_row is not None and original_row['state']=='unknown'
    bound_ref=dict(kind='bound_call',call_id=scene.call_id,submission_ref='S001',origin_attempt=0)
    assert original_row['result_ref']==bound_ref
    lookups=[];bound_response=bridge._bound_call_response
    def observe(ledger,row,config,**kwargs):
        lookups.append((row['submission_ref'],kwargs.get('read_only')))
        return bound_response(ledger,row,config,**kwargs)
    monkeypatch.setattr(bridge,'_bound_call_response',observe)

    bridge._handle(server,_request(['query',f'--call-id={scene.call_id}'],reference='S002'))

    result=c.read(server.directory/'response.json')['result']
    assert result['status']=='unknown' and result['call_id']==scene.call_id
    assert result.get('accepted') is not True and 'state' not in result
    assert lookups==[('S001',True)]
    assert ledger.get(6,'S001')==original_row
    preserved=original_row['response']
    assert preserved['status']=='unknown' and preserved['call_id']==scene.call_id
    second_row=ledger.get(6,'S002')
    assert second_row is not None and second_row['state']=='unknown'
    assert second_row['call_id']==scene.call_id and second_row['result_ref']==bound_ref
    assert second_row['submission_seq']>original_row['submission_seq']
    assert not (server.ledger_path.parent/'worker-submissions').exists()
    assert len(scene.executions)==1 and e.Records(server.configuration).calls()==[]

    bridge._handle(server,scene.raw)
    restored=c.read(server.directory/'response.json')['result']
    assert restored['status']=='unknown' and restored['call_id']==scene.call_id
    assert len(scene.executions)==1
    bridge._handle(server,_request(['query',f'--call-id={scene.call_id}'],reference='S002'))
    assert c.read(server.directory/'response.json')['result']['status']=='unknown'
    assert ledger.get(6,'S001')==original_row and ledger.get(6,'S002')==second_row
    assert len(scene.executions)==1 and e.Records(server.configuration).calls()==[]


def test_refused_collect_preserves_existing_historical_implementation_read(server,tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_budget, accepted_prefix, handoff_state, history, originals
    old='old-W002-call';older=tmp_path/'older-node/artifacts';older.mkdir(parents=True)
    materials=[]
    for number in range(7):
        path=older/f'{number:03d}.txt';path.write_text(f'original material {number}\n')
        materials.append(dict(path=f'inputs/parents/002/artifacts/{path.name}',source=str(path),
            **{key:value for key,value in e.proof(path).items() if key!='path'}))
    output=older/'outer_predictions.npz';output.write_bytes(b'exact historical array original')
    materials.append(dict(path=f'inputs/parents/002/artifacts/experiments/{old}/artifacts/{output.name}',
        source=str(output),**{key:value for key,value in e.proof(output).items() if key!='path'}))
    seal=dict(materials=materials);receipt=dict(seal_ref='accepted-W002-seal')
    owner=originals.NodeSource(origin_identity={},step=2,original_root=str(tmp_path),storage_root=tmp_path)
    from types import SimpleNamespace
    head=SimpleNamespace(base=dict(frozen='accepted settings'))
    facts=dict(owner=owner);loads=[];head_reads=[]
    def load_head(root):
        assert root==tmp_path
        head_reads.append(root)
        return head
    def member(root,receipts,step):
        assert root==tmp_path and receipts==['frozen-prefix'] and step==2
        return receipt
    def source_facts(root,step,*,head,base):
        assert root==tmp_path and step==2 and base is head.base
        loads.append(step)
        return facts
    monkeypatch.setattr(accepted_budget,'read',load_head)
    monkeypatch.setattr(accepted_prefix,'member',member)
    monkeypatch.setattr(handoff_state,'source_facts',source_facts)
    monkeypatch.setattr(handoff_state,'source_from_facts',
        lambda selected:(dict(role='W',step=2),None,seal,receipt['seal_ref']))
    monkeypatch.setattr(bridge,'_execute',lambda *args,**kwargs:pytest.fail('Historical reading cannot execute a call'))

    bridge._handle(server,_request(['collect','--call-id',old]))
    assert c.read(server.directory/'response.json')['result']['status']=='caller_error'
    material=history.resolve_implementation(tmp_path,'W002-I008',['frozen-prefix'])

    assert material['path']==materials[-1]['path'] and Path(material['source'])==output
    assert Path(material['source']).read_bytes()==b'exact historical array original'
    assert head_reads==[tmp_path] and loads==[2] and e.Records(server.configuration).calls()==[]
