"""Author closeout leaves task-specific scientific judgments to the Worker."""
import json
import os
from pathlib import Path
import threading

import pytest

from scidiscovery.research_loop import author_closeout, budget, contracts as c, controller, execution, native, runtime


@pytest.mark.parametrize('attempt,role,review,objective,evidence', [
    *[pytest.param(0,role,False,'Compare retained scientific observations.','Retained observations.',
        id='ordinary-'+role) for role in 'HWAE'],
    pytest.param(0,'A',True,'Independently review the retained scientific implementation.',
        'Retained scientific implementation.',id='independent-formal-review'),
    pytest.param(1,'W',False,
        'Compare ionic conductivity measurements; no audit or delivery is required.',
        'The retained conductivity measurements include uncertainty intervals.',
        id='first-author-no-audit-or-delivery'),
    pytest.param(2,'W',False,
        'Estimate the orbital period from retained observations. Independent audit and report delivery are complete.',
        'The observations, completed independent audit and delivered report are retained.',
        id='successor-author-completed-audit-and-delivery'),
])
def test_author_closeout_transport_retains_original_evidence(tmp_path, monkeypatch, attempt, role, review, objective, evidence):
    public = tmp_path / 'public'
    public.mkdir()
    goal = public / 'objective.md'
    goal.write_text(objective)
    if review:
        (public / 'review-subject.txt').write_text(evidence)
    root = tmp_path / 'instance'
    nodes = {role: dict(max_observed_tokens=10000, max_seconds=120) for role in 'HWAE'}
    controller.prepare(root, goal, public, ['captured-native'],
        max_tokens=100000, max_seconds=600, max_steps=4,
        model='fixture-no-model', reasoning_effort='high', search_policy=None,
        node_budget_policy=nodes, node_budget_mode='soft',
        user_updates=[public / 'review-subject.txt'] if review else [])
    if review:
        # Only capture the real review prompt branch; qualification and author
        # independence are verified by the separate formal-review tests.
        from scidiscovery.research_loop import formal_review
        monkeypatch.setattr(formal_review,'selected_compiler',lambda *args,**kwargs:None)
        monkeypatch.setattr(formal_review,'input_binding',lambda *args,**kwargs:dict(materials=[]))
        subject = next(row for row in c.settings(root)['global_materials']
            if row['source'] == str(public / 'review-subject.txt'))
        request = dict(question='Independently assess the retained scientific subject.',
            subject=dict(material=subject))
        monkeypatch.setattr(formal_review, '_request_original', lambda *args: (None, request))
        publish_task=c.publish_task
        def publish_review_task(owner,job,**values):
            # Enter the synthetic review packet before the real publication;
            # native launch must retain the accepted task seal.
            job['formal_review']=dict(fixture='prompt capture only; no scientific verdict')
            values['science_task']=c.science_view(job,owner)
            values['result_schema']=c.result_schema(job['role'],**c.response_options(job))
            return publish_task(owner,job,**values)
        with monkeypatch.context() as draft:
            draft.setattr(c,'publish_task',publish_review_task)
            job=c.build_job(root, 1, role, [])
    else:
        job=c.build_job(root, 1, role, [])
    work = c.workspace(root, 1)
    (work / 'artifacts/retained-evidence.txt').write_text(evidence)
    task = c.read(work / 'science-task.json')
    materials=c.read(root / 'jobs/001.json')['global_materials']
    if review:
        # Review packets expose only their declared subject and global inputs.
        subject_row=next(row for row in materials if row['path']==task['review']['subject'])
        assert Path(subject_row['source']).read_text()==evidence
        objective_row=next(row for row in materials
            if row['path'] in task['global_inputs'] and row['path'].endswith('/objective.md'))
    else:
        # The task references the framed objective original.
        objective_row=next(row for row in materials if row['path']==task['global']['objective'])
    assert Path(objective_row['source']).read_text() == objective
    assert 'candidate_audit_policy' not in c.settings(root)
    assert 'delivery_policy' not in c.settings(root)

    # Capture prompts after the eligibility boundary; authorization/chain
    # validation has its own tests. Keep the real task, profile, budgets,
    # prompt assembly and stdin path without constructing a synthetic grant.
    origin = execution.origin(root, 1)
    chain = [origin, *[origin / 'continuations' / f'{number:03d}' for number in range(1, attempt + 1)]]
    anchor = dict(task_ref=c.record_ref(root / 'jobs/001.json'), role=role,
        boot_id=budget.clock_stamp()['boot_id'], advance_seconds=0., limits=nodes[role],
        shared_limits=dict(max_tokens=100000, max_seconds=600),
        previous_tokens=0, previous_seconds=0.)
    meter = dict(input_tokens=0, cached_input_tokens=0, output_tokens=0)
    for number, record in enumerate(chain):
        intent = dict(task_ref=anchor['task_ref'], budget_slice=anchor)
        if number:
            intent.update(attempt=number, continuation_kind='author_closeout', context_mode='new_context',
                root_intent_ref=c.record_ref(origin / 'native-intent.json'), previous=execution.proof(chain[number - 1]))
        c.write(record / 'native-intent.json', intent)
        c.write(record / 'runner-process.json', dict(fixture='no runner process'))
        if number < attempt:
            c.write(record / 'usage.json', meter)
            c.write(record / 'native-outcome.json', dict(budget_slice=dict(role=role,
                advance_seconds=0., **meter, observed_tokens=0, dispatches=number + 1,
                limits=nodes[role], usage_observed=True)))
    monkeypatch.setattr(execution, 'records', lambda root, step: chain if step == 1 else [execution.origin(root, step)])
    monkeypatch.setattr(author_closeout, 'load_intent_eligibility',
        lambda *args, **kwargs: (dict(max_tokens=1000, max_seconds=60,
            scope='author_closeout_only' if attempt == 1 else 'author_closeout_successor_only',
            attempt=attempt), None))

    prompts = []

    readers = []

    def capture_stdin():
        # The launcher writes through a real nonblocking pipe; collect the whole request.
        read_fd, write_fd = os.pipe()

        def drain():
            with os.fdopen(read_fd, 'rb') as stream:
                prompts.append(stream.read().decode())

        reader = threading.Thread(target=drain)
        reader.start()
        readers.append(reader)
        return os.fdopen(write_fd, 'wb')

    # The prompt sink never execs its argv. Keep the full input and mount
    # plan, but do not require a host namespace to capture a synthetic stdin.
    from scidiscovery.research_loop import shared_input_views
    monkeypatch.setattr(shared_input_views, 'ensure_capability', lambda **kwargs: 'capture-only')
    real_popen = native.subprocess.Popen

    class CaptureProcess:
        pid = 999999999
        returncode = 0

        def __new__(cls, args, **kwargs):
            # Keep unrelated subprocesses outside the capture.
            if '--output-last-message' not in args:
                return real_popen(args, **kwargs)
            return super().__new__(cls)

        def __init__(self, args, **kwargs):
            self.stdin = capture_stdin()
            read_fd, write_fd = os.pipe()
            self.stdout = os.fdopen(read_fd, 'rb')
            try:
                os.write(write_fd, (json.dumps(dict(type='turn.completed',
                    usage=dict(input_tokens=7, cached_input_tokens=2, output_tokens=3))) + '\n').encode())
            finally:
                os.close(write_fd)
            # Native completion is transport only; this test claims no science
            # verdict and does not seal or route a synthetic response.
            c.write(Path(args[args.index('--output-last-message') + 1]), dict(fixture='captured prompt'))

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(native.subprocess, 'Popen', CaptureProcess)
    monkeypatch.setattr(runtime, 'process_identity', lambda pid, binding: dict(task_ref=binding))
    monkeypatch.setattr(runtime, 'process_matches', lambda *args: False)
    monkeypatch.setattr(runtime, 'cleanup_owned_group', lambda *args: 'observed_group_cleaned')
    outcome = native.run_native(root, 1, attempt)
    for reader in readers:
        reader.join(10)

    assert outcome['returncode'] == 0 and outcome['stop_reason'] is None
    assert len(prompts) == 1
    if review:
        assert 'science-task.json' in prompts[0]
    assert (work / 'artifacts/retained-evidence.txt').read_text() == evidence


