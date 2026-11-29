"""Cached CLI acknowledgements retain their own immutable operation originals."""
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from execution_fixtures import execution_registry
from test_cli_one_line_registration import _w_config
from scidiscovery.research_loop import contracts as c, experiment_client, experiments as e
from scidiscovery.research_loop import worker_execution_bridge as bridge


def _server(tmp_path,monkeypatch):
    work,config,config_path=_w_config(tmp_path)
    config['native_attempt']=dict(number=0)
    record=tmp_path/'host-record'
    record.mkdir()
    claims=tmp_path/'claims'
    claims.mkdir()
    directory=work/'work/experiment'
    directory.mkdir()
    server=SimpleNamespace(configuration=config,config_path=config_path,work=work,record=record,
        claims=claims,directory=directory,client=dict(step=1,attempt=0),environment={},
        stop=threading.Event(),launch=lambda *args:None,diagnostic_clean=lambda value,limit:value)
    monkeypatch.setattr(bridge,'_configuration',lambda _:config)
    monkeypatch.setattr(bridge,'_bridge_deadline',lambda *args:None)
    monkeypatch.setattr(experiment_client,'root_for_configuration',lambda *args,**kwargs:None)
    monkeypatch.setattr(bridge,'_response_calls',lambda *args:[])
    monkeypatch.setattr(bridge,'_publish_diagnostic',lambda *args:None)
    return server


@pytest.mark.parametrize('command,relative,status',[
    ('register','calls/original/completed.json','registered'),
    ('register','calls/original/registrations/0001.json','registered'),
    ('memo','memos/M001.json','memo_recorded'),
    ('fetch','fetches/0001.json','fetched'),
    ('research-declare','research/000001.json','research_declared'),
])
@pytest.mark.parametrize('damage',['missing','same_size_changed','receipt_field_removed','receipt_null'])
def test_handle_and_resume_verify_operation_original_without_reexecution(
        tmp_path,monkeypatch,execution_registry,command,relative,status,damage):
    server=_server(tmp_path,monkeypatch)
    original=tmp_path/'private-originals'/relative
    original.parent.mkdir(parents=True)
    original.write_bytes(b'exact immutable receipt')
    invocations=[]
    def main(arguments):
        invocations.append(arguments)
        e._operation_receipt(command,original)
        print(json.dumps(dict(status=status)))
        return 0
    monkeypatch.setattr(e,'main',main)
    request=dict(submission_ref='S001',arguments=[command])
    raw=bridge._encoded(request)
    bridge._handle(server,raw)
    public=c.read(server.directory/'response.json')
    assert public['code']==0 and public['result']['status']==status
    assert str(original) not in json.dumps(public)
    binding=c.read(server.claims/'S001/binding.json')
    outcome=c.read(server.claims/'S001/outcome.json')
    assert binding['proof_version']==2
    assert outcome['receipts']==[dict(command=command,original=e.proof(original))]
    bridge._handle(server,raw)
    assert c.read(server.directory/'response.json')['code']==0
    assert bridge._recover_submission(server,['resume','--submission-ref','S001'])['result']['status']==status
    if damage=='receipt_field_removed':
        outcome.pop('receipts')
        c.write(server.claims/'S001/outcome.json',outcome)
    elif damage=='receipt_null':
        outcome['receipts']=None
        c.write(server.claims/'S001/outcome.json',outcome)
        original.unlink()
    elif damage=='missing':
        original.unlink()
    else:
        original.write_bytes(b'other immutable receipt')
        assert original.stat().st_size==len(b'exact immutable receipt')
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server,['resume','--submission-ref','S001'])
    bridge._handle(server,raw)
    assert c.read(server.directory/'response.json')['result']['status']=='integrity_error'
    assert len(invocations)==1


def test_resume_of_resume_keeps_receipt_and_ignores_writable_fetch_destination(
        tmp_path,monkeypatch,execution_registry):
    server=_server(tmp_path,monkeypatch)
    receipt=tmp_path/'private-fetch-receipt.json'
    receipt.write_text('immutable host provenance')
    destination=server.work/'code/imported.py'
    destination.write_text('initial imported code')
    def main(arguments):
        e._operation_receipt('fetch',receipt)
        print(json.dumps(dict(status='fetched',path='code/imported.py')))
        return 0
    monkeypatch.setattr(e,'main',main)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=['fetch'])))
    destination.write_text('ordinary W edits after importing')
    bridge._handle(server,bridge._encoded(dict(submission_ref='S002',
        arguments=['resume','--submission-ref','S001'])))
    assert c.read(server.directory/'response.json')['result']['status']=='fetched'
    receipt.unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server,['resume','--submission-ref','S002'])


