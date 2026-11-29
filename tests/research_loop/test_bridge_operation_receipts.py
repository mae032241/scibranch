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
    from scidiscovery.research_loop import execution,public_output
    server=_server(tmp_path,monkeypatch)
    claims=tmp_path/'worker-submissions';server.claims.rename(claims);server.claims=claims
    c.write(server.record/'experiment-config.json',server.configuration)
    monkeypatch.setattr(execution,'record',lambda *args:server.record)
    monkeypatch.setattr(c,'settings',lambda *args:{})
    monkeypatch.setattr(public_output,'cleaner',lambda *args:lambda value,limit:value[:limit])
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
    binding_path=claims/'S001/binding.json'
    original_claim=bridge._operation_claim_binding(c.read(binding_path),e.proof(binding_path),'S001')
    assert e.recover_metadata_publication(server.configuration,binding=original_claim,
        command='memo',read_only=True) is None
    assert bridge.terminal_caller_error(tmp_path,dict(step=1),server.record) is None
    bridge._handle(server,bridge._encoded(dict(submission_ref='S003',arguments=['resume','--submission-ref','S001'])))
    resumed=c.read(server.directory/'response.json')['result']
    assert resumed['status']=='unknown'
    assert resumed['handoff']['reason']=='original_submission_incomplete'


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


def test_recover_metadata_publication_read_only_isolation_and_ack_symlink_safety(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import shared_input_views
    server = _server(tmp_path, monkeypatch)
    arguments = ['memo', '--kind', 'next', '--text', 'Read-only recovery check']

    class Crash(BaseException):
        pass

    published = e._metadata_published
    monkeypatch.setattr(e, '_metadata_published', lambda *args: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=arguments)))
    monkeypatch.setattr(e, '_metadata_published', published)

    claim = server.claims / 'S001'
    binding_path = claim / 'binding.json'
    original_claim = bridge._operation_claim_binding(c.read(binding_path), e.proof(binding_path), 'S001')
    memo_path = Path(server.configuration['record_dir']) / 'memos/M001.json'
    assert memo_path.exists() and not (claim / 'metadata-ack.json').exists()

    def forbidden(*args, **kwargs):
        raise AssertionError('read_only metadata recovery must not acquire write locks or mutate state')

    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(shared_input_views, 'dynamic_root', forbidden)
        readonly.setattr(e.Records, 'admission_lease', forbidden)
        readonly.setattr(c, 'write', forbidden)
        recovered = e.recover_metadata_publication(server.configuration, binding=original_claim,
            command='memo', read_only=True)
    assert recovered is not None
    assert recovered[0]['memo_id'] == 'M001' and recovered[1] == memo_path
    assert not (claim / 'metadata-ack.json').exists()

    # Symlink at metadata-ack.json (dangling or pointing to a regular file) always fails closed with IntegrityError.
    ack = claim / 'metadata-ack.json'
    ack.symlink_to(tmp_path / 'dangling-ack.json')
    with pytest.raises(e.IntegrityError):
        e.recover_metadata_publication(server.configuration, binding=original_claim, command='memo', read_only=True)
    target = tmp_path / 'real-ack.json'
    c.write(target, dict(binding=original_claim, command='memo', original=e.proof(memo_path), result=recovered[0]))
    ack.unlink()
    ack.symlink_to(target)
    with pytest.raises(e.IntegrityError):
        e.recover_metadata_publication(server.configuration, binding=original_claim, command='memo', read_only=True)
    ack.unlink()

    # Acknowledged metadata whose original was replaced by a different inode still raises IntegrityError.
    c.write(ack, dict(binding=original_claim, command='memo', original=e.proof(memo_path), result=recovered[0]))
    body = memo_path.read_bytes()
    replacement = memo_path.with_name('.replacement-memo.tmp')
    replacement.write_bytes(body)
    replacement.replace(memo_path)
    with pytest.raises(e.IntegrityError, match='different original operation'):
        e.recover_metadata_publication(server.configuration, binding=original_claim, command='memo', read_only=True)

    # Malformed intent['original'] schema fails closed before inspecting the target path.
    publication_path = claim / 'metadata-publication.json'
    intent = c.read(publication_path)
    intent['original'] = dict(size_bytes=True, file_stat=[1, 2, 3])
    c.write(publication_path, intent)
    with pytest.raises(e.IntegrityError, match='original reference is invalid'):
        e.recover_metadata_publication(server.configuration, binding=original_claim, command='memo', read_only=True)


def test_handle_retry_seals_unsealed_memo_and_fetch_and_recovers_sealed_unknown_fetch(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import atomic_files

    class Crash(BaseException):
        pass

    # 1. Unsealed memo retry seals claim/response.json and claim/outcome.json.
    server = _server(tmp_path / 'memo', monkeypatch)
    args = ['memo', '--kind', 'next', '--text', 'Seal on retry']
    raw = bridge._encoded(dict(submission_ref='S001', arguments=args))
    published = e._metadata_published
    monkeypatch.setattr(e, '_metadata_published', lambda *a: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        bridge._handle(server, raw)
    monkeypatch.setattr(e, '_metadata_published', published)
    claim = server.claims / 'S001'
    assert not (claim / 'response.json').exists() and not (claim / 'outcome.json').exists()
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Unsealed memo retry must recover without redispatch'))
    bridge._handle(server, raw)
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 0 and reply['result']['status'] == 'memo_recorded'
    assert reply['result']['memo_id'] == 'M001'
    assert reply['result']['recovery']['submission_ref'] == 'S001'
    assert (claim / 'response.json').exists() and (claim / 'outcome.json').exists()
    sealed = c.read(claim / 'response.json')
    assert sealed['code'] == 0 and sealed['submission_ref'] == 'S001'
    assert 'recovery' not in sealed['result'] and 'submission_ref' not in sealed['result']
    outcome = c.read(claim / 'outcome.json')
    assert len(outcome['receipts']) == 1 and outcome['receipts'][0]['command'] == 'memo'
    # Subsequent retry reads the sealed claim cleanly.
    bridge._handle(server, raw)
    again = c.read(server.directory / 'response.json')
    assert again['code'] == 0 and again['result']['status'] == 'memo_recorded'

    # 2. Unsealed fetch retry seals claim/response.json & claim/outcome.json;
    #    sealed-unknown fetch retry recovers the fetched result without re-transfer.
    for sealed_unknown in (False, True):
        case_root = tmp_path / ('fetch-sealed-unknown' if sealed_unknown else 'fetch-unsealed')
        server = _server(case_root, monkeypatch)
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        transfers = []

        def transfer(source, target):
            transfers.append(source)
            target.write_bytes(b'original')
            return dict(source=source, path=str(target), size_bytes=8,
                sha256=hashlib.sha256(b'original').hexdigest())

        adapter = SimpleNamespace(fetch_file=transfer)

        def fetch_main(argv):
            purpose = bridge._request_consumption(argv[2:])
            try:
                result = e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)
            except OSError:
                print(json.dumps(dict(status='unknown')))
                return 3
            print(json.dumps(result))
            return 0

        monkeypatch.setattr(e, 'main', fetch_main)
        publish = atomic_files.publish_bytes

        def fail_receipt(path, *a, **kw):
            if path.parent.name == 'fetches':
                if sealed_unknown:
                    raise OSError('simulated receipt write failure')
                raise Crash()
            return publish(path, *a, **kw)

        fetch_raw = bridge._encoded(dict(submission_ref='S001',
            arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
        monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)
        if sealed_unknown:
            bridge._handle(server, fetch_raw)
            assert c.read(server.directory / 'response.json')['result']['status'] == 'unknown'
            assert (server.claims / 'S001/outcome.json').exists()
        else:
            with pytest.raises(Crash):
                bridge._handle(server, fetch_raw)
            assert not (server.claims / 'S001/response.json').exists()
            assert not (server.claims / 'S001/outcome.json').exists()
        monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
        monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Fetch retry must recover without redispatch'))
        bridge._handle(server, fetch_raw)
        reply = c.read(server.directory / 'response.json')
        assert reply['code'] == 0 and reply['result']['status'] == 'fetched'
        assert reply['result']['path'] == 'code/model.py'
        assert transfers == ['/app/model.py']
        assert (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
        if not sealed_unknown:
            sealed = c.read(server.claims / 'S001/response.json')
            outcome = c.read(server.claims / 'S001/outcome.json')
            assert 'recovery' not in sealed['result'] and 'submission_ref' not in sealed['result']
            assert len(outcome['receipts']) == 1 and outcome['receipts'][0]['command'] == 'fetch'


@pytest.mark.parametrize('command', ['memo', 'fetch'])
def test_terminal_caller_error_handles_unsealed_fetch_and_lazy_recovery_mtime_inversion(
        tmp_path, monkeypatch, execution_registry, command):
    import time
    from scidiscovery.research_loop import atomic_files, execution, public_output
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))

    class Crash(BaseException):
        pass

    if command == 'memo':
        s1_args = ['memo', '--kind', 'next', '--text', 'Earlier committed memo']
        published = e._metadata_published
        monkeypatch.setattr(e, '_metadata_published', lambda *a: (_ for _ in ()).throw(Crash()))
        s1_raw = bridge._encoded(dict(submission_ref='S001', arguments=s1_args))
        with pytest.raises(Crash):
            bridge._handle(server, s1_raw)
        monkeypatch.setattr(e, '_metadata_published', published)
    else:
        def transfer(source, target):
            target.write_bytes(b'original')
            return dict(source=source, path=str(target), size_bytes=8,
                sha256=hashlib.sha256(b'original').hexdigest())

        adapter = SimpleNamespace(fetch_file=transfer)

        def fetch_main(argv):
            purpose = bridge._request_consumption(argv[2:])
            print(json.dumps(e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)))
            return 0

        monkeypatch.setattr(e, 'main', fetch_main)
        publish = atomic_files.publish_bytes

        def crash_receipt(path, *a, **kw):
            if path.parent.name == 'fetches':
                raise Crash()
            return publish(path, *a, **kw)

        monkeypatch.setattr(atomic_files, 'publish_bytes', crash_receipt)
        s1_args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
        s1_raw = bridge._encoded(dict(submission_ref='S001', arguments=s1_args))
        with pytest.raises(Crash):
            bridge._handle(server, s1_raw)
        monkeypatch.setattr(atomic_files, 'publish_bytes', publish)

    assert not (claims / 'S001/outcome.json').exists()
    time.sleep(0.02)

    # T2 > T1: later command fails with CallerError.
    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Correct the selected implementation'))))
        return 2

    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'

    # Before lazy recovery, terminal_caller_error observes unsealed S001 strictly read-only.
    def forbidden(*a, **kw):
        raise AssertionError('terminal_caller_error must remain strictly read-only')

    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        result = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert result == dict(diagnostic='Correct the selected implementation', arguments=['compile'])
    if command == 'fetch':
        assert not (Path(server.configuration['record_dir']) / 'fetches').exists()
    else:
        assert not (claims / 'S001/metadata-ack.json').exists()

    # T3 > T2: resume S001 (writing metadata-ack.json for memo at T3 while still unsealed)
    # and direct retry of S001 (lazily sealing outcome.json at T3 > T2) must NOT outrank S002!
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Lazy recovery must not redispatch'))
    if command == 'memo':
        bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
            arguments=['resume', '--submission-ref', 'S001'])))
        assert (claims / 'S001/metadata-ack.json').exists()
        assert not (claims / 'S001/outcome.json').exists()
        assert (claims / 'S001/metadata-ack.json').stat().st_mtime_ns > (claims / 'S002/outcome.json').stat().st_mtime_ns
        assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
            diagnostic='Correct the selected implementation', arguments=['compile'])
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['code'] == 0
    assert (claims / 'S001/outcome.json').exists()
    assert (claims / 'S001/outcome.json').stat().st_mtime_ns > (claims / 'S002/outcome.json').stat().st_mtime_ns
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Correct the selected implementation', arguments=['compile'])