@pytest.mark.parametrize('context_mode',['new_context','same_session'])
@pytest.mark.parametrize('author_turn',[False,True])
def test_automatic_recovery_render_points_new_context_to_frozen_brief(tmp_path,context_mode,author_turn):
    public=tmp_path/'public';public.mkdir()
    goal=public/'objective.md';goal.write_text('Continue the original scientific task from retained evidence.')
    root=tmp_path/'instance'
    controller.prepare(root,goal,public,['captured-native'],max_tokens=10000,max_seconds=120,
        max_steps=4,model='fixture-no-model',reasoning_effort='high',search_policy=None)
    job=c.build_job(root,1,'W',[])
    task=c.read(c.workspace(root,1)/'science-task.json')
    intent=dict(continuation_kind='automatic_recovery',context_mode=context_mode)
    author=None
    if author_turn:
        intent['author_closeout']={}
        author=dict(facts='work/author-closeout-science.json',
            limits=dict(max_observed_tokens=1000,max_seconds=60))
    backend=native.backends.selected(c.settings(root))
    prompt,_,schema=native.render_scientific_request(job,task,intent,backend_name=backend.name,
        instruction_transport=backend.instruction_transport,author=author)
    assert (native.NEW_CONTEXT_INSTRUCTION in prompt) is (context_mode=='new_context')
    assert 'decision' in schema['properties']['stage_intent']['enum']
