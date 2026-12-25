"""Real CLI transport freezes output repair without changing native configuration."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scidiscovery.research_loop import contracts as c, continuation, execution, experiment_client
from execution_fixtures import execution_registry
from scidiscovery.research_loop import search as search_contract

pytestmark=pytest.mark.process_e2e


NATIVE = r'''import json,os,pathlib,sys
args=sys.argv[1:]
app_server='app-server' in args
if app_server:
 import shlex,subprocess
 try:
  import tomllib
 except ModuleNotFoundError:
  import tomli as tomllib
 wire_config={}
 def merge(target,source):
  for key,value in source.items():
   if isinstance(value,dict) and isinstance(target.get(key),dict):merge(target[key],value)
   else:target[key]=value
 for index,arg in enumerate(args[:-1]):
  if arg=='-c':merge(wire_config,tomllib.loads(args[index+1]))
 def send(value):print(json.dumps(value,separators=(',',':')),flush=True)
 def receive():return json.loads(sys.stdin.readline())
 request=receive();assert request['method']=='initialize';send(dict(id=request['id'],result={}))
 assert receive()['method']=='initialized';request=receive()
 if request['method']=='hooks/list':
  hooks=[]
  for name,key,event in [('PostToolUse','post_tool_use','postToolUse'),('PostModelRequest','post_model_request','postModelRequest'),('PostCompact','post_compact','postCompact')]:
   if name not in wire_config.get('hooks',{}):continue
   handler=wire_config['hooks'][name][0]['hooks'][0]
   hooks.append(dict(key='/<session-flags>/config.toml:'+key+':0:0',eventName=event,
    enabled=True,isManaged=False,trustStatus='untrusted',currentHash='sha256:'+'0'*64,
    source='sessionFlags',sourcePath='/<session-flags>/config.toml',handlerType='command',
    displayOrder=len(hooks),matcher=None,command=handler['command'],timeoutSec=handler['timeout'],
    additionalContextLimit=handler.get('additionalContextLimit'),**{'async':handler.get('async',False)}))
  send(dict(id=request['id'],result=dict(data=[dict(cwd=os.environ['THIN_HWA_WORKSPACE'],hooks=hooks,warnings=[],errors=[])])))
  raise SystemExit(0)
 resume=request['method']=='thread/resume'
 assert request['method'] in {'thread/start','thread/resume'},request
 start=request['params'];wire_work=pathlib.Path(os.environ['THIN_HWA_WORKSPACE'])
 wire_thread='11111111-2222-4333-8444-'+('%012d'%int(wire_work.name))
 if not resume and (wire_work/'work/launches').is_file():
  wire_thread='11111111-2222-4333-8444-'+('%012d'%(int(wire_work.name)+1000))
 send(dict(id=request['id'],result=dict(thread=dict(id=wire_thread,turns=[]),model=start['model'],cwd=str(wire_work),
  approvalPolicy=start['approvalPolicy'],sandbox=dict(type='workspaceWrite',writableRoots=[],networkAccess=wire_config['sandbox_workspace_write']['network_access']),
  reasoningEffort=wire_config.get('model_reasoning_effort'),serviceTier=start.get('serviceTier'))))
 request=receive();assert request['method']=='turn/start';turn=request['params'];wire_turn='fixture-repair' if resume else 'fixture-turn'
 send(dict(id=request['id'],result=dict(turn=dict(id=wire_turn,items=[],status='inProgress'))))
 prompt=turn['input'][0]['text']
 args=(['resume',wire_thread] if resume else [])+['--output-last-message',str(wire_work/'work/fake-final.json')]
else:
 prompt=sys.stdin.read();resume='resume' in args

def native_event(value):
 if not app_server:
  print(json.dumps(value),flush=True);return
 if value['type']!='turn.completed':return
 session=pathlib.Path(os.environ['CODEX_HOME'])/'sessions'/('rollout-'+wire_thread+'.jsonl')
 handler=wire_config['hooks']['PostModelRequest'][0]['hooks'][0]
 event=dict(session_id=wire_thread,cwd=str(wire_work),transcript_path=str(session),hook_event_name='PostModelRequest',
  status='completed',token_usage=value['usage'])
 reported=subprocess.run(shlex.split(handler['command']),input=json.dumps(event),text=True,capture_output=True,timeout=handler['timeout'])
 assert reported.returncode==0,reported.stderr
 message=pathlib.Path(args[args.index('--output-last-message')+1]).read_text()
 send(dict(method='item/completed',params=dict(threadId=wire_thread,turnId=wire_turn,
  item=dict(type='agentMessage',text=message,phase='final_answer'))))
 send(dict(method='turn/completed',params=dict(threadId=wire_thread,turn=dict(id=wire_turn,status='completed'))))
config=json.loads(pathlib.Path(__file__).resolve().with_name('launcher-config.json').read_text())
work=pathlib.Path(os.environ['THIN_HWA_WORKSPACE']);role=os.environ['THIN_HWA_ROLE']
home=pathlib.Path(os.environ['CODEX_HOME'])
if config['default_home']:
 assert str(home)!=config['home']
 assert os.environ['CODEX_SQLITE_HOME']==str(home)
 assert not (home/'config.toml').exists()
 assert not any(os.path.lexists(home/name) for name in ('auth.json','auth.lock','auth.json.lock'))
 if app_server:
  assert wire_config['cli_auth_credentials_store']=='file'
transport_resume=resume
fresh_repair=(not resume and (work/'work/launches').is_file()
 and 'work/repair-source-output.json' in prompt)
fresh_report_continuation=(not resume and (work/'work/launches').is_file()
 and config['fault']=='narrative-only' and not fresh_repair
 and (work/'work/science-resume.json').is_file())
if fresh_repair:
 assert (work/'work/science-resume.json').is_file()
 assert (work/'work/repair-source-output.json').is_file()
 assert (work/'work/completed-observation').read_text()=='one retained observation'
 (work/'work/fresh-repair-prompt.txt').write_text(prompt)
 resume=True
if fresh_report_continuation:
 assert (work/'work/science-resume.json').is_file()
 resume=True
if config['fault']=='narrative-only' and role=='W' and resume:
 assert prompt.strip()
 assert (work/'work/completed-observation').read_text()=='one retained observation'
 (work/'work/report-missing-prompt.txt').write_text(prompt)
thread=wire_thread if app_server else '11111111-2222-4333-8444-'+('%012d'%int(work.name))
with (work/'work/launches').open('a') as stream:stream.write('resume\n' if transport_resume else 'exec\n')
native_event(dict(type='thread.started',thread_id=thread))
if not transport_resume:
 session=home/'sessions'/('rollout-'+thread+'.jsonl');session.parent.mkdir(parents=True,exist_ok=True)
 session.write_text(json.dumps(dict(type='session_meta',payload=dict(id=thread,cwd=str(work))))+'\n')
if not resume:
 (work/'work/completed-observation').write_text('one retained observation')
elif transport_resume:
 assert thread in args
 assert prompt.strip()
 assert (work/'work/completed-observation').read_text()=='one retained observation'
if config.get('output_repair_probe') and role=='W':
 retained_config=work/'work/experiment-config.json'
 original_config=work/'work/original-experiment-config.json'
 has_experiment_tool=('scid_experiment' in wire_config.get('mcp_servers',{}) if app_server
  else any(arg.startswith('mcp_servers.scid_experiment=') for arg in args))
 if not resume:
  assert has_experiment_tool
  original_config.write_bytes(retained_config.read_bytes())
 else:
  assert retained_config.read_bytes()==original_config.read_bytes()
  assert has_experiment_tool is transport_resume
  if has_experiment_tool:
   from scidiscovery.research_loop import experiment_tool
   server=wire_config['mcp_servers']['scid_experiment'] if app_server else None
   if server is None:
    try:
     import tomllib
    except ModuleNotFoundError:
     import tomli as tomllib
    server=tomllib.loads(next(arg for arg in args if arg.startswith('mcp_servers.scid_experiment=')))['mcp_servers']['scid_experiment']
   assert '--output-repair' in server['args'] and '--launcher' not in server['args']
   messages=[dict(jsonrpc='2.0',id=1,method='tools/list'),dict(jsonrpc='2.0',id=2,
    method='tools/call',params=dict(name='exp',arguments=dict(arguments=['run','--script','code/must-not-run.py'])))]
   import subprocess
   reply=subprocess.run([server['command'],*server['args']],input=''.join(json.dumps(row)+'\n' for row in messages),
    capture_output=True,text=True,check=True,timeout=10,env=dict(os.environ,**server.get('env',{})))
   rows=[json.loads(line) for line in reply.stdout.splitlines()]
   expected_tools=[experiment_tool.TOOL,experiment_tool.SHELL_TOOL] if '--workspace-shell' in server['args'] else [experiment_tool.TOOL]
   assert rows[0]['result']['tools']==expected_tools
   receipt=json.loads(rows[1]['result']['content'][0]['text'])
   assert receipt['status']=='known_not_started' and receipt['reason']=='output_repair_only'
  (work/'work/output-repair-retained.json').write_text(json.dumps(dict(
   config=json.loads(retained_config.read_text()),
   original_output=(work/'work/completed-observation').read_text())))
payload=dict(summary='Deterministic CLI transport',scientific_result='No scientific qualification is asserted.',
 limitations=['Only native communication is simulated.'],implementation_selection=None)
if role=='H':
 payload.update(next_action='analyze',route_reason='Review retained evidence',search_plan=None)
 if config['fault']=='narrative-only':
  payload.update(next_action='experiment',search_plan=dict(scope='Declared bounded fixture mechanisms',
   commitments=[dict(label='Fixture mechanism',minimal_test='Read a bounded observation',existing_ref=None)],
   focus=dict(index=None,action='screen')))
 if config['fault']=='caller-no-search':payload['next_action']='experiment'
elif role=='W':
 payload.update(stage_intent='decision',mechanism_findings=None)
 task=json.loads((work/'science-task.json').read_text())
 mechanisms=task.get('candidate_nomination_mechanisms',[])
 if config['fault']=='caller-no-search':
  import subprocess
  from scidiscovery.research_loop.worker_execution_bridge import SUBMISSION_DIRECTORY
  directory=work/'experiments/no-search';directory.mkdir(parents=True,exist_ok=True)
  code=work/'code';code.mkdir(exist_ok=True);script=code/'run.py'
  script.write_text('from pathlib import Path\nPath("artifacts/result.json").write_text('+repr(json.dumps(dict(version=1,metrics=[],outputs=[])))+')\n')
  arguments=[sys.executable,'-m','scidiscovery.research_loop.worker_execution_bridge','--submission-directory',str(work/SUBMISSION_DIRECTORY),
   'run','--experiment-dir',str(directory),'--script',str(script)]
  if not resume:arguments+=['--misspelled-option','value']
  if resume and config.get('repair_research'):
   research=work/'code/corrected-research.json';research.write_text(json.dumps(config['repair_research']))
   assert config['repair_research']['mechanism_ref']=='w'+work.name+'.m1'
   arguments+=['--research',str(research)]
  outcome=subprocess.run(arguments,capture_output=True,text=True)
  response=json.loads(outcome.stdout)
  if resume:
   assert outcome.returncode==0 and response['status']=='known_success',(outcome.stdout,outcome.stderr)
   (work/'work/only-accepted-call.json').write_text(json.dumps(response))
   if config.get('repair_research'):
    payload['mechanism_findings']=[dict(mechanism=config['repair_research']['mechanism_ref'],basis='observed',
     finding='The corrected independent request produced the declared local transport observation; no target qualification is asserted.')]
  else:
   assert outcome.returncode==2 and response['status']=='caller_error' and response['accepted'] is False,(outcome.stdout,outcome.stderr)
   (work/'work/caller-refusal.json').write_text(json.dumps(response));payload['stage_intent']='decision'
 if config['fault']=='narrative-only':
  payload['candidate_nominations']=dict(representatives=[],extras=[],gaps=[dict(mechanism_ref=row['mechanism_ref'],
   reason='This fixture supplies no scientific model suitability claim.') for row in mechanisms if row['status']!='waived'])
 if config.get('output_repair_probe') and not resume:payload.pop('stage_intent')
else:
 assert role=='A'
 payload.update(next_action='finish',route_reason='The measured scientific objective remains unresolved.',
  candidate_recommendation='declared-fixture-choice',search_review=None,progress_assessment=None,decision_request=None)
 task=json.loads((work/'science-task.json').read_text())
 references=task.get('final_coverage_mechanisms',[])
 if task.get('portfolio_assessment',{}).get('required_for_completed_w'):
  payload['portfolio_review']=dict(discriminating_work=None,main_line=references[0] if references else None,
   reason='The exact first W observation does not qualify target performance. Competing target comparisons require missing input; defer them until that input arrives and revisit before further investment.')
 if references:
  payload['final_coverage']=[dict(mechanism_ref=ref,status='unexplored',
   reason='This synthetic transport fixture supplies no scientific coverage qualification; target behavior and remaining discriminating questions are unanswered.') for ref in references]
 if config['fault']=='narrative-only':
  task=json.loads((work/'science-task.json').read_text())
  mechanisms=json.loads((work/task['lineage']['indexes']['mechanisms']).read_text())
  payload['search_review']=dict(dispositions=[dict(mechanism_ref=mechanisms['mechanisms'][0]['mechanism_ref'],
   status='pending',reason='The W contribution lacks the requested scientific findings.')],next_focus=None)
report=json.dumps(payload)
if config['fault']=='narrative-only' and role=='W' and not resume:
 report='1. The retained x_{max} observation is available. I will continue the assigned comparison before returning the scientific report.\n'*200
pathlib.Path(args[args.index('--output-last-message')+1]).write_text(report)
native_event(dict(type='turn.completed',usage=dict(input_tokens=10,cached_input_tokens=3,output_tokens=4)))
'''


def cli(root,*arguments,env,trace_timeout=False,timeout=40,missing_repair_session=False):
    entry=[sys.executable,'-m','scidiscovery.research_loop.cli']
    if trace_timeout or missing_repair_session:
        # The same CLI under a bounded diagnostic wrapper; no timeout increase.
        entry=[sys.executable,'-c','''import runpy,sys,traceback
from pathlib import Path
from scidiscovery.research_loop import native, continuation, contracts as c, execution
original_wait=native.wait_native
def traced_wait(*args,**kwargs):
 try:return original_wait(*args,**kwargs)
 except RuntimeError as error:
  if type(error) is RuntimeError:traceback.print_exc(limit=40)
  raise
native.wait_native=traced_wait
if MISSING_REPAIR_SESSION:
 def lose_completed_session(function):
  def invoke(root,step,record,*args,**kwargs):
   if Path(record)==execution.origin(root,step):
    outcome=c.native_outcome(record)
    assert outcome['returncode']==0 and outcome['terminal_observed'] is True
    assert outcome['cleanup']=='observed_group_cleaned' and outcome['stop_reason'] is None
    retained=(outcome.get('native_identity') or {}).get('session')
    assert isinstance(retained,dict)
    path=Path(retained['path'])
    assert path.parent==Path(c.settings(root)['codex_store']['home'])/'sessions'
    path.unlink(missing_ok=True)
   return function(root,step,record,*args,**kwargs)
  return invoke
 continuation.session=lose_completed_session(continuation.session)
 continuation._automatic_session=lose_completed_session(continuation._automatic_session)
sys.argv=["scid-research",*sys.argv[1:]]
runpy.run_module("scidiscovery.research_loop.cli",run_name="__main__")'''.replace(
    'MISSING_REPAIR_SESSION',repr(missing_repair_session))]
    try:
        completed=subprocess.run([*entry,*arguments,'--root',str(root)],
            env=env,capture_output=True,text=True,timeout=timeout)
    except subprocess.TimeoutExpired as error:
        stderr=error.stderr or b''
        if isinstance(stderr,bytes):stderr=stderr.decode('utf-8',errors='replace')
        print(nomination_diagnostic(root,dict(status='cli_timeout',stderr=stderr[-16384:]),fault='cli-timeout'))
        raise
    # CLI permission/admission rejections remain structured JSON too.
    if trace_timeout and completed.stderr:
        print(nomination_diagnostic(root,dict(status='cli_host_trace',returncode=completed.returncode,
            stderr=completed.stderr[-24576:]),fault='cli-host-trace'))
    if not completed.stdout.strip():
        print(nomination_diagnostic(root,dict(status='cli_empty_output',returncode=completed.returncode,
            stderr=completed.stderr[-16384:]),fault='cli-empty-output'))
    assert completed.stdout.strip(),(completed.returncode,completed.stderr)
    return json.loads(completed.stdout)


def nomination_diagnostic(root, result, *, fault, fragment=False):
    """Only the failing fake W's exact transport files, at most 128 KiB."""
    record=execution.origin(root,2)
    observed={}
    for name,limit in (('native-outcome.json',8192),('native.stderr',8192),
                       ('native.jsonl',4096),('runner.stderr',8192),
                       ('checkpoint.json',4096),('stage-end.json',4096),
                       ('continuations/001/native-outcome.json',8192),
                       ('continuations/001/native.stderr',8192),
                       ('continuations/001/native.jsonl',4096),
                       ('continuations/001/runner.stderr',8192),
                       ('continuations/001/checkpoint.json',4096),
                       ('continuations/001/stage-end.json',4096),
                       ('continuations/002/native-outcome.json',8192),
                       ('continuations/002/native.stderr',8192),
                       ('continuations/002/native.jsonl',4096),
                       ('continuations/002/runner.stderr',8192),
                       ('continuations/002/checkpoint.json',4096),
                       ('continuations/002/stage-end.json',4096)):
        path=record/name
        if not path.is_file():
            observed[name]='missing'
            continue
        with path.open('rb') as stream:
            stream.seek(max(0,path.stat().st_size-limit))
            observed[name]=stream.read(limit).decode('utf-8',errors='replace')
    launches=c.workspace(root,2)/'work/launches'
    if launches.is_file():observed['work/launches']=launches.read_bytes()[:4096].decode('utf-8',errors='replace')
    # Explicitly authorized node-002 host diagnostics only: one directory level,
    # four entries at most. These stay in the test failure log, never science.
    directory=root/'host-runtime/experiment-control/002/execution-diagnostics'
    if directory.is_dir():
        with os.scandir(directory) as entries:
            for index,entry in enumerate(entries):
                if index>=4:break
                if not entry.name.endswith('.json') or not entry.is_file(follow_symlinks=False):continue
                with Path(entry.path).open('rb') as stream:
                    observed['execution-diagnostics/'+entry.name]=stream.read(8192).decode('utf-8',errors='replace')
    rendered=json.dumps(dict(result=result,node=2,transport=observed),ensure_ascii=False,indent=2)
    rendered=rendered.encode('utf-8')[:128*1024].decode('utf-8',errors='ignore')
    if os.environ.get('SCID_TEST_LOG_DIR'):
        destination=Path(os.environ['SCID_TEST_LOG_DIR']);destination.mkdir(parents=True,exist_ok=True)
        (destination/f'{fault}-fragment-{int(fragment)}-node002.txt').write_text(rendered)
    return rendered


