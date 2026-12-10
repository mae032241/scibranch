"""V3 purpose contracts and actual fixed wire guidance remain bounded."""
import json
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
    assert 'inputs/global/objective.md' in prompt
    if goal_bytes<=24*1024:
        assert prompt.count(objective)==1
        assert 'Read this complete assigned objective' not in prompt
    else:
        assert objective not in prompt
        assert 'Read this complete assigned objective' in prompt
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
@pytest.mark.parametrize('prior_delivered',[False,True])
def test_real_same_session_intents_render_only_continuation_deltas(kind,context_mode,repair,prior_delivered):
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
        backend_name='codex',instruction_transport='prompt',
        requester_job=job if prior_delivered else None,
        requester_facts_delivered=prior_delivered,execution_binding_unchanged=prior_delivered)
    assert job['goal_text'] not in prompt
    if not prior_delivered:assert 'inputs/global/objective.md' in prompt
    assert '\nTask: ' not in prompt
    if repair:assert intent[repair]['diagnostic'] in prompt
    if kind=='execution_wake':assert 'work/execution-results.json' in prompt


@pytest.mark.parametrize('repair',[None,'work_repair','output_repair'])
@pytest.mark.parametrize('thread',['ordinary','author','retained_author'])
def test_codex_developer_repairs_repeat_fields_on_validated_same_thread(repair,thread):
    from scidiscovery.research_loop import native
    job=dict(role='W',step=1)
    task=dict(c.response_instructions(job))
    intent=dict(context_mode='same_session',session=dict(thread_id='original-session'))
    if repair:intent[repair]=dict(code='retained_gap',diagnostic='Repair only this retained gap.')
    author=dict(facts='work/author-facts.json',limits={}) if 'author' in thread else None
    retained=native.AUTHOR_THREAD_INSTRUCTION if thread=='retained_author' else None
    prompt,instruction,schema=native.render_scientific_request(job,task,intent,
        backend_name='codex',instruction_transport='developer',author=author,
        retained_instruction=retained,requester_job=job,resume_session_accepted=True,
        requester_facts_delivered=True,response_rules_delivered=True,execution_binding_unchanged=True,
        **(_managed(1) if thread=='ordinary' and repair=='work_repair' else {}))
    menu=backends.renderer('codex').response_guidance(schema)
    assert (menu in prompt) is (repair is not None or retained is not None or author is not None)
    if repair:assert prompt.count(menu)==1 and intent[repair]['diagnostic'] in prompt
    if retained is not None:assert instruction==retained
    assert '\nExecution: ' not in prompt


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
    # Both transports use the same task binding; only the portable launcher
    # alias reaches the model, including when the blocking tool is available.
    assert facts['launcher']=='work/.task-bin/exp'
    assert '/task/work/.task-bin/exp' not in prompt
    assert 'Batch known edits and exp submission in one non-login shell call.' in prompt
    assert 'Submit only after the edits succeed.' in prompt
    assert 'Check the terminal receipt or retained output against the criterion and return the call ID and observed result.' in prompt
    assert 'scid_experiment.exp' not in prompt and '<edits>' not in prompt
    shell_wait=backend_name=='codex' and not blocking_tool
    for marker in ('exec_command','write_stdin','yield_time_ms:30000'):
        assert (marker in prompt) is shell_wait
    assert ('login:false' in prompt) is (backend_name=='codex')
    # The bound bridge supplies wait options in optional help and actionable
    # output/handoff instructions in each receipt, when they become relevant.
    execution_text=prompt.split('\nExecution: ',1)[1]
    for receipt_guidance in ('Default wait','--wait-seconds 0','output_preview','output_dir',
            'handoff.action finalize_response','return_control means'):
        assert receipt_guidance not in execution_text
    assert 'original-call-id' not in prompt
    assert 'Reuse an active mechanism or declare a new one (see exp help run and exp help research-declare).' in prompt
    assert '--register artifacts/<name>' not in prompt
    assert '--research work/research.json' not in prompt and '--mechanism <mechanism_ref>' not in prompt


@pytest.mark.parametrize('backend_name',['codex','pi'])
def test_fresh_worker_with_bound_seed_offers_exact_choices_without_registration_template(backend_name,monkeypatch):
    from scidiscovery.research_loop import native
    job=_worker(5,search=dict(worker_research=dict(seed=[
        dict(mechanism_ref='w001.control',status='active'),
        dict(mechanism_ref='w003.alternative',status='active'),
        dict(mechanism_ref='w002.retired',status='retired')])))
    monkeypatch.setattr(native,'read',lambda *args,**kwargs:pytest.fail('Rendering must not reload seed state'))
    prompt,_,_=native.render_scientific_request(job,{}, {},backend_name=backend_name,
        instruction_transport='prompt',**_managed(5))
    choices,_=json.JSONDecoder().raw_decode(prompt.split('Frozen mechanism choices: ',1)[1])
    assert choices==dict(refs=['w001.control','w003.alternative'],omitted_count=0)
    assert 'Reuse an active ref or declare a new mechanism (see exp help run and exp help research-declare).' in prompt
    assert '--mechanism' not in prompt and '--declare' not in prompt
    assert 'Example JSON' not in prompt and 'w005.baseline' not in prompt
    assert '--revise/--merge/--resume' not in prompt and 'exp research-declare --retire' not in prompt
    assert '"declarations"' not in prompt and '"predecessors"' not in prompt
    assert '--research work/research.json' not in prompt
    assert 'w002.retired' not in prompt


def test_fresh_worker_with_only_retired_seed_points_to_mechanism_help():
    from scidiscovery.research_loop import native
    job=_worker(5,search=dict(worker_research=dict(seed=[dict(mechanism_ref='w001.old',status='retired')])))
    prompt,_,_=native.render_scientific_request(job,{}, {},backend_name='codex',
        instruction_transport='prompt',**_managed(5))
    assert 'Frozen mechanism choices' not in prompt
    assert 'w001.old' not in prompt
    assert 'Reuse an active mechanism or declare a new one (see exp help run and exp help research-declare).' in prompt
    assert '--register artifacts/<name>' not in prompt


def test_fresh_mechanism_choices_match_initial_breadth_and_seed_overrides():
    from scidiscovery.research_loop import native,worker_research
    def catalog(ref,status='pending',**extra):
        return dict(mechanism_ref=ref,minimal_test='Measure the control',label='Control',status=status,
            source_step=1,source_role='H',source_ref=dict(path='inputs/parents/001/scientific-original.json'),
            source_goal_id='test-goal',origin_ref=dict(mechanism_ref=ref),ordinal=1,**extra)
    breadth=dict(mechanisms=[catalog('h001.control'),catalog('h001.overridden'),
        catalog('h001.waived','waived'),catalog('h001.bound',research_binding=dict(
            mechanism_ref='h001.bound',status='retired',revision=1))])
    seed=[dict(mechanism_ref='h001.overridden',status='retired',revision=1)]
    config=dict(breadth=breadth,worker_research_seed=seed,worker_research_goal_id='test-goal',scope={})
    expected=[ref for ref,row in worker_research.initial(config)['mechanisms'].items() if row['status']=='active']
    job=_worker(5,search=dict(breadth=breadth,worker_research=dict(seed=seed)))
    prompt,_,_=native.render_scientific_request(job,{}, {},backend_name='codex',
        instruction_transport='prompt',**_managed(5))
    choices,_=json.JSONDecoder().raw_decode(prompt.split('Frozen mechanism choices: ',1)[1])
    assert choices==dict(refs=expected,omitted_count=0)
    assert expected==['h001.control']
    assert 'Example JSON' not in prompt


def test_fresh_mechanism_choices_bound_preview_and_hide_private_refs():
    from scidiscovery.research_loop import native
    seed=[dict(mechanism_ref='/private-host-marker/secret',status='active'),
        dict(mechanism_ref='w001.retired',status='retired'),
        *[dict(mechanism_ref=f'w001.choice{number}',status='active') for number in range(6)]]
    prompt,_,_=native.render_scientific_request(_worker(5,search=dict(worker_research=dict(seed=seed))),{}, {},
        backend_name='codex',instruction_transport='prompt',**_managed(5))
    choices,_=json.JSONDecoder().raw_decode(prompt.split('Frozen mechanism choices: ',1)[1])
    assert choices==dict(refs=[f'w001.choice{number}' for number in range(4)],omitted_count=3)
    assert '/private-host-marker/secret' not in prompt and 'w001.retired' not in prompt
    assert 'w001.choice4' not in prompt and 'w001.choice5' not in prompt


@pytest.mark.parametrize('backend_name',['codex','pi'])
def test_custom_same_turn_client_keeps_guidance_without_bound_bridge_receipts(backend_name):
    from scidiscovery.research_loop import native
    interface=_managed(1)['execution_interface']
    prompt,_,_=native.render_scientific_request(_worker(1),{}, {},backend_name=backend_name,
        instruction_transport='prompt',execution_interface=interface,managed_command=['custom'])
    execution_text=prompt.split('\nExecution: ',1)[1]
    assert 'Default wait' not in execution_text and '--wait-seconds 0' not in execution_text
    assert 'output_preview' in execution_text and 'output_dir' in execution_text
    assert 'handoff.action finalize_response' in execution_text and 'return_control means' in execution_text
    assert 'exp query --call-id' not in prompt and 'exp resume --submission-ref' not in prompt


@pytest.mark.parametrize('allowed', [False, True])
def test_delivered_execution_binding_records_operator_early_receipt_permission(allowed):
    from scidiscovery.research_loop import native, turn_input
    job = _worker(1)
    managed = _managed(1)
    prompt, _, _ = native.render_scientific_request(job, {}, {}, backend_name='codex',
        instruction_transport='prompt', allow_early_receipt=allowed, **managed)
    binding, _ = json.JSONDecoder().raw_decode(prompt.split('\nExecution: ', 1)[1])
    assert binding.get('allow_early_receipt', False) is allowed
    denied = native._execution_request_binding(job, {}, managed['execution_interface'],
        managed['managed_command'], managed.get('managed_launcher'), managed.get('managed_tool'))
    assert (turn_input.digest(binding) == turn_input.digest(denied)) is (not allowed)
    assert 'early_receipt_usage' not in binding and '--wait-seconds 0' not in prompt
    assert ('follow its handoff and review the original call' in prompt) is allowed
    assert 'exp help <command>' in prompt


