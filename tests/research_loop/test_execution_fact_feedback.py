"""Exact-call feedback through existing CLI/bridge, without a native or solver."""
from collections import Counter
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import threading

import pytest

from execution_fixtures import (DifferentExternalIdentity, execution_registry,
    remote_registry)
from test_mutable_run_inputs import (fixed_code, live_fragment, live_terminal_code,
    _code, _research)
from scidiscovery.research_loop import (accepted_budget, contracts as c,
    controller, execution_facts, experiments as e, native, worker_execution_bridge)
from scidiscovery.research_loop.local_experiments import LocalExecution


def _server(root, job, record, config):
    work=c.workspace(root,job['step']);path=work/'work/version-config.json'
    def forbidden(*args,**options):pytest.fail('Feedback launched a native or local process')
    return SimpleNamespace(work=work,record=record,config_path=path,
        client=c.read(path),configuration=config,stop=threading.Event(),
        environment={},launch=forbidden)


def _fact(result):
    view=result['execution_facts']
    assert view['scope']['kind']=='single_call' and view['observed_calls']==1
    assert view['coverage']=='accepted_scope' and view['additional_calls']==0
    return view['calls'][0]


@pytest.mark.parametrize('status',['known_success','known_failed'])
def test_large_single_terminal_navigation_keeps_exact_machine_fact_and_error(status):
    error=dict(code='solver_failed',diagnostic='Original validation failed',returncode=7)
    fact=dict(call_id='call-A',status=status,observation_basis='accepted_terminal',
        scientific_result='invalid' if status=='known_failed' else 'available',
        native_attempt=3,native_state='failed' if status=='known_failed' else 'succeeded',
        selected_code=dict(commit='a'*40,entry='code/original.py'))
    if status=='known_failed':fact['public_error']=error
    aliases=['work/retained-experiments/call-A/outputs/'+f'artifact-{index:02d}-'+'x'*140+'.npz'
        for index in range(27)]
    original=deepcopy(fact)
    view=execution_facts.render(facts=[fact],scope=dict(kind='single_call',node='current'),
        public_refs={'call-A':dict(result=aliases)},coverage='accepted_scope')
    row,=view['calls']
    assert view['omitted_rows']==0 and view['observed_calls']==1
    for key in ('call_id','status','observation_basis','scientific_result','native_attempt','native_state'):
        assert row[key]==fact[key]
    assert row['selected_code']['commit']=='a'*40 and row['selected_code']['entry']=='code/original.py'
    if status=='known_failed':assert row['public_error']==error
    assert row['navigation_omitted_count']+len(row['navigation']['result'])==27
    assert row['navigation']['result']==aliases[:len(row['navigation']['result'])]
    assert len(execution_facts.serialized_bytes(view))<=execution_facts.MAX_BYTES
    assert fact==original


def test_local_bridge_distinguishes_current_query_from_frozen_collection(
        live_fragment,live_terminal_code,monkeypatch):
    root,job,record=live_fragment;row=live_terminal_code()
    config=row['config'];call=row['accepted']['call_id']
    server=_server(root,job,record,config)
    counts=Counter()
    for name in ('status_details','collect_original'):
        original=getattr(LocalExecution,name)
        def counted(self,*args,_name=name,_original=original,**options):
            counts[_name]+=1
            return _original(self,*args,**options)
        monkeypatch.setattr(LocalExecution,name,counted)
    def forbidden(*args,**options):pytest.fail('Active W feedback accepted a stopped inventory')
    monkeypatch.setattr(c,'accept_current_inventory',forbidden)
    before={name:(row['directory']/name).read_bytes() for name in (
        'accepted.json','completed.json','submission.json','terminal.json')}

    reply=worker_execution_bridge._execute(server,['query','--call-id',call])
    assert reply['code']==0 and reply['result']['state']=='succeeded'
    assert 'research_note_hint' not in reply['result']
    fact=_fact(reply['result'])
    assert fact['call_id']==call and fact['status']=='known_success'
    assert fact['observation_basis']=='current_observation'
    assert fact['scientific_result']=='not_accepted'
    assert counts==dict(status_details=1)
    assert not (row['directory']/'execution-observation.json').exists()

    reply=worker_execution_bridge._execute(server,['collect','--call-id',call])
    assert reply['code']==0 and reply['result']['status']=='collected'
    fact=_fact(reply['result'])
    assert fact['observation_basis']=='accepted_terminal'
    # This fixture retains an output file but supplies no optional result.json.
    assert fact['scientific_result']=='missing'
    assert fact['selected_code']['commit']==row['accepted']['code_version']['commit']
    assert fact['native_attempt']==0
    alias=f'work/retained-experiments/{call}/outputs/result.txt'
    assert alias in fact['navigation']['result']
    assert (c.workspace(root,job['step'])/alias).read_bytes()==row['output'].read_bytes()
    assert counts==dict(status_details=2,collect_original=1)
    saved=(row['directory']/'execution-observation.json').read_bytes()

    reply=worker_execution_bridge._execute(server,['query','--call-id',call])
    assert _fact(reply['result'])['observation_basis']=='accepted_terminal'
    assert any(item['name']=='result.txt' for item in reply['result']['outputs'])
    assert reply['result']['state']=='succeeded' and 'status' not in reply['result']
    assert counts==dict(status_details=3,collect_original=1)
    assert (row['directory']/'execution-observation.json').read_bytes()==saved
    assert all((row['directory']/name).read_bytes()==raw for name,raw in before.items())
    public=json.dumps(reply['result']['execution_facts'])
    assert str(root) not in public and 'host-runtime' not in public