def prepare_cli(tmp_path,*,fault='missing',custom=False,explicit_false=False,final=False,fragment=False,automatic=None,max_tokens=None,output_repair_probe=False,max_seconds=60,repair_research=None):
    public=tmp_path/'public';public.mkdir();objective=public/'objective.md';objective.write_text('Retain scientific uncertainty.')
    home=tmp_path/'inherited-home';home.mkdir()
    configuration='[sandbox_workspace_write]\nnetwork_access=true\nexclude_tmpdir_env_var=true\n'
    (home/'config.toml').write_text(configuration);(home/'auth.json').write_text('{"fixture":"private authentication marker"}')
    program=tmp_path/'native.py'
    if fault=='caller-no-search':
        # The model wire is fake; managed local execution still needs the real
        # sandbox auxiliary from the selected native installation, as in the
        # existing default-local transport fixture.
        from test_default_native_local_execution import actual_native
        actual=actual_native()
        package=tmp_path/'node_modules/@openai/codex'
        program=package/'bin/codex.js';program.parent.mkdir(parents=True)
        architecture,target={'x86_64':('x64','x86_64-unknown-linux-musl'),
            'aarch64':('arm64','aarch64-unknown-linux-musl')}[os.uname().machine]
        auxiliary=package/'node_modules/@openai'/('codex-linux-'+architecture)/'vendor'/target/'bin/codex'
        auxiliary.parent.mkdir(parents=True);auxiliary.symlink_to(actual)
    program.write_text('#!'+sys.executable+'\n'+NATIVE);program.chmod(0o755)
    binary=tmp_path/'bin';binary.mkdir();(binary/'codex').symlink_to(program)
    c.write(program.with_name('launcher-config.json'),dict(fault=fault,home=str(home),configuration=configuration,default_home=not custom,output_repair_probe=output_repair_probe,repair_research=repair_research))
    env=dict(os.environ,CODEX_HOME=str(home),PATH=str(binary)+os.pathsep+os.environ.get('PATH',''))
    source=str(Path(__file__).resolve().parents[2]/'src')
    env['PYTHONPATH']=source+os.pathsep+env.get('PYTHONPATH','')
    root=tmp_path/'instance';search=tmp_path/'search.json'
    c.write(search,dict(search_contract.DEFAULT_POLICY,initial_calls=1) if fault=='narrative-only' else None)
    launcher=[sys.executable,str(program)] if custom else [str(binary/'codex') if explicit_false or fragment or automatic is not None else 'codex']
    arguments=['prepare','--objective',str(objective),'--public-root',str(public),
        '--native-launcher-json',json.dumps(launcher),
        '--max-tokens',str(max_tokens) if max_tokens is not None else '1' if final else '1000','--max-seconds',str(max_seconds),'--max-steps','1' if final else '6',
        '--search-policy',str(search)]
    if explicit_false:
        policy=tmp_path/'resume.json';c.write(policy,dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',output_repair=False))
        nodes=tmp_path/'nodes.json';c.write(nodes,{role:dict(max_observed_tokens=1000,max_seconds=60) for role in 'HWAE'})
        arguments+=['--worker-resume-policy',str(policy),'--node-budget-policy',str(nodes)]
    if fragment or automatic is not None:
        policy=tmp_path/'resume.json';c.write(policy,dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',
            output_repair=True,output_only=True,native_home=str(home),
            **(dict(automatic_recovery=automatic) if automatic is not None else {})))
        nodes=tmp_path/'nodes.json';c.write(nodes,{role:dict(max_observed_tokens=1000,max_seconds=60) for role in 'HWAE'})
        arguments+=['--worker-resume-policy',str(policy),'--node-budget-policy',str(nodes)]
        if fragment:arguments+=['--worker-context','same_session']
    prepared=cli(root,*arguments,env=env)
    assert prepared['status']=='prepared',prepared
    return root,home,env


