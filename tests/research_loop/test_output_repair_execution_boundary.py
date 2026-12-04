"""A narrow final-response repair cannot start new managed scientific work."""
import sys
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import (accepted_budget, budget, configuration_updates,
    backends, contracts as c, controller, execution, experiment_client, experiments, native,
    native_app_server)
from execution_fixtures import execution_registry


@pytest.mark.parametrize('changed_job,session,tool,legacy_registration,changed_outcome,expected',[
    ({},dict(thread_id='original'),True,True,{},True),
    ({},dict(thread_id='original'),True,False,dict(managed_experiment_tool=dict(server='scid_experiment',tool='exp')),True),
    ({},dict(thread_id='original'),True,True,dict(managed_experiment_tool=None),False),
    ({},dict(thread_id='fresh'),True,True,{},False),
    ({},None,True,True,{},False),
    ({},dict(thread_id='original'),False,True,{},False),
    (dict(role='A'),dict(thread_id='original'),True,True,{},False),
    (dict(experiment_mode='external'),dict(thread_id='original'),True,True,{},False),
    (dict(worker_view_version=0),dict(thread_id='original'),True,True,{},True),
    ({},dict(thread_id='original'),True,False,{},False),
    ({},dict(thread_id='original'),True,True,dict(native_started=False),False),
    ({},dict(thread_id='original'),True,True,dict(native_backend='protocol'),False),
])
def test_output_repair_tool_requires_original_same_thread_registration(
        changed_job,session,tool,legacy_registration,changed_outcome,expected):
    identity=dict(server='scid_experiment',tool='exp')
    job=dict(dict(role='W',experiment_mode='local',worker_view_version=1),**changed_job)
    outcome=dict(dict(native_started=True,native_backend='codex',thread_id='original'),**changed_outcome)
    backend=backends.Codex(dict(native_launcher_argv=['codex']))
    argv=(backend.experiment_tool_path(['codex','exec','-'],'/task/work/.task-bin',
        launcher='/task/work/.task-bin/exp') if legacy_registration else None)
    assert native._output_repair_tool(job,session,identity if tool else None,
        outcome,legacy_argv=argv)==(identity if expected else None)


def test_historical_repairs_without_registration_do_not_infer_an_older_tool():
    job=dict(role='W',experiment_mode='local',worker_view_version=1)
    identity=dict(server='scid_experiment',tool='exp')
    outcome=dict(native_started=True,native_backend='codex',thread_id='original')
    assert native._output_repair_tool(job,dict(thread_id='original'),identity,outcome) is None
    assert native._output_repair_tool(job,dict(thread_id='original'),identity,outcome,
        legacy_argv=['codex','exec','-c','mcp_servers.scid_experiment={enabled=false,args=["--launcher"]}']) is None


@pytest.mark.parametrize('role,mode,other', [('A','review','extract'), ('E','extract','review')])
def test_probe_repair_requires_the_exact_original_role_and_mode(role, mode, other):
    job=dict(role=role,experiment_mode='local')
    session=dict(thread_id='original')
    outcome=dict(native_started=True,native_backend='codex',thread_id='original')
    exp=dict(server='scid_experiment',tool='exp')
    tool=dict(exp,shell_tool='shell')
    identity=dict(exp,**{mode+'_probe':True})
    mismatched=dict(exp,**{other+'_probe':True})

    def legacy(*flags):
        import json
        args=json.dumps(['--launcher','/task/work/.task-bin/exp',*flags])
        return ['codex','exec','-c',f'mcp_servers.scid_experiment={{args={args}}}']

    def retained(original, argv=None, **changes):
        return native._output_repair_tool(job,session,tool,
            dict(outcome,managed_experiment_tool=original,**changes),legacy_argv=argv)

    assert retained(identity)==identity
    assert retained(dict(identity,shell_tool='shell')) is None
    assert retained(identity,thread_id='foreign') is None
    assert retained(identity,native_backend='pi') is None
    assert retained(mismatched,legacy(f'--{mode}-probe-only')) is None
    assert retained(exp) is None
    assert retained(None,legacy(f'--{mode}-probe-only')) is None
    assert retained(exp,legacy(f'--{mode}-probe-only'))==identity
    assert retained(exp,legacy(f'--{mode}-probe-only','--workspace-shell')) is None
    assert retained(exp,legacy()) is None
    assert native._output_repair_tool(job,session,tool,outcome,
        legacy_argv=legacy(f'--{mode}-probe-only'))==identity
    assert native._output_repair_tool(job,session,tool,outcome,
        legacy_argv=legacy(f'--{other}-probe-only')) is None
    assert native._output_repair_tool(dict(job,role='W'),session,tool,outcome,
        legacy_argv=legacy(f'--{mode}-probe-only')) is None


