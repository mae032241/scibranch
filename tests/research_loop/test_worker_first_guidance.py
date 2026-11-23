"""V3 purpose contracts and actual fixed wire guidance remain bounded."""
import pytest

from scidiscovery.research_loop import backends,contracts as c,guidance
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_result_schema import rendered_contract
from test_scientific_guidance import prepare


@pytest.mark.parametrize('backend_name',['codex','pi'])
@pytest.mark.parametrize('goal_bytes',[24*1024,24*1024+1])
def test_first_request_contains_exact_bounded_assigned_objective(backend_name,goal_bytes,monkeypatch):
    from scidiscovery.research_loop import native
    objective='題'*(24*1024//3)+('x' if goal_bytes>24*1024 else '')
    job=dict(role='W',step=1,goal_text=objective,
        global_materials=[dict(path='inputs/global/objective.md')],research_strategy_version=3,
        advisory_scope_version=1,native_role_instruction='Scientific worker instruction.')
    task=dict(c.response_instructions(job),question='Resolve the exact assigned comparison.',
        outputs='artifacts/',scratch='work/')
    task['global']=dict(objective='inputs/global/objective.md',updates=[])
    original=dict(task)
    monkeypatch.setattr(native,'read',lambda *args,**kwargs:pytest.fail('Renderer must not read originals'))
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport='prompt',budget_status=dict(shared_seconds_remaining=90,
            shared_observed_tokens_remaining=None))
    assert 'Resolve the exact assigned comparison.' in prompt
    assert 'Read science-task.json' not in prompt
    assert 'wait 10-30 seconds' not in prompt
    assert 'inputs/global/objective.md' in prompt
    if goal_bytes<=24*1024:
        assert prompt.count(objective)==1
        assert 'Read this complete assigned objective' not in prompt
    else:
        assert objective not in prompt
        assert 'Read this complete assigned objective' in prompt
    assert prompt.count('stage_intent says what happens after this response:')==1
    assert task==original


def test_first_request_refuses_unassigned_goal_and_keeps_frozen_task_fallback():
    from scidiscovery.research_loop import native
    job=dict(role='W',step=1,goal_text='Unassigned hidden objective',
        global_materials=[dict(path='inputs/global/other.md')])
    task=dict(c.response_instructions(job))
    task['global']=dict(objective='inputs/global/objective.md')
    prompt,_,_=native.render_scientific_request(job,task,{},backend_name='codex',instruction_transport='prompt')
    assert 'Unassigned hidden objective' not in prompt
    assert 'Read science-task.json' in prompt


@pytest.mark.parametrize('kind,context_mode,repair',[
    ('repair',None,'output_repair'),('repair',None,'work_repair'),
    ('execution_wake','same_session',None),('automatic_recovery','same_session',None),
    ('fragment','same_context',None),
])
def test_real_same_session_intents_render_only_continuation_deltas(kind,context_mode,repair):
    from scidiscovery.research_loop import native
    job=dict(role='W',step=1,goal_text='Exact original objective.',
        global_materials=[dict(path='inputs/global/objective.md')])
    task=dict(c.response_instructions(job))
    task['global']=dict(objective='inputs/global/objective.md')
    intent=dict(continuation_kind=kind,session=dict(thread_id='original-session'))
    if context_mode is not None:intent['context_mode']=context_mode
    if repair:intent[repair]=dict(code='retained_gap',diagnostic='Repair only this retained gap.')
    if kind=='execution_wake':intent['execution_wake']=dict(reason='original_results_available')
    prompt,_,_=native.render_scientific_request(job,task,intent,
        backend_name='codex',instruction_transport='prompt')
    assert job['goal_text'] not in prompt and '\nTask: ' not in prompt
    if repair:assert intent[repair]['diagnostic'] in prompt
    if kind=='execution_wake':assert 'work/execution-results.json' in prompt


@pytest.mark.parametrize('context_mode,accepted,expected',[
    ('same_session',True,False),(None,True,False),
    ('same_session',False,True),('new_context',True,True),
])
def test_actual_accepted_resume_decision_drives_task_rendering(context_mode,accepted,expected):
    from scidiscovery.research_loop import native
    job=dict(role='W',step=1,goal_text='Retained objective',
        global_materials=[dict(path='inputs/global/objective.md')])
    task=dict(c.response_instructions(job))
    task['global']=dict(objective='inputs/global/objective.md')
    intent=dict(session=dict(thread_id='source'),context_mode=context_mode)
    prompt,_,_=native.render_scientific_request(job,task,intent,backend_name='codex',
        instruction_transport='prompt',resume_session_accepted=accepted)
    assert ('\nTask: ' in prompt)==expected