@pytest.mark.parametrize('missing_session',[False,True])
def test_default_cli_completed_prose_continues_same_task_and_preserves_original(tmp_path,execution_registry,missing_session):
    from scidiscovery.research_loop import native_recovery
    root,_,env=prepare_cli(tmp_path,fault='narrative-only',automatic=dict(
        max_continues=1,max_retries=0,initial_backoff_seconds=0))
    result=cli(root,'run',env=env,missing_repair_session=missing_session)
    record=execution.origin(root,1)
    assert (record/'result-identity.json').exists(),result
    chain=execution.records(root,1)
    assert len(chain)==2
    original=c.native_outcome(record)
    assert original['terminal_observed'] is True and original['returncode']==0
    assert original['output_status']=='report_missing' and original['native_failure'] is None
    assert (record/'science-output.json').read_text()==(
        '1. The retained x_{max} observation is available. I will continue the assigned comparison before returning the scientific report.\n'*200)
    follow=c.read(chain[1]/'native-intent.json')
    assert follow['continuation_kind']==('reentry' if missing_session else 'automatic_recovery')
    assert follow['automatic_recovery']['action']=='continue'
    assert follow['automatic_recovery']['reason']=='native_report_missing'
    if missing_session:
        assert follow['context_mode']=='new_context' and 'session' not in follow
    else:
        assert follow['session']['thread_id']==original['thread_id']
        assert follow.get('context_mode')!='new_context'
    assert 'output_repair' not in follow and 'work_repair' not in follow
    assert native_recovery.counters([c.read(record/'native-intent.json'),follow])['continues']==1
    assert (c.workspace(root,1)/'work/launches').read_text().splitlines()==['exec','exec' if missing_session else 'resume']
    assert (c.workspace(root,1)/'work/report-missing-prompt.txt').read_text().strip()
    assert c.native_outcome(chain[1])['terminal_observed'] is True
    assert c.science_payload(chain[1]/'science-output.json','W')['summary']=='Deterministic CLI transport'