@pytest.mark.parametrize('payload', [
    {},
    dict(package={}, client={}, public={}),
    dict(package=dict(path='only-path'), client=dict(path='only-path'), public=dict(path='only-path')),
])
def test_compile_publication_with_malformed_proofs_raises_integrity_error(
        tmp_path, monkeypatch, execution_registry, payload):
    server = _server(tmp_path, monkeypatch)
    server.configuration['worker_view_version'] = 1
    receipt = tmp_path / 'publication.json'
    c.write(receipt, payload)
    claim = server.claims / 'S001'
    claim.mkdir()
    request = dict(submission_ref='S001', arguments=['compile'])
    bridge._publish(claim / 'submit.json', bridge._encoded(request))
    c.write(claim / 'binding.json', dict(step=1, attempt=0, configuration=server.configuration,
        retained_at_start=False, submission=e.proof(claim / 'submit.json'), proof_version=2))
    response = dict(code=0, result=dict(status='compiled', path='artifacts/implementation.json'),
        submission_ref='S001', request=request)
    bridge._publish(claim / 'response.json', bridge._encoded(response))
    c.write(claim / 'outcome.json', dict(submission=e.proof(claim / 'binding.json'),
        response=e.proof(claim / 'response.json'), calls=[],
        receipts=[dict(command='compile', original=e.proof(receipt))]))
    with pytest.raises(e.IntegrityError, match='immutable package'):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])


def test_memo_near_max_bytes_through_metadata_prepare_stays_compact_and_readable(tmp_path, execution_registry):
    _, config, _ = _w_config(tmp_path)
    claim = tmp_path / 'claims/S001'
    claim.mkdir(parents=True)
    binding_path = claim / 'binding.json'
    c.write(binding_path, dict(step=1, attempt=0))
    binding = dict(step=1, attempt=0, submission_ref='S001', original=e.proof(binding_path))
    sample = dict(version=1, sequence=1, memo_id='M001', scope=config['scope'], kind='next', text='x', refs=[])
    padding = e.MAX_BYTES - len(e.encoded(sample))
    assert padding > 0
    text = 'x' * (1 + padding)
    assert len(e.encoded(dict(sample, text=text))) == e.MAX_BYTES
    with e.metadata_claim(binding):
        result = e.publish_memo(config, kind='next', text=text)
    assert result['status'] == 'memo_recorded' and result['memo_id'] == 'M001'
    memo_path = Path(config['record_dir']) / 'memos/M001.json'
    staged = claim / 'metadata-original.json'
    assert memo_path.stat().st_size == e.MAX_BYTES
    assert memo_path.stat().st_mode & 0o777 == 0o400
    assert staged.stat().st_mode & 0o777 == 0o400
    loaded = e.load_memos(config['record_dir'], scope=config['scope'])
    assert len(loaded) == 1 and loaded[0]['text'] == text

    # Dangling symlink at metadata-original.json is rejected rather than overwritten.
    claim2 = tmp_path / 'claims/S002'
    claim2.mkdir(parents=True)
    binding_path2 = claim2 / 'binding.json'
    c.write(binding_path2, dict(step=1, attempt=0))
    binding2 = dict(step=1, attempt=0, submission_ref='S002', original=e.proof(binding_path2))
    (claim2 / 'metadata-original.json').symlink_to(tmp_path / 'dangling-staged.json')
    with e.metadata_claim(binding2), pytest.raises(e.IntegrityError):
        e.publish_memo(config, kind='next', text='Symlinked staged rejected')


@pytest.mark.parametrize('collision', ['other_file', 'symlink', 'directory'])
def test_pre_link_crashed_fetch_collision_does_not_crash_terminal_caller_error(
        tmp_path, monkeypatch, execution_registry, collision):
    from scidiscovery.research_loop import atomic_files, execution
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
    work = server.work
    (work / 'code').mkdir(parents=True, exist_ok=True)
    (work / 'work').mkdir(parents=True, exist_ok=True)
    # Create an unsealed fetch claim S001 that wrote ready_path before crashing prior to os.link.
    claim = server.claims / 'S001'
    claim.mkdir()
    request = dict(submission_ref='S001', arguments=['fetch', '--source', '/app/a.py', '--to', 'code/a.py'])
    bridge._publish(claim / 'submit.json', bridge._encoded(request))
    binding = dict(step=1, attempt=0, configuration=server.configuration,
        retained_at_start=False, submission=e.proof(claim / 'submit.json'), proof_version=2)
    c.write(claim / 'binding.json', binding)
    original_claim = bridge._operation_claim_binding(binding, e.proof(claim / 'binding.json'), 'S001')
    staged_dir = work / 'work/.scid-fetch-prelink'
    staged_dir.mkdir(parents=True)
    staged = staged_dir / 'file'
    staged.write_bytes(b'from s001')
    destination = work / 'code/a.py'
    ready_path = e._fetch_ready_path(e.Records(server.configuration), original_claim)
    ready = dict(version=1, scope=server.configuration['scope'], claim=original_claim,
        staged_path=str(staged), source='/app/a.py', path=str(destination), size_bytes=9,
        sha256=hashlib.sha256(b'from s001').hexdigest(), file_stat=e.proof(staged)['file_stat'])
    atomic_files.publish_bytes(ready_path, e.encoded(ready), mode=0o400)
    if collision == 'other_file':
        destination.write_bytes(b'created by s002')
    elif collision == 'symlink':
        other = work / 'code/other.py'
        other.write_bytes(b'target')
        destination.symlink_to(other)
    else:
        destination.mkdir()
    assert e.recover_container_fetch(server.configuration, '/app/a.py', 'code/a.py',
        binding=original_claim, allow_publish=False, read_only=True) is None
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) is None