@pytest.mark.parametrize('context',['fresh','rebound','unchanged'])
@pytest.mark.parametrize('allowed',[False,True])
def test_combined_shell_guidance_is_delivered_once_without_changing_wait_permission(context,allowed):
    from scidiscovery.research_loop import native
    job=_worker(5)
    same=context!='fresh'
    intent=dict(context_mode='same_session',session=dict(thread_id='original')) if same else {}
    prompt,_,schema=native.render_scientific_request(job,{},intent,backend_name='codex',
        instruction_transport='developer',allow_early_receipt=allowed,
        requester_job=job if same else None,execution_binding_unchanged=context=='unchanged',
        response_rules_delivered=same,**_managed(5))
    assert ('Batch known edits and exp submission' in prompt) is (not same)
    assert ('login:false' in prompt) is (not same)
    assert '--wait-seconds 0' not in prompt
    early_receipt_help='For an early receipt, follow its handoff and review the original call when it finishes.'
    assert (early_receipt_help in prompt) is (allowed and not same)
    assert PRIVATE_HOST not in prompt
    assert schema==c.result_schema('W',**c.response_options(job))
    if context!='unchanged':
        binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
        assert binding.get('allow_early_receipt',False) is allowed


@pytest.mark.parametrize('restriction',[
    'reviewer','no_query','custom_client','final_only','final_report','correction','final_return','work_repair'])
def test_early_receipt_permission_adds_only_the_permission_flag(restriction):
    from scidiscovery.research_loop import native
    job=_worker(5,correction=restriction=='correction')
    intent={}
    managed=_managed(5)
    if restriction=='reviewer':job['role']='A'
    elif restriction=='no_query':managed['execution_interface']['capabilities']['query']=False
    elif restriction=='custom_client':
        managed.pop('managed_launcher');managed.pop('managed_tool')
        managed['managed_command']=['custom']
    elif restriction in {'final_only','final_report'}:job[restriction]=True
    elif restriction=='work_repair':intent['work_repair']=dict(code='gap')
    def binding(allowed):
        return native._execution_request_binding(job,intent,managed['execution_interface'],
            managed['managed_command'],managed.get('managed_launcher'),managed.get('managed_tool'),
            final_return=restriction=='final_return',allow_early_receipt=allowed)
    assert binding(True)==dict(binding(False),allow_early_receipt=True)


@pytest.mark.parametrize('early_receipt',[False,True])
@pytest.mark.parametrize('resumed',[False,True])
def test_codex_worker_uses_direct_shell_for_compound_experiment(early_receipt,resumed):
    from scidiscovery.research_loop import native
    managed=_managed(5)
    managed['managed_tool']=dict(server='scid_experiment',tool='exp',shell_tool='shell')
    job=_worker(5)
    intent=dict(context_mode='same_session',session=dict(thread_id='original')) if resumed else {}
    prompt,_,_=native.render_scientific_request(job,{},intent,backend_name='codex',
        requester_job=job if resumed else None,execution_binding_unchanged=False,
        instruction_transport='developer',allow_early_receipt=early_receipt,**managed)
    assert 'scid_experiment.shell' in prompt
    assert ('Batch known edits and exp submission' in prompt) is (not resumed)
    assert 'scid_experiment.exp' not in prompt and '<edits>' not in prompt
    assert 'yield_time_ms' not in prompt
    binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    assert binding.get('allow_early_receipt',False) is early_receipt


def test_repair_of_older_codex_thread_keeps_the_original_exp_only_inventory():
    from scidiscovery.research_loop import native
    job=dict(role='W',experiment_mode='local',worker_view_version=1)
    session=dict(thread_id='thread')
    original=dict(server='scid_experiment',tool='exp')
    current=dict(**original,shell_tool='shell')
    outcome=dict(native_started=True,native_backend='codex',thread_id='thread')
    assert native._output_repair_tool(job,session,current,
        dict(outcome,managed_experiment_tool=original))==original
    assert native._output_repair_tool(job,session,current,outcome,legacy_argv=[
        '-c','mcp_servers.scid_experiment={args=["--launcher","/task/work/.task-bin/exp"]}'])==original


@pytest.mark.parametrize('restriction',[
    'output_repair','author','final_return','final_only','final_report','empty_correction','no_launcher','reviewer'])
def test_combined_shell_guidance_requires_available_launcher_and_permitted_work(restriction):
    from scidiscovery.research_loop import native
    job=_worker(5,correction=restriction=='empty_correction')
    intent={};kwargs={};managed=_managed(5)
    if restriction=='output_repair':
        intent['output_repair']=dict(code='invalid_json',diagnostic='Retain the original findings.')
    elif restriction=='author':kwargs['author']=dict(facts='work/author-facts.json',limits={})
    elif restriction=='final_return':kwargs['final_return']=True
    elif restriction in {'final_only','final_report'}:job[restriction]=True
    elif restriction=='empty_correction':job['search']['breadth']['mechanisms']=[]
    elif restriction=='no_launcher':managed['managed_launcher']=None
    elif restriction=='reviewer':job['role']='A'
    prompt,_,_=native.render_scientific_request(job,{},intent,backend_name='codex',
        instruction_transport='developer',**managed,**kwargs)
    assert 'Batch known edits and exp submission' not in prompt
    assert PRIVATE_HOST not in prompt
    if restriction=='empty_correction':
        assert '--research work/research.json' not in prompt
    elif restriction=='no_launcher':
        assert 'scid_experiment.exp' in prompt
        binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
        assert 'launcher' not in binding
    elif restriction in {'output_repair','author'}:
        assert '\nExecution: ' not in prompt


@pytest.mark.parametrize('has_mechanism',[False,True])
def test_first_correction_uses_only_its_frozen_mechanisms(has_mechanism):
    from scidiscovery.research_loop import native
    job=_worker(6,correction=True)
    if not has_mechanism:job['search']['breadth']['mechanisms']=[]
    managed=_managed(6)
    managed['execution_interface']['worker_run_max_seconds']=3600
    prompt,_,_=native.render_scientific_request(job,{}, {},backend_name='codex',
        instruction_transport='developer',**managed)
    binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    assert ('run_timeout' in binding) is has_mechanism
    assert 'Example JSON' not in prompt and '--research work/research.json' not in prompt
    assert ('Use only the frozen mechanism numbers (see exp help run).' in prompt) is has_mechanism
    assert binding['frozen_mechanisms']==([dict(number=1,mechanism_ref='w001.m1')] if has_mechanism else [])
    if not has_mechanism:
        managed=_managed(6)
        managed.pop('managed_tool')
        handoff,_,_=native.render_scientific_request(job,{},dict(context_mode='new_context',
            continuation_kind='reentry',attempt=1,session=dict(thread_id='original')),
            backend_name='codex',instruction_transport='developer',resume_session_accepted=False,**managed)
        assert '\nExecution: ' in handoff
        exec_section=handoff.split('\nExecution: ',1)[1]
        assert 'exp run --script code/<entry> --mechanism N' not in handoff and '--mechanism N' not in exec_section
        for rendered in (prompt,handoff):
            assert 'Use retained evidence only; this correction has no frozen mechanism for new execution.' in rendered
            assert 'Use scid_experiment.exp for managed commands' not in rendered
            assert 'paths are relative to the task root' not in rendered
    assert 'using --mechanism N when one is frozen; otherwise retained evidence only' in prompt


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
    if accepted:
        # The same thread already holds the unchanged binding and procedure.
        assert '\nExecution: ' not in prompt and str(launcher) not in prompt
        assert 'Capture freezes code/' not in prompt and '--wait-seconds 0' not in prompt
    else:
        facts,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
        assert facts==dict(command=['exp'],lifecycle={},result_protocol='local-result-v1',
            launcher='work/.task-bin/exp',**({'blocking_tool':tool} if tool else {}))
    assert intent['work_repair']['diagnostic'] in prompt
    assert 'exp query --call-id' not in prompt and 'exp resume --submission-ref' not in prompt
    assert ('exp help <command>' in prompt) is (not accepted)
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
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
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
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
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
        from scidiscovery.research_loop import experiment_tool, shared_input_views
        client_timeout = experiment_tool.client_timeout_seconds(backend.settings)
        assert server['args']==[*shared_input_views.experiment_python_command(
            'scidiscovery.research_loop.experiment_tool')[1:],'--launcher',str(launcher),
            '--client-timeout-seconds', str(client_timeout)]
        assert server['env']==shared_input_views.experiment_python_environment()
        assert server['startup_timeout_sec']==10
        assert server['tool_timeout_sec']==client_timeout+experiment_tool.TOOL_TIMEOUT_MARGIN_SECONDS
    assert backend.experiment_tool()==dict(server='scid_experiment',tool='exp')
    assert backends.Protocol(dict(native_launcher_argv=['fixture'])).experiment_tool_path(argv,path)==argv


def test_declared_codex_launch_disables_ambient_apps_and_plugins_without_changing_native_grants(tmp_path):
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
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


def test_worker_delivery_owner_changes_only_worker_default_and_preserves_consultation():
    assert guidance.policy(guidance.WORKER_DELIVERY_OWNER)==guidance.WORKER_DELIVERY_OWNER
    assert sum(len(v.encode()) for v in guidance.DEFAULT.values())<=guidance.MAX_BYTES-200
    for role in ('H','A','E'):
        assert guidance.role_instruction(dict(role=role,worker_delivery_owner=True))==guidance.DEFAULT[role]
    assert guidance.role_instruction(dict(role='W',worker_delivery_owner=True))==guidance.WORKER_DELIVERY_OWNER['W']
    assert guidance.role_instruction(dict(role='W'))==guidance.DEFAULT['W']


@pytest.mark.parametrize('backend_name,transport',[('codex','developer'),('pi','prompt')])
@pytest.mark.parametrize('context',['fresh','new_context','same_session','work_repair','output_repair'])
def test_worker_delivery_owner_keeps_one_delivery_contract_on_reconnect(backend_name,transport,context):
    from scidiscovery.research_loop import native
    job=dict(role='W',step=3,research_strategy_version=3,advisory_scope_version=1,
        worker_continuity_version=2,worker_delivery_owner=True,
        native_role_instruction=guidance.WORKER_DELIVERY_OWNER['W'])
    task=c.response_instructions(job)
    intent={}
    if context=='new_context':intent['context_mode']='new_context'
    elif context!='fresh':
        intent.update(context_mode='same_session',session=dict(thread_id='retained'))
        if context in {'work_repair','output_repair'}:
            intent[context]=dict(code='retained_gap',diagnostic='Preserve exact original evidence.')
    prompt,instruction,schema=native.render_scientific_request(job,task,intent,
        backend_name=backend_name,instruction_transport=transport,
        requester_job=job if context not in {'fresh','new_context'} else None,
        resume_session_accepted=context not in {'fresh','new_context'},
        response_rules_delivered=True)
    # Prompt transports already compose the instruction into the outgoing text.
    wire=prompt if transport=='prompt' else prompt+'\n'+(instruction or '')
    assert 'final A' not in wire
    control=c.response_instructions(dict(job,worker_delivery_owner=False))['stage_response']
    assert task['stage_response']!=control
    assert 'worker_delivery_owner' not in schema['properties']
    assert len(wire.encode())<=c.MAX_FIXED_RESPONSE_BYTES