def _remote_owner(tmp_path,*,backend,outcome='known_success'):
    public=tmp_path/'public';public.mkdir()
    goal=public/'goal.md';goal.write_text('Use exact public observations.')
    root=tmp_path/'instance';configuration=dict(outcome=outcome)
    backend_options=(dict(native_backend='pi',native_options=dict(workspace='workspace-write',
        network=True,web='disabled',subagents=False),model='fixture/exact-model',service_tier=None)
        if backend=='pi' else dict(native_backend='protocol',native_options={},model='no-model'))
    controller.prepare(root,goal,public,['never-launched'],max_tokens=1000,
        max_seconds=100,max_steps=8,reasoning_effort='high',search_policy=None,
        experiment_mode='local',execution_config=dict(executor='remote_execution:fixture',
            configuration=configuration),**backend_options)
    job=c.build_job(root,1,'W',[]);record=c.host_record(c.workspace(root,1))
    intent=dict(step=1,task_ref=c.record_ref(root/'jobs/001.json'),
        **native.profiles.binding(c.settings(root),job))
    accepted_budget.accept_native(root,1,record,intent)
    writer=native.runtime.process_identity(os.getpid(),intent['task_ref'])
    for name in ('runner-process.json','native-process.json'):c.write(record/name,writer)
    work=c.workspace(root,1);path=work/'work/version-config.json'
    config=e.configure(root,1,'remote_execution:fixture',configuration,path)
    source=_code(root,job,raw=b'{"message":"remote-original"}')
    research=work/'work/research.json';c.write(research,_research(config))
    return root,job,record,config,source,research


@pytest.mark.parametrize('backend',['protocol','pi'])
def test_remote_metricless_run_query_collect_keep_original_provider_counts(
        tmp_path,remote_registry,fixed_code,monkeypatch,backend):
    root,job,record,config,source,research=_remote_owner(tmp_path,backend=backend)
    server=_server(root,job,record,config);counts=Counter()
    for name in ('prepare','submit','status_details','collect_original'):
        original=getattr(DifferentExternalIdentity,name)
        def counted(self,*args,_name=name,_original=original,**options):
            counts[_name]+=1
            return _original(self,*args,**options)
        monkeypatch.setattr(DifferentExternalIdentity,name,counted)
    def forbidden(*args,**options):pytest.fail('Exact-call feedback scanned a stopped inventory')
    monkeypatch.setattr(c,'accept_current_inventory',forbidden)

    reply=worker_execution_bridge._execute(server,['run','--script',str(source),
        '--research',str(research)])
    assert reply['code']==0 and reply['result']['status']=='known_success'
    call=reply['result']['call_id'];fact=_fact(reply['result'])
    assert fact['call_id']==call and fact['scientific_result']=='available'
    assert fact['observation_basis']=='accepted_terminal'
    assert 'metrics' not in reply['result'] and 'result' not in reply['result']
    assert counts==dict(prepare=1,submit=1,status_details=1,collect_original=1)
    directory=e.Records(config).directory(call)
    originals={name:(directory/name).read_bytes() for name in (
        'accepted.json','completed.json','submission.json','execution-observation.json')}

    query=worker_execution_bridge._execute(server,['query','--call-id',call])
    collect=worker_execution_bridge._execute(server,['collect','--call-id',call])
    assert query['code']==collect['code']==0
    assert _fact(query['result'])['observation_basis']=='accepted_terminal'
    assert 'research_note_hint' not in query['result']
    assert _fact(collect['result'])['scientific_result']=='available'
    assert collect['result']['outputs'] and 'metrics' not in collect['result']
    assert counts==dict(prepare=1,submit=1,status_details=2,collect_original=2)
    assert all((directory/name).read_bytes()==raw for name,raw in originals.items())