def test_handle_seals_v1_research_declare_and_existing_response_without_outcome(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import worker_research
    server = _server(tmp_path, monkeypatch)
    server.configuration['research_strategy_version'] = 3
    server.configuration['worker_research_goal_id'] = 'goal-test'
    c.write(server.record / 'experiment-config.json', server.configuration)
    # 1. Legacy proof_version=1 unsealed research-declare recovers and seals cleanly.
    claim = server.claims / 'S001'
    claim.mkdir()
    raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['research-declare', '--declare', 'm1', '--question', 'Why?']))
    bridge._publish(claim / 'submit.json', raw)
    binding = dict(step=1, attempt=0, configuration=server.configuration,
        retained_at_start=False, submission=e.proof(claim / 'submit.json'), proof_version=1)
    c.write(claim / 'binding.json', binding)
    original_claim = bridge._operation_claim_binding(binding, e.proof(claim / 'binding.json'), 'S001')
    previous = worker_research.load(server.configuration, recover=True)
    current = worker_research.declare(server.configuration, previous,
        dict(declarations=[dict(action='declare', mechanism_ref='w001.m1', question='Why?')]))
    result = dict(status='research_declared', accepted=False,
        research=worker_research.project(current), mechanism_ref='w001.m1')
    receipt = Path(server.configuration['record_dir']) / 'research/000001.json'
    with e.metadata_claim(original_claim):
        assert e._metadata_prepare('research-declare', receipt, current, result)
        worker_research._publish_head(server.configuration, current, receipt)
    bridge._handle(server, raw)
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 0 and reply['result']['status'] == 'research_declared'
    assert (claim / 'response.json').exists() and (claim / 'outcome.json').exists()
    assert c.read(claim / 'outcome.json')['receipts'] == []

    # 2. Existing matching response.json without outcome.json seals outcome.json;
    # symlinked response.json fails closed with code 3.
    raw2 = bridge._encoded(dict(submission_ref='S002',
        arguments=['memo', '--kind', 'next', '--text', 'Continue cleanly']))
    bridge._handle(server, raw2)
    reply2 = c.read(server.directory / 'response.json')
    assert reply2['code'] == 0 and reply2['result']['status'] == 'memo_recorded'
    claim2 = server.claims / 'S002'
    (claim2 / 'outcome.json').unlink()
    bridge._handle(server, raw2)
    retry2 = c.read(server.directory / 'response.json')
    assert retry2['code'] == 0 and (claim2 / 'outcome.json').exists()
    (claim2 / 'outcome.json').unlink()
    (claim2 / 'response.json').unlink()
    (claim2 / 'response.json').symlink_to(tmp_path / 'fake-response.json')
    bridge._handle(server, raw2)
    symlink_reply = c.read(server.directory / 'response.json')
    assert symlink_reply['code'] == 3 and symlink_reply['result']['status'] == 'integrity_error'


def test_recover_metadata_remount_and_existing_replacement_and_sealed_pub_symlink(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import execution
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    # Remount st_dev change on a published memo still recovers cleanly.
    raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'Remount test']))
    bridge._handle(server, raw)
    reply = c.read(server.directory / 'response.json')
    assert reply['code'] == 0
    claim = server.claims / 'S001'
    pub = claim / 'metadata-publication.json'
    intent = c.read(pub)
    intent['original']['file_stat'][0] += 99
    c.write(pub, intent)
    (claim / 'metadata-ack.json').unlink()
    binding = c.read(claim / 'binding.json')
    original_claim = bridge._operation_claim_binding(binding, e.proof(claim / 'binding.json'), 'S001')
    recovered = e.recover_metadata_publication(server.configuration, binding=original_claim,
        command='memo', allow_repair=False, read_only=True)
    assert recovered is not None and recovered[0]['memo_id'] == 'M001'

    # existing=True original replacement before ack raises IntegrityError instead of returning None.
    memo_path = Path(server.configuration['record_dir']) / 'memos/M001.json'
    intent['original'] = e.proof(memo_path)
    c.write(pub, intent)
    memo_bytes = memo_path.read_bytes()
    memo_path.unlink()
    memo_path.write_bytes(memo_bytes)
    memo_path.chmod(0o400)
    with pytest.raises(e.IntegrityError, match='different original operation'):
        e.recover_metadata_publication(server.configuration, binding=original_claim,
            command='memo', allow_repair=False, read_only=True)

    # Restore original receipt so _verify_calls passes, then verify symlinked sealed
    # metadata-publication.json fails closed in terminal_caller_error.
    outcome = c.read(claim / 'outcome.json')
    outcome['receipts'][0]['original'] = e.proof(memo_path)
    c.write(claim / 'outcome.json', outcome)
    pub.unlink()
    pub.symlink_to(tmp_path / 'outside.json')
    with pytest.raises(e.IntegrityError, match='ordinary original'):
        bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)