@pytest.mark.parametrize('custom',[False,True])
def test_worker_delivery_owner_freezes_job_and_custom_guidance(tmp_path,monkeypatch,custom):
    from scidiscovery.research_loop import accepted_budget,controller
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective';objective.write_text('Produce a supported reusable scientific result.')
    root=tmp_path/'instance'
    advice=dict(guidance.DEFAULT,W='Custom scientific worker guidance.') if custom else None
    controller.prepare(root,objective,public,['fake'],max_tokens=100000,max_seconds=3600,max_steps=8,
        model='fake',reasoning_effort='high',search_policy=None,role_guidance=advice,
        delivery_review_policy=dict(worker_delivery_owner=True))
    job=c.build_job(root,1,'W',[])
    assert job['worker_delivery_owner'] is True
    assert job['native_role_instruction']==(advice['W'] if custom else guidance.WORKER_DELIVERY_OWNER['W'])
    settings=c.settings(root);head=accepted_budget.read(root);work=c.workspace(root,1)
    c.load_validated_input_facts(root,work,job,base=settings,policy=settings,head=head)
    for value in ('missing',False,None,1):
        changed=dict(job)
        if value=='missing':changed.pop('worker_delivery_owner')
        else:changed['worker_delivery_owner']=value
        with pytest.raises(ValueError,match='delivery owner differs from its frozen configuration'):
            c.load_validated_input_facts(root,work,changed,base=settings,policy=settings,head=head)
    paths=(root/'jobs/001.json',c.workspace(root,1)/'science-task.json')
    frozen={path:path.read_bytes() for path in paths}
    monkeypatch.setitem(guidance.WORKER_DELIVERY_OWNER,'W','Changed future instructions.')
    assert c.build_job(root,1,'W',[])==job
    assert all(path.read_bytes()==value for path,value in frozen.items())


def test_worker_delivery_owner_keeps_background_review_and_exact_repair_criteria():
    from scidiscovery.research_loop import delivery_review
    review=dict(role='A',step=2,research_strategy_version=3,advisory_scope_version=1,
        evidence_return=delivery_review.make('delivery_review',1,0))
    owner=dict(review,worker_delivery_owner=True)
    assert guidance.role_contract(owner)==guidance.role_contract(review)
    assert c.response_options(owner)==c.response_options(review)
    request=dict(decision='candidate',question='Check the retained counterexample.',
        change_criterion='Pass the exact original acceptance condition.')
    original=dict(request)
    for render in (guidance.resume_research,guidance.delivery_correction):
        for delivery_owner in (False,True):
            text=render(2,request,'Preserve retained evidence.',worker_delivery_owner=delivery_owner)
            assert request['question'] in text and request['change_criterion'] in text
            source='A step 002' if render is guidance.delivery_correction else 'inputs/parents/002/conclusion.json'
            assert source in text
            assert 'Preserve retained evidence.' in text
            if delivery_owner:
                assert 'final A' not in text and 'final assessment' not in text
            else:
                assert 'final A' in text
    fallback=guidance.resume_research(2,request,'Preserve retained evidence.',
        include_request=False,worker_delivery_owner=True)
    assert request['question'] not in fallback and request['change_criterion'] not in fallback
    assert 'inputs/parents/002/conclusion.json' in fallback
    assert 'Preserve retained evidence.' in fallback
    assert 'final A' not in fallback and "that A's" not in fallback
    assert request==original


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
    for same_session,reply_target in ((True,
                'Your reply normally returns to the same W session, though it may fall back to a new W context; '
                'keep your conclusion, evidence links and limits self-contained.'),
            (False,'Your reply goes to a new W that has not seen this exchange.')):
        h_consult=guidance.worker_consultation(1,'Need rival hypotheses.',question=question,
            intent='revise_h',same_session=same_session)
        assert 'inputs/parents/001/conclusion.json' in h_consult
        assert question in h_consult
        assert reply_target in h_consult


@pytest.mark.parametrize('backend_name,transport',[('codex','developer'),('protocol','prompt'),('pi','prompt')])
def test_h_consultation_request_renders_updated_guidance_within_bound(tmp_path,backend_name,transport):
    from scidiscovery.research_loop import controller,handoff_state,native
    from test_history_handoff import finish
    question='What unobserved mechanism accounts for the residual failure pattern?'
    root=prepare(tmp_path,None,research_strategy_version=3)
    w1,_,_=finish(root,1,'W',[],stage_intent='revise_h',consultation_question=question)
    route=controller._route(root,1,'W',handoff_state.read_sealed(root,1),w1,None,1)
    assert route.role=='H'
    job=c.build_job(root,2,route.role,list(route.parents),
        instruction=route.instruction,evidence_return=route.evidence_return)
    task=c.read(c.workspace(root,2)/'science-task.json')
    assert task['consultation']['question']==question
    prompt,instruction,schema=native.render_scientific_request(job,task,{},
        backend_name=backend_name,instruction_transport=transport)
    assert schema['properties']['next_action']['enum']==['wait']
    if transport=='developer':
        assert guidance.ADVISORY_WORKER_FIRST['H'] in (instruction or '')
        assert 'inputs/parents/001/conclusion.json' in prompt
    else:
        assert guidance.ADVISORY_WORKER_FIRST['H'] in prompt
        assert 'inputs/parents/001/conclusion.json' in prompt
    assert prompt.count(question)==1
    wire=prompt if transport=='prompt' else prompt+'\n'+(instruction or '')
    assert len(wire.encode())<=c.MAX_FIXED_RESPONSE_BYTES


def test_worker_consultation_division_and_builtin_worker_guidance():
    assert not hasattr(guidance,'_PREVIOUS_WORKER_GUIDANCE')
    for policy in (guidance.ADVISORY_WORKER_FIRST,guidance.WORKER_DELIVERY_OWNER):
        assert sum(len(value.encode()) for value in policy.values())<=guidance.MAX_BYTES
    for text in (guidance.ADVISORY_WORKER_FIRST['W'],guidance.WORKER_DELIVERY_OWNER['W']):
        assert guidance.is_builtin_worker_instruction(text) is True
    assert guidance.is_builtin_worker_instruction('Custom worker guidance.') is False
    assert guidance.is_builtin_worker_instruction(None) is False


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
    assert job['native_role_instruction']==guidance.WORKER_DELIVERY_OWNER['W']
    purpose_instruction=job['role_purpose_instruction']
    monkeypatch.setitem(guidance.WORKER_DELIVERY_OWNER,'W','Changed future guidance; preserve the original task.')
    monkeypatch.setattr(guidance,'role_contract',lambda job:'Changed future purpose; preserve the original task.')
    assert c.build_job(root,1,'W',[])==job
    assert c.read(c.workspace(root,1)/'science-task.json')['role_contract']==purpose_instruction
    with pytest.raises(protocol.UnsupportedProtocol):
        protocol.require_settings_format(dict(c.settings(root),research_strategy_version=version))
    assert all(path.read_bytes()==data for path,data in frozen.items())


@pytest.mark.parametrize('backend_name',['codex','protocol'])
@pytest.mark.parametrize('role,scope,branch,delivery_owner',[
    ('H','ordinary','ordinary',False),('H','consultation','ordinary',False),
    ('W','ordinary','ordinary',False),('W','ordinary','fragment',False),('W','ordinary','repair',False),
    ('A','ordinary','ordinary',False),('A','ordinary','repair',False),('A','consultation','ordinary',False),
    ('A','supervision','ordinary',False),('A','reflection','ordinary',False),('A','reflection','repair',False),
    ('A','final','ordinary',False),('E','ordinary','ordinary',False),
    ('W','correction','ordinary',False),('W','correction','repair',False),
    ('W','ordinary','ordinary',True),('W','ordinary','fragment',True),('W','ordinary','repair',True),
    ('W','correction','ordinary',True),('W','correction','repair',True),
])
def test_worker_first_actual_fixed_wire_contract_fits(tmp_path,backend_name,role,scope,branch,delivery_owner):
    job=dict(role=role,step=3,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,worker_view_version=1,native_subagents=backend_name=='codex',
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST[role],formal_review_version=1)
    if delivery_owner:
        job.update(worker_delivery_owner=True,native_role_instruction=guidance.WORKER_DELIVERY_OWNER[role])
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


PRIVATE_HOST='/private-host-marker-91c2/instance/project/nodes'


def _managed(step):
    from pathlib import Path
    from scidiscovery.research_loop import experiment_client
    item=experiment_client.same_turn_wait_capability()
    interface=dict(capabilities={'query':True},result_protocol='local-result-v1',public_capabilities=[dict(
        key=item.key,kind=item.kind,schema_id=item.schema_id,payload_schema_version=item.payload_schema_version,
        media_type=item.media_type,public_summary=dict(item.public_summary),size_bytes=len(item.content))])
    return dict(execution_interface=interface,managed_command=['exp'],
        managed_launcher=Path(f'{PRIVATE_HOST}/{step:03d}/work/.task-bin/exp'),
        managed_tool=dict(server='scid_experiment',tool='exp'))


def _worker(step,**extra):
    from scidiscovery.research_loop import delivery_review
    job=dict(role='W',step=step,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,worker_view_version=1,worker_continuity_version=2,
        native_role_instruction=guidance.ADVISORY_WORKER_FIRST['W'])
    job.update(extra)
    if extra.get('correction'):
        job.pop('correction')
        job.update(evidence_return=delivery_review.make('delivery_correction',step-1,1),
            search=dict(breadth=dict(mechanisms=[dict(ordinal=1,mechanism_ref='w001.m1')])))
    return job


def test_execution_binding_exposes_supported_run_timeout_only_to_worker():
    from scidiscovery.research_loop import native
    job=_worker(3)
    interface=_managed(3)['execution_interface']
    def binding(role,options):
        return native._execution_request_binding(dict(job,role=role),{},options,['exp'],None,None)
    assert 'run_timeout' not in binding('W',interface)
    supported=dict(interface,worker_run_max_seconds=6300)
    assert 'run_timeout' not in binding('A',supported)
    assert binding('W',supported)['run_timeout']==dict(max_seconds=6300)
    current=dict(supported,worker_run_default_timeout_seconds=225)
    assert 'run_timeout' not in binding('A',current)
    assert binding('W',current)['run_timeout']==dict(max_seconds=6300,default_timeout_seconds=225)


def _task_container_managed(step):
    from scidiscovery.operations.execution import LOCAL_RESULT_PROTOCOL
    from scidiscovery.research_loop import experiment_client
    from scidiscovery.research_loop.local_experiments import RESULT_SCHEMA
    managed=_managed(step)
    managed['execution_interface']['executor']='harbor_execution:experiment'
    managed['execution_interface']['result_protocol']=LOCAL_RESULT_PROTOCOL
    item=experiment_client.frozen_code_directory_capability()
    managed['execution_interface']['public_capabilities'].append(dict(key=item.key,kind=item.kind,schema_id=item.schema_id,
        payload_schema_version=item.payload_schema_version,media_type=item.media_type,
        public_summary=dict(item.public_summary),size_bytes=len(item.content)))
    managed['execution_interface']['public_capabilities'].append(dict(key='task_container',kind='execution',
        schema_id='scidiscovery.task-container.v1',payload_schema_version=1,media_type='application/json',
        public_summary=dict(cwd='per_call_scratch_outside_app',code='complete_host_frozen_code_directory',
            optional_result=dict(protocol=LOCAL_RESULT_PROTOCOL,path='artifacts/result.json',schema=RESULT_SCHEMA),
            private_marker=PRIVATE_HOST)))
    return managed


