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
    assert binding['proof_version']==1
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
        def accepted(self,call):return dict(interface=dict(result_protocol=e.LOCAL_RESULT_PROTOCOL))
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