@pytest.mark.parametrize('base',[True,False])
def test_registration_producer_reports_exact_completed_or_sidecar_original(tmp_path,monkeypatch,base):
    directory=tmp_path/'calls/original'
    directory.mkdir(parents=True)
    output=directory/'model.bin'
    output.write_bytes(b'model')
    scope=dict(role='W',step=1)
    declaration=dict(artifact='artifacts/model.bin')
    completed=dict(call_id='original',scope=scope,status='known_success',
        outputs=[dict(e.proof(output),name='model.bin')],result=dict(status='available',metrics=[],
            outputs=[dict(path='artifacts/model.bin')],candidates=[declaration] if base else []))
    c.write(directory/'completed.json',completed)
    class Records:
        def __init__(self,config):self.root=tmp_path
        def calls(self):return [directory]
        def lease(self):return nullcontext()
        def accepted(self,call):return dict(call_id='original',scope=scope,
            interface=dict(result_protocol=e.LOCAL_RESULT_PROTOCOL))
        def directory(self,call):return directory
    monkeypatch.setattr(e,'Records',Records)
    monkeypatch.setattr(e,'_require_new_execution',lambda *args,**kwargs:None)
    receipts=[]
    config=dict(scope=scope,record_dir=str(tmp_path))
    with e.operation_receipt_reporter(lambda command,path:receipts.append((command,path))):
        result=e.publish_registration.__wrapped__(config,call_id='original',artifact='artifacts/model.bin')
        repeated=e.publish_registration.__wrapped__(config,call_id='original',artifact='artifacts/model.bin')
    expected=directory/('completed.json' if base else 'registrations/0001.json')
    assert receipts==[('register',expected),('register',expected)]
    assert result['candidate_id']==repeated['candidate_id']
    assert str(expected) not in json.dumps(result)


def test_memo_and_fetch_producers_report_host_originals(tmp_path,monkeypatch,execution_registry):
    work,config,_=_w_config(tmp_path)
    monkeypatch.setattr(experiment_client,'load_client_facts',lambda _:dict(work=work))
    receipts=[]
    class Adapter:
        def fetch_file(self,source,destination):
            destination.write_bytes(b'imported code')
            return dict(source=source,path=str(destination),size_bytes=13,
                sha256=hashlib.sha256(b'imported code').hexdigest())
    with e.operation_receipt_reporter(lambda command,path:receipts.append((command,path))):
        first=e.publish_memo(config,kind='next',text='Inspect another bounded measurement')
        second=e.publish_memo(config,kind='next',text='Preserve the unresolved question')
        fetched=e.fetch_container_file(config,Adapter(),'/remote/original.py',work/'code/imported.py')
    records=Path(config['record_dir'])
    assert receipts==[('memo',records/'memos/M001.json'),('memo',records/'memos/M002.json'),
        ('fetch',records/'fetches/0001.json')]
    assert first['memo_id']=='M001' and second['memo_id']=='M002'
    assert str(records) not in json.dumps([first,second,fetched])
    (work/'code/imported.py').write_text('later editable working source')
    assert c.read(receipts[-1][1])['sha256']==hashlib.sha256(b'imported code').hexdigest()


def test_old_frozen_claim_without_receipt_version_keeps_legacy_shape(tmp_path,monkeypatch,execution_registry):
    server=_server(tmp_path,monkeypatch)
    def main(arguments):
        print(json.dumps(dict(status='described')))
        return 0
    monkeypatch.setattr(e,'main',main)
    assert set(bridge._execute(server,['describe']))=={'code','result'}
    raw=bridge._encoded(dict(submission_ref='S001',arguments=['describe']))
    bridge._handle(server,raw)
    claim=server.claims/'S001'
    binding=c.read(claim/'binding.json')
    binding.pop('proof_version')
    c.write(claim/'binding.json',binding)
    outcome=c.read(claim/'outcome.json')
    outcome.pop('receipts')
    outcome['submission']=e.proof(claim/'binding.json')
    c.write(claim/'outcome.json',outcome)
    assert bridge._recover_submission(server,['resume','--submission-ref','S001'])['result']['status']=='described'
    bridge._handle(server,raw)
    assert c.read(server.directory/'response.json')['result']['status']=='described'