@pytest.mark.parametrize('backend_name,blocking_tool',[('codex',False),('codex',True),('pi',False)])
@pytest.mark.parametrize('same_turn',[False,True])
def test_execution_guidance_binds_real_launcher_and_supported_blocking_tool(backend_name,blocking_tool,same_turn):
    import json
    from pathlib import Path
    from scidiscovery.research_loop import experiment_client,native
    capabilities=[]
    if same_turn:
        item=experiment_client.same_turn_wait_capability()
        capabilities=[dict(key=item.key,kind=item.kind,schema_id=item.schema_id,
            payload_schema_version=item.payload_schema_version,media_type=item.media_type,
            public_summary=dict(item.public_summary),size_bytes=len(item.content))]
    interface=dict(capabilities={},public_capabilities=capabilities,result_protocol='local-result-v1')
    job=dict(role='W',step=1,research_strategy_version=3,worker_view_version=1)
    tool=dict(server='scid_experiment',tool='exp') if blocking_tool else None
    prompt,_,_=native.render_scientific_request(job,{}, {},backend_name=backend_name,
        instruction_transport='prompt',execution_interface=interface,managed_command=['exp'],
        managed_launcher=Path('/task/work/.task-bin/exp'),
        managed_tool=tool)
    facts,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    assert facts['command']==['exp'] and facts.get('blocking_tool')==tool
    assert facts['launcher']=='/task/work/.task-bin/exp'
    shell_wait=backend_name=='codex' and not blocking_tool
    for marker in ('exec_command','write_stdin','yield_time_ms:30000'):
        assert (marker in prompt) is shell_wait
    assert '--wait-seconds 0' in prompt and 'original-call-id' in prompt
    assert 'output_preview' in prompt and 'output_dir' in prompt
    assert 'wait 10-30 seconds' not in prompt
    example,_=json.JSONDecoder().raw_decode(prompt.split('Example JSON: ',1)[1])
    ref=example['mechanism_ref']
    assert example['declarations']==[dict(action='declare',mechanism_ref=ref,question='<mechanism question>')]
    assert set(example['experiment_question'])=={'question','change_criterion'}
    assert prompt.count('"declarations"')==1
    assert '--research work/research.json' in prompt and '--mechanism <mechanism_ref>' in prompt


@pytest.mark.parametrize('accepted',[True,False])
@pytest.mark.parametrize('backend_name',['codex','pi'])
@pytest.mark.parametrize('same_turn',[False,True])
def test_execution_resume_keeps_binding_and_only_fresh_context_repeats_procedure(accepted,backend_name,same_turn):
    import json
    from pathlib import Path
    from scidiscovery.research_loop import experiment_client,native
    item=experiment_client.same_turn_wait_capability()
    interface=dict(capabilities={},result_protocol='local-result-v1',public_capabilities=[dict(
        key=item.key,kind=item.kind,schema_id=item.schema_id,
        payload_schema_version=item.payload_schema_version,media_type=item.media_type,
        public_summary=dict(item.public_summary),size_bytes=len(item.content))] if same_turn else [])
    job=dict(role='W',step=1,research_strategy_version=3,worker_view_version=1)
    tool=dict(server='scid_experiment',tool='exp') if backend_name=='codex' else None
    launcher=Path('/task/work/.task-bin/exp')
    intent=dict(context_mode='same_session',session=dict(thread_id='original'),
        work_repair=dict(code='retained_gap',diagnostic='Use the retained originals.'))
    prompt,_,_=native.render_scientific_request(job,{},intent,backend_name=backend_name,
        instruction_transport='prompt',execution_interface=interface,managed_command=['exp'],
        managed_launcher=launcher,managed_tool=tool,resume_session_accepted=accepted)
    facts,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    assert facts==dict(command=['exp'],lifecycle={},result_protocol='local-result-v1',
        launcher=str(launcher),**({'blocking_tool':tool} if tool else {}))
    assert intent['work_repair']['diagnostic'] in prompt
    assert 'original-call-id' in prompt
    assert ('work/research.json' in prompt) is (not accepted)
    assert 'write_stdin' not in prompt