def test_unknown_remote_run_and_exact_query_never_replay(
        tmp_path,remote_registry,fixed_code,monkeypatch):
    root,job,record,config,source,research=_remote_owner(tmp_path,backend='protocol',outcome='unknown')
    server=_server(root,job,record,config);submissions=[]
    original=DifferentExternalIdentity.submit
    def submit(self,payload):
        submissions.append(payload.name)
        return original(self,payload)
    monkeypatch.setattr(DifferentExternalIdentity,'submit',submit)
    run=worker_execution_bridge._execute(server,['run','--script',str(source),
        '--research',str(research)])
    assert run['code']==2 and run['result']['status']=='unknown'
    call=run['result']['call_id']
    assert _fact(run['result'])['status']=='unknown'
    assert run['result']['execution_facts']['unresolved_calls']==1
    query=worker_execution_bridge._execute(server,['query','--call-id',call])
    assert _fact(query['result'])['status']=='unknown'
    assert _fact(query['result'])['observation_basis']=='current_observation'
    assert submissions==[call]
    assert not (e.Records(config).directory(call)/'execution-observation.json').exists()


def test_projection_preserves_arbitrary_adapter_values_and_performs_no_reads(monkeypatch):
    accepted=dict(call_id='opaque-call',native_attempt=dict(number=2),
        code_version=dict(commit='a'*40),script=dict(path='/private/source'))
    result=dict(status='known_success',call_id='opaque-call',
        metric='domain.metric',result=dict(status='available',metrics=[dict(name='score',value=.75)]),
        domain_report=dict(custom='unchanged'))
    original=deepcopy(result)
    observed=dict(status='known_success',public_result=deepcopy(result),scientific_outputs=[])
    def forbidden(*args,**options):pytest.fail('A feedback consumer acquired new state')
    for name in ('open','stat','resolve'):monkeypatch.setattr(Path,name,forbidden)
    monkeypatch.setattr(e,'load',forbidden)
    value=e._execution_feedback(result,accepted=accepted,observed=observed,command='run',
        operation_started=True,work=None)
    assert all(value[key]==item for key,item in original.items()) and result==original
    assert _fact(value)['selected_code']['commit']=='a'*40
    assert '/private' not in json.dumps(value['execution_facts'])


@pytest.mark.parametrize('command',['run','query'])
@pytest.mark.parametrize('status',['known_success','known_failed'])
def test_fast_terminal_reuses_verified_public_descriptors_without_reacquisition(monkeypatch,command,status):
    work=Path('/public/exact-task');call='accepted-original'
    name='execution-logs-2/stderr.txt';path=str(work/'work/retained-experiments'/call/'outputs'/name)
    descriptor=dict(name=name,local_path=path,size_bytes=31,media_type='text/plain')
    item=dict(name=name,path=path,size_bytes=31,source=dict(path=path,size_bytes=31),descriptor=descriptor)
    observed=dict(status=status,scientific_outputs=[item],public_result=dict(status=status))
    accepted=dict(call_id=call)
    result=dict(call_id=call,**(dict(status=status) if command=='run' else
        dict(state='succeeded' if status=='known_success' else 'failed')))
    original=deepcopy(result);saved=deepcopy(observed)
    def forbidden(*args,**options):pytest.fail('Fast terminal feedback reacquired an accepted original')
    for method in ('open','stat','resolve'):monkeypatch.setattr(Path,method,forbidden)
    for method in ('read','proof','verify_observation','scientific_outputs'):monkeypatch.setattr(e,method,forbidden)
    value=e._execution_feedback(result,accepted=accepted,observed=observed,
        command=command,operation_started=True,work=work)
    assert all(value[key]==item for key,item in original.items())
    assert value['outputs']==[dict(name=name,path=path,size_bytes=31,
        media_type='text/plain',retention='retained_original')]
    assert _fact(value)['navigation']['result']==[f'work/retained-experiments/{call}/outputs/{name}']
    assert result==original and observed==saved