@pytest.mark.parametrize('command,status',[('research-declare','research_declared'),('compile','compiled')])
def test_v1_metadata_without_new_proof_keeps_legacy_rules_through_resume_chain(tmp_path,monkeypatch,execution_registry,command,status):
    server=_server(tmp_path,monkeypatch)
    claim=server.claims/'S001';claim.mkdir()
    request=dict(submission_ref='S001',arguments=[command])
    bridge._publish(claim/'submit.json',bridge._encoded(request))
    c.write(claim/'binding.json',dict(step=1,attempt=0,configuration=server.configuration,
        retained_at_start=False,submission=e.proof(claim/'submit.json'),proof_version=1))
    response=dict(code=0,result=dict(status=status),submission_ref='S001',request=request)
    bridge._publish(claim/'response.json',bridge._encoded(response))
    c.write(claim/'outcome.json',dict(submission=e.proof(claim/'binding.json'),
        response=e.proof(claim/'response.json'),calls=[],receipts=[]))
    monkeypatch.setattr(e,'main',lambda *args:pytest.fail('Legacy operation was redispatched'))
    for source,target in [('S001','S002'),('S002','S003')]:
        bridge._handle(server,bridge._encoded(dict(submission_ref=target,arguments=['resume','--submission-ref',source])))
        assert c.read(server.directory/'response.json')['result']['status']==status
        assert c.read(server.claims/target/'outcome.json')['receipt_version']==1
    server.client['attempt']=1;server.configuration['native_attempt']['number']=1
    for source,target in [('S003','S004'),('S004','S005')]:
        bridge._handle(server,bridge._encoded(dict(submission_ref=target,arguments=['resume','--submission-ref',source])))
        result=c.read(server.directory/'response.json')['result']
        assert result['status']=='unknown'
        assert result['recovery']['attempt']==0 and result['recovery']['current_attempt_match'] is False
        assert result['recovery']['original_call_bound'] is False and result['recovery']['same_turn_wait'] is False


def test_standalone_compile_without_worker_receipt_does_not_gain_cross_attempt_metadata_authority(tmp_path,monkeypatch,execution_registry):
    server=_server(tmp_path,monkeypatch)
    assert server.configuration.get('worker_view_version')!=1
    def main(args):print(json.dumps(dict(status='compiled',path='standalone.json')));return 0
    monkeypatch.setattr(e,'main',main)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=['compile'])))
    assert c.read(server.directory/'response.json')['result']['status']=='compiled'
    server.client['attempt']=1;server.configuration['native_attempt']['number']=1
    assert bridge._recover_submission(server,['resume','--submission-ref','S001'])['result']['status']=='unknown'


@pytest.mark.parametrize('command,status,field,value', [
    ('memo', 'memo_recorded', 'memo_id', 'M001'),
    ('fetch', 'fetched', 'path', 'code/imported.py'),
    ('register', 'registered', 'candidate_id', 'local-original'),
    ('research-declare', 'research_declared', 'mechanism_ref', 'w001.original'),
])
def test_new_attempt_can_read_completed_metadata_without_a_call_to_reconcile(
        tmp_path, monkeypatch, execution_registry, command, status, field, value):
    server = _server(tmp_path, monkeypatch)
    receipt = tmp_path / 'immutable-metadata.json'
    receipt.write_text('immutable operation original')
    executions = []

    def main(args):
        executions.append(args)
        e._operation_receipt(command, receipt)
        print(json.dumps({'status': status, field: value}))
        return 0

    monkeypatch.setattr(e, 'main', main)
    def send(reference, arguments):
        bridge._handle(server, bridge._encoded(dict(submission_ref=reference, arguments=arguments)))
        return c.read(server.directory / 'response.json')

    assert send('S001', [command])['code'] == 0
    server.client['attempt'] = 1
    server.configuration['native_attempt']['number'] = 1
    for source, destination in [('S001', 'S002'), ('S002', 'S003')]:
        reply = send(destination, ['resume', '--submission-ref', source])
        assert reply['code'] == 0
        result = reply['result']
        assert (result['status'], result[field]) == (status, value)
        assert result.get('handoff') is None
        assert result['recovery'] == dict(submission_ref=source, attempt=0,
            current_attempt_match=False, original_call_bound=False, same_turn_wait=False)
        assert str(receipt) not in json.dumps(reply)
    receipt.unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S003'])
    assert len(executions) == 1