@pytest.mark.parametrize('accepted',[True,False])
def test_output_repair_ignores_new_execution_bindings(accepted):
    from pathlib import Path
    from scidiscovery.research_loop import native
    job=dict(role='W',step=1,managed_execution_wait={})
    intent=dict(context_mode='same_session',session=dict(thread_id='original'),
        output_repair=dict(code='invalid_json',diagnostic='Retain the original findings.'))
    prompt,_,_=native.render_scientific_request(job,{},intent,backend_name='codex',
        instruction_transport='prompt',resume_session_accepted=accepted,
        execution_interface=dict(capabilities={},result_protocol='local-result-v1'),
        managed_command=['exp'],managed_launcher=Path('/task/work/.task-bin/exp'),
        managed_tool=dict(server='scid_experiment',tool='exp'))
    assert '\nExecution: ' not in prompt
    assert 'scid_experiment' not in prompt and '/task/work/.task-bin/exp' not in prompt
    assert 'return_control' not in prompt
    assert intent['output_repair']['diagnostic'] in prompt


def test_codex_child_path_contains_only_task_alias_and_known_runtime_paths(tmp_path,monkeypatch):
    import os
    import tomllib
    from pathlib import Path
    from scidiscovery.research_loop import native
    monkeypatch.setenv('PATH','/private/operator-tools:/private/other-tools')
    runtime=tmp_path/'venv/bin/python3'
    runtime.parent.mkdir(parents=True)
    runtime.symlink_to(Path(native.sys.executable).resolve())
    monkeypatch.setattr(native.sys,'executable',str(runtime))
    launcher=tmp_path/'work/.task-bin/exp'
    child_path=native._experiment_child_path(launcher)
    assert child_path.split(os.pathsep)==list(dict.fromkeys([
        str(launcher.parent),str(runtime.parent),'/usr/local/bin',*os.defpath.split(os.pathsep)]))
    assert str(runtime.parent)!=str(runtime.resolve().parent)
    backend=backends.Codex(dict(native_launcher_argv=['codex'],native_options=None))
    args=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'pending',tmp_path/'schema','instruction')
    bound=backend.experiment_tool_path(args,child_path)
    config=next(item for item in bound if item.startswith('shell_environment_policy.set.PATH='))
    assert tomllib.loads(config)['shell_environment_policy']['set']['PATH']==child_path
    assert '/private/' not in config
    assert os.environ['PATH']=='/private/operator-tools:/private/other-tools'


def test_codex_tool_path_is_retained_in_actual_launch_and_resume_argv(tmp_path):
    import tomllib
    backend=backends.Codex(dict(native_launcher_argv=['codex'],native_options=None))
    profile=dict(model='fixture',reasoning_effort='high',service_tier='default')
    path='/task/work/.task-bin:/usr/bin:/bin'
    argv=backend.launch(profile,tmp_path,tmp_path/'pending',tmp_path/'schema','instruction')
    launcher=tmp_path/'work/.task-bin/exp'
    assert not any(item.startswith('mcp_servers.scid_experiment=') for item in backend.experiment_tool_path(argv,path))
    bound=backend.experiment_tool_path(argv,path,launcher=launcher)
    resumed,_=backend.resume(bound,profile,tmp_path,tmp_path/'pending',tmp_path/'schema',dict(thread_id='original'))
    for command in (bound,resumed):
        config='shell_environment_policy.set.PATH="'+path+'"'
        assert command[command.index(config)-1]=='-c'
        assert command[command.index('--sandbox')+1]=='workspace-write'
        definition=next(item for item in command if item.startswith('mcp_servers.scid_experiment='))
        server=tomllib.loads(definition)['mcp_servers']['scid_experiment']
        from scidiscovery.research_loop import shared_input_views
        assert server['args']==[*shared_input_views.experiment_python_command(
            'scidiscovery.research_loop.experiment_tool')[1:],'--launcher',str(launcher)]
        assert server['env']==shared_input_views.experiment_python_environment()
        assert server['startup_timeout_sec']==10 and server['tool_timeout_sec']==360
    assert backend.experiment_tool()==dict(server='scid_experiment',tool='exp')
    assert backends.Protocol(dict(native_launcher_argv=['fixture'])).experiment_tool_path(argv,path)==argv