def test_default_cli_automatic_work_repair_uses_existing_allowance_and_seals(tmp_path,execution_registry):
    from scidiscovery.research_loop import accepted_budget, experiments, native_recovery
    from test_worker_research_admission import batch
    root,home,env=prepare_cli(tmp_path,fault='caller-no-search',repair_research=batch(
        question='Does this corrected independent local request produce the declared transport observation?'))
    configuration={path:path.read_bytes() for path in (home/'config.toml',home/'auth.json')}
    policy=c.read(root/'settings.json')['resume_policy']
    assert policy['output_only'] is True and policy['automatic_recovery']['enabled'] is True
    result=cli(root,'run',env=env)
    job=c.read(root/'jobs/001.json')
    assert job['role']=='W' and job['step']==1
    work=c.workspace(root,1);record=execution.origin(root,1)
    assert (record/'result-identity.json').exists(),json.dumps(dict(result=result,
        outcome=c.read(record/'native-outcome.json') if (record/'native-outcome.json').exists() else None,
        stderr=(record/'native.stderr').read_text() if (record/'native.stderr').exists() else None,
        repair_outcome=c.read(record/'continuations/001/native-outcome.json') if (record/'continuations/001/native-outcome.json').exists() else None,
        repair_stderr=(record/'continuations/001/native.stderr').read_text() if (record/'continuations/001/native.stderr').exists() else None),indent=2)
    chain=execution.records(root,1)
    assert len(chain)==2
    original=c.read(record/'native-intent.json')
    repair=c.read(chain[1]/'native-intent.json')
    assert repair['continuation_kind']=='automatic_recovery'
    assert repair['work_repair']['code']=='worker_delivery_incomplete'
    assert repair['work_repair']['source_attempt']==0 and 'output_repair' not in repair
    assert repair['native_profile']==original['native_profile']
    assert repair['automatic_recovery']['action']=='continue'
    assert native_recovery.counters([original,repair])['continues']==1
    refusal=c.read(work/'work/caller-refusal.json')
    assert refusal['status']=='caller_error' and refusal['accepted'] is False
    assert (work/'work/launches').read_text().splitlines()==['exec','resume']
    final=c.native_outcome(chain[1])
    assert final['native_started'] is True and final['terminal_observed'] is True
    assert final['returncode']==0 and final['stop_reason'] is None
    assert final['budget_slice']['observed_tokens']>=repair['budget_slice']['previous_tokens']+14
    accepted=accepted_budget.native_attempt(root,1,chain[1])
    assert accepted['status']=='closed' and accepted['intent']==repair
    assert accepted['meter']==dict(input_tokens=10,cached_input_tokens=3,output_tokens=4)
    config=c.read(record/'experiment-config.json')
    calls=experiments.Records(config)
    corrected=c.read(work/'work/only-accepted-call.json')['call_id']
    assert {item.name for item in calls.calls()}=={corrected}
    originals={path:path.read_bytes() for path in (record/'native-intent.json',
        chain[1]/'native-intent.json',calls.directory(corrected)/'accepted.json',calls.directory(corrected)/'submission.json')}
    # The same fully accepted attempt has no work permission when interpreted
    # as an ordinary output repair rather than its independent automatic grant.
    ordinary=dict(repair,continuation_kind='repair')
    with pytest.raises(ValueError,match='does not authorize scientific work repair'):
        continuation.validate_repair(root,1,ordinary,prior_record=record,prior_intents=[original])
    continuation.validate_repair_chain(root,1,chain)
    assert {path:path.read_bytes() for path in originals}==originals
    assert {path:path.read_bytes() for path in configuration}==configuration