@pytest.mark.parametrize('missing',['proof_size','descriptor_size','outside_slot','unverified'])
def test_fast_terminal_never_invents_output_size_or_public_slot(monkeypatch,missing):
    work=Path('/public/exact-task');call='accepted-original';name='result.txt'
    path=str(work/'work/retained-experiments'/call/'outputs'/name)
    item=dict(name=name,path=path,size_bytes=31,
        descriptor=dict(name=name,local_path=path,size_bytes=31,media_type='text/plain'))
    if missing=='proof_size':item.pop('size_bytes')
    elif missing=='descriptor_size':item['descriptor'].pop('size_bytes')
    elif missing=='outside_slot':item['path']='/private/retained-original'
    observed=None if missing=='unverified' else dict(status='known_success',scientific_outputs=[item])
    def forbidden(*args,**options):pytest.fail('A missing frozen size triggered IO')
    for method in ('open','stat','resolve'):monkeypatch.setattr(Path,method,forbidden)
    value=e._execution_feedback(dict(status='known_success',call_id=call),
        accepted=dict(call_id=call),observed=observed,command='run',operation_started=True,work=work)
    assert 'outputs' not in value and value['status']=='known_success'


def test_registered_progress_keeps_original_provider_error_without_requery(
        live_fragment,live_terminal_code,monkeypatch):
    row=live_terminal_code();call=row['accepted']['call_id']
    error=dict(code='TimeoutError',diagnostic='Original terminal response timed out',
        cleanup_confirmed=False,transport_complete=False)
    queries=[]
    def details(self,call_id):
        queries.append(call_id)
        return dict(call_id=call_id,state='unknown',public_error=error)
    monkeypatch.setattr(LocalExecution,'status_details',details)
    result=e.progress(row['config'])
    assert queries==[call]
    assert result['calls'][0]['status']=='unknown' and result['calls'][0]['public_error']==error


@pytest.mark.parametrize('state',['accepted','submitted','queued','running','cancelling'])
def test_live_feedback_retains_supported_pending_states(state):
    accepted=dict(call_id='pending-original',native_attempt=dict(number=1))
    response=dict(state=state,call_id='pending-original')
    original=deepcopy(response)
    result=e._execution_feedback(response,accepted=accepted,observed=None,
        command='query',operation_started=True,work=None)
    fact=_fact(result);view=result['execution_facts']
    assert response==original and result['state']==state
    assert fact['call_id']==result['call_id']=='pending-original'
    assert fact['status']==fact['native_state']==state
    assert fact['observation_basis']=='current_observation'
    assert fact['scientific_result']=='not_accepted'
    assert view['unresolved_calls']==1 and view['status_counts'][state]==1
    assert 'research_note_hint' not in result


@pytest.mark.parametrize('status',['known_success','known_failed'])
@pytest.mark.parametrize('command',['run','collect'])
def test_note_hint_accepts_terminal_failure_diagnostics_without_new_reads(monkeypatch,status,command):
    accepted=dict(call_id='exact-original')
    observed=dict(status=status,scientific_outputs=[])
    def forbidden(*args,**options):pytest.fail('Note hint acquired new originals')
    for name in ('open','stat','resolve'):monkeypatch.setattr(Path,name,forbidden)
    e._execution_feedback(dict(status=status if command=='run' else 'collected'),
        accepted=accepted,observed=observed,command=command,operation_started=True,work=None)


@pytest.mark.parametrize('status,observed,started',[
    ('submitted',None,True),('unknown',None,True),('caller_error',None,False),
    ('integrity_error',dict(status='known_failed'),True),
    ('known_success',dict(status='known_success'),False)])
def test_note_hint_skips_unaccepted_or_nonfresh_results(status,observed,started):
    result=e._execution_feedback(dict(status=status),accepted=dict(call_id='exact-original'),
        observed=observed,command='run',operation_started=started,work=None)
    assert 'research_note_hint' not in result