def test_declared_codex_launch_disables_ambient_apps_and_plugins_without_changing_native_grants(tmp_path):
    import tomllib
    options=dict(workspace='read-only',network=False,web='disabled',subagents=False)
    backend=backends.Codex(dict(native_launcher_argv=['codex'],native_options=options))
    argv=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'pending',tmp_path/'schema','instruction')
    overrides=[tomllib.loads(item) for index,item in enumerate(argv) if index and argv[index-1]=='-c']
    assert {key:value for entry in overrides for key,value in entry.get('features',{}).items()
        if key in {'apps','plugins'}}==dict(apps=False,plugins=False)
    assert any(entry.get('mcp_servers',{}).get('scidiscovery',{}).get('enabled') is False for entry in overrides)
    assert '--ignore-user-config' in argv
    assert argv[argv.index('--sandbox')+1]=='read-only'
    inherited=backends.Codex(dict(native_launcher_argv=['codex'],native_options=None))
    original=inherited.launch(dict(model='fixture'),tmp_path,tmp_path/'pending',tmp_path/'schema','instruction')
    assert 'features.apps=false' not in original and 'features.plugins=false' not in original


def test_model_handoff_preview_keeps_short_claim_and_exact_original_without_full_memory():
    from scidiscovery.research_loop import research_memory
    source=dict(source_step=1,source_role='W',original='inputs/parents/001/scientific-original.json')
    memory=dict(source=source,question='Which retained control changes the decision?',
        next_step=dict(action='Check the retained counterexample',reason='It distinguishes the mechanisms'),
        candidates=[],clues=[dict(observed_fact='Detailed retained conditional observation',
            evidence=[dict(ref='inputs/parents/001/artifacts/result.json',relation='supports',note='Original values')])])
    preview=research_memory.preview(dict(summary='One bounded conclusion',scientific_result='Long understanding',
        limitations=['Conditional on the retained sample']),memory=memory,source=source)
    projected=c._compact_model_view(c._short_research_preview(preview))
    assert projected['scientific_summary']=='One bounded conclusion'
    assert projected['next_step']==memory['next_step']
    assert projected['memory_source']==source
    assert projected['omitted_clues']==1
    assert 'clues' not in projected and 'candidates' not in projected
    assert projected['limitations']==['Conditional on the retained sample']
    assert preview['clues']==memory['clues']


def test_worker_first_literals_and_final_contract_are_versioned():
    current=guidance.ADVISORY_WORKER_FIRST
    assert guidance.DEFAULT is current
    assert c.ROLE_INSTRUCTIONS is current
    assert guidance.policy(current)==current
    worker=dict(role='W',step=1,research_strategy_version=3,advisory_scope_version=1)
    fields=c.response_fields(worker,{})
    assert 'exploration_rounds' not in fields and 'research_memory' in fields
    ordinary=dict(role='A',research_strategy_version=3,advisory_scope_version=1)
    assert c.result_schema('A',**c.response_options(ordinary))['properties']['next_action']['enum']==['continue_w']
    final=dict(ordinary,final_only=True,delivery_sources=dict(items=[{}]))
    assert c.response_options(final)['final_decline'] is True
    assert c.result_schema('A',**c.response_options(final))['properties']['next_action']['enum']==['deliver','finish']


def test_ordinary_worker_science_views_keep_original_objective_binding(tmp_path):
    root=prepare(tmp_path)
    job=c.build_job(root,1,'W',[])
    task=c.read(c.workspace(root,1)/'science-task.json')
    for view in (task,c.science_view(job,root)):
        assert 'research_preview' not in view['lineage']
        assert view['global']['objective']=='inputs/global/objective.md'


def test_consultation_return_keeps_original_bindings():
    returned=guidance.consultation_return(1,2)
    assert 'inputs/parents/001/conclusion.json' in returned
    assert 'inputs/parents/002/conclusion.json' in returned
    handoff=guidance.worker_handoff(1,'Preserve the unresolved comparison.')
    assert 'inputs/parents/001/conclusion.json' in handoff


def test_v3_consultation_requires_the_requesting_workers_concrete_question(tmp_path):
    value=dict(summary='Advice needed',scientific_result='A retained observation is unresolved',limitations=[],stage_intent='review')
    original=tmp_path/'science.json';c.write(original,value)
    with pytest.raises(OutputRepairRequired,match='consultation_question'):
        c.science_payload(original,'W',worker_consultation_question=True)
    c.write(original,dict(value,consultation_question='Would the conditional failure change candidate selection?'))
    assert c.science_payload(original,'W',worker_consultation_question=True)['consultation_question'].startswith('Would')
    c.write(original,value)
    assert c.science_payload(original,'W')['stage_intent']=='review'


