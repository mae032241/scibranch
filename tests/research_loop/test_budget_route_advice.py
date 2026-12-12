"""Scientific ownership and local budget advice use the real native request."""
import json

import pytest

from scidiscovery.research_loop import contracts as c, continuation, controller, guidance, native
from test_history_handoff import finish


def request_scene(tmp_path, role, *, advice=None, instruction=''):
    public=tmp_path/'public';public.mkdir()
    objective=public/'objective.md';objective.write_text('Retain scientific requirements and use exact prior evidence.')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,['never-launch'],max_tokens=1000,max_seconds=120,max_steps=6,
        model='fixture',reasoning_effort='high',search_policy=None,
        **(dict(role_guidance=advice) if advice is not None else {}))
    if role=='A':
        finish(root,1,'W',[],stage_intent='decision')
        step,parents=2,[1]
    else:
        step,parents=1,[]
    job=c.build_job(root,step,role,parents,instruction)
    work=c.workspace(root,step)
    return root,job,c.read(work/'science-task.json'),work


@pytest.mark.parametrize('role','HAW')
@pytest.mark.parametrize('backend_name,transport',[('codex','developer'),('protocol','prompt')])
def test_role_planning_uses_control_allowance_without_rewriting_science(tmp_path,role,transport,backend_name):
    root,job,task,work=request_scene(tmp_path,role)
    originals={path:path.read_bytes() for path in
        (root/'settings.json',root/'jobs'/f"{job['step']:03d}.json",work/'science-task.json')}
    status=dict(shared_seconds_remaining=9,shared_observed_tokens_remaining=17,
        node_budget=dict(max_observed_tokens=900000,max_seconds=120),
        exploration=dict(observed_tokens_remaining_upper_bound=17,
            active_seconds_available=9,token_usage_unknown=True))
    prompt,instruction,schema=native.render_scientific_request(job,task,{},backend_name=backend_name,
        instruction_transport=transport,budget_status=status)
    if role=='W':assert job['step']==1 and job['direct_refs']==[]
    if role=='A':
        assert 'decision_request' in job['scientific_response_fields']
        assert set(schema['required'])=={'summary','scientific_result','limitations','next_action','route_reason'}
        assert schema['additionalProperties'] is True
    # The renderer serializes status after the request body's first paragraph;
    # prompt transport prepends the complete instruction, and W has trailing advice.
    if transport=='prompt':
        assert prompt.startswith(instruction+'\n')
        body=prompt[len(instruction)+1:]
    else:
        body=prompt
    serialized_status=next(line for line in body.splitlines() if line.startswith('{'))
    delivered_status,_=json.JSONDecoder().raw_decode(serialized_status)
    assert delivered_status==status
    assert schema==c.result_schema(role,job['handoff_protocol'],'selection' in job,**c.response_options(job))
    assert instruction.startswith(job['native_role_instruction']+'\n')
    assert all(path.read_bytes()==value for path,value in originals.items())


@pytest.mark.parametrize('variant,role',[
    ('output_repair','A'),('output_repair','W'),('work_repair','A'),('work_repair','W'),
    ('output_only_repair','W'),('author','A'),('author','W'),('final','A'),
    ('closeout','A'),('final_report','A'),('final_only','A'),('formal_review','A'),
])
def test_restricted_returns_do_not_expand_scientific_scope(tmp_path,variant,role):
    _,job,task,_=request_scene(tmp_path,role)
    intent={};options={}
    if variant=='output_repair':intent['output_repair']=dict(code='json',diagnostic='Return the existing result as JSON.')
    elif variant=='work_repair':intent['work_repair']=dict(code='missing_work',diagnostic='Complete only the original assignment.')
    elif variant=='output_only_repair':intent.update(continuation_kind='repair',output_repair=dict(
        code='missing_output',diagnostic='Return the missing scientific summary without rerunning completed work.'))
    elif variant=='author':options['author']=dict(facts='work/author-closeout-science.json',limits={})
    elif variant=='final':options['final_return']=True
    elif variant=='closeout':job['purpose']='closeout'
    elif variant=='final_report':job['final_report']={'source_cutoff':1}
    elif variant=='final_only':job['final_only']=True
    else:
        job['formal_review']={'subject':'original'}
        task['review_instruction']='Independently assess the exact original.'
    expected_schema=c.result_schema(role,job['handoff_protocol'],
        **c.response_options(job,author_closeout=variant=='author'))
    if variant=='author' and 'stage_intent' in expected_schema['properties']:
        expected_schema['properties']['stage_intent']['enum']=['decision']
    for backend_name,transport in [('codex','developer'),('protocol','prompt')]:
        _,instruction,schema=native.render_scientific_request(job,task,intent,backend_name=backend_name,
            instruction_transport=transport,**options)
        assert schema==expected_schema
        if variant=='formal_review':assert instruction.startswith(task['review_instruction'])
        elif variant=='author':assert instruction.startswith(native.AUTHOR_INSTRUCTION)
        else:assert instruction.startswith(job['native_role_instruction']+'\n')