def test_real_cli_fetch_receipt_oserror_recovers_and_preserves_original_error(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import atomic_files

    def run_initial_failure(case_root, *, crash_before_outcome=False):
        server = _server(case_root, monkeypatch)
        server.config_path.write_text(json.dumps(server.configuration))
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        transfers = []

        def transfer(source, target):
            transfers.append(source)
            target.write_bytes(b'original')
            return dict(source=source, path=str(target), size_bytes=8,
                sha256=hashlib.sha256(b'original').hexdigest())

        adapter = SimpleNamespace(fetch_file=transfer)
        monkeypatch.setattr(e, 'load', lambda config, **kw: adapter)
        publish = atomic_files.publish_bytes

        def fail_receipt(path, *a, **kw):
            if path.parent.name == 'fetches':
                raise OSError('simulated receipt write failure')
            return publish(path, *a, **kw)

        args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
        raw = bridge._encoded(dict(submission_ref='S001', arguments=args))
        monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)

        class Crash(BaseException):
            pass

        orig_write = c.write
        if crash_before_outcome:
            def crash_outcome(path, value):
                if Path(path) == server.claims / 'S001/outcome.json':
                    raise Crash()
                return orig_write(path, value)
            monkeypatch.setattr(c, 'write', crash_outcome)
            with pytest.raises(Crash):
                bridge._handle(server, raw)
            monkeypatch.setattr(c, 'write', orig_write)
        else:
            bridge._handle(server, raw)
        monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
        return server, raw, transfers

    # 1. Sealed real-CLI integrity_error recovers consistently on same-ref retry and explicit resume.
    server, raw, transfers = run_initial_failure(tmp_path / 'sealed')
    claim = server.claims / 'S001'
    first_reply = c.read(server.directory / 'response.json')
    assert first_reply['code'] == 3 and first_reply['result']['status'] == 'integrity_error'
    assert (claim / 'response.json').exists() and (claim / 'outcome.json').exists()
    first_response_bytes = (claim / 'response.json').read_bytes()
    first_outcome_bytes = (claim / 'outcome.json').read_bytes()
    assert not (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert (server.work / 'code/model.py').read_bytes() == b'original'

    monkeypatch.setattr(e, 'load', lambda *a, **kw: pytest.fail('Fetch recovery must not re-load adapter'))
    bridge._handle(server, raw)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] == 0 and retry_reply['result']['status'] == 'fetched'
    assert retry_reply['result']['path'] == 'code/model.py'
    assert retry_reply['result']['sha256'] == hashlib.sha256(b'original').hexdigest()
    assert transfers == ['/app/model.py']
    assert (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert (claim / 'response.json').read_bytes() == first_response_bytes
    assert (claim / 'outcome.json').read_bytes() == first_outcome_bytes
    recovered_outcome = c.read(claim / 'recovered-outcome.json')
    assert recovered_outcome['code'] == 0 and recovered_outcome['result']['status'] == 'fetched'
    assert recovered_outcome['original_response'] == e.proof(claim / 'response.json')
    assert len(recovered_outcome['receipts']) == 1 and recovered_outcome['receipts'][0]['command'] == 'fetch'

    resume_raw = bridge._encoded(dict(submission_ref='S002', arguments=['resume', '--submission-ref', 'S001']))
    bridge._handle(server, resume_raw)
    resume_reply = c.read(server.directory / 'response.json')
    assert resume_reply['code'] == 0 and resume_reply['result'] == retry_reply['result']
    assert transfers == ['/app/model.py']
    assert (claim / 'response.json').read_bytes() == first_response_bytes
    assert (claim / 'outcome.json').read_bytes() == first_outcome_bytes
    assert c.read(claim / 'recovered-outcome.json') == recovered_outcome

    # 2. Real digest/byte mismatch before recovery still fails closed with integrity_error.
    server2, raw2, transfers2 = run_initial_failure(tmp_path / 'tampered')
    claim2 = server2.claims / 'S001'
    assert c.read(server2.directory / 'response.json')['result']['status'] == 'integrity_error'
    (server2.work / 'code/model.py').write_bytes(b'tampered')
    monkeypatch.setattr(e, 'load', lambda *a, **kw: pytest.fail('Tampered fetch must fail closed without re-load'))
    bridge._handle(server2, raw2)
    tampered_retry = c.read(server2.directory / 'response.json')
    assert tampered_retry['code'] == 3 and tampered_retry['result']['status'] == 'integrity_error'
    bridge._handle(server2, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    tampered_resume = c.read(server2.directory / 'response.json')
    assert tampered_resume['code'] == 3 and tampered_resume['result']['status'] == 'integrity_error'
    assert not (Path(server2.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert not (claim2 / 'recovered-outcome.json').exists()
    assert transfers2 == ['/app/model.py']

    # 3. Crash after writing error response.json before outcome.json preserves error response,
    #    seals outcome.json matching the original error, records recovered-outcome.json, and recovers.
    server3, raw3, transfers3 = run_initial_failure(tmp_path / 'crash-window', crash_before_outcome=True)
    claim3 = server3.claims / 'S001'
    assert (claim3 / 'response.json').exists() and not (claim3 / 'outcome.json').exists()
    first_error_bytes = (claim3 / 'response.json').read_bytes()
    assert json.loads(first_error_bytes)['result']['status'] == 'integrity_error'
    monkeypatch.setattr(e, 'load', lambda *a, **kw: pytest.fail('Crash-window recovery must not re-load adapter'))
    bridge._handle(server3, raw3)
    crash_retry = c.read(server3.directory / 'response.json')
    assert crash_retry['code'] == 0 and crash_retry['result']['status'] == 'fetched'
    assert crash_retry['result']['path'] == 'code/model.py'
    assert (claim3 / 'response.json').read_bytes() == first_error_bytes
    outcome3 = c.read(claim3 / 'outcome.json')
    assert outcome3['response'] == e.proof(claim3 / 'response.json')
    assert outcome3['calls'] == [] and outcome3['receipts'] == []
    recovered3 = c.read(claim3 / 'recovered-outcome.json')
    assert recovered3['code'] == 0 and recovered3['result']['status'] == 'fetched'
    assert recovered3['original_response'] == e.proof(claim3 / 'response.json')
    assert (Path(server3.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert transfers3 == ['/app/model.py']
    bridge._handle(server3, bridge._encoded(dict(submission_ref='S002',
        arguments=['resume', '--submission-ref', 'S001'])))
    crash_resume = c.read(server3.directory / 'response.json')
    assert crash_resume['code'] == 0 and crash_resume['result'] == crash_retry['result']


def test_sealed_v1_research_declare_late_seal_ordering_and_cross_attempt_resume(
        tmp_path, monkeypatch, execution_registry):
    import time
    from scidiscovery.research_loop import execution, public_output, worker_research
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    server.configuration['research_strategy_version'] = 3
    server.configuration['worker_research_goal_id'] = 'goal-test'
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])

    # T1: Unsealed proof_version=1 research-declare commits metadata-publication.json and research/000001.json.
    claim = claims / 'S001'
    claim.mkdir()
    s1_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['research-declare', '--declare', 'm1', '--question', 'Why?']))
    bridge._publish(claim / 'submit.json', s1_raw)
    binding = dict(step=1, attempt=0, configuration=server.configuration,
        retained_at_start=False, submission=e.proof(claim / 'submit.json'), proof_version=1)
    c.write(claim / 'binding.json', binding)
    original_claim = bridge._operation_claim_binding(binding, e.proof(claim / 'binding.json'), 'S001')
    previous = worker_research.load(server.configuration, recover=True)
    current = worker_research.declare(server.configuration, previous,
        dict(declarations=[dict(action='declare', mechanism_ref='w001.m1', question='Why?')]))
    result = dict(status='research_declared', accepted=False,
        research=worker_research.project(current), mechanism_ref='w001.m1')
    receipt = Path(server.configuration['record_dir']) / 'research/000001.json'
    with e.metadata_claim(original_claim):
        assert e._metadata_prepare('research-declare', receipt, current, result)
        worker_research._publish_head(server.configuration, current, receipt)

    # T2 > T1: Later compile command fails with CallerError.
    time.sleep(0.02)
    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Fix implementation slot'))))
        return 2
    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'

    # T3 > T2: Late-seal S001 (proof_version=1 -> receipts=[]), then verify T3 outcome does not outrank S002.
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Sealed v1 research-declare must not redispatch'))
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'research_declared'
    assert c.read(claim / 'outcome.json')['receipts'] == []
    assert (claim / 'outcome.json').stat().st_mtime_ns > (claims / 'S002/outcome.json').stat().st_mtime_ns

    def forbidden(*a, **kw):
        raise AssertionError('terminal_caller_error must remain strictly read-only')
    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        readonly.setattr(c, 'write', forbidden)
        observed = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert observed == dict(diagnostic='Fix implementation slot', arguments=['compile'])

    # Cross-attempt exp resume on sealed v1 research-declare keeps status='research_declared'.
    server.client['attempt'] = 1
    server.configuration['native_attempt']['number'] = 1
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
        arguments=['resume', '--submission-ref', 'S001'])))
    resumed = c.read(server.directory / 'response.json')
    assert resumed['code'] == 0 and resumed['result']['status'] == 'research_declared'
    assert resumed['result']['mechanism_ref'] == 'w001.m1'
    assert resumed['result']['recovery']['attempt'] == 0
    assert resumed['result']['recovery']['current_attempt_match'] is False
    assert 'handoff' not in resumed['result']

    # Chained resume also retains verified research_declared across attempts.
    bridge._handle(server, bridge._encoded(dict(submission_ref='S004',
        arguments=['resume', '--submission-ref', 'S003'])))
    chained = c.read(server.directory / 'response.json')
    assert chained['code'] == 0 and chained['result']['status'] == 'research_declared'
    assert chained['result']['recovery']['attempt'] == 0

    # Deleting the original fails closed with IntegrityError.
    receipt.unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])


@pytest.mark.parametrize('initial_status', ['unknown', 'integrity_error'])
def test_sealed_recoverable_fetch_error_preserves_later_caller_error(
        tmp_path, monkeypatch, execution_registry, initial_status):
    import time
    from scidiscovery.research_loop import atomic_files, execution, public_output
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    server.config_path.write_text(json.dumps(server.configuration))
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))

    def transfer(source, target):
        target.write_bytes(b'original')
        return dict(source=source, path=str(target), size_bytes=8,
            sha256=hashlib.sha256(b'original').hexdigest())

    adapter = SimpleNamespace(fetch_file=transfer)
    publish = atomic_files.publish_bytes

    def fail_receipt(path, *a, **kw):
        if path.parent.name == 'fetches':
            raise OSError('simulated receipt write failure')
        return publish(path, *a, **kw)

    s1_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
    monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)
    if initial_status == 'integrity_error':
        monkeypatch.setattr(e, 'load', lambda config, **kw: adapter)
        bridge._handle(server, s1_raw)
    else:
        def unknown_main(argv):
            purpose = bridge._request_consumption(argv[2:])
            try:
                result = e.fetch_container_file(server.configuration, adapter, purpose.source, purpose.to)
            except OSError:
                print(json.dumps(dict(status='unknown')))
                return 3
            print(json.dumps(result))
            return 0
        monkeypatch.setattr(e, 'main', unknown_main)
        bridge._handle(server, s1_raw)
    monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
    assert c.read(claims / 'S001/response.json')['result']['status'] == initial_status
    assert (claims / 'S001/outcome.json').exists()

    # T2 > T1: Later compile command fails with CallerError.
    time.sleep(0.02)
    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Correct the selected implementation'))))
        return 2
    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'

    # Strictly read-only terminal_caller_error preserves S002 before S001 recovers.
    def forbidden(*a, **kw):
        raise AssertionError('terminal_caller_error must remain strictly read-only')
    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        readonly.setattr(c, 'write', forbidden)
        before_recovery = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert before_recovery == dict(diagnostic='Correct the selected implementation', arguments=['compile'])
    assert not (Path(server.configuration['record_dir']) / 'fetches/0001.json').exists()
    assert not (claims / 'S001/recovered-outcome.json').exists()

    # T3 > T2: Recover S001, then confirm terminal_caller_error still preserves S002.
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Fetch recovery must not redispatch'))
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'fetched'
    assert (claims / 'S001/recovered-outcome.json').exists()
    assert (claims / 'S001/recovered-outcome.json').stat().st_mtime_ns > (claims / 'S002/outcome.json').stat().st_mtime_ns
    with monkeypatch.context() as readonly:
        readonly.setattr(e.instance_owner, 'lease_for_configuration', forbidden)
        readonly.setattr(c, 'record_writer', forbidden)
        readonly.setattr(e.Records, 'lease', forbidden)
        readonly.setattr(c, 'write', forbidden)
        after_recovery = bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)
    assert after_recovery == dict(diagnostic='Correct the selected implementation', arguments=['compile'])

    # Symlinked recovered-outcome.json fails closed in terminal_caller_error.
    (claims / 'S001/recovered-outcome.json').unlink()
    (claims / 'S001/recovered-outcome.json').symlink_to(tmp_path / 'outside.json')
    with pytest.raises(e.IntegrityError, match='recovery outcome'):
        bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)