def test_only_exact_v3_delivery_correction_accepts_the_frozen_legacy_binding():
    from scidiscovery.research_loop import delivery_review,history
    ref='w001.initial';source=dict(path='/instance/native-evidence/001/result-identity.json')
    origin=dict(goal_id='goal',source_step=1,source_role='W',mechanism_ref=ref)
    proof=dict(ordinal=1,origin_ref=origin,source_goal_id='goal')
    row=dict(mechanism_ref=ref,label='Retained direction',source_step=1,source_ref=source,source_role='W',
        minimal_test='Resolve the assigned gap',status='pending',**proof)
    breadth=dict(version=3,initial_calls=1,mechanisms=[row],baseline=[dict(mechanism_ref=ref,accepted_count=1)],
        grant=None,prior_unknown=False,outside_initial_owed=0,catalog=dict(prefix=dict(version=1,cutoff=2),max_ordinal=1))
    scope=dict(job_ref=dict(path='/instance/jobs/003.json'))
    legacy=dict(mechanism_ref=ref,source_step=1,source_ref=source,source_role='W',
        job_ref=scope['job_ref'],grant=None,catalog_binding=proof)
    correction=dict(role='W',step=3,research_strategy_version=3,search=dict(breadth=breadth),
        evidence_return=delivery_review.make('delivery_correction',2,1))
    assert history._check_call_binding(correction,legacy,scope)==legacy
    ordinary={key:value for key,value in correction.items() if key!='evidence_return'}
    with pytest.raises(ValueError):history._check_call_binding(ordinary,legacy,scope)
    with pytest.raises(ValueError):history._check_call_binding(dict(ordinary,purpose='delivery_correction'),legacy,scope)
    with pytest.raises(ValueError):history._check_call_binding(correction,dict(legacy,research_binding={}),scope)
    for version in (None,1,2):
        assert history._check_call_binding(dict(ordinary,research_strategy_version=version),legacy,scope)==legacy


def test_real_v3_final_correction_seals_without_loading_live_research(tmp_path,monkeypatch):
    from scidiscovery.research_loop import delivery_review,worker_research
    from test_delivery_review_guidance import correction_return,reviewed
    from test_history_handoff import finish
    root=prepare(tmp_path,None,research_strategy_version=3)
    finish(root,1,'W',[],stage_intent='decision')
    reviewed(root,2,1,0)
    finish(root,2,'A',[1],action='continue_w')
    correction=c.build_job(root,3,'W',[2],evidence_return=delivery_review.make('delivery_correction',2,1))
    assert not (correction.get('search') or {}).get('worker_research')
    def forbidden_live_load(*args,**kwargs):raise AssertionError('Correction has no live declaration permission')
    monkeypatch.setattr(worker_research,'load',forbidden_live_load)
    correction_return(root,correction)
    assert (root/'native-evidence/003/result-identity.json').is_file()
    final=reviewed(root,4,3,1)
    assert c.result_schema('A',**c.response_options(final))['properties']['next_action']['enum']==[
        'deliver','finish','resume_research']


def test_h_consultation_keeps_requesting_worker_binding():
    question='What flips the label?'
    h_consult=guidance.worker_consultation(1,'Need rival hypotheses.',question=question,
        intent='revise_h',same_session=True)
    assert 'inputs/parents/001/conclusion.json' in h_consult
    assert question in h_consult


def test_v3_optional_research_memory_and_shared_reflection_contract():
    from scidiscovery.research_loop import protocol
    worker=dict(role='W',step=1,research_strategy_version=3,advisory_scope_version=1)
    stage=c.response_instructions(worker)['stage_response']
    assert 'research_memory' in stage
    assert 'research_memory' not in c.result_schema('W',**c.response_options(worker))['required']
    ordinary=dict(role='A',research_strategy_version=3,advisory_scope_version=1)
    marked=dict(ordinary,supervision_request=dict(policy_version=4,review_kind='ordinary_reflection'))
    contract=guidance.role_contract(ordinary)
    assert guidance.role_contract(marked)==contract
    with pytest.raises(protocol.UnsupportedProtocol):
        protocol.require_current_behavior(dict(marked,research_strategy_version=2))