@pytest.mark.parametrize('backend_name',['codex','pi'])
@pytest.mark.parametrize('context',['fresh','rebound','unchanged'])
def test_worker_task_container_facts_follow_delivered_execution_binding(backend_name,context,monkeypatch):
    from scidiscovery.research_loop import native
    job=_worker(5)
    same=context!='fresh'
    intent=dict(context_mode='same_session',session=dict(thread_id='original')) if same else {}
    managed=_task_container_managed(5)
    monkeypatch.setattr(native,'read',lambda *args,**kwargs:pytest.fail('Renderer must not acquire container facts'))
    prompt,_,_=native.render_scientific_request(job,{},intent,backend_name=backend_name,
        instruction_transport='prompt',resume_session_accepted=same,requester_job=job if same else None,
        execution_binding_unchanged=context=='unchanged',**managed)
    if context=='unchanged':
        assert '\nExecution: ' not in prompt
    else:
        binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
        assert 'task_container' in binding
        for token in ('scratch directory outside /app','complete frozen code/ directory',
                'explicitly registered','listing outputs alone does not register a candidate',
                'Write observed measurements to artifacts/result.json','Keep whole files out of stdout'):
            assert token in binding['task_container']
        assert binding==native._execution_request_binding(job,intent,managed['execution_interface'],
            managed['managed_command'],managed['managed_launcher'],managed['managed_tool'])
        assert '--' not in binding['task_container']
        assert 'result_declarations' not in binding
    assert PRIVATE_HOST not in prompt


@pytest.mark.parametrize('subagents,frozen_code,scope,expected',[
    (True,True,None,(True,True)),
    (False,True,None,(True,False)),
    (None,True,None,(True,False)),
    (True,False,None,(False,False)),
    (True,True,'project',(False,False)),
    (True,True,'correction',(True,False)),
    (True,True,'author_correction',(True,False)),
    (True,True,'correction_request',(True,False)),
    (True,True,'work_repair',(True,False)),
    (True,True,'no_launcher',(True,False)),
    (True,True,'no_container',(False,False)),
])
def test_container_code_and_subtree_submission_follow_exact_gates(subagents,frozen_code,scope,expected):
    from scidiscovery.research_loop import native
    job=_worker(5,**({'correction':True} if scope=='correction' else {}))
    intent={};managed=_task_container_managed(5);interface=managed['execution_interface']
    if subagents is not None:job['native_subagents']=subagents
    if not frozen_code:interface['public_capabilities'].pop(-2)
    if scope in {'project','author_correction','correction_request'}:job[scope]={'version':1}
    elif scope=='work_repair':intent[scope]=dict(code='retained_gap')
    elif scope=='no_launcher':managed['managed_launcher']=None
    elif scope=='no_container':interface['public_capabilities'].pop()
    binding=native._execution_request_binding(job,intent,interface,
        managed['managed_command'],managed['managed_launcher'],managed['managed_tool'])
    text=binding.get('task_container','')
    assert ('frozen code/' in text) is expected[0]
    assert ('Subagents may submit scoped subtree runs directly from the task root.' in text) is expected[1]
    assert '--' not in text
    assert PRIVATE_HOST not in text


def test_container_code_fact_validates_the_frozen_code_capability():
    from scidiscovery.research_loop import experiments,native
    managed=_task_container_managed(5)
    managed['execution_interface']['public_capabilities'][-2]['size_bytes']+=1
    with pytest.raises(experiments.IntegrityError,match='Frozen code directory capability'):
        native._execution_request_binding(_worker(5),{},managed['execution_interface'],
            managed['managed_command'],managed['managed_launcher'],managed['managed_tool'])


def test_supported_subtree_guidance_follows_execution_delivery():
    from scidiscovery.research_loop import native,turn_input
    job=_worker(5,native_subagents=True)
    managed=_task_container_managed(5)
    binding=native._execution_request_binding(job,{},managed['execution_interface'],
        managed['managed_command'],managed['managed_launcher'],managed['managed_tool'])
    prompt,_,_=native.render_scientific_request(job,{}, {},backend_name='codex',instruction_transport='prompt',**managed)
    delivered,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    subtree_fact='Subagents may submit scoped subtree runs directly from the task root.'
    assert delivered==binding and subtree_fact in prompt
    retained,_,_=native.render_scientific_request(job,{},dict(context_mode='same_session',session=dict(thread_id='original')),
        backend_name='codex',instruction_transport='prompt',resume_session_accepted=True,requester_job=job,
        execution_binding_unchanged=True,**managed)
    assert subtree_fact not in retained
    previous=native._execution_request_binding(dict(job,native_subagents=False),{},managed['execution_interface'],
        managed['managed_command'],managed['managed_launcher'],managed['managed_tool'])
    assert turn_input.digest(binding)!=turn_input.digest(previous)
    assert PRIVATE_HOST not in prompt and PRIVATE_HOST not in retained


@pytest.mark.parametrize('case',['absent','other_capability','future_version','malformed_summary',
    'H','A','E','output_repair','author'])
def test_task_container_facts_require_selected_worker_execution_contract(case):
    from scidiscovery.research_loop import native
    managed=_task_container_managed(5)
    interface=managed['execution_interface']
    if case=='absent':interface['public_capabilities'].pop()
    if case=='other_capability':interface['public_capabilities'][-1]['key']='other_container'
    if case=='future_version':interface['public_capabilities'][-1]['payload_schema_version']=2
    if case=='malformed_summary':interface['public_capabilities'][-1]['public_summary']='unknown'
    job=_worker(5) if case not in {'H','A','E'} else dict(role=case,step=5)
    intent=dict(output_repair=dict(code='invalid_json')) if case=='output_repair' else {}
    binding=native._execution_request_binding(job,intent,interface,managed['managed_command'],
        managed['managed_launcher'],managed['managed_tool'],author=case=='author')
    assert binding is None or 'task_container' not in binding


def test_standalone_docker_worker_receives_frozen_code_and_result_contract():
    from scidiscovery.research_loop import native
    managed=_task_container_managed(5)
    interface=managed['execution_interface']
    interface['executor']='docker_execution:experiment'
    capability=interface['public_capabilities'][-1]
    capability.update(key='docker_container',schema_id='scidiscovery.docker-container.v1')
    capability['public_summary']['cwd']='per_call_scratch'
    binding=native._execution_request_binding(_worker(5),{},interface,managed['managed_command'],
        managed['managed_launcher'],managed['managed_tool'])
    assert 'own container scratch directory' in binding['task_container']
    assert 'artifacts/result.json' in binding['task_container']
    assert '/app' not in binding['task_container']
    assert 'result_declarations' not in binding


@pytest.mark.parametrize('container_capability',[False,True])
def test_local_worker_prompt_keeps_only_local_execution_invariants(container_capability):
    from scidiscovery.research_loop import native
    managed=_task_container_managed(5)
    interface=managed['execution_interface']
    interface['executor']='local_execution:command'
    if not container_capability:
        interface['public_capabilities'].pop()
    prompt,instruction,_=native.render_scientific_request(_worker(5,native_subagents=True),{}, {},
        backend_name='codex',instruction_transport='prompt',**managed)
    binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    declarations=binding['result_declarations']
    assert 'independent experiments/<name> directory separate from code/' in declarations
    assert 'Delivery candidates must be explicitly registered.' in declarations
    assert 'Write observed measurements to artifacts/result.json.' in declarations
    assert 'See exp help run and exp help register.' in declarations
    for text in (prompt,instruction):
        assert 'container' not in text.lower()
        assert '/app' not in text and '../candidate' not in text


@pytest.mark.parametrize('optional',[None,'future result shape',['artifacts/result.json']])
def test_worker_container_optional_result_hint_ignores_unknown_shapes(optional):
    from scidiscovery.research_loop import native
    managed=_task_container_managed(5)
    interface=managed['execution_interface']
    interface['public_capabilities'][-1]['public_summary']['optional_result']=optional
    binding=native._execution_request_binding(_worker(5),{},interface,managed['managed_command'],
        managed['managed_launcher'],managed['managed_tool'])
    assert 'scratch directory outside /app' in binding['task_container']
    assert 'artifacts/result.json' not in binding['task_container']


@pytest.mark.parametrize('mismatch',['optional_protocol','interface_protocol'])
def test_worker_container_result_invariants_require_matching_local_result_protocol(mismatch):
    from scidiscovery.research_loop import native
    managed=_task_container_managed(5)
    interface=managed['execution_interface']
    if mismatch=='optional_protocol':
        interface['public_capabilities'][-1]['public_summary']['optional_result']['protocol']='future-result-v2'
    else:
        interface['result_protocol']='future-result-v2'
    binding=native._execution_request_binding(_worker(5),{},interface,managed['managed_command'],
        managed['managed_launcher'],managed['managed_tool'])
    assert binding.get('task_container')
    for token in ('--register','artifacts/result.json','exp fetch'):
        assert token not in binding['task_container']
    assert '--code-dir' not in binding['task_container'] and '--probe' not in binding['task_container']


def _unresolved_facts(step):
    return dict(scope=dict(kind='accepted_sources',node=f'A{step-1:03d}'),unresolved_calls=3,
        unresolved_omitted=1,unresolved_id_access='limited',calls=[
            dict(call_id='0007-own',node=f'W{step:03d}',status='unknown',
                navigation=dict(reconcile='inputs/history/own/0007/index.json')),
            dict(call_id='0003-other',node='W001',status='running',
                navigation=dict(reconcile='inputs/history/nodes/001/index.json')),
            dict(call_id='0001-done',node='W001',status='known_success')])