@pytest.mark.parametrize('predecessor,expected',[
    (dict(native_started=False),0),
    (dict(native_started=True,thread_id='different'),0),
    (dict(native_started=True),None),
    (dict(native_started=None,thread_id='original'),None),
    (dict(native_started=None,thread_id='different'),None),
    (None,None),
    (dict(native_started=True,thread_id='original',managed_experiment_tool=None),1),
])
def test_retained_thread_launch_crosses_only_proved_gaps(tmp_path,monkeypatch,predecessor,expected):
    records=[tmp_path/'original',tmp_path/'predecessor']
    records[0].mkdir()
    (records[0]/'native-outcome.json').write_text('{}')
    original=dict(native_started=True,native_backend='codex',thread_id='original',
        codex_thread_instruction=0,managed_experiment_tool=dict(server='scid_experiment',tool='exp'))
    loads=[]
    def load(record):
        loads.append(record)
        assert record==records[0], 'The operation already owns its immediate predecessor outcome'
        return original
    monkeypatch.setattr(native,'native_outcome',load)
    monkeypatch.setattr(execution,'record',lambda root,step,attempt:records[attempt])

    retained=native._latest_started_thread_launch(tmp_path,1,2,dict(thread_id='original'),
        prior_record=records[1],prior_outcome=predecessor)

    assert (None if retained is None else retained[0])==expected
    assert loads==([records[0]] if expected==0 else [])
    if retained is not None:
        assert retained[2] is (original if expected==0 else predecessor)
        tool=dict(server='scid_experiment',tool='exp')
        assert native._output_repair_tool(dict(role='W',experiment_mode='local',worker_view_version=1),
            dict(thread_id='original'),tool,retained[2])==(tool if expected==0 else None)


@pytest.mark.parametrize('declared_permissions',[False,True])
def test_codex_repair_registration_has_no_executable_launcher_or_shell_path(tmp_path,declared_permissions):
    options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False) if declared_permissions else None
    backend=backends.Codex(dict(native_launcher_argv=['codex'],native_options=options))
    profile=dict(model='fixture')
    launch=backend.launch(profile,tmp_path,tmp_path/'response',tmp_path/'schema','instructions')
    args=backend.output_repair_experiment_tool(launch)
    config=native_app_server.invocation(args)['config']
    direct_only=dict(direct_only_tool_namespaces=['mcp__scid_experiment']) if declared_permissions else None
    server=config['mcp_servers']['scid_experiment']
    assert '--output-repair' in server['args'] and '--launcher' not in server['args']
    assert 'shell_environment_policy' not in config
    expected_tools=dict(exp=dict(approval_mode='approve'))
    if declared_permissions:expected_tools['shell']=dict(approval_mode='approve')
    assert server['tools']==expected_tools
    normal=backend.experiment_tool_path(launch,'/task/work/.task-bin',launcher='/task/work/.task-bin/exp')
    for registered in (normal,args):
        resumed,_=backend.resume(registered,profile,tmp_path,tmp_path/'response',tmp_path/'schema',dict(thread_id='original'))
        for argv in (registered,resumed):
            invocation=native_app_server.invocation(argv)
            assert invocation['config']['features'].get('code_mode')==direct_only
            direct='features.code_mode.direct_only_tool_namespaces=["mcp__scid_experiment"]'
            assert argv.count(direct)==invocation['command'].count(direct)==int(declared_permissions)
    expected_tool=dict(server='scid_experiment',tool='exp')
    if declared_permissions:expected_tool['shell_tool']='shell'
    assert backend.experiment_tool()==expected_tool
    custom=backends.Codex(dict(native_launcher_argv=['custom-launcher']))
    assert custom.experiment_tool() is None
    assert custom.output_repair_experiment_tool(['custom-launcher','exec','-'])==['custom-launcher','exec','-']