def test_registered_receipt_stays_complete_without_observation_across_attempts(
        tmp_path,monkeypatch,execution_registry):
    server=_server(tmp_path,monkeypatch)
    directory=Path(server.configuration['record_dir'])/'calls/original'
    directory.mkdir(parents=True)
    script=directory/'source.py';script.write_text('print("original")')
    accepted=dict(call_id='original',scope=server.configuration['scope'],
        script=e.proof(script),interface={},snapshot_files=[])
    c.write(directory/'accepted.json',accepted)
    c.write(directory/'completed.json',dict(call_id='original',scope=accepted['scope']))
    receipt=directory/'registration.json';c.write(receipt,dict(artifact='artifacts/model.bin'))
    class Records:
        def __init__(self,config):self.root=Path(config['record_dir'])
        def calls(self):return [directory]
        def directory(self,call):assert call=='original';return directory
        def accepted(self,call):return accepted
        def external(self,call):return None
    monkeypatch.setattr(e,'Records',Records)
    monkeypatch.setattr(e,'_observation_file_roles',lambda *args,**kwargs:([],[]))
    monkeypatch.setattr(bridge,'_response_calls',lambda *args:[bridge._call_evidence(server.configuration,'original')])
    def main(args):
        e._operation_receipt('register',receipt)
        print(json.dumps(dict(status='registered',call_id='original',candidate_id='candidate')))
        return 0
    monkeypatch.setattr(e,'main',main)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=[
        'register','--call-id','original','--artifact','artifacts/model.bin'])))
    assert c.read(server.directory/'response.json')['result']['status']=='registered'
    server.client['attempt']=1;server.configuration['native_attempt']['number']=1
    for source,target in [('S001','S002'),('S002','S003')]:
        bridge._handle(server,bridge._encoded(dict(submission_ref=target,
            arguments=['resume','--submission-ref',source])))
        result=c.read(server.directory/'response.json')['result']
        assert result['status']=='registered' and 'handoff' not in result
        assert result['recovery']==dict(submission_ref=source,attempt=0,
            current_attempt_match=False,original_call_bound=False,same_turn_wait=False)


@pytest.mark.parametrize('command',['memo','research-declare'])
@pytest.mark.parametrize('crash_point',['before_ack','after_ack'])
def test_metadata_commit_recovers_exact_claim_without_reexecution_or_content_dedup(
        tmp_path,monkeypatch,execution_registry,command,crash_point):
    server=_server(tmp_path,monkeypatch)
    arguments=(['memo','--kind','next','--text','Inspect bounded evidence'] if command=='memo'
        else ['research-declare','--declare','first','--question','Inspect bounded evidence'])
    class Crash(BaseException):pass
    published=e._metadata_published
    def crash(name,path,result):
        if crash_point=='after_ack':published(name,path,result)
        raise Crash()
    monkeypatch.setattr(e,'_metadata_published',crash)
    raw=bridge._encoded(dict(submission_ref='S001',arguments=arguments))
    with pytest.raises(Crash):bridge._handle(server,raw)
    monkeypatch.setattr(e,'_metadata_published',published)
    original_main=e.main
    monkeypatch.setattr(e,'main',lambda *args:pytest.fail('Recovered metadata was redispatched'))
    server.client['attempt']=1;server.configuration['native_attempt']['number']=1
    bridge._handle(server,bridge._encoded(dict(submission_ref='S002',
        arguments=['resume','--submission-ref','S001'])))
    reply=c.read(server.directory/'response.json')
    assert reply['code']==0,reply
    assert reply['result']['status']==('memo_recorded' if command=='memo' else 'research_declared')
    assert reply['result']['recovery']['current_attempt_match'] is False
    assert reply['result']['recovery']['original_call_bound'] is False
    assert 'handoff' not in reply['result'] and str(tmp_path) not in json.dumps(reply)
    monkeypatch.setattr(e,'main',original_main)
    if command=='memo':
        # A new claim with identical content is a separate authored memo.
        bridge._handle(server,bridge._encoded(dict(submission_ref='S003',arguments=arguments)))
        assert c.read(server.directory/'response.json')['result']['memo_id']=='M002'
    else:
        assert c.read(Path(server.configuration['record_dir'])/'research.json')['revision']==1