def test_remount_st_dev_change_succeeds_for_acked_metadata_and_receipted_fetch(
        tmp_path, monkeypatch, execution_registry):
    # 1. Already-acknowledged metadata-ack.json tolerates st_dev change, rejects inode change.
    meta_server = _server(tmp_path / 'meta', monkeypatch)
    bridge._handle(meta_server, bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'Acknowledged remount'])))
    assert c.read(meta_server.directory / 'response.json')['code'] == 0
    claim = meta_server.claims / 'S001'
    pub = claim / 'metadata-publication.json'
    ack = claim / 'metadata-ack.json'
    intent = c.read(pub)
    intent['original']['file_stat'][0] += 77
    c.write(pub, intent)
    ack_value = c.read(ack)
    ack_value['original']['file_stat'][0] += 77
    c.write(ack, ack_value)
    binding = c.read(claim / 'binding.json')
    original_claim = bridge._operation_claim_binding(binding, e.proof(claim / 'binding.json'), 'S001')
    for read_only in (True, False):
        recovered = e.recover_metadata_publication(meta_server.configuration, binding=original_claim,
            command='memo', allow_repair=False, read_only=read_only)
        assert recovered is not None and recovered[0]['memo_id'] == 'M001'
    ack_value['original']['file_stat'][1] += 1
    c.write(ack, ack_value)
    with pytest.raises(e.IntegrityError, match='acknowledgement changed'):
        e.recover_metadata_publication(meta_server.configuration, binding=original_claim,
            command='memo', allow_repair=False, read_only=True)

    # 2. Already-receipted fetches/0001.json and pre-receipt fetch-ready tolerate st_dev change,
    #    while inode mismatch still fails closed.
    fetch_server = _server(tmp_path / 'fetch', monkeypatch)
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=fetch_server.work))
    fetch_claim = fetch_server.claims / 'S001'
    fetch_claim.mkdir()
    binding_path = fetch_claim / 'binding.json'
    c.write(binding_path, dict(step=1, attempt=0))
    fetch_binding = dict(step=1, attempt=0, submission_ref='S001', original=e.proof(binding_path))

    def transfer(source, target):
        target.write_bytes(b'remounted')
        return dict(source=source, path=str(target), size_bytes=9,
            sha256=hashlib.sha256(b'remounted').hexdigest())

    adapter = SimpleNamespace(fetch_file=transfer)
    with e.fetch_claim(fetch_binding):
        fetched = e.fetch_container_file(fetch_server.configuration, adapter, '/app/remount.py',
            fetch_server.work / 'code/remount.py')
    assert fetched['status'] == 'fetched'
    records = e.Records(fetch_server.configuration)
    ready_path = e._fetch_ready_path(records, fetch_binding)
    receipt_path = records.root / 'fetches/0001.json'
    receipt = c.read(receipt_path)
    receipt['ready_original']['file_stat'][0] += 77
    receipt_path.chmod(0o600)
    receipt_path.write_bytes(e.encoded(receipt))
    receipt_path.chmod(0o400)
    for read_only in (True, False):
        recovered = e.recover_container_fetch(fetch_server.configuration, '/app/remount.py', 'code/remount.py',
            binding=fetch_binding, allow_publish=False, read_only=read_only)
        assert recovered is not None and recovered[0]['status'] == 'fetched' and recovered[1] == receipt_path
    receipt['ready_original']['file_stat'][1] += 1
    receipt_path.chmod(0o600)
    receipt_path.write_bytes(e.encoded(receipt))
    receipt_path.chmod(0o400)
    for read_only in (True, False):
        with pytest.raises(e.IntegrityError, match='prepared original'):
            e.recover_container_fetch(fetch_server.configuration, '/app/remount.py', 'code/remount.py',
                binding=fetch_binding, allow_publish=False, read_only=read_only)

    # Pre-receipt remount (st_dev change in fetch-ready/<hash>.json before fetches/0001.json exists).
    receipt_path.unlink()
    ready = c.read(ready_path)
    ready['file_stat'][0] += 77
    ready_path.chmod(0o600)
    ready_path.write_bytes(e.encoded(ready))
    ready_path.chmod(0o400)
    ro = e.recover_container_fetch(fetch_server.configuration, '/app/remount.py', 'code/remount.py',
        binding=fetch_binding, allow_publish=False, read_only=True)
    assert ro is not None and ro[0]['status'] == 'fetched' and ro[1] == ready_path
    rw = e.recover_container_fetch(fetch_server.configuration, '/app/remount.py', 'code/remount.py',
        binding=fetch_binding, allow_publish=False, read_only=False)
    assert rw is not None and rw[0]['status'] == 'fetched' and rw[1] == receipt_path


def test_read_only_fetch_oserror_returns_none_and_corrupt_receipt_raises_integrity_error(
        tmp_path, monkeypatch, execution_registry):
    import os
    from scidiscovery.research_loop import atomic_files, execution

    def setup_unsealed_fetch(case_root, relative_to, *, link_destination=False):
        server = _server(case_root, monkeypatch)
        claims = case_root / 'worker-submissions'
        server.claims.rename(claims)
        server.claims = claims
        c.write(server.record / 'experiment-config.json', server.configuration)
        monkeypatch.setattr(execution, 'record', lambda *args: server.record)
        monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        work = server.work
        (work / 'code').mkdir(parents=True, exist_ok=True)
        (work / 'work').mkdir(parents=True, exist_ok=True)
        claim = claims / 'S001'
        claim.mkdir()
        request = dict(submission_ref='S001', arguments=['fetch', '--source', '/app/a.py', '--to', relative_to])
        bridge._publish(claim / 'submit.json', bridge._encoded(request))
        binding = dict(step=1, attempt=0, configuration=server.configuration,
            retained_at_start=False, submission=e.proof(claim / 'submit.json'), proof_version=2)
        c.write(claim / 'binding.json', binding)
        original_claim = bridge._operation_claim_binding(binding, e.proof(claim / 'binding.json'), 'S001')
        staged_dir = work / 'work/.scid-fetch-case'
        staged_dir.mkdir(parents=True)
        staged = staged_dir / 'file'
        staged.write_bytes(b'from s001')
        destination = work / relative_to
        if link_destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.link(staged, destination, follow_symlinks=False)
        ready_path = e._fetch_ready_path(e.Records(server.configuration), original_claim)
        ready = dict(version=1, scope=server.configuration['scope'], claim=original_claim,
            staged_path=str(staged), source='/app/a.py', path=str(destination), size_bytes=9,
            sha256=hashlib.sha256(b'from s001').hexdigest(), file_stat=e.proof(staged)['file_stat'])
        atomic_files.publish_bytes(ready_path, e.encoded(ready), mode=0o400)
        return server, original_claim, destination

    # 1. NotADirectoryError: parent directory replaced by an ordinary file returns None cleanly.
    case1 = tmp_path / 'notdir'
    server1, claim1, _ = setup_unsealed_fetch(case1, 'code/sub/a.py')
    (server1.work / 'code/sub').write_text('ordinary file instead of directory')
    assert e.recover_container_fetch(server1.configuration, '/app/a.py', 'code/sub/a.py',
        binding=claim1, allow_publish=False, read_only=True) is None
    assert bridge.terminal_caller_error(case1, dict(step=1), server1.record) is None

    # 2. PermissionError: chmod 000 on linked destination file returns None cleanly (restore mode in finally).
    case2 = tmp_path / 'perm'
    server2, claim2, destination2 = setup_unsealed_fetch(case2, 'code/a.py', link_destination=True)
    destination2.chmod(0o000)
    try:
        if os.geteuid() != 0:
            assert e.recover_container_fetch(server2.configuration, '/app/a.py', 'code/a.py',
                binding=claim2, allow_publish=False, read_only=True) is None
            assert bridge.terminal_caller_error(case2, dict(step=1), server2.record) is None
    finally:
        destination2.chmod(0o600)

    # 3. Corrupt fetches/0001.json (invalid JSON and "ready_original": null) fails closed with IntegrityError.
    case3 = tmp_path / 'corrupt'
    server3, claim3, destination3 = setup_unsealed_fetch(case3, 'code/a.py', link_destination=True)
    fetches = Path(server3.configuration['record_dir']) / 'fetches'
    fetches.mkdir(parents=True)
    receipt = fetches / '0001.json'
    receipt.write_bytes(b'{not valid json')
    with pytest.raises(e.IntegrityError, match='unreadable'):
        e.recover_container_fetch(server3.configuration, '/app/a.py', 'code/a.py',
            binding=claim3, allow_publish=False, read_only=True)
    with pytest.raises(e.IntegrityError, match='unreadable'):
        bridge.terminal_caller_error(case3, dict(step=1), server3.record)

    c.write(receipt, dict(version=2, sequence=1, scope=server3.configuration['scope'],
        source='/app/a.py', path=str(destination3), size_bytes=9,
        sha256=hashlib.sha256(b'from s001').hexdigest(), ready_original=None))
    with pytest.raises(e.IntegrityError):
        e.recover_container_fetch(server3.configuration, '/app/a.py', 'code/a.py',
            binding=claim3, allow_publish=False, read_only=True)
    with pytest.raises(e.IntegrityError):
        bridge.terminal_caller_error(case3, dict(step=1), server3.record)