def test_custom_frozen_instruction_is_retained_with_launcher_level_budget_advice(tmp_path):
    custom={**guidance.DEFAULT,'H':'Retain all 25 required runs and the final eight unimproved audits. This finite stage permits exactly two calls.'}
    root,job,task,_=request_scene(tmp_path,'H',advice=custom)
    prompt,instruction,_=native.render_scientific_request(job,task,{},backend_name='codex',
        instruction_transport='prompt')
    assert job['native_role_instruction']==custom['H']
    assert instruction.startswith(custom['H']+'\n') and prompt.startswith(custom['H']+'\n')
    # H is authored guidance; the unchanged built-in W selects the new-instance
    # delivery-owner wording without changing that custom scientific instruction.
    expected=dict(custom,W=guidance.WORKER_DELIVERY_OWNER['W'])
    assert c.settings(root)['role_guidance']==expected


def test_work_unit_task_retains_exact_requirements_with_decision_led_improvement(tmp_path):
    # Explicit work-unit recipes retain their scientific requirements.
    root,job,_,work=request_scene(tmp_path,'W',
        instruction='Keep five required comparisons and the exact validation split.')
    assert job['instruction']=='Keep five required comparisons and the exact validation split.'
    assert c.read(root/'jobs'/f"{job['step']:03d}.json")['instruction']==job['instruction']
    # Quantitative scientific requirements remain binding even when ordinary
    # improvement can adapt methods after a suggested local comparison.
    originals={path:path.read_bytes() for path in
        (root/'settings.json',root/'jobs'/f"{job['step']:03d}.json",work/'science-task.json')}
    for unit in ('screen','improve','validate','repair'):
        recipe=dict(job,scientific_work_unit=guidance.WORK_UNITS[unit])
        task=c.science_view(recipe,root)
        _,instruction,schema=native.render_scientific_request(recipe,task,{},backend_name='protocol',
            instruction_transport='prompt')
        assert schema==c.result_schema('W',job['handoff_protocol'],**c.response_options(job))
        assert task['question'].startswith(job['instruction']+'\n')
        assert instruction.startswith(job['native_role_instruction']+'\n')
    assert all(path.read_bytes()==value for path,value in originals.items())


@pytest.mark.parametrize('waiting',['wake','managed','interface'])
def test_worker_handoff_distinguishes_final_scientific_response_from_pending_wait(tmp_path,waiting):
    root,job,task,work=request_scene(tmp_path,'W')
    originals={path:path.read_bytes() for path in
        (root/'settings.json',root/'jobs/001.json',work/'science-task.json')}
    intent={};options={}
    if waiting=='wake':intent['execution_wake']=True
    elif waiting=='managed':job['managed_execution_wait']={}
    else:options=dict(execution_interface=dict(capabilities={},result_protocol={}),managed_command=['original-tool'])
    for transport in ('prompt','developer'):
        prompt,instruction,schema=native.render_scientific_request(job,task,intent,backend_name='codex',
            instruction_transport=transport,**options)
        assert instruction.startswith(job['native_role_instruction']+'\n')
        assert schema==c.result_schema('W',job['handoff_protocol'],'selection' in job,**c.response_options(job))
        if waiting=='interface':
            managed=json.JSONDecoder().raw_decode(prompt.split('Execution: ',1)[1])[0]
            assert managed==dict(command=['original-tool'],lifecycle={},result_protocol={})
    if waiting=='wake':
        assert intent==dict(execution_wake=True)
    # Rendering wake/wait advice cannot alter frozen permissions or the task.
    assert all(path.read_bytes()==value for path,value in originals.items())


@pytest.mark.parametrize('wake,allowed',[(None,False),(False,False),(True,True)])
def test_output_only_wake_requires_independent_frozen_opt_in(tmp_path,monkeypatch,wake,allowed):
    # continuation.wake_allowed / validate_wake_policy retain restricted-wake
    # coverage: output-only JSON repair permission alone cannot authorize wake.
    # execution.validate_records likewise checks this gate independently from
    # output repair. An explicitly permitted wake resumes ordinary W scope; it
    # does not turn the repair itself into permission for new scientific work.
    limits=dict(output_only=True,output_repair=True)
    if wake is not None:limits['execution_wake']=wake
    original=dict(limits)
    monkeypatch.setattr(continuation,'validate_launcher',lambda root,step:limits)
    assert continuation.wake_allowed(limits) is allowed
    if allowed:
        assert continuation.validate_wake_policy(tmp_path,1)==limits
    else:
        with pytest.raises(continuation.ResumeUnavailable,match='worker_execution_wake_unauthorized'):
            continuation.validate_wake_policy(tmp_path,1)
    assert limits==original