def test_new_declaration_reconciles_orphan_revision_before_advancing(tmp_path,monkeypatch,execution_registry):
    from scidiscovery.research_loop import worker_research
    _,config,_=_w_config(tmp_path)
    previous=worker_research.initial(config)
    first=worker_research.declare(config,previous,dict(declarations=[
        dict(action='declare',mechanism_ref='w001.first',question='First measurement')]))
    write=c.write
    def fail_head(path,value):
        if Path(path).name=='research.json':raise OSError('Crash before head update')
        return write(path,value)
    monkeypatch.setattr(c,'write',fail_head)
    with pytest.raises(OSError):worker_research.publish(config,previous,first)
    monkeypatch.setattr(c,'write',write)
    recovered=worker_research.load(config,recover=True)
    second=worker_research.declare(config,recovered,dict(declarations=[
        dict(action='declare',mechanism_ref='w001.second',question='Different measurement')]))
    worker_research.publish(config,recovered,second)
    assert worker_research.load(config)['revision']==2
    assert set(second['mechanisms'])=={'w001.first','w001.second'}


@pytest.mark.parametrize('damaged',['package','client','public'])
def test_compiled_metadata_replay_verifies_originals_across_attempts(tmp_path,monkeypatch,execution_registry,damaged):
    server=_server(tmp_path,monkeypatch)
    server.configuration['worker_view_version']=1
    package=tmp_path/'package.json';c.write(package,dict(version=1))
    client=tmp_path/'client.json';c.write(client,dict(implementation_ref='I001'))
    public=server.work/'code/client.json';c.write(public,dict(implementation_ref='I001'))
    originals=dict(package=package,client=client,public=public)
    receipt=tmp_path/'publication.json';c.write(receipt,{key:e.proof(path) for key,path in originals.items()})
    def main(args):
        e._operation_receipt('compile',receipt)
        print(json.dumps(dict(status='compiled',path='artifacts/implementation.json')))
        return 0
    monkeypatch.setattr(e,'main',main)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=['compile'])))
    server.client['attempt']=1;server.configuration['native_attempt']['number']=1
    response=bridge._recover_submission(server,['resume','--submission-ref','S001'])
    assert response['result']['status']=='compiled' and 'handoff' not in response['result']
    originals[damaged].unlink()
    with pytest.raises(e.IntegrityError):bridge._recover_submission(server,['resume','--submission-ref','S001'])


def test_unpublished_memo_intent_cannot_adopt_later_identical_operation(tmp_path,monkeypatch,execution_registry):
    server=_server(tmp_path,monkeypatch)
    arguments=['memo','--kind','next','--text','Same authored statement']
    class Crash(BaseException):pass
    link=e.os.link
    def crash(source,destination,**kwargs):
        if Path(destination).parent.name=='memos':raise Crash()
        return link(source,destination,**kwargs)
    monkeypatch.setattr(e.os,'link',crash)
    with pytest.raises(Crash):
        bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=arguments)))
    monkeypatch.setattr(e.os,'link',link)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S002',arguments=arguments)))
    assert c.read(server.directory/'response.json')['result']['memo_id']=='M001'
    bridge._handle(server,bridge._encoded(dict(submission_ref='S003',arguments=['resume','--submission-ref','S001'])))
    assert c.read(server.directory/'response.json')['result']['status']=='integrity_error'


def test_cross_attempt_declaration_receipt_does_not_repair_scientific_head(tmp_path,monkeypatch,execution_registry):
    server=_server(tmp_path,monkeypatch)
    arguments=['research-declare','--declare','first','--question','First measurement']
    class Crash(BaseException):pass
    write=c.write
    def crash(path,value):
        if Path(path).name=='research.json':raise Crash()
        return write(path,value)
    monkeypatch.setattr(c,'write',crash)
    with pytest.raises(Crash):bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=arguments)))
    monkeypatch.setattr(c,'write',write)
    server.client['attempt']=1;server.configuration['native_attempt']['number']=1
    bridge._handle(server,bridge._encoded(dict(submission_ref='S002',arguments=['resume','--submission-ref','S001'])))
    assert c.read(server.directory/'response.json')['result']['status']=='research_declared'
    head=Path(server.configuration['record_dir'])/'research.json'
    assert not head.exists()
    bridge._handle(server,bridge._encoded(dict(submission_ref='S003',arguments=[
        'research-declare','--declare','second','--question','Second measurement'])))
    assert c.read(server.directory/'response.json')['result']['research']['revision']==2
    assert c.read(head)['revision']==2