def test_terminal_caller_error_uses_monotonic_submission_seq_despite_future_mtime(
        tmp_path, monkeypatch, execution_registry):
    import os
    import time
    from scidiscovery.research_loop import execution, public_output
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])

    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'Earlier memo'])))
    assert c.read(server.directory / 'response.json')['code'] == 0
    assert c.read(claims / 'S001/binding.json')['submission_seq'] == 1

    def rejected(argv):
        print(json.dumps(e.caller_feedback(e.CallerError('Fix compilation inputs'))))
        return 2

    monkeypatch.setattr(e, 'main', rejected)
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(server.directory / 'response.json')['result']['status'] == 'caller_error'
    assert c.read(claims / 'S002/binding.json')['submission_seq'] == 2

    # Push S001's binding.json, metadata-publication.json and outcome.json mtimes far into the future.
    future = time.time_ns() + 10_000_000_000
    s1_binding = claims / 'S001/binding.json'
    s1_outcome = claims / 'S001/outcome.json'
    s1_pub = claims / 'S001/metadata-publication.json'
    os.utime(s1_binding, ns=(future, future))
    outcome = c.read(s1_outcome)
    outcome['submission'] = e.proof(s1_binding)
    c.write(s1_outcome, outcome)
    os.utime(s1_outcome, ns=(future, future))
    os.utime(s1_pub, ns=(future, future))
    s2_mtime = (claims / 'S002/outcome.json').stat().st_mtime_ns
    assert s1_binding.stat().st_mtime_ns > s2_mtime
    assert s1_outcome.stat().st_mtime_ns > s2_mtime
    assert s1_pub.stat().st_mtime_ns > s2_mtime

    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Fix compilation inputs', arguments=['compile'])

    # Re-initializing the sequence state on a restarted bridge continues monotonically from existing claims.
    del server._submission_seq_state
    monkeypatch.setattr(e, 'main', lambda argv: (print(json.dumps(dict(status='described'))), 0)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003', arguments=['describe'])))
    assert c.read(claims / 'S003/binding.json')['submission_seq'] == 3
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Fix compilation inputs', arguments=['compile'])


def test_duplicate_and_invalid_submission_seq_raises_integrity_error(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import execution, public_output
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])

    bridge._handle(server, bridge._encoded(dict(submission_ref='S001',
        arguments=['memo', '--kind', 'next', '--text', 'First claim'])))
    monkeypatch.setattr(e, 'main',
        lambda argv: (print(json.dumps(e.caller_feedback(e.CallerError('Fix implementation')))), 2)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    assert c.read(claims / 'S001/binding.json')['submission_seq'] == 1
    assert c.read(claims / 'S002/binding.json')['submission_seq'] == 2

    def rewrite_seq(seq_value):
        binding_path = claims / 'S002/binding.json'
        outcome_path = claims / 'S002/outcome.json'
        binding = c.read(binding_path)
        binding['submission_seq'] = seq_value
        c.write(binding_path, binding)
        outcome = c.read(outcome_path)
        outcome['submission'] = e.proof(binding_path)
        c.write(outcome_path, outcome)

    rewrite_seq(1)
    with pytest.raises(e.IntegrityError, match='Submission sequence identity collided'):
        bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)

    for invalid in (0, -1, True, '1'):
        rewrite_seq(invalid)
        with pytest.raises(e.IntegrityError, match='binding changed'):
            bridge.terminal_caller_error(tmp_path, dict(step=1), server.record)