def test_codex_developer_prefix_is_identical_across_w_nodes_scopes_and_author_turns():
    """A same-thread W resume never sees a different developer instruction."""
    from scidiscovery.research_loop import native
    thread=dict(context_mode='same_session',session=dict(thread_id='original'))
    cases=[(_worker(3),{},False,None),
        (_worker(5),dict(thread,worker_continuation=dict(mode='resume_requested',advice_step=4)),True,None),
        (_worker(6,correction=True),dict(thread,worker_continuation=dict(mode='resume_requested',advice_step=5)),True,None),
        (_worker(6),dict(thread,continuation_kind='reentry',attempt=1),True,None),
        (_worker(6),dict(thread,continuation_kind='author_closeout'),True,dict(facts='work/author.json',limits={}))]
    instructions=set();prompts=[]
    for job,intent,accepted,author in cases:
        task=c.response_instructions(job)
        prompt,instruction,_=native.render_scientific_request(job,task,intent,backend_name='codex',
            instruction_transport='developer',resume_session_accepted=accepted,author=author,
            **({} if author else _managed(job['step'])))
        instructions.add(instruction);prompts.append(prompt)
    assert len(instructions)==1
    instruction,=instructions
    # Static rules and conventions are stated once, in the developer channel.
    assert instruction.count(guidance.REQUEST_CONVENTIONS)==1
    assert instruction.count(c.RESEARCH_MEMORY_RULE)==1 and instruction.count(c.MECHANISM_NAMING_RULE)==1
    assert 'exp run --declare' not in c.MECHANISM_NAMING_RULE
    for prompt in prompts:
        assert guidance.REQUEST_CONVENTIONS not in prompt and c.RESEARCH_MEMORY_RULE not in prompt
        assert PRIVATE_HOST not in prompt
    assert PRIVATE_HOST not in instruction
    # The per-task mechanism prefix and frozen correction menu stay in the turn.
    assert 'w005.' in prompts[1]
    assert '--mechanism N' in prompts[2] and '"frozen_mechanisms":[{"number":1' in prompts[2]
    assert native.AUTHOR_THREAD_INSTRUCTION!=instruction


@pytest.mark.parametrize('role',['A','H'])
def test_codex_non_worker_task_rules_live_in_developer_text_once(role):
    from scidiscovery.research_loop import native
    job=dict(role=role,step=4,handoff_protocol=c.HANDOFF_PROTOCOL,research_strategy_version=3,
        advisory_scope_version=1,native_role_instruction=guidance.ADVISORY_WORKER_FIRST[role])
    rules=c.response_instructions(job)
    for intent,accepted in (({},False),(dict(context_mode='same_session',session=dict(thread_id='t'),
            output_repair=dict(code='invalid_json',diagnostic='Close the object.')),True)):
        prompt,instruction,_=native.render_scientific_request(job,dict(rules),intent,backend_name='codex',
            instruction_transport='developer',resume_session_accepted=accepted)
        assert instruction.count(json.dumps(rules,ensure_ascii=False,separators=(',',':')))==1
        assert '"role_contract"' not in prompt and 'Required: ' not in prompt
        assert guidance.REQUEST_CONVENTIONS not in prompt
    # Other backends still deliver the same rules through their own transport.
    prompt,instruction,_=native.render_scientific_request(job,dict(rules),{},backend_name='pi',
        instruction_transport='prompt')
    assert instruction.count(guidance.REQUEST_CONVENTIONS)==1 and 'role_contract' in instruction


def test_same_context_increments_carry_changes_and_reconcilable_unknown_calls():
    import json
    from scidiscovery.research_loop import native
    thread=dict(context_mode='same_session',session=dict(thread_id='original'))
    job=_worker(5)
    task=dict(c.response_instructions(job),execution_facts=_unresolved_facts(5),parents=[dict(
        conclusion='inputs/parents/004/conclusion.json',relation='consultation_advice',role='A',
        scientific_result='Check the dense allocation.',decision_request=dict(decision='mechanism',
            question='Does it fit?',change_criterion='It completes under the limit.'))])
    # First effective delivery after a proven-undelivered reentry: full increment.
    intent=dict(thread,continuation_kind='reentry',attempt=1,
        worker_continuation=dict(mode='resume_requested',advice_step=4))
    prompt,_,_=native.render_scientific_request(job,task,intent,backend_name='codex',
        instruction_transport='developer',resume_session_accepted=True,
        remaining=dict(previous_consumed_observed_tokens=10),**_managed(5))
    assert 'Check the dense allocation.' in prompt and '"decision_request"' in prompt
    binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    assert binding['blocking_tool']==dict(server='scid_experiment',tool='exp')
    assert binding['launcher']=='work/.task-bin/exp' and PRIVATE_HOST not in prompt
    assert 'w005.' in prompt
    calls,_=json.JSONDecoder().raw_decode(prompt.split('\nUnresolved calls: ',1)[1])
    assert [row['call_id'] for row in calls['calls']]==['0007-own','0003-other']
    assert calls['calls'][0]==dict(call_id='0007-own',node='W005',status='unknown',
        reconcile='inputs/history/own/0007/index.json',query='exp')
    assert calls['calls'][1]['query']=='original_entry' and calls['calls'][1]['status']=='running'
    assert (calls['unresolved_calls'],calls['unresolved_omitted'],calls['unresolved_id_access'])==(3,1,'limited')
    assert binding['lifecycle']['query'] is True
    assert 'Never resubmit an unresolved call.' in prompt
    assert 'Reconcile historical calls at their assigned original entries.' in prompt
    # Unchanged static procedure is not repeated on the resumed thread.
    for static in ('Capture freezes code/','--wait-seconds 0','Example JSON','Use capabilities or describe'):
        assert static not in prompt
    # An ordinary same-node recovery retains the exact unresolved snapshot.
    plain,_,_=native.render_scientific_request(job,task,dict(thread,continuation_kind='reentry',attempt=1),
        backend_name='codex',instruction_transport='developer',resume_session_accepted=True,
        remaining=dict(previous_consumed_observed_tokens=10),requester_job=job,
        requester_facts_delivered=True,response_rules_delivered=True,execution_binding_unchanged=True,**_managed(5))
    assert '\nExecution: ' not in plain and '\nUnresolved calls: ' in plain and 'Required: ' not in plain
    retained,_=json.JSONDecoder().raw_decode(plain.split('\nUnresolved calls: ',1)[1])
    assert retained==calls
    assert 'Never resubmit an unresolved call.' in plain
    # A wake refreshes results and reuses the proven binding and handoff meaning.
    wake,_,_=native.render_scientific_request(job,task,dict(thread,execution_wake=dict(observations=[])),
        backend_name='codex',instruction_transport='developer',resume_session_accepted=True,
        wake_results=dict(executions=[dict(call_id='0007-own',status='known_success')]),
        requester_job=job,requester_facts_delivered=True,response_rules_delivered=True,execution_binding_unchanged=True,**_managed(5))
    assert '\nExecution: ' not in wake and '"0007-own"' in wake and 'return_control' not in wake
    # A sparse frozen task still supplies exact unresolved navigation inline.
    fresh,_,_=native.render_scientific_request(job,task,{},backend_name='codex',
        instruction_transport='developer',**_managed(5))
    assert '\nUnresolved calls: ' in fresh


def test_manual_execution_without_reconciling_tool_offers_no_exp_query():
    from scidiscovery.research_loop import native
    job=_worker(5,worker_view_version=None)
    task=dict(c.response_instructions(job),execution_facts=_unresolved_facts(5))
    prompt,_,_=native.render_scientific_request(job,task,{},backend_name='codex',
        instruction_transport='developer',execution_interface=dict(capabilities={'query':True},result_protocol='local-result-v1'),
        managed_command=['experiment'])
    assert 'exp query' not in prompt and 'exp resume' not in prompt
    assert '"query":"exp"' not in prompt and 'assigned original entries' in prompt


@pytest.mark.parametrize('query',[False,True])
def test_fresh_managed_worker_sees_query_capability_and_help_before_any_call(query,monkeypatch):
    from scidiscovery.research_loop import native
    managed=_managed(5)
    managed['execution_interface']=dict(managed['execution_interface'],capabilities=dict(query=query))
    monkeypatch.setattr(native,'read',lambda *args,**kwargs:pytest.fail('Rendering must not acquire recovery records'))
    prompt,_,_=native.render_scientific_request(_worker(5),{}, {},backend_name='codex',
        instruction_transport='developer',**managed)
    binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    assert binding['lifecycle']['query'] is query
    assert 'exp help <command>' in prompt
    assert 'exp query --call-id' not in prompt and 'exp resume --submission-ref' not in prompt
    assert PRIVATE_HOST not in prompt
    assert '\nUnresolved calls: ' not in prompt


@pytest.mark.parametrize('kind',['repair','operator_resume','reentry'])
def test_same_node_recovery_retains_scoped_ids_receipts_and_omissions(kind):
    from scidiscovery.research_loop import native
    job=_worker(5)
    facts=_unresolved_facts(5)
    facts['calls'][0].update(submission_ref='S017',blocking_submission_ref='S019')
    facts['navigation']='inputs/history/index.json'
    intent=dict(context_mode='same_session',session=dict(thread_id='original'),continuation_kind=kind)
    if kind=='repair':intent['work_repair']=dict(code='gap',diagnostic='Retain the original.')
    if kind=='reentry':intent['explicit_recovery']=True
    prompt,_,_=native.render_scientific_request(job,dict(execution_facts=facts),intent,
        backend_name='codex',instruction_transport='developer',resume_session_accepted=True,
        requester_job=job,requester_facts_delivered=True,execution_binding_unchanged=True,**_managed(5))
    view,_=json.JSONDecoder().raw_decode(prompt.split('\nUnresolved calls: ',1)[1])
    assert view['scope']==facts['scope'] and view['navigation']==facts['navigation']
    assert (view['unresolved_calls'],view['unresolved_omitted'],view['unresolved_id_access'])==(3,1,'limited')
    assert view['calls'][0]['submission_ref']=='S017' and view['calls'][0]['blocking_submission_ref']=='S019'
    assert view['calls'][1]['query']=='original_entry'
    assert view['calls'][0]['query']=='exp'
    assert 'Never resubmit an unresolved call.' in prompt
    assert '\nExecution: ' not in prompt and PRIVATE_HOST not in prompt


@pytest.mark.parametrize('facts',[None,dict(unresolved_calls=0,calls=[]),dict(unresolved_calls=1,
    calls=[dict(call_id='0003-other',node='W001',status='unknown')])])
def test_same_node_prompt_does_not_invent_unresolved_calls(facts):
    from scidiscovery.research_loop import native
    job=_worker(5)
    for kind in ('reentry','fragment',None):
        intent=dict(context_mode='same_session',session=dict(thread_id='original'),continuation_kind=kind)
        task={} if facts is None else dict(execution_facts=facts)
        prompt,_,_=native.render_scientific_request(job,task,intent,backend_name='codex',
            instruction_transport='developer',resume_session_accepted=True,requester_job=job,
            requester_facts_delivered=True,execution_binding_unchanged=True,**_managed(5))
        assert 'exp query --call-id' not in prompt and 'exp resume --submission-ref' not in prompt
        if facts and facts['calls']:
            view,_=json.JSONDecoder().raw_decode(prompt.split('\nUnresolved calls: ',1)[1])
            assert view['calls']==[dict(facts['calls'][0],query='original_entry')]
            assert 'Never resubmit an unresolved call.' in prompt
        else:
            assert '\nUnresolved calls: ' not in prompt