@pytest.mark.parametrize('existing',[True,False])
def test_registration_commit_before_ack_recovers_exact_original(tmp_path,monkeypatch,execution_registry,existing):
    server=_server(tmp_path,monkeypatch)
    directory=Path(server.configuration['record_dir'])/'calls/original'
    directory.mkdir(parents=True)
    output=directory/'model.bin';output.write_bytes(b'model')
    scope=server.configuration['scope'];declaration=dict(artifact='artifacts/model.bin')
    c.write(directory/'completed.json',dict(call_id='original',scope=scope,status='known_success',
        outputs=[dict(e.proof(output),name='model.bin')],result=dict(status='available',metrics=[],
            outputs=[dict(path='artifacts/model.bin')],candidates=[declaration] if existing else [])))
    class Records:
        def __init__(self,config):self.root=Path(config['record_dir'])
        def calls(self):return [directory]
        def lease(self):return nullcontext()
        def directory(self,call):return directory
        def accepted(self,call):return dict(call_id='original',scope=scope,
            interface=dict(result_protocol=e.LOCAL_RESULT_PROTOCOL))
    monkeypatch.setattr(e,'Records',Records)
    monkeypatch.setattr(e,'_require_new_execution',lambda *args,**kwargs:None)
    def main(args):
        result=e.publish_registration.__wrapped__(server.configuration,
            call_id='original',artifact='artifacts/model.bin')
        print(json.dumps(result));return 0
    monkeypatch.setattr(e,'main',main)
    class Crash(BaseException):pass
    published=e._metadata_published
    monkeypatch.setattr(e,'_metadata_published',lambda *args:(_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=[
            'register','--call-id','original','--artifact','artifacts/model.bin'])))
    monkeypatch.setattr(e,'_metadata_published',published)
    monkeypatch.setattr(e,'main',lambda *args:pytest.fail('Registration was redispatched'))
    bridge._handle(server,bridge._encoded(dict(submission_ref='S002',arguments=['resume','--submission-ref','S001'])))
    result=c.read(server.directory/'response.json')['result']
    assert result['status']=='registered' and result['call_id']=='original'
    assert result['already_registered'] is existing