def test_cli_nonascii_fact_view_obeys_its_actual_wire_byte_bound(
        tmp_path,remote_registry,fixed_code,capsys):
    root,job,record,config,source,research=_remote_owner(tmp_path,backend='protocol')
    # Descriptor names remain within their established ASCII contract. The
    # selected code entry supports Unicode without changing that contract.
    selected=source.with_name('研究入口.py');source.rename(selected);source=selected
    path=c.workspace(root,job['step'])/'work/version-config.json'
    errors=[]
    with e.diagnostic_reporter(errors.append,clean=lambda value,limit:value):
        code=e.main(['--config',str(path),'run','--script',str(source),
            '--research',str(research)])
    assert code==0, [repr(error) for error in errors]
    raw=capsys.readouterr().out
    marker='"execution_facts":'
    start=raw.index(marker)+len(marker)
    start+=len(raw[start:])-len(raw[start:].lstrip())
    view,end=json.JSONDecoder().raw_decode(raw[start:])
    wire=raw[start:start+end].encode('utf-8')
    assert '研究入口.py' in wire.decode('utf-8')
    assert len(wire)<=execution_facts.MAX_BYTES
    assert view==json.loads(raw)['execution_facts']
    assert view['calls'][0]['selected_code']['entry']=='研究入口.py'


def test_optional_render_failure_preserves_cli_reply_but_identity_failure_stays_strict(
        live_fragment,live_terminal_code,monkeypatch):
    root,job,record=live_fragment;row=live_terminal_code()
    server=_server(root,job,record,row['config']);call=row['accepted']['call_id']
    def unavailable(**options):raise RuntimeError('/private/provider-display-failure')
    monkeypatch.setattr(execution_facts,'render',unavailable)
    reply=worker_execution_bridge._execute(server,['query','--call-id',call])
    assert reply['code']==0 and reply['result']['state']=='succeeded'
    assert reply['result']['call_id']==call
    assert reply['result']['execution_facts']==execution_facts.unavailable(
        scope=dict(kind='single_call',node='current'))
    assert '/private' not in json.dumps(reply['result'])
    def invalid_original(self,call_id,**options):
        raise e.IntegrityError('Original accepted identity changed')
    monkeypatch.setattr(e.Records,'accepted',invalid_original)
    reply=worker_execution_bridge._execute(server,['query','--call-id',call])
    assert reply['code']==3 and reply['result']['status']=='integrity_error'
    assert 'execution_facts' not in reply['result']


def test_retained_unknown_keeps_original_public_cause_and_diagnostic():
    error=dict(code='TimeoutError',diagnostic='Original query lost its terminal response')
    original=dict(code=3,result=dict(status='unknown',call_id='original-call',state='running',
        note='Transport closed before the original response.',public_error=error,
        diagnostic=dict(path='work/experiment/diagnostics/Doriginal.json'),
        calls=[dict(call_id='original-call',status='unknown',public_error=error)]))
    retained=worker_execution_bridge._pending_cache(original,[dict(call_id='original-call')])['result']
    assert retained['status']==retained['state']=='unknown'
    assert retained['public_error']==error and retained['calls'][0]['public_error']==error
    assert retained['diagnostic']==original['result']['diagnostic']


def test_bridge_publication_failure_still_returns_clean_original_cause(tmp_path,monkeypatch):
    import errno
    from scidiscovery.research_loop import public_output
    server=SimpleNamespace(configuration={},diagnostic_clean=public_output.cleaner(tmp_path,{}))
    monkeypatch.setattr(worker_execution_bridge,'_publish_diagnostic',lambda *args:None)
    reply=worker_execution_bridge._with_diagnostic(server,dict(code=3,result=dict(status='unknown')),
        TimeoutError(errno.ETIMEDOUT,f'Original private socket at {tmp_path}; token=synthetic-hidden-token'),'S001')
    result=reply['result']
    assert result['status']=='unknown' and result['public_error']['code']=='TimeoutError'
    assert 'ETIMEDOUT' in result['public_error']['diagnostic']
    assert str(tmp_path) not in json.dumps(result) and 'synthetic-hidden-token' not in json.dumps(result)


def test_bridge_keeps_opaque_provider_text_private_and_publishes_actual_errno_and_frames(tmp_path):
    from scidiscovery.research_loop import public_output
    private='hidden-operator@198.51.100.47 via hidden-jump.internal; opaque-ssh-material-8364'
    work=tmp_path/'task';directory=work/'work/experiment';directory.mkdir(parents=True)
    host=tmp_path/'private';host.mkdir()
    server=SimpleNamespace(work=work,directory=directory,diagnostic=host/'latest.json',
        client=dict(step=2,attempt=0),diagnostic_clean=public_output.cleaner(tmp_path,{}))
    try:raise OSError(5,private)
    except OSError as error:reference=worker_execution_bridge._publish_diagnostic(server,error,'S001')
    public=c.read(work/reference['path'])
    original=c.read(host/(reference['reference']+'.json'))
    assert private in original['note'] and private in original['traceback']
    assert public['submission_ref']=='S001' and public['error']=='OSError'
    assert public['causes'][0]['errno']==5 and 'EIO' in public['note']
    assert public['frames'] and reference['source_location']
    assert all(secret not in json.dumps(public) for secret in
        ('hidden-operator','198.51.100.47','hidden-jump.internal','opaque-ssh-material-8364'))