def test_missing_id_and_unsupported_custom_client_use_original_entries():
    from scidiscovery.research_loop import native
    facts=dict(unresolved_calls=1,calls=[dict(node='W005',status='unknown')])
    prompt,_,_=native.render_scientific_request(_worker(5),dict(execution_facts=facts),{},
        backend_name='codex',instruction_transport='developer',execution_interface=dict(
            capabilities=dict(query=False),result_protocol='local-result-v1'),managed_command=['custom'])
    view,_=json.JSONDecoder().raw_decode(prompt.split('\nUnresolved calls: ',1)[1])
    assert view['calls']==[dict(node='W005',status='unknown',query='original_entry')]
    assert 'historical' not in prompt and 'exp query' not in prompt and 'exp resume' not in prompt


def test_terminal_wake_suppresses_only_current_original_recovery():
    from scidiscovery.research_loop import native
    job=_worker(5)
    thread=dict(context_mode='same_session',session=dict(thread_id='original'),execution_wake=dict(observations=[]))
    facts=dict(scope=dict(kind='accepted_sources'),unresolved_calls=1,unresolved_omitted=0,
        calls=[dict(call_id='0007-own',node='W005',status='running')])
    terminal=dict(executions=[dict(call_id='0007-own',status='known_success',
        result_path='work/execution-results/0007-own/result.json')])
    def render(facts,results=terminal):
        return native.render_scientific_request(job,dict(execution_facts=facts),thread,
            backend_name='codex',instruction_transport='developer',resume_session_accepted=True,
            wake_results=results,requester_job=job,requester_facts_delivered=True,
            execution_binding_unchanged=True,**_managed(5))[0]
    prompt=render(facts)
    assert '\nUnresolved calls: ' not in prompt
    assert 'exp query --call-id' not in prompt and 'exp resume --submission-ref' not in prompt
    assert 'Reconcile historical calls' not in prompt
    assert 'work/execution-results/0007-own/result.json' in prompt
    mixed=render(dict(facts,calls=[*facts['calls'],dict(call_id='0007-own',node='W001',status='unknown')]))
    foreign,_=json.JSONDecoder().raw_decode(mixed.split('\nUnresolved calls: ',1)[1])
    assert foreign['calls']==[dict(call_id='0007-own',node='W001',status='unknown',query='original_entry')]

    omitted=render(dict(facts,unresolved_calls=2,unresolved_omitted=1))
    omitted_view,_=json.JSONDecoder().raw_decode(omitted.split('\nUnresolved calls: ',1)[1])
    assert omitted_view['calls']==[] and omitted_view['unresolved_omitted']==1
    unknown=render(facts,{'executions':[{'call_id':'0007-own','status':'unknown'}]})
    unknown_view,_=json.JSONDecoder().raw_decode(unknown.split('\nUnresolved calls: ',1)[1])
    assert unknown_view['calls']==[dict(facts['calls'][0],query='exp')]
    for unresolved in (mixed,omitted,unknown):
        assert 'Never resubmit an unresolved call.' in unresolved


@pytest.mark.parametrize('context,omitted_count,route,query',[
    ('fresh',None,'managed',True),
    ('rebound',0,'managed',True),
    ('same_context',1,'managed',True),
    ('fresh',1,'query_only',True),
    ('fresh',1,'receipt_only',False),
    ('fresh',1,'unavailable',False),
    ('same_context',1,'no_interface',False),
])
def test_terminal_wake_keeps_binding_and_navigation_to_omitted_results(context,omitted_count,route,query):
    from scidiscovery.research_loop import native
    job=_worker(5)
    facts=dict(unresolved_calls=1,unresolved_omitted=0,
        calls=[dict(call_id='0007-own',node='W005',status='running')])
    task=dict(execution_facts=facts)
    result=dict(call_id='0007-own',status='known_success',
        result_path='work/execution-results/0007-own/result.json')
    results=dict(executions=[result])
    if omitted_count is not None:results['omitted_count']=omitted_count
    intent=dict(context_mode='new_context' if context=='fresh' else 'same_session',
        continuation_kind='execution_wake',execution_wake=dict(observations=[]))
    if context!='fresh':intent['session']=dict(thread_id='original')
    managed=_managed(5)
    if route in {'query_only','unavailable'}:
        managed.pop('managed_tool');managed.pop('managed_launcher')
    if route in {'receipt_only','unavailable'}:
        managed['execution_interface']=dict(managed['execution_interface'],capabilities=dict(query=False))
    if route=='unavailable':managed['managed_command']=['custom']
    if route=='no_interface':managed={}
    prompt,_,_=native.render_scientific_request(job,task,intent,
        backend_name='codex',instruction_transport='developer',resume_session_accepted=context!='fresh',
        wake_results=results,requester_job=job if context!='fresh' else None,
        requester_facts_delivered=context=='same_context',execution_binding_unchanged=context=='same_context',
        **managed)
    if context!='same_context':
        binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
        assert binding['lifecycle']['query'] is query
        assert ('launcher' in binding) is (route in {'managed','receipt_only'})
    else:
        assert '\nExecution: ' not in prompt
    assert 'Use work/execution-results.json' in prompt
    assert 'Never rerun an accepted call.' in prompt
    assert '\nUnresolved calls: ' not in prompt and '"status":"unknown"' not in prompt
    assert json.dumps(results,separators=(',',':')) in prompt


def test_fresh_prepare_implicitly_freezes_worker_delivery_owner_true(tmp_path):
    from scidiscovery.research_loop import accepted_budget
    root=prepare(tmp_path,None,research_strategy_version=3)
    settings=c.settings(root)
    assert settings['delivery_review_policy']['worker_delivery_owner'] is True
    job=c.build_job(root,1,'W',[])
    assert job['worker_delivery_owner'] is True
    assert job['native_role_instruction']==guidance.WORKER_DELIVERY_OWNER['W']
    c.load_validated_input_facts(root,c.workspace(root,1),job,base=settings,policy=settings,
        head=accepted_budget.read(root))


def test_explicit_worker_delivery_owner_false_is_consistent_end_to_end(tmp_path):
    from scidiscovery.research_loop import accepted_budget, controller, delivery_review, handoff_state
    from test_history_handoff import finish
    public = tmp_path / 'public'; public.mkdir()
    objective = public / 'objective'; objective.write_text('Produce a supported reusable scientific result.')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['fake'], max_tokens=100000, max_seconds=3600, max_steps=8,
        model='fake', reasoning_effort='high', search_policy=None,
        delivery_review_policy=dict(rework_enabled=True, worker_delivery_owner=False))
    w1 = c.build_job(root, 1, 'W', [])
    assert 'worker_delivery_owner' not in w1
    assert w1['native_role_instruction']==guidance.ADVISORY_WORKER_FIRST['W']
    settings = c.settings(root); head = accepted_budget.read(root); work1 = c.workspace(root, 1)
    c.load_validated_input_facts(root, work1, w1, base=settings, policy=settings, head=head)
    for value in (False, None, 0, 1, True):
        with pytest.raises(ValueError, match='delivery owner differs from its frozen configuration'):
            c.load_validated_input_facts(root, work1, dict(w1, worker_delivery_owner=value),
                base=settings, policy=settings, head=head)
    finish(root, 1, 'W', [], stage_intent='decision')
    a2 = c.build_job(root, 2, 'A', [1], evidence_return=delivery_review.make('delivery_review', 1, 0))
    assert 'worker_delivery_owner' not in a2
    finish(root, 2, 'A', [1], action='resume_research')
    route = controller._route(root, 2, 'A', handoff_state.read_sealed(root, 2), a2, None, 1)
    w3 = c.build_job(root, 3, route.role, list(route.parents), instruction=route.instruction)
    assert 'worker_delivery_owner' not in w3
    task3 = c.read(c.workspace(root, 3) / 'science-task.json')
    advice = next(row for row in task3['parents'] if row.get('relation') == 'consultation_advice')
    assert advice['conclusion'] == 'inputs/parents/002/conclusion.json'
    head = accepted_budget.read(root)
    c.load_validated_input_facts(root, c.workspace(root, 3), w3, base=settings, policy=settings, head=head)


def test_prechange_absent_delivery_owner_settings_and_job_rebuild_unchanged(tmp_path):
    from scidiscovery.research_loop import accepted_budget, controller
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective';objective.write_text('Preserve the original supported result.')
    root=tmp_path/'instance'
    options=dict(max_tokens=100000,max_seconds=3600,max_steps=8,
        model='fake',reasoning_effort='high',search_policy=None)
    controller.prepare(root,objective,public,['fake'],
        delivery_review_policy=dict(worker_delivery_owner=False),**options)
    # Reproduce the pre-change settings fixture before publishing any jobs.
    # The original legacy declaration had no delivery-owner marker.
    settings=c.settings(root)
    settings['delivery_review_policy'].pop('worker_delivery_owner')
    c.write(root/'settings.json',settings)
    job=c.build_job(root,1,'W',[])
    assert 'worker_delivery_owner' not in job
    assert job['native_role_instruction']==settings['role_guidance']['W']
    paths=(root/'settings.json',root/'jobs/001.json',c.workspace(root,1)/'science-task.json')
    originals={path:path.read_bytes() for path in paths}
    c.load_validated_input_facts(root,c.workspace(root,1),job,base=settings,policy=settings,
        head=accepted_budget.read(root))
    rebuilt=controller.prepare(root,objective,public,['fake'],validate_only=True,
        _existing_settings=settings,delivery_review_policy=settings['delivery_review_policy'],**options)
    assert 'worker_delivery_owner' not in rebuilt['delivery_review_policy']
    assert rebuilt['role_guidance']['W']==settings['role_guidance']['W']
    assert c.build_job(root,1,'W',[])==job
    assert all(path.read_bytes()==value for path,value in originals.items())


def _final_probe_review():
    from scidiscovery.research_loop import delivery_review
    return dict(role='A',step=2,experiment_mode='local',research_strategy_version=3,
        advisory_scope_version=1,evidence_return=delivery_review.make('delivery_review',1,0))


@pytest.mark.parametrize('max_calls',[None,2],ids=['default_unlimited','finite_compatibility'])
def test_final_review_probe_admission_has_no_default_call_cap(tmp_path,monkeypatch,max_calls):
    from scidiscovery.research_loop import delivery_review,experiments
    assert delivery_review.MAX_PROBE_CALLS is None
    if max_calls is not None:monkeypatch.setattr(delivery_review,'MAX_PROBE_CALLS',max_calls)
    records=experiments.Records(dict(record_dir=str(tmp_path),review_probe_only=True,
        admission=dict(version=experiments.ADMISSION_VERSION,mode='hard')))
    # Supply the accepted-call inventory at the admission boundary without launching an executor.
    calls=[tmp_path/'0001-scientific']
    monkeypatch.setattr(records,'calls',lambda:list(calls))
    for number in range(12 if max_calls is None else max_calls):
        assert records.admission_binding(None,debug_probe=True) is None
        calls.append(tmp_path/f'probe-{number+1:04d}-accepted')
    if max_calls is not None:
        with pytest.raises(experiments.ReviewRequired,match='at most 2 accepted --probe calls per node'):
            records.admission_binding(None,debug_probe=True)