@pytest.mark.parametrize('command',['memo','research-declare'])
def test_recovered_partial_metadata_does_not_hide_later_caller_error(tmp_path,monkeypatch,execution_registry,command):
    from scidiscovery.research_loop import execution,public_output
    server=_server(tmp_path,monkeypatch)
    claims=tmp_path/'worker-submissions';server.claims.rename(claims);server.claims=claims
    c.write(server.record/'experiment-config.json',server.configuration)
    monkeypatch.setattr(execution,'record',lambda *args:server.record)
    monkeypatch.setattr(c,'settings',lambda *args:{})
    monkeypatch.setattr(public_output,'cleaner',lambda *args:lambda value,limit:value[:limit])
    arguments=(['memo','--kind','next','--text','Inspect original evidence'] if command=='memo'
        else ['research-declare','--declare','first','--question','Inspect original evidence'])
    class Crash(BaseException):pass
    published=e._metadata_published
    monkeypatch.setattr(e,'_metadata_published',lambda *args:(_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):bridge._handle(server,bridge._encoded(dict(submission_ref='S001',arguments=arguments)))
    monkeypatch.setattr(e,'_metadata_published',published)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S002',arguments=['resume','--submission-ref','S001'])))
    assert not (claims/'S001/outcome.json').exists()
    def rejected(args):
        print(json.dumps(e.caller_feedback(e.CallerError('Correct the selected implementation'))));return 2
    monkeypatch.setattr(e,'main',rejected)
    bridge._handle(server,bridge._encoded(dict(submission_ref='S003',arguments=['compile'])))
    assert c.read(server.directory/'response.json')['result']['status']=='caller_error'
    originals={path:e.proof(path) for path in (claims/'S001').iterdir()}
    result=bridge.terminal_caller_error(tmp_path,dict(step=1),server.record)
    assert result==dict(diagnostic='Correct the selected implementation',arguments=['compile'])
    assert {path:e.proof(path) for path in originals}==originals


@pytest.mark.parametrize('crash', [False, True])
def test_fetch_resume_recovers_only_original_transfer_after_receipt_write_failure(
        tmp_path, monkeypatch, execution_registry, crash):
    from scidiscovery.research_loop import atomic_files
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
    transfers = []

    class InterruptedPublication(BaseException):
        pass

    def transfer(source, target):
        transfers.append(source)
        target.write_bytes(b'original')
        return dict(source=source, path=str(target), size_bytes=8,
            sha256=hashlib.sha256(b'original').hexdigest())

    adapter = SimpleNamespace(fetch_file=transfer)
    def main(args):
        purpose = bridge._request_consumption(args[2:])
        try:
            result = e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)
        except OSError:
            print(json.dumps(dict(status='unknown')))
            return 3
        print(json.dumps(result))
        return 0

    monkeypatch.setattr(e, 'main', main)
    publish = atomic_files.publish_bytes
    def fail_receipt(path, *args, **kwargs):
        if path.parent.name == 'fetches':
            if crash:
                raise InterruptedPublication()
            raise OSError('simulated receipt write failure')
        return publish(path, *args, **kwargs)

    args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
    raw = bridge._encoded(dict(submission_ref='S001', arguments=args))
    monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)
    if crash:
        with pytest.raises(InterruptedPublication):
            bridge._handle(server, raw)
    else:
        bridge._handle(server, raw)
        assert c.read(server.directory / 'response.json')['result']['status'] == 'unknown'
    destination = server.work / 'code/model.py'
    assert destination.read_bytes() == b'original'
    monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
    server.client['attempt'] = 1
    server.configuration['native_attempt']['number'] = 1
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['resume','--submission-ref','S001'])))
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 0 and reply['result']['path'] == 'code/model.py'
    assert reply['result']['recovery']['current_attempt_match'] is False
    assert reply['result']['status'] == 'fetched' and 'handoff' not in reply['result']
    assert str(tmp_path) not in json.dumps(reply)
    assert transfers == ['/app/model.py']


@pytest.mark.process_e2e
@pytest.mark.parametrize('publish', [True, False])
def test_shell_and_chain_uses_worker_cli_registration_result(
        tmp_path, monkeypatch, execution_registry, publish):
    import subprocess
    import sys
    import time

    server = _server(tmp_path, monkeypatch)
    errors = []
    monkeypatch.setattr(bridge, '_publish_diagnostic', lambda server, error, ref: errors.append(str(error)))
    server.launch = lambda config, accepted, command, cwd: (command, cwd, None)
    original = {key: value for key, value in server.configuration.items() if key != 'execution_interface'}
    server.configuration.update(e.freeze(original, 'local_execution:command', path=server.config_path))
    server.config_path.write_text(json.dumps(server.configuration))
    script = server.work / 'code/train.py'
    script.write_text(
        "from pathlib import Path\nimport json\nd=Path('artifacts'); d.mkdir(exist_ok=True)\n"
        "(d/'result.json').write_text(json.dumps(dict(version=1, outputs=[], metrics=[dict(name='loss',value=0.25)])))\n"
        + ("(d/'model.bin').write_bytes(b'model')\n" if publish else ""))
    marker = tmp_path / 'after-registration'
    command = ['/bin/bash', '-c', '"$@" && touch "$0"', str(marker),
        sys.executable, '-m', 'scidiscovery.research_loop.worker_execution_bridge',
        '--submission-directory', str(server.directory), '--', 'run', '--experiment-dir', 'code',
        '--script', 'code/train.py', '--declare', 'base', '--question', 'Check measured loss',
        '--register', 'artifacts/model.bin', '--candidate-metric', 'loss']
    with subprocess.Popen(command, cwd=server.work, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            request = server.directory / 'submit.json'
            while not request.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.025)
            if request.exists():
                bridge._handle(server, bridge._read_file(request))
            stdout, stderr = child.communicate(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
    assert child.returncode == (0 if publish else 1), (errors or stderr.decode() or stdout.decode())
    result = json.loads(stdout)
    assert result['returncode'] == 0 and result['execution_status'] == 'known_success'
    assert result['registration']['registered_count'] == int(publish)
    assert marker.exists() is publish