def test_thin_client_unknown_returns_clean_transport_exception(tmp_path,monkeypatch,capsys):
    def failed(*args,**kwargs):
        raise ValueError('Original submission slot was replaced; token=synthetic-hidden-token')
    monkeypatch.setattr(worker_execution_bridge,'client',failed)
    assert worker_execution_bridge.main(['--submission-directory',str(tmp_path),'query','--call-id','original'])==3
    result=json.loads(capsys.readouterr().out)
    assert result['status']=='unknown' and result['public_error']['code']=='ValueError'
    assert 'Original submission slot was replaced' in result['public_error']['diagnostic']
    assert 'synthetic-hidden-token' not in json.dumps(result)


def test_candidate_audit_receipt_retains_unknown_execution_cause_for_next_role(tmp_path,monkeypatch):
    from scidiscovery.research_loop import candidate_audit
    reference=dict(step=2,path='candidate-audit/outcome.json')
    error=dict(code='TimeoutError',diagnostic='Original audit adapter response ended before its cleanup acknowledgement')
    outcome=dict(candidate_id='candidate-original',result=dict(status='unknown',
        note='candidate_audit_dispatch_unknown',cleanup_confirmed=False,
        diagnostic=error['diagnostic'],public_error=error))
    monkeypatch.setattr(candidate_audit,'receipt_ref',lambda *args:reference)
    monkeypatch.setattr(candidate_audit,'_outcome',lambda *args:deepcopy(outcome))
    public=candidate_audit.public_receipt(tmp_path,reference)
    assert public['status']=='unknown' and public['qualification']=='not_completed'
    assert public['public_error']==error and public['diagnostic']==error['diagnostic']


def test_transport_destination_redaction_preserves_real_cause_and_host_process_prose():
    from scidiscovery.plugin_runtime.diagnostics import redact
    for target in ('destination hidden-node.internal', 'host="hidden-node.internal"',
            'endpoint=https://hidden-node.internal:8443/rpc', 'hostname node-private'):
        message='ConnectionResetError: errno=104; '+target+'; original response ended before acknowledgement'
        public=redact(message)
        assert 'hidden-node.internal' not in public and 'node-private' not in public
        assert 'ConnectionResetError: errno=104' in public
        assert 'original response ended before acknowledgement' in public
    assert redact('The host process exited before its terminal receipt')=='The host process exited before its terminal receipt'


def test_native_transport_exception_keeps_safe_actual_cause_without_request_body():
    from scidiscovery.research_loop import native_app_server,native_usage
    error=OSError(5,'private request prompt=hidden-control cookie=hidden-cookie','/private/native/request.json')
    captured=[]
    transport=native_app_server.Transport(dict(config={}),emit=captured.append,send=lambda value:None)
    transport.turn_submission_possible=True
    transport.diagnostic('rpc_response','native_io_error',error=error)
    selected=native_usage.actionable_stop(dict(technical_diagnostic=captured[0]['diagnostic']))
    assert selected['original_call_state']=='unknown'
    assert selected['public_error']['code']=='OSError'
    assert 'errno=5' in selected['public_error']['diagnostic']
    assert 'Input/output' in selected['public_error']['diagnostic']
    assert all(private not in json.dumps(selected) for private in
        ('hidden-control','hidden-cookie','/private/native/request.json'))


def test_optional_engineering_read_failure_keeps_actual_clean_cause(tmp_path,monkeypatch):
    from scidiscovery.research_loop import replay_check,public_output
    def failed(*args,**kwargs):raise OSError(5,'Original engineering receipt could not be read','/private/host/outcome.json')
    monkeypatch.setattr(e,'Records',failed)
    errors=[]
    with e.diagnostic_reporter(errors.append,clean=public_output.cleaner(tmp_path,{})):
        result=replay_check.public({},'original-call')
    assert result['status']=='unknown' and result['public_error']['code']=='OSError'
    assert 'EIO' in result['public_error']['diagnostic']
    assert '/private/host' not in json.dumps(result)
    assert len(errors)==1 and isinstance(errors[0],OSError)