@pytest.mark.parametrize('backend_name,transport',[('codex','developer'),('pi','prompt')])
@pytest.mark.parametrize('queryable',[False,True])
def test_final_delivery_review_probe_prompt_is_narrow_and_task_relative(backend_name,transport,queryable):
    from scidiscovery.research_loop import native
    managed=_managed(2)
    managed['execution_interface'].update(reviewer_probe_only=True,capabilities=dict(query=queryable))
    if backend_name=='pi':managed['managed_tool']=None
    prompt,_,_=native.render_scientific_request(_final_probe_review(),{}, {},
        backend_name=backend_name,instruction_transport=transport,**managed)
    binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    assert binding['review_probe']==dict(max_calls=None,
        default_timeout_seconds=60,candidate='../candidate',candidate_access='read-only',outputs='stdout/stderr only')
    assert binding['lifecycle']==dict(query=queryable)
    assert binding.get('blocking_tool')==(dict(server='scid_experiment',tool='exp') if backend_name=='codex' else None)
    assert binding['launcher']=='work/.task-bin/exp'
    assert 'code/<entry> within original native permissions' in prompt
    assert 'See Execution for limits, default timeout, candidate location and read-only/output bounds.' in prompt
    assert 'See exp help run for CLI syntax.' in prompt
    assert 'Override the default timeout with `--timeout-seconds`.' in prompt and 'stdout/stderr only' in prompt
    assert 'Bundle lightweight schema and invariant checks in one probe' in prompt and 'post-rework regressions' in prompt
    assert 'static hash' not in prompt
    assert 'focus probes on top primary-objective failure modes' in prompt
    assert 'verify every independent requirement, enumerable real-data items and boundary cases' not in prompt
    assert 'never invent pseudo-target benchmarks to grade or rank candidates' in prompt
    assert 'fresh allowance' not in prompt and 'spend remaining probes' not in prompt
    assert prompt.count('../candidate')==prompt.count('stdout/stderr only')==1
    assert 'Never repeat an uncertain run.' in prompt
    assert 'exp query --call-id' not in prompt and 'exp run --probe' not in prompt
    for forbidden in ('scid_experiment.shell','one non-login shell call','--register','--mechanism',
            'standalone experiment already prepared elsewhere','Use capabilities or describe',PRIVATE_HOST):
        assert forbidden not in prompt


@pytest.mark.parametrize('change,intent,author,final_return',[
    ({'evidence_return':None},{},False,False),
    ({'project':{'base_root':'/project'}},{},False,False),
    ({'formal_review':True},{},False,False),
    ({'purpose':'worker_consultation'},{},False,False),
    ({'final_only':True},{},False,False),
    ({'experiment_mode':'external'},{},False,False),
    ({},{'output_repair':{'code':'gap'}},False,False),
    ({},{'work_repair':{'code':'gap'}},False,False),
    ({},{},True,False),
    ({},{},False,True),
])
def test_probe_binding_cannot_widen_other_review_or_repair_scope(change,intent,author,final_return):
    from scidiscovery.research_loop import native
    managed=_managed(2)
    interface=dict(managed['execution_interface'],reviewer_probe_only=True)
    job=dict(_final_probe_review(),**change)
    assert native._execution_request_binding(job,intent,interface,['exp'],managed['managed_launcher'],
        managed['managed_tool'],author=author,final_return=final_return) is None


def _extraction_consultation():
    return dict(role='E',step=2,experiment_mode='local',research_strategy_version=3,
        advisory_scope_version=1,purpose='worker_consultation',evidence_return=dict(role='W',step=1),
        consultation_question='What measurements are in the original data?')


@pytest.mark.parametrize('backend_name,transport',[('codex','developer'),('pi','prompt')])
@pytest.mark.parametrize('queryable',[False,True])
def test_extraction_probe_prompt_is_narrow_and_task_relative(backend_name,transport,queryable):
    from scidiscovery.research_loop import native, prompts
    managed=_managed(2)
    managed['execution_interface'].update(extract_probe_only=True,capabilities=dict(query=queryable))
    managed['managed_tool']['shell_tool']='shell'
    if backend_name=='pi':managed['managed_tool']=None
    prompt,instruction,_=native.render_scientific_request(_extraction_consultation(),{}, {},
        backend_name=backend_name,instruction_transport=transport,**managed)
    binding,_=json.JSONDecoder().raw_decode(prompt.split('\nExecution: ',1)[1])
    expected=dict(command=['exp'],lifecycle=dict(query=queryable),result_protocol='local-result-v1',
        extract_probe=dict(default_timeout_seconds=30,access='read-only',outputs='stdout/stderr only'),
        launcher='work/.task-bin/exp')
    if backend_name=='codex':expected['blocking_tool']=dict(server='scid_experiment',tool='exp')
    assert binding==expected
    assert prompts.load('runtime_protocol','extract_probe_help') in prompt
    assert prompt.count('stdout/stderr only')==1
    assert 'Never repeat an uncertain run.' in prompt
    assert 'exp query --call-id' not in prompt and 'exp run --probe' not in prompt
    for forbidden in ('scid_experiment.shell','--register','--candidate','--mechanism',
            'standalone experiment already prepared elsewhere','Use capabilities or describe',PRIVATE_HOST):
        assert forbidden not in prompt and forbidden not in instruction


@pytest.mark.parametrize('job_factory,probe_flag',[
    (_final_probe_review,'reviewer_probe_only'),(_extraction_consultation,'extract_probe_only')])
@pytest.mark.parametrize('update',[dict(continuation_kind='reentry'),dict(execution_wake=True)],ids=['resume','wake'])
def test_unchanged_probe_turn_does_not_repeat_execution_help(job_factory,probe_flag,update):
    from scidiscovery.research_loop import native
    managed=_managed(2)
    managed['execution_interface'][probe_flag]=True
    intent=dict(context_mode='same_context',session=dict(thread_id='original'),**update)
    prompt,_,_=native.render_scientific_request(job_factory(),{},intent,backend_name='codex',
        instruction_transport='developer',execution_binding_unchanged=True,**managed)
    assert '\nExecution: ' not in prompt
    assert 'exp run --probe' not in prompt
    assert 'fresh allowance' not in prompt
    assert 'exp query --call-id' not in prompt


@pytest.mark.parametrize('change,intent,author,final_return',[
    *[(dict(role=role),{},False,False) for role in ('W','H')],
    (dict(role='A',purpose=None),{},False,False),
    (dict(role='A',purpose='closeout'),{},False,False),
    (dict(role='A',purpose='formal_review'),{},False,False),
    (dict(role='A',purpose=None,evidence_return=dict(kind='delivery_review',step=1,corrections_used=0)),{},False,False),
    (dict(project=dict(base_root='/project')),{},False,False),
    (dict(experiment_mode='external'),{},False,False),
    (dict(formal_review=True),{},False,False),
    (dict(engineering_repair=True),{},False,False),
    ({},dict(output_repair=dict(code='gap')),False,False),
    ({},dict(work_repair=dict(code='gap')),False,False),
    ({},{},True,False),
    ({},{},False,True),
])
def test_extraction_probe_binding_cannot_widen_other_native_scopes(change,intent,author,final_return):
    from scidiscovery.research_loop import native
    managed=_managed(2)
    interface=dict(managed['execution_interface'],extract_probe_only=True)
    job=dict(_extraction_consultation(),**change)
    assert native._execution_request_binding(job,intent,interface,['exp'],managed['managed_launcher'],
        managed['managed_tool'],author=author,final_return=final_return) is None


@pytest.mark.parametrize('workspace',['workspace-write','read-only'])
@pytest.mark.parametrize('job_factory',[_final_probe_review,_extraction_consultation])
def test_native_probe_reuses_selected_runtime_without_widening_permissions(tmp_path,monkeypatch,workspace,job_factory):
    from types import SimpleNamespace
    from scidiscovery.research_loop import author_closeout,experiments,native,native_execution
    job=job_factory()
    selected=dict(executor='selected:container',configuration=dict(runtime='exact-frozen-runtime'))
    settings=dict(experiment_mode='local',execution_config=selected,max_seconds=60)
    work=tmp_path/'node';work.mkdir()
    job_path=tmp_path/'jobs/002.json';job_path.parent.mkdir()
    job_path.write_text(json.dumps(job),encoding='utf-8')
    monkeypatch.setattr(native,'workspace',lambda *args:work)
    monkeypatch.setattr(native,'_load_published_native_task',lambda *args,**kwargs:(job,settings,{}))
    monkeypatch.setattr(native.execution,'record',lambda *args:tmp_path/'record')
    monkeypatch.setattr(native_execution,'load_native_facts',lambda *args,**kwargs:dict(intent={}))
    monkeypatch.setattr(author_closeout,'author_intent',lambda intent:False)
    monkeypatch.setattr(native,'interrupt_binding',lambda *args:None)
    monkeypatch.setattr(native.control_budget,'final_a_return',lambda *args:None)
    monkeypatch.setattr(native.profiles,'validate_intent',lambda *args:{})
    initial=SimpleNamespace(validate_profile=lambda profile:None,project_skills=lambda *args:None,
        namespace_launcher=lambda settings:None,
        permissions=lambda settings:dict(effective=dict(workspace=workspace)))
    class StopAfterConfiguration(Exception):pass
    selections=[]
    def backend_selection(*args,**kwargs):
        selections.append(kwargs)
        if len(selections)>1:raise StopAfterConfiguration()
        return initial
    monkeypatch.setattr(native.backends,'selected',backend_selection)
    monkeypatch.setattr(native.execution,'schema_transport',lambda *args:'prompt')
    monkeypatch.setattr(experiments,'validate_operator_configuration',lambda value:None)
    configured=[]
    def configure(*args,**kwargs):
        configured.append((args,kwargs))
        return None  # An unsuitable adapter supplies no active config or tool.
    monkeypatch.setattr(experiments,'configure',configure)
    with pytest.raises(StopAfterConfiguration):native.run_native(tmp_path,2)
    assert len(configured)==int(workspace=='workspace-write')
    if configured:
        args,kwargs=configured[0]
        assert args[2:4]==(selected['executor'],selected['configuration'])
        assert kwargs['worker_options']=={}
    assert not (work/'work/experiment-config.json').exists()