def test_real_local_register_recovery_survives_subsequent_collect_without_stubbing_response_calls(
        tmp_path, monkeypatch, execution_registry):
    real_response_calls = bridge._response_calls
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge, '_response_calls', real_response_calls)
    server.launch = lambda config, accepted, command, cwd: (command, cwd, None)
    original = {key: value for key, value in server.configuration.items() if key != 'execution_interface'}
    server.configuration.update(e.freeze(original, 'local_execution:command', path=server.config_path))
    server.config_path.write_text(json.dumps(server.configuration))
    script = server.work / 'code/train.py'
    script.write_text(
        "from pathlib import Path\nimport json\nd=Path('artifacts'); d.mkdir(exist_ok=True)\n"
        "(d/'result.json').write_text(json.dumps(dict(version=1, outputs=[], metrics=[dict(name='loss',value=0.25)])))\n"
        "(d/'model.bin').write_bytes(b'model')\n")

    # 1. Run a real completed Local call without writing execution-observation.json yet.
    with monkeypatch.context() as no_obs:
        no_obs.setattr(e, 'record_observation', lambda *a, **kw: None)
        bridge._handle(server, bridge._encoded(dict(submission_ref='S001', arguments=[
            'run', '--experiment-dir', 'code', '--script', 'code/train.py',
            '--declare', 'base', '--question', 'Check measured model',
            '--retain', 'artifacts/model.bin'])))
    run_reply = c.read(server.directory / 'response.json')
    assert run_reply['code'] == 0, run_reply
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    call_dir = Path(server.configuration['record_dir']) / 'calls' / call_id
    assert (call_dir / 'completed.json').exists()
    assert not (call_dir / 'execution-observation.json').exists()

    # 2. First register commits registrations/0001.json then fails with OSError on receipt ack -> integrity_error.
    reg_args = ['register', '--call-id', call_id, '--artifact', 'artifacts/model.bin']
    reg_raw = bridge._encoded(dict(submission_ref='S002', arguments=reg_args))
    orig_write = c.write

    def fail_ack(path, value):
        if Path(path).name == 'metadata-ack.json':
            raise OSError('simulated registration receipt ack failure')
        return orig_write(path, value)

    monkeypatch.setattr(c, 'write', fail_ack)
    bridge._handle(server, reg_raw)
    monkeypatch.setattr(c, 'write', orig_write)
    first_reg = c.read(server.directory / 'response.json')
    assert first_reg['code'] == 3 and first_reg['result']['status'] == 'integrity_error'
    reg_path = call_dir / 'registrations/0001.json'
    assert reg_path.exists()
    assert (server.claims / 'S002/outcome.json').exists()

    # 3. Retry same-ref recovers 'registered' and records recovered-outcome.json with calls[0]['observation'] is None.
    monkeypatch.setattr(e, 'publish_registration',
        lambda *a, **kw: pytest.fail('register retry must recover without re-execution'))
    bridge._handle(server, reg_raw)
    recovered_reply = c.read(server.directory / 'response.json')
    assert recovered_reply['code'] == 0 and recovered_reply['result']['status'] == 'registered'
    assert recovered_reply['result']['call_id'] == call_id
    recovered_outcome = c.read(server.claims / 'S002/recovered-outcome.json')
    assert len(recovered_outcome['calls']) == 1
    assert recovered_outcome['calls'][0]['call_id'] == call_id
    assert recovered_outcome['calls'][0]['observation'] is None
    assert len(recovered_outcome['receipts']) == 1 and recovered_outcome['receipts'][0]['command'] == 'register'

    # 4. Real exp collect writes execution-observation.json.
    bridge._handle(server, bridge._encoded(dict(submission_ref='S003',
        arguments=['collect', '--call-id', call_id])))
    collect_reply = c.read(server.directory / 'response.json')
    assert collect_reply['code'] == 0, collect_reply
    assert collect_reply['result']['status'] == 'collected'
    assert (call_dir / 'execution-observation.json').exists()

    # 5. Subsequent same-ref retry AND exp resume --submission-ref BOTH return 'registered' cleanly.
    bridge._handle(server, reg_raw)
    retry_after_collect = c.read(server.directory / 'response.json')
    assert retry_after_collect['code'] == 0 and retry_after_collect['result']['status'] == 'registered'
    assert retry_after_collect['result']['call_id'] == call_id
    assert c.read(server.claims / 'S002/recovered-outcome.json') == recovered_outcome

    bridge._handle(server, bridge._encoded(dict(submission_ref='S004',
        arguments=['resume', '--submission-ref', 'S002'])))
    resume_after_collect = c.read(server.directory / 'response.json')
    assert resume_after_collect['code'] == 0 and resume_after_collect['result']['status'] == 'registered'
    assert resume_after_collect['result']['call_id'] == call_id
    assert bridge._recover_submission(server, ['resume', '--submission-ref', 'S002'])['result']['status'] == 'registered'

    # 6. Tampering registrations/0001.json still fails closed with IntegrityError.
    tampered = c.read(reg_path)
    tampered['declaration']['label'] = 'tampered'
    reg_path.unlink()
    c.write(reg_path, tampered)
    reg_path.chmod(0o400)
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S002'])
    bridge._handle(server, reg_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'integrity_error'


def test_terminal_caller_error_rejects_tampered_and_orphaned_recovered_outcome(
        tmp_path, monkeypatch, execution_registry):
    import time
    from scidiscovery.research_loop import atomic_files, execution, public_output

    def setup_server(case_root, mp):
        server = _server(case_root, mp)
        claims = case_root / 'worker-submissions'
        server.claims.rename(claims)
        server.claims = claims
        server.config_path.write_text(json.dumps(server.configuration))
        c.write(server.record / 'experiment-config.json', server.configuration)
        mp.setattr(execution, 'record', lambda *args: server.record)
        mp.setattr(c, 'settings', lambda *args: {})
        mp.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])
        mp.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))
        return server, claims

    # 1. Recovered fetch followed by compile CallerError: verify tamper cases in recovered-outcome.json
    #    and deleting fetches/0001.json after recovery all raise IntegrityError.
    with monkeypatch.context() as mp:
        case1 = tmp_path / 'tampered'
        server, claims = setup_server(case1, mp)

        def transfer(source, target):
            target.write_bytes(b'original')
            return dict(source=source, path=str(target), size_bytes=8,
                sha256=hashlib.sha256(b'original').hexdigest())

        adapter = SimpleNamespace(fetch_file=transfer)
        mp.setattr(e, 'load', lambda config, **kw: adapter)
        publish = atomic_files.publish_bytes

        def fail_receipt(path, *a, **kw):
            if path.parent.name == 'fetches':
                raise OSError('simulated receipt write failure')
            return publish(path, *a, **kw)

        s1_raw = bridge._encoded(dict(submission_ref='S001',
            arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
        mp.setattr(atomic_files, 'publish_bytes', fail_receipt)
        bridge._handle(server, s1_raw)
        mp.setattr(atomic_files, 'publish_bytes', publish)
        assert c.read(claims / 'S001/response.json')['result']['status'] == 'integrity_error'

        time.sleep(0.02)
        mp.setattr(e, 'main',
            lambda argv: (print(json.dumps(e.caller_feedback(e.CallerError('Fix compile')))), 2)[1])
        bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
        mp.setattr(e, 'main', lambda *a: pytest.fail('Fetch recovery must not redispatch'))
        bridge._handle(server, s1_raw)
        assert c.read(server.directory / 'response.json')['result']['status'] == 'fetched'
        rec_path = claims / 'S001/recovered-outcome.json'
        orig_rec = c.read(rec_path)
        assert bridge.terminal_caller_error(case1, dict(step=1), server.record) == dict(
            diagnostic='Fix compile', arguments=['compile'])

        decoy = case1 / 'decoy.json'
        decoy.write_text('{"decoy": true}')
        tamper_variants = [
            dict(orig_rec, result=dict(orig_rec['result'], path='code/other.py')),
            dict(orig_rec, receipts=[]),
            dict(orig_rec, receipts=[dict(command='fetch', original=e.proof(decoy))]),
            dict(orig_rec, receipt_version=1),
            dict(orig_rec, receipt_version=2),
            dict(orig_rec, receipt_version=True),
            dict(orig_rec, receipt_version=99),
        ]
        for mutated in tamper_variants:
            c.write(rec_path, mutated)
            with pytest.raises(e.IntegrityError):
                bridge.terminal_caller_error(case1, dict(step=1), server.record)
        c.write(rec_path, orig_rec)
        assert bridge.terminal_caller_error(case1, dict(step=1), server.record) == dict(
            diagnostic='Fix compile', arguments=['compile'])

        # Deleting fetches/0001.json after recovery raises IntegrityError.
        (Path(server.configuration['record_dir']) / 'fetches/0001.json').unlink()
        with pytest.raises(e.IntegrityError):
            bridge.terminal_caller_error(case1, dict(step=1), server.record)

    # 2. Orphaned recovered-outcome.json on an ordinary claim or an incomplete claim raises IntegrityError.
    with monkeypatch.context() as mp:
        case2 = tmp_path / 'orphan'
        server2, claims2 = setup_server(case2, mp)
        bridge._handle(server2, bridge._encoded(dict(submission_ref='S001',
            arguments=['memo', '--kind', 'next', '--text', 'Ordinary memo'])))
        assert c.read(server2.directory / 'response.json')['code'] == 0
        orphan_payload = dict(
            submission=e.proof(claims2 / 'S001/binding.json'),
            original_response=e.proof(claims2 / 'S001/response.json'),
            code=0, result=c.read(claims2 / 'S001/response.json')['result'], calls=[], receipts=[])
        c.write(claims2 / 'S001/recovered-outcome.json', orphan_payload)
        with pytest.raises(e.IntegrityError, match='recovery outcome'):
            bridge.terminal_caller_error(case2, dict(step=1), server2.record)
        (claims2 / 'S001/recovered-outcome.json').unlink()

        # Incomplete claim (missing outcome.json and response.json) with orphaned recovered-outcome.json.
        incomplete_claim = claims2 / 'S002'
        incomplete_claim.mkdir()
        inc_req = dict(submission_ref='S002', arguments=['memo', '--kind', 'next', '--text', 'Incomplete'])
        bridge._publish(incomplete_claim / 'submit.json', bridge._encoded(inc_req))
        c.write(incomplete_claim / 'binding.json', dict(step=1, attempt=0, configuration=server2.configuration,
            retained_at_start=False, submission=e.proof(incomplete_claim / 'submit.json'), proof_version=2,
            submission_seq=2))
        c.write(incomplete_claim / 'recovered-outcome.json', dict(orphan_payload))
        with pytest.raises(e.IntegrityError, match='recovery outcome'):
            bridge.terminal_caller_error(case2, dict(step=1), server2.record)


def test_cross_attempt_handle_retained_does_not_mutate_prior_attempt_claim(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import atomic_files

    class Crash(BaseException):
        pass

    # 1. Missing both response.json and outcome.json on Attempt 0's memo claim.
    with monkeypatch.context() as mp:
        server = _server(tmp_path / 'memo', mp)
        raw = bridge._encoded(dict(submission_ref='S001',
            arguments=['memo', '--kind', 'next', '--text', 'Cross-attempt immutability']))
        orig_publish = bridge._publish

        def crash_response(path, data):
            if Path(path) == server.claims / 'S001/response.json':
                raise Crash()
            return orig_publish(path, data)

        mp.setattr(bridge, '_publish', crash_response)
        with pytest.raises(Crash):
            bridge._handle(server, raw)
        mp.setattr(bridge, '_publish', orig_publish)
        claim = server.claims / 'S001'
        assert not (claim / 'response.json').exists() and not (claim / 'outcome.json').exists()
        before_files = {p.name: p.read_bytes() for p in claim.iterdir()}

        server.client['attempt'] = 1
        server.configuration['native_attempt']['number'] = 1
        mp.setattr(e, 'main', lambda *a: pytest.fail('Cross-attempt retained retry must not redispatch'))
        bridge._handle(server, raw, retained=True)
        reply = c.read(server.directory / 'response.json')
        assert reply['code'] == 0 and reply['result']['status'] == 'memo_recorded'
        assert reply['result']['memo_id'] == 'M001'
        assert reply['result']['recovery']['attempt'] == 0
        assert reply['result']['recovery']['current_attempt_match'] is False
        assert not (claim / 'response.json').exists()
        assert not (claim / 'outcome.json').exists()
        assert {p.name: p.read_bytes() for p in claim.iterdir()} == before_files

    # 2. Existing integrity_error response.json without outcome.json on Attempt 0's fetch claim.
    with monkeypatch.context() as mp:
        server2 = _server(tmp_path / 'fetch', mp)
        server2.config_path.write_text(json.dumps(server2.configuration))
        mp.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server2.work))

        def transfer(source, target):
            target.write_bytes(b'original')
            return dict(source=source, path=str(target), size_bytes=8,
                sha256=hashlib.sha256(b'original').hexdigest())

        adapter = SimpleNamespace(fetch_file=transfer)
        mp.setattr(e, 'load', lambda config, **kw: adapter)
        publish = atomic_files.publish_bytes

        def fail_receipt(path, *a, **kw):
            if path.parent.name == 'fetches':
                raise OSError('simulated receipt write failure')
            return publish(path, *a, **kw)

        orig_write = c.write

        def crash_outcome(path, value):
            if Path(path) == server2.claims / 'S001/outcome.json':
                raise Crash()
            return orig_write(path, value)

        raw2 = bridge._encoded(dict(submission_ref='S001',
            arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
        mp.setattr(atomic_files, 'publish_bytes', fail_receipt)
        mp.setattr(c, 'write', crash_outcome)
        with pytest.raises(Crash):
            bridge._handle(server2, raw2)
        mp.setattr(c, 'write', orig_write)
        mp.setattr(atomic_files, 'publish_bytes', publish)
        claim2 = server2.claims / 'S001'
        assert (claim2 / 'response.json').exists() and not (claim2 / 'outcome.json').exists()
        first_error_bytes = (claim2 / 'response.json').read_bytes()

        server2.client['attempt'] = 1
        server2.configuration['native_attempt']['number'] = 1
        mp.setattr(e, 'load', lambda *a, **kw: pytest.fail('Cross-attempt fetch must not re-load adapter'))
        bridge._handle(server2, raw2, retained=True)
        reply2 = c.read(server2.directory / 'response.json')
        assert reply2['code'] == 0 and reply2['result']['status'] == 'fetched'
        assert reply2['result']['recovery']['attempt'] == 0
        assert reply2['result']['recovery']['current_attempt_match'] is False
        assert (claim2 / 'response.json').read_bytes() == first_error_bytes
        assert not (claim2 / 'outcome.json').exists()
        assert not (claim2 / 'recovered-outcome.json').exists()


def test_sealed_v1_research_declare_parity_across_handle_and_recover_submission(
        tmp_path, monkeypatch, execution_registry):
    from scidiscovery.research_loop import execution, worker_research

    # 1. Tracked sealed v1 research-declare (metadata-publication.json present):
    #    deleting research original OR symlinking metadata-publication.json fails in BOTH
    #    _recover_submission and same-ref _handle (and terminal_caller_error).
    case1 = tmp_path / 'tracked'
    server = _server(case1, monkeypatch)
    claims = case1 / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    server.configuration['research_strategy_version'] = 3
    server.configuration['worker_research_goal_id'] = 'goal-test'
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)

    claim = claims / 'S001'
    claim.mkdir()
    s1_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['research-declare', '--declare', 'm1', '--question', 'Why?']))
    bridge._publish(claim / 'submit.json', s1_raw)
    binding = dict(step=1, attempt=0, configuration=server.configuration,
        retained_at_start=False, submission=e.proof(claim / 'submit.json'), proof_version=1)
    c.write(claim / 'binding.json', binding)
    original_claim = bridge._operation_claim_binding(binding, e.proof(claim / 'binding.json'), 'S001')
    previous = worker_research.load(server.configuration, recover=True)
    current = worker_research.declare(server.configuration, previous,
        dict(declarations=[dict(action='declare', mechanism_ref='w001.m1', question='Why?')]))
    result = dict(status='research_declared', accepted=False,
        research=worker_research.project(current), mechanism_ref='w001.m1')
    receipt = Path(server.configuration['record_dir']) / 'research/000001.json'
    with e.metadata_claim(original_claim):
        assert e._metadata_prepare('research-declare', receipt, current, result)
        worker_research._publish_head(server.configuration, current, receipt)

    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('v1 research-declare must not redispatch'))
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'research_declared'
    assert (claim / 'outcome.json').exists() and (claim / 'response.json').exists()
    assert bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])['result']['status'] == 'research_declared'
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'research_declared'

    # (a) Symlinking metadata-publication.json fails closed in both exp resume and same-ref _handle.
    pub_path = claim / 'metadata-publication.json'
    pub_bytes = pub_path.read_bytes()
    outside = case1 / 'outside-pub.json'
    outside.write_bytes(pub_bytes)
    pub_path.unlink()
    pub_path.symlink_to(outside)
    with pytest.raises(e.IntegrityError, match='ordinary original'):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    bridge._handle(server, s1_raw)
    reply_symlink = c.read(server.directory / 'response.json')
    assert reply_symlink['code'] == 3 and reply_symlink['result']['status'] == 'integrity_error'
    with pytest.raises(e.IntegrityError, match='ordinary original'):
        bridge.terminal_caller_error(case1, dict(step=1), server.record)

    # Restore real metadata-publication.json and confirm both paths succeed again.
    pub_path.unlink()
    pub_path.write_bytes(pub_bytes)
    assert bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])['result']['status'] == 'research_declared'
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'research_declared'

    # (b) Deleting the research original fails closed in both exp resume and same-ref _handle.
    receipt.unlink()
    with pytest.raises(e.IntegrityError):
        bridge._recover_submission(server, ['resume', '--submission-ref', 'S001'])
    bridge._handle(server, s1_raw)
    reply_deleted = c.read(server.directory / 'response.json')
    assert reply_deleted['code'] == 3 and reply_deleted['result']['status'] == 'integrity_error'
    with pytest.raises(e.IntegrityError):
        bridge.terminal_caller_error(case1, dict(step=1), server.record)

    # 2. Historical v1 research-declare without metadata-publication.json succeeds in BOTH paths.
    case2 = tmp_path / 'historical'
    server2 = _server(case2, monkeypatch)
    claim2 = server2.claims / 'S001'
    claim2.mkdir()
    req2 = dict(submission_ref='S001', arguments=['research-declare', '--declare', 'm1', '--question', 'Why?'])
    raw2 = bridge._encoded(req2)
    bridge._publish(claim2 / 'submit.json', raw2)
    c.write(claim2 / 'binding.json', dict(step=1, attempt=0, configuration=server2.configuration,
        retained_at_start=False, submission=e.proof(claim2 / 'submit.json'), proof_version=1))
    resp2 = dict(code=0, result=dict(status='research_declared', mechanism_ref='w001.m1'),
        submission_ref='S001', request=req2)
    bridge._publish(claim2 / 'response.json', bridge._encoded(resp2))
    c.write(claim2 / 'outcome.json', dict(submission=e.proof(claim2 / 'binding.json'),
        response=e.proof(claim2 / 'response.json'), calls=[], receipts=[]))
    assert not (claim2 / 'metadata-publication.json').exists()
    assert bridge._recover_submission(server2, ['resume', '--submission-ref', 'S001'])['result']['status'] == 'research_declared'
    bridge._handle(server2, raw2)
    hist_reply = c.read(server2.directory / 'response.json')
    assert hist_reply['code'] == 0 and hist_reply['result']['status'] == 'research_declared'