def test_output_repair_retains_original_tool_and_outputs_without_execution_attachment(
        tmp_path,execution_registry):
    root,_,env=prepare_cli(tmp_path,fault='missing',output_repair_probe=True)
    result=cli(root,'run',env=env)
    work=c.workspace(root,1);chain=execution.records(root,1)
    assert len(chain)==2,result
    assert (chain[0]/'result-identity.json').is_file(),result
    assert not experiment_client.supports_same_turn_wait(c.read(chain[0]/'experiment-config.json')['execution_interface'])
    assert 'output_repair' in c.read(chain[1]/'native-intent.json')
    assert not (chain[1]/'experiment-config.json').exists()
    assert not (chain[1]/'native-execution-permissions.json').exists()
    assert c.native_outcome(chain[1])['managed_experiment_tool']==c.native_outcome(chain[0])['managed_experiment_tool']
    retained=c.read(work/'work/output-repair-retained.json')
    assert retained['original_output']=='one retained observation'
    assert retained['config']==c.read(work/'work/original-experiment-config.json')
    assert (work/'work/experiment-config.json').read_bytes()==(work/'work/original-experiment-config.json').read_bytes()


@pytest.mark.parametrize('repair_kind',['output','work'])
def test_default_cli_first_repair_without_session_uses_fresh_context_and_seals(
        tmp_path,execution_registry,repair_kind):
    from scidiscovery.research_loop import accepted_budget, experiments, native_recovery
    from test_worker_research_admission import batch
    work_repair=repair_kind=='work'
    root,home,env=prepare_cli(tmp_path,fault='caller-no-search' if work_repair else 'missing',
        output_repair_probe=not work_repair,
        repair_research=batch(question='Does the corrected independent request yield the assigned local observation?')
            if work_repair else None)
    configuration={path:path.read_bytes() for path in (home/'config.toml',home/'auth.json')}
    # Only the optional fixture session file is lost, after the native owner
    # has published known completion and usage. The model wire is synthetic.
    result=cli(root,'run',env=env,missing_repair_session=True)
    record=execution.origin(root,1);work=c.workspace(root,1)
    assert (record/'result-identity.json').exists(),result
    chain=execution.records(root,1)
    assert len(chain)==2
    original=c.read(record/'native-intent.json');repair=c.read(chain[1]/'native-intent.json')
    source=c.native_outcome(record);final=c.native_outcome(chain[1])
    assert source['terminal_observed'] is True and source['returncode']==0 and source['stop_reason'] is None
    assert not Path(source['native_identity']['session']['path']).exists()
    assert repair['continuation_kind']==('automatic_recovery' if work_repair else 'repair')
    assert repair['context_mode']=='new_context' and 'session' not in repair
    assert repair['native_home']==c.settings(root)['codex_store']['home'] != str(home)
    assert repair['native_home_mode']=='retained' and not (home/'sessions').exists()
    assert repair['native_profile']==original['native_profile']
    assert repair['task_ref']==original['task_ref'] and repair['root_intent_ref']==c.record_ref(record/'native-intent.json')
    request=repair['work_repair' if work_repair else 'output_repair']
    assert request['source_attempt']==0
    if work_repair:
        assert repair['automatic_recovery']['action']=='continue'
        assert repair['automatic_recovery']['startup_retry'] is True
        assert native_recovery.counters([original,repair])['continues']==1
        assert c.read(work/'work/caller-refusal.json')['accepted'] is False
        calls=experiments.Records(c.read(record/'experiment-config.json'))
        assert {item.name for item in calls.calls()}=={c.read(work/'work/only-accepted-call.json')['call_id']}
    else:
        assert repair['context_reason']=='worker_resume_metadata_unavailable'
        assert 'work_repair' not in repair
        assert (work/'work/output-repair-retained.json').is_file()
    assert repair['repair_source_projection']['status']=='unverified_author_draft'
    assert (work/'work/repair-source-output.json').read_bytes()==(record/'science-output.json').read_bytes()
    assert c.read(work/'work/science-resume.json')==repair['science_resume']
    assert 'repair-source-output.json' in (work/'work/fresh-repair-prompt.txt').read_text()
    assert (work/'work/launches').read_text().splitlines()==['exec','exec']
    assert source['thread_id']!=final['thread_id']
    assert final['native_started'] is True and final['terminal_observed'] is True
    assert final['returncode']==0 and final['stop_reason'] is None
    assert repair['budget_slice']['previous_tokens']>=14
    assert final['budget_slice']['observed_tokens']>=repair['budget_slice']['previous_tokens']+14
    accepted=accepted_budget.native_attempt(root,1,chain[1])
    assert accepted['status']=='closed' and accepted['intent']==repair
    assert accepted['meter']==dict(input_tokens=10,cached_input_tokens=3,output_tokens=4)
    continuation.validate_repair_chain(root,1,chain)
    assert {path:path.read_bytes() for path in configuration}==configuration


@pytest.mark.parametrize('native_home',['relative-home','~/.codex'])
def test_default_cli_rejects_literal_relative_native_home(tmp_path,native_home):
    binary=tmp_path/'bin';binary.mkdir();program=binary/'codex'
    program.write_text('#!'+sys.executable+'\nraise SystemExit(99)\n');program.chmod(0o755)
    public=tmp_path/'public';public.mkdir();objective=public/'objective.md';objective.write_text('Do not submit native work.')
    root=tmp_path/'instance';env=dict(os.environ,CODEX_HOME=native_home,PATH=str(binary)+os.pathsep+os.environ.get('PATH',''))
    env['PYTHONPATH']=str(Path(__file__).resolve().parents[2]/'src')+os.pathsep+env.get('PYTHONPATH','')
    result=cli(root,'prepare','--objective',str(objective),'--public-root',str(public),
        '--native-launcher-json','["codex"]','--max-tokens','1000','--max-seconds','60','--max-steps','6',env=env)
    assert result['status']=='error'
    assert not root.exists()