@pytest.mark.parametrize('probe',['review','extract'])
def test_codex_probe_tool_keeps_native_policy_and_has_no_combined_shell(tmp_path,probe):
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False)
    backend=backends.Codex(dict(native_launcher_argv=['codex'],native_options=options))
    argv=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'pending',tmp_path/'schema','instruction')
    bound=backend.experiment_tool_path(argv,'/task/work/.task-bin:/usr/bin:/bin',
        launcher=tmp_path/'work/.task-bin/exp',**{f'{probe}_probe':True})
    definition=next(item for item in bound if item.startswith('mcp_servers.scid_experiment='))
    server=tomllib.loads(definition)['mcp_servers']['scid_experiment']
    assert f'--{probe}-probe-only' in server['args']
    assert '--workspace-shell' not in server['args']
    assert server['tools']==dict(exp=dict(approval_mode='approve'))
    assert bound[bound.index('--sandbox')+1]=='workspace-write'
    assert backend.options==options


def test_final_probe_mcp_lists_exact_narrow_schema_and_refuses_general_execution(monkeypatch):
    import io
    from scidiscovery.research_loop import experiment_tool
    monkeypatch.setattr(experiment_tool.subprocess,'Popen',lambda *args,**kwargs:pytest.fail('No child may start'))
    frames=[dict(id=1,method='tools/list'),
        dict(id=2,method='tools/call',params=dict(name='exp',arguments=dict(arguments=['run','--script','code/x.py']))),
        dict(id=3,method='tools/call',params=dict(name='shell',arguments=dict(command='touch forbidden'))),
        dict(id=4,method='tools/call',params=dict(name='exp',arguments=dict(arguments=['help','run'])))]
    requests=io.BytesIO(b''.join(json.dumps(row).encode()+b'\n' for row in frames));responses=io.BytesIO()
    experiment_tool.serve(None,requests,responses,workspace_shell=True,review_probe=True)
    replies=[json.loads(row) for row in responses.getvalue().splitlines()]
    tools=replies[0]['result']['tools']
    assert tools==[experiment_tool.REVIEW_PROBE_TOOL]
    assert tools[0]['inputSchema']==experiment_tool.TOOL['inputSchema']
    assert 'run --probe --script code/<entry> --candidate <exact-full-frozen-reference>' in tools[0]['description']
    assert 'fresh allowance' not in tools[0]['description']
    assert 'independent of prior review rounds' not in tools[0]['description']
    assert 'Default 60s, override with --timeout-seconds N.' in tools[0]['description']
    assert 'bounded by executor max_seconds and the research deadline' in tools[0]['description']
    assert replies[1]['result']['isError'] is True
    assert replies[2]['result']['isError'] is True
    assert replies[3]['result']['content'][0]['text']==tools[0]['description']


def test_extract_probe_mcp_cli_lists_narrow_tool_and_checks_arguments(tmp_path,monkeypatch):
    import io
    import sys
    from types import SimpleNamespace
    from scidiscovery.research_loop import experiment_tool

    launcher=tmp_path/'work/.task-bin/exp'
    launcher.parent.mkdir(parents=True)
    launcher.touch(mode=0o500)
    allowed=[['run','--probe','--script','code/extract.py'],['query','--call-id','probe-0001-example']]
    refused=[['run','--script','code/extract.py'],[*allowed[0],'--candidate','x'],
        [*allowed[0],'--candidate=x'],['register'],['memo'],['fetch']]
    frames=[dict(id=1,method='tools/list')]
    frames.extend(dict(id=index,method='tools/call',params=dict(name='exp',arguments=dict(arguments=tokens)))
        for index,tokens in enumerate([*allowed,['help'],*refused],2))
    requests=io.BytesIO(b''.join(json.dumps(row).encode()+b'\n' for row in frames))
    responses=io.BytesIO()
    started=[]

    class Process:
        def __init__(self,argv,**options):
            started.append(argv)
            assert options['cwd']==tmp_path
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def communicate(self,timeout):return b'{"status":"known_success"}\n',b''

    monkeypatch.setattr(experiment_tool.subprocess,'Popen',Process)
    monkeypatch.setattr(sys,'argv',['exp-tool','--launcher',str(launcher),'--extract-probe-only'])
    with monkeypatch.context() as stream_patch:
        stream_patch.setattr(sys,'stdin',SimpleNamespace(buffer=requests))
        stream_patch.setattr(sys,'stdout',SimpleNamespace(buffer=responses))
        experiment_tool.main()
    replies=[json.loads(row)['result'] for row in responses.getvalue().splitlines()]
    assert replies[0]['tools']==[experiment_tool.EXTRACT_PROBE_TOOL]
    assert started==[[str(launcher),*tokens] for tokens in allowed]
    for reply in replies[1:3]:
        assert json.loads(reply['content'][0]['text'])==dict(status='known_success')
    assert replies[3]['content'][0]['text']==experiment_tool.EXTRACT_PROBE_TOOL['description']
    assert 'Default 30s, override with --timeout-seconds N.' in replies[3]['content'][0]['text']
    assert 'bounded by executor max_seconds and the research deadline' in replies[3]['content'][0]['text']
    assert all(reply['isError'] for reply in replies[4:])


def test_rework_owner_disables_mid_research_review_by_default_and_preserves_opt_in(tmp_path):
    from scidiscovery.research_loop import accepted_budget, controller, delivery_review, guidance
    from scidiscovery.research_loop.output_repair import OutputRepairRequired
    from test_history_handoff import finish

    public = tmp_path / 'public'; public.mkdir()
    objective = public / 'objective'; objective.write_text('Produce a supported reusable scientific result.')
    root = tmp_path / 'default_off'
    controller.prepare(root, objective, public, ['fake'], max_tokens=100000, max_seconds=3600, max_steps=8,
        model='fake', reasoning_effort='high', search_policy=None,
        delivery_review_policy=dict(rework_enabled=True))
    settings = c.settings(root)
    assert settings['delivery_review_policy']['worker_delivery_owner'] is True
    assert settings['delivery_review_policy']['worker_review_consultation'] is False
    w1 = c.build_job(root, 1, 'W', [])
    assert w1['worker_delivery_owner'] is True
    assert w1['worker_review_consultation'] is False
    assert w1['native_role_instruction'] == guidance.WORKER_DELIVERY_OWNER_NO_REVIEW['W']

    options = c.response_options(w1)
    assert options['worker_review_consultation'] is False
    schema = c.result_schema('W', **options)
    assert schema['properties']['stage_intent']['enum'] == ['continue', 'handoff', 'revise_h', 'extract', 'decision']
    stage_response = c.response_instructions(w1)['stage_response']
    assert 'review=scoped A advice;' not in stage_response
    assert 'revise_h/extract require a nonblank consultation_question.' in stage_response

    out = tmp_path / 'review-output.json'
    c.write(out, dict(summary='Attempt review', scientific_result='Question', limitations=[],
        stage_intent='review', consultation_question='Critique this claim.'))
    with pytest.raises(OutputRepairRequired, match='expected one of continue, handoff, revise_h, extract, decision'):
        c.science_payload(out, 'W', **options)
    finish(root, 1, 'W', [], stage_intent='decision')
    with pytest.raises(ValueError, match='Worker review consultation is disabled'):
        controller._route(root, 1, 'W', dict(stage_intent='review', consultation_question='Critique this claim.',
            scientific_result='Question', summary='Attempt review', limitations=[]), w1, None, None)

    # Tampering with frozen worker_review_consultation fails closed.
    work1 = c.workspace(root, 1)
    head = accepted_budget.read(root)
    for bad in ('missing', True, 'false'):
        mutated = dict(w1)
        if bad == 'missing':
            mutated.pop('worker_review_consultation')
        else:
            mutated['worker_review_consultation'] = bad
        with pytest.raises(ValueError, match='Worker review consultation differs'):
            c.load_validated_input_facts(root, work1, mutated, base=settings, policy=settings, head=head)

    # _validate_worker_consultation rejects A consultation from a review-disabled W requester.
    crafted_a = dict(step=2, role='A', purpose='worker_consultation',
        direct_refs=[dict(path='inputs/parents/001/conclusion.json')],
        evidence_return=dict(role='W', step=1), consultation_question='Critique this claim.')
    with pytest.raises(ValueError, match='original question or research scope'):
        c._validate_worker_consultation(crafted_a, dict(job=w1, payload=dict(
            stage_intent='review', consultation_question='Critique this claim.')))

    # Resume-research transition omits review guidance when worker_review_consultation is False.
    req = dict(decision='candidate', question='Check worst outlier', change_criterion='Residual within bound')
    resumed = guidance.resume_research(2, req, 'Focus on worst outlier.',
        include_request=False, worker_delivery_owner=True, worker_review_consultation=False)
    assert 'H/E consultation' in resumed and 'H/A/E' not in resumed
    assert 'Use review only' not in resumed

    # Explicit opt-in keeps mid-research A consultation available.
    opt_root = tmp_path / 'explicit_on'
    controller.prepare(opt_root, objective, public, ['fake'], max_tokens=100000, max_seconds=3600, max_steps=8,
        model='fake', reasoning_effort='high', search_policy=None,
        delivery_review_policy=dict(rework_enabled=True, worker_review_consultation=True))
    w_on = c.build_job(opt_root, 1, 'W', [])
    assert 'worker_review_consultation' not in w_on
    assert 'review' in c.result_schema('W', **c.response_options(w_on))['properties']['stage_intent']['enum']
    assert 'review=scoped A advice;' in c.response_instructions(w_on)['stage_response']
    assert w_on['native_role_instruction'] == guidance.WORKER_DELIVERY_OWNER['W']

    # Historical job without worker_review_consultation keeps 'review' enabled.
    legacy_w = dict(role='W', step=1, worker_delivery_owner=True)
    assert c.response_options(legacy_w)['worker_review_consultation'] is True
    assert 'review' in c.result_schema('W', **c.response_options(legacy_w))['properties']['stage_intent']['enum']

    # Live revision disabling worker_review_consultation between A and resumed W aligns transition and schema.
    from scidiscovery.research_loop import configuration_updates, research_config
    finish(opt_root, 1, 'W', [], stage_intent='decision')
    a2 = c.build_job(opt_root, 2, 'A', [1], evidence_return=delivery_review.make('delivery_review', 1, 0))
    finish(opt_root, 2, 'A', [1], action='resume_research')
    doc = research_config.to_document(opt_root)
    doc['policies']['delivery_review']['worker_review_consultation'] = False
    configuration_updates.submit(opt_root, doc, expected_revision=0)
    routed = controller._route(opt_root, 2, 'A', dict(next_action='resume_research',
        route_reason='Investigate worst outlier.', decision_request=req), a2, None, 1)
    assert routed.role == 'W'
    assert 'H/E consultation' in routed.instruction and 'H/A/E' not in routed.instruction
    assert 'Use review only' not in routed.instruction
    w3 = c.build_job(opt_root, 3, 'W', routed.parents, instruction=routed.instruction)
    assert w3['worker_review_consultation'] is False
    assert 'review' not in c.result_schema('W', **c.response_options(w3))['properties']['stage_intent']['enum']