def accepted_attempts(tmp_path, monkeypatch, continuations, *, output_only=True, automatic=None):
    root=tmp_path/'instance';first=root/'native-evidence/001'
    first.mkdir(parents=True);(root/'jobs').mkdir()
    c.write(root/'jobs/001.json',dict(role='W',step=1))
    task=c.record_ref(root/'jobs/001.json')
    original=dict(task_ref=task)
    c.write(first/'native-intent.json',original)
    intents=[(first,original)]
    for number,body in enumerate(continuations,1):
        record=first/'continuations'/f'{number:03d}';record.mkdir(parents=True)
        intent=dict(body,attempt=number,task_ref=task)
        c.write(record/'native-intent.json',intent);intents.append((record,intent))
    policy=dict(output_only=output_only,output_repair=True)
    if automatic is not None:policy['automatic_recovery']=automatic
    monkeypatch.setattr(experiment_client,'root_for_configuration',lambda *_,**__:root)
    monkeypatch.setattr(execution,'accepted_intents',lambda *_:iter(intents))
    monkeypatch.setattr(execution,'records',lambda *_:[record for record,_ in intents])
    monkeypatch.setattr(configuration_updates,'for_job',lambda *_:dict(resume_policy=policy))
    number=len(intents)-1
    config=dict(scope=dict(step=1),native_attempt=dict(number=number,
        execution_key=c.record_ref(root/'jobs/001.json' if number==0 else intents[number][0]/'native-intent.json')))
    return root,config,intents


@pytest.mark.parametrize('output_only',[False,True])
@pytest.mark.parametrize('automatic',[None,dict(enabled=True,max_continues=2,max_retries=3)])
def test_output_repair_never_borrows_independent_work_permission(tmp_path,monkeypatch,output_only,automatic):
    _,config,_=accepted_attempts(tmp_path,monkeypatch,[dict(continuation_kind='repair',
        output_repair=dict(code='candidate_nominations_incomplete'))],output_only=output_only,automatic=automatic)
    with pytest.raises(experiments.UnsupportedExecution,match='Output repair permits original results only'):
        experiments._require_new_execution(config)


@pytest.mark.parametrize('entry',['accept','compile'])
def test_new_accept_and_compile_reject_before_adapter_or_output_effect(tmp_path,monkeypatch,execution_registry,entry):
    public=tmp_path/'public';public.mkdir()
    objective=public/'goal';objective.write_text('Only the original response may be corrected.')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,['never-launched'],max_tokens=1000,
        max_seconds=60,max_steps=4,model='fixture',reasoning_effort='high',
        search_policy=None,node_budget_mode='soft')
    job=c.build_job(root,1,'H',[]);record=execution.record(root,1)
    intent=dict(task_ref=c.record_ref(root/'jobs/001.json'))
    anchor=budget.accept_node(root,job)
    if anchor is not None:intent['budget_slice']=anchor
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,1,record,intent)
    experiments.configure(root,1,'local_execution:command',dict(run_argv=[sys.executable]),tmp_path/'config.json')
    config=c.read(record/'experiment-config.json')
    # Keep the real original client and its loaded facts. An independently
    # retained latest response-repair intent also forbids borrowing that client.
    latest=dict(attempt=1,task_ref=intent['task_ref'],continuation_kind='repair',
        output_repair=dict(code='missing_output'))
    monkeypatch.setattr(execution,'accepted_intents',lambda *_:iter([
        (record,intent),(record/'continuations/001',latest)]))
    def forbidden(*args,**kwargs):pytest.fail('Output repair cannot enter the compiler')
    adapter=SimpleNamespace(compile_implementation=forbidden)
    output=tmp_path/'new-implementation.json'
    with pytest.raises(experiments.UnsupportedExecution,match='Output repair permits original results only'):
        if entry=='accept':
            experiments.Records(config).accept(object(),{}, {})
        else:
            experiments.compile_implementation(config,adapter,tmp_path/'source.py',{},output)
    assert not output.exists()
    assert experiments.Records(config).calls()==[]