@pytest.mark.parametrize('version',[None,1,2])
def test_rebuilding_current_tasks_preserves_literals_and_refuses_old_strategy(tmp_path,monkeypatch,version):
    from scidiscovery.research_loop import protocol
    root=prepare(tmp_path,None,research_strategy_version=3)
    job=c.build_job(root,1,'W',[])
    paths=(root/'settings.json',root/'jobs/001.json',c.workspace(root,1)/'science-task.json')
    frozen={path:path.read_bytes() for path in paths}
    assert job['native_role_instruction']==guidance.ADVISORY_WORKER_FIRST['W']
    purpose_instruction=job['role_purpose_instruction']
    monkeypatch.setitem(guidance.ADVISORY_WORKER_FIRST,'W','Changed future guidance; preserve the original task.')
    monkeypatch.setattr(guidance,'role_contract',lambda job:'Changed future purpose; preserve the original task.')
    assert c.build_job(root,1,'W',[])==job
    assert c.read(c.workspace(root,1)/'science-task.json')['role_contract']==purpose_instruction
    with pytest.raises(protocol.UnsupportedProtocol):
        protocol.require_settings_format(dict(c.settings(root),research_strategy_version=version))
    assert all(path.read_bytes()==data for path,data in frozen.items())


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('role,scope,branch',[
    ('H','ordinary','ordinary'),('H','consultation','ordinary'),
    ('W','ordinary','ordinary'),('W','ordinary','fragment'),('W','ordinary','repair'),
    ('A','ordinary','ordinary'),('A','ordinary','repair'),('A','consultation','ordinary'),
    ('A','supervision','ordinary'),('A','reflection','ordinary'),('A','reflection','repair'),
    ('A','final','ordinary'),('E','ordinary','ordinary'),
    ('W','correction','ordinary'),('W','correction','repair'),
])
def test_worker_first_actual_fixed_wire_contract_fits(tmp_path,backend_name,role,scope,branch):
    job=dict(role=role,step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,worker_view_version=1,native_subagents=backend_name=='codex',
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST[role],formal_review_version=1)
    if role in {'H','W'}:job['search']={}
    if role=='W':
        job.update(worker_fragment_policy=dict(context='same_session',context_handoff_version=2),
            scientific_work_unit=max(guidance.WORK_UNITS.values(),key=lambda value:len(value.encode())))
    if scope=='consultation':job['purpose']='worker_consultation'
    elif scope=='correction':
        from scidiscovery.research_loop import delivery_review
        job['evidence_return']=delivery_review.make('delivery_correction',2,1)
    elif scope in {'supervision','reflection'}:
        job['supervision_request']=dict(version=1,cutoff=dict(total_rounds=0,source_step=None,round_id=None),
            due_reasons=['fixture'],budget_fraction=None,automatic=True,final=False)
        if scope=='reflection':job['supervision_request'].update(review_kind='ordinary_reflection',reflection_scope='worker_question_clues_evidence')
    elif scope=='final':job.update(purpose='closeout',search=None,final_only=True,delivery_sources=dict(items=[{}]))
    job['scientific_response_fields']=c.response_fields(job,{})
    job['role_purpose_instruction']=guidance.role_contract(job)
    task=c.response_instructions(job)
    if scope=='correction':
        assert 'breadth_response' not in task
    backend=backends.selected(dict(native_backend=backend_name,
        native_launcher_argv=['codex'] if backend_name=='codex' else ['independent'],
        native_options={} if backend_name=='codex' else None),
        schema_transport='prompt' if backend_name=='codex' else None)
    intent={};remaining=None
    if branch=='fragment':intent['continuation_kind']='fragment';remaining={}
    elif branch=='repair':
        repair_field='work_repair' if role=='W' else 'output_repair'
        intent[repair_field]=OutputRepairRequired('candidate_recommendation_missing','D'*512).request();remaining={}
    context=dict(remaining=remaining,final_return=scope=='final',
        budget_status=dict(shared_seconds_remaining=None,shared_observed_tokens_remaining=None),
        execution_interface=dict(capabilities={},result_protocol='local-result-v1',executor='local_execution:command') if role=='W' else None,
        managed_command=['experiment'] if role=='W' else None)
    size,_,_,_=rendered_contract(tmp_path,job,task,intent,backend,**context)
    if branch=='repair':
        empty=dict(intent,**{repair_field:dict(intent[repair_field],diagnostic='')})
        fixed_size,_,_,_=rendered_contract(tmp_path,job,task,empty,backend,**context)
        assert fixed_size+512<=c.MAX_FIXED_RESPONSE_BYTES,(role,scope,backend_name,fixed_size)
    assert size<=c.MAX_FIXED_RESPONSE_BYTES,(role,scope,backend_name,branch,size)