def test_legacy_without_submission_seq_sealed_recoverable_fetch_preserves_later_caller_error(
        tmp_path, monkeypatch, execution_registry):
    import time
    from scidiscovery.research_loop import atomic_files, execution, public_output
    server = _server(tmp_path, monkeypatch)
    claims = tmp_path / 'worker-submissions'
    server.claims.rename(claims)
    server.claims = claims
    server.config_path.write_text(json.dumps(server.configuration))
    c.write(server.record / 'experiment-config.json', server.configuration)
    monkeypatch.setattr(execution, 'record', lambda *args: server.record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr(public_output, 'cleaner', lambda *args: lambda value, limit: value[:limit])
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda _: dict(work=server.work))

    def transfer(source, target):
        target.write_bytes(b'original')
        return dict(source=source, path=str(target), size_bytes=8,
            sha256=hashlib.sha256(b'original').hexdigest())

    adapter = SimpleNamespace(fetch_file=transfer)
    monkeypatch.setattr(e, 'load', lambda config, **kw: adapter)
    publish = atomic_files.publish_bytes

    def fail_receipt(path, *a, **kw):
        if path.parent.name == 'fetches':
            raise OSError('simulated receipt write failure')
        return publish(path, *a, **kw)

    # T1: Sealed recoverable fetch without submission_seq.
    s1_raw = bridge._encoded(dict(submission_ref='S001',
        arguments=['fetch', '--source', '/app/model.py', '--to', 'code/model.py']))
    monkeypatch.setattr(atomic_files, 'publish_bytes', fail_receipt)
    bridge._handle(server, s1_raw)
    monkeypatch.setattr(atomic_files, 'publish_bytes', publish)
    assert c.read(claims / 'S001/response.json')['result']['status'] == 'integrity_error'

    s1_binding_path = claims / 'S001/binding.json'
    s1_binding = c.read(s1_binding_path)
    old_claim = bridge._operation_claim_binding(s1_binding, e.proof(s1_binding_path), 'S001')
    old_ready_path = e._fetch_ready_path(e.Records(server.configuration), old_claim)
    ready = c.read(old_ready_path)
    s1_binding.pop('submission_seq')
    c.write(s1_binding_path, s1_binding)
    s1_outcome = c.read(claims / 'S001/outcome.json')
    s1_outcome['submission'] = e.proof(s1_binding_path)
    c.write(claims / 'S001/outcome.json', s1_outcome)
    new_claim = bridge._operation_claim_binding(s1_binding, e.proof(s1_binding_path), 'S001')
    new_ready_path = e._fetch_ready_path(e.Records(server.configuration), new_claim)
    old_ready_path.unlink()
    ready['claim'] = new_claim
    atomic_files.publish_bytes(new_ready_path, e.encoded(ready), mode=0o400)
    assert 'submission_seq' not in c.read(s1_binding_path)

    # T2 > T1: Later compile CallerError without submission_seq.
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main',
        lambda argv: (print(json.dumps(e.caller_feedback(e.CallerError('Fix legacy compile')))), 2)[1])
    bridge._handle(server, bridge._encoded(dict(submission_ref='S002', arguments=['compile'])))
    s2_binding_path = claims / 'S002/binding.json'
    s2_binding = c.read(s2_binding_path)
    s2_binding.pop('submission_seq')
    c.write(s2_binding_path, s2_binding)
    s2_outcome = c.read(claims / 'S002/outcome.json')
    s2_outcome['submission'] = e.proof(s2_binding_path)
    c.write(claims / 'S002/outcome.json', s2_outcome)
    assert 'submission_seq' not in c.read(s2_binding_path)
    assert max(s1_binding_path.stat().st_mtime_ns, new_ready_path.stat().st_mtime_ns) < (claims / 'S002/outcome.json').stat().st_mtime_ns

    # Before recovery: terminal_caller_error preserves S002 under use_seq=False.
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Fix legacy compile', arguments=['compile'])

    # T3 > T2: Recover S001 so recovered-outcome.json has a newer mtime than S002/outcome.json.
    time.sleep(0.02)
    monkeypatch.setattr(e, 'main', lambda *a: pytest.fail('Legacy fetch recovery must not redispatch'))
    monkeypatch.setattr(e, 'load', lambda *a, **kw: pytest.fail('Legacy fetch recovery must not re-load adapter'))
    bridge._handle(server, s1_raw)
    assert c.read(server.directory / 'response.json')['result']['status'] == 'fetched'
    assert (claims / 'S001/recovered-outcome.json').exists()
    assert (claims / 'S001/recovered-outcome.json').stat().st_mtime_ns > (claims / 'S002/outcome.json').stat().st_mtime_ns

    # After recovery: terminal_caller_error still preserves S002 under use_seq=False.
    assert bridge.terminal_caller_error(tmp_path, dict(step=1), server.record) == dict(
        diagnostic='Fix legacy compile', arguments=['compile'])