def test_latest_output_repair_cannot_borrow_original_client(tmp_path,monkeypatch):
    root,config,_=accepted_attempts(tmp_path,monkeypatch,[dict(continuation_kind='repair',
        output_repair=dict(code='missing_output'))])
    config['native_attempt']=dict(number=0,execution_key=c.record_ref(root/'jobs/001.json'))
    with pytest.raises(experiments.UnsupportedExecution,match='Output repair permits original results only'):
        experiments._require_new_execution(config)


@pytest.mark.parametrize('changed',[dict(number=99,execution_key={}),dict(number=True,execution_key={}),
    dict(number=1,execution_key=dict(path='jobs/001.json'))])
def test_new_effect_requires_exact_accepted_attempt(tmp_path,monkeypatch,changed):
    _,config,_=accepted_attempts(tmp_path,monkeypatch,[dict(continuation_kind='automatic_recovery')])
    config['native_attempt']=changed
    with pytest.raises(experiments.IntegrityError,match='exact accepted native'):
        experiments._require_new_execution(config)


def test_current_work_continue_keeps_new_work_after_historical_output_repair(tmp_path,monkeypatch):
    _,config,_=accepted_attempts(tmp_path,monkeypatch,[dict(continuation_kind='repair',
        output_repair=dict(code='missing_output')),dict(continuation_kind='automatic_recovery',
        automatic_recovery=dict(action='continue'),work_repair=dict(code='worker_delivery_incomplete'))],
        automatic=dict(enabled=True,max_continues=2,max_retries=3))
    experiments._require_new_execution(config)


@pytest.mark.parametrize('output_only',[False,True])
def test_execution_completion_keeps_original_work_permission_separate_from_output_repair(tmp_path,monkeypatch,output_only):
    _,config,_=accepted_attempts(tmp_path,monkeypatch,[dict(continuation_kind='execution_wake')],output_only=output_only)
    experiments._require_new_execution(config)


def test_latest_output_repair_after_three_wakes_still_rejects_stale_full_task_client(tmp_path,monkeypatch):
    root,config,_=accepted_attempts(tmp_path,monkeypatch,[
        *[dict(continuation_kind='execution_wake') for _ in range(3)],
        dict(continuation_kind='repair',output_repair=dict(code='missing_output'))])
    config['native_attempt']=dict(number=0,execution_key=c.record_ref(root/'jobs/001.json'))
    with pytest.raises(experiments.UnsupportedExecution,match='Output repair permits original results only'):
        experiments._require_new_execution(config)


@pytest.mark.parametrize('recovery_kind', ['automatic_recovery', 'reentry'])
@pytest.mark.parametrize('stale_client', [False, True])
def test_recovered_output_repair_continues_blocking_new_execution(tmp_path, monkeypatch, recovery_kind, stale_client):
    root, config, _ = accepted_attempts(tmp_path, monkeypatch, [
        dict(continuation_kind='repair', output_repair=dict(code='missing_output')),
        dict(continuation_kind=recovery_kind, output_repair=dict(code='missing_output'))],
        automatic=dict(enabled=True, max_continues=2, max_retries=3))
    if stale_client:
        config['native_attempt'] = dict(number=0, execution_key=c.record_ref(root / 'jobs/001.json'))
    with pytest.raises(experiments.UnsupportedExecution, match='Output repair permits original results only'):
        experiments._require_new_execution(config)


@pytest.mark.parametrize('kind', ['author_closeout', 'automatic_recovery', 'reentry', 'repair'])
@pytest.mark.parametrize('stale_client', [False, True])
def test_direct_and_recovered_author_closeout_blocks_new_execution(tmp_path, monkeypatch, kind, stale_client):
    permit = dict(path='host-recovery/author-closeout/001.json', size_bytes=1)
    attempts = [dict(continuation_kind='author_closeout', author_closeout=permit)]
    if kind != 'author_closeout':
        attempts.append(dict(continuation_kind=kind, author_closeout=permit))
    root, config, _ = accepted_attempts(tmp_path, monkeypatch, attempts,
        automatic=dict(enabled=True, max_continues=2, max_retries=3))
    if stale_client:
        config['native_attempt'] = dict(number=0, execution_key=c.record_ref(root / 'jobs/001.json'))
    with pytest.raises(experiments.UnsupportedExecution, match='Author closeout permits completed originals only'):
        experiments._require_new_execution(config)
