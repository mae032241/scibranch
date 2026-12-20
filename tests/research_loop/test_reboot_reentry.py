"""Reboot accounting and same-session reentry; finite fake native only."""
import json
import sys

import pytest

from scidiscovery.research_loop import accepted_budget, budget, continuation, contracts as c, controller, execution, native, profiles, runtime
from test_worker_resume import FAKE, instance


THREAD = '11111111-2222-4333-8444-555555555555'


def interrupted_instance(tmp_path, monkeypatch, *, formal_review=False, output_only=False, fake=FAKE,
                         closed_clock=False, final=False, legacy_source_home=False):
    if formal_review or output_only:
        public=tmp_path/'public'; public.mkdir()
        objective=public/'objective.md'; objective.write_text('Continue the original bounded task.')
        launcher=tmp_path/'native.py'; launcher.write_text(fake)
        root=tmp_path/'instance'
        controller.prepare(root,objective,public,[sys.executable,str(launcher)],
            max_tokens=1000,max_seconds=120,max_steps=6,model='no-model',reasoning_effort='high',
            search_policy=None,formal_review_policy=dict(version=1) if formal_review else None,
            node_budget_policy={role:dict(max_observed_tokens=100,max_seconds=20) for role in 'HWAE'},
            resume_policy=dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',
                **(dict(output_only=True,output_repair=True,execution_wake=True,
                    native_home=str(tmp_path/'original-native-home')) if output_only else {})))
    else:
        root = instance(tmp_path, fake=fake)
    if not final:job = c.build_job(root, 1, 'H', [])
    current = budget.clock_stamp()
    old = dict(at_unix=current['at_unix'] - (current['at_boottime'] + 20. if closed_clock else 10.),
        at_boottime=100., boot_id='7fb57e39-2543-4933-9b0e-ae762114b1df')
    with monkeypatch.context() as clock:
        clock.setattr(budget, 'clock_stamp', lambda: dict(old))
        if final:
            budget.begin_closeout(root, 0, 1, 'Original final report', final_only=True)
            job = c.build_job(root, 1, 'A', [], final_report=dict(source_cutoff=0, stopped_original=None))
        c.write(root/'host-started.json', old)
        budget.transition(root, 'advance', 'original_native_launch')
        anchor = budget.accept_node(root, job)
        record = execution.origin(root, 1)
        accepted_budget.accept_native(root, 1, record, dict(step=1,
            task_ref=c.record_ref(root/'jobs/001.json'), budget_slice=anchor,
            operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
            **(dict(native_home=str(root/'native-homes/001/context-000')) if legacy_source_home else {}),
            **profiles.binding(c.settings(root,job), job)))
        if closed_clock:
            # A completed control interval on the old boot leaves ten seconds
            # consumed. Its paused reboot gap can span the real current uptime
            # in both this process and the detached runner, without new limits
            # or a synthetic current clock that disappears across exec.
            stopped = dict(old, at_unix=old['at_unix'] + 10., at_boottime=110.)
            clock.setattr(budget, 'clock_stamp', lambda: dict(stopped))
            budget.transition(root, 'paused', 'old_controller_stopped')
    binding = execution.identity(root, 1)
    for name in ('runner-process.json','native-process.json','watchdog-process.json'):
        c.write(record/name, dict(pid=999999, boot_id=old['boot_id'], start_ticks=1,
            pgid=999999, sid=999999, ppid=1, task_ref=binding))
    (record/'native.jsonl').write_text(json.dumps(dict(type='thread.started',thread_id=THREAD))+'\n')
    c.write(record/'usage.json',dict(input_tokens=10,cached_input_tokens=3,output_tokens=4))
    home = execution.home(root,1); (home/'sessions').mkdir(parents=True)
    session = home/'sessions/original.jsonl'
    session.write_text(json.dumps(dict(type='session_meta',payload=dict(id=THREAD,cwd=str(c.workspace(root,1)))))+'\n')
    work = c.workspace(root,1)
    (work/'work').mkdir(exist_ok=True)
    (work/'artifacts').mkdir(exist_ok=True)
    (work/'work/checkpoint').write_text('original checkpoint')
    (work/'artifacts/retained.txt').write_text('original scientific artifact')
    c.write(work/'work/original-call.json', dict(call_id='unchanged-original-call',status='unknown'))
    saved_paths = [root/'settings.json', root/'jobs/001.json', root/'host-started.json',
        root/'control-ledger/000001.json', session, work/'work/checkpoint',
        work/'artifacts/retained.txt', work/'work/original-call.json',
        *[record/name for name in ('native-intent.json','native.jsonl','usage.json',
            'runner-process.json','native-process.json','watchdog-process.json')]]
    if closed_clock:
        saved_paths.append(root/'control-ledger/000002.json')
    return root, {path:path.read_bytes() for path in saved_paths}


def test_cross_boot_timestamp_gap_keeps_recorded_consumption():
    first = dict(at_unix=100.,at_boottime=10.,boot_id='a')
    later = dict(at_unix=104.,at_boottime=16.,boot_id='a')
    restarted = dict(at_unix=124.,at_boottime=2.,boot_id='b')
    assert budget._duration(first,later) == 6  # Retain existing measured cost.
    assert budget._duration(later,restarted) == 20
    assert budget._duration(later,dict(restarted,at_unix=90.)) == 0


def test_cross_boot_snapshot_charges_open_interval_without_reset(tmp_path,monkeypatch):
    root, saved = interrupted_instance(tmp_path,monkeypatch)
    current = budget.clock_stamp()
    before = budget.snapshot(root, sample_stamp=current)
    assert before['consumed_seconds'] >= 10
    assert before['consumed_seconds'] == current['at_boottime']
    budget.transition(root,'advance','recover_original')
    after = budget.snapshot(root)
    assert after['consumed_seconds'] >= before['consumed_seconds']
    assert after['max_seconds'] == 120
    assert all(path.read_bytes()==data for path,data in saved.items())


@pytest.mark.parametrize('new_context', [False, True])
@pytest.mark.parametrize('legacy_source_home', [False, True])
def test_explicit_reentry_uses_frozen_home_and_retains_requested_context_selection(
        tmp_path, monkeypatch, new_context, legacy_source_home):
    root,saved=interrupted_instance(tmp_path,monkeypatch,output_only=True,closed_clock=True,
        legacy_source_home=legacy_source_home)
    first=execution.origin(root,1)
    home=tmp_path/'original-native-home';home.mkdir(exist_ok=True)
    sentinel=home/'sentinel';sentinel.write_text('public home fixture; no credentials')
    source=c.read(first/'native-intent.json')
    def unavailable(*args,**kwargs):
        raise continuation.ResumeUnavailable('worker_resume_metadata_unavailable')
    monkeypatch.setattr(continuation,'session',unavailable)
    launched=[];monkeypatch.setattr(runtime,'start',lambda *args:launched.append(args))
    original_ref=dict(path=str(first/'native-intent.json'))
    intent=continuation.reenter(root,1,explicit=True,expected_attempt=0,
        native_intent_ref=original_ref,new_context=new_context)
    successor=first/'continuations/001'
    assert intent['context_mode']=='new_context' and intent['recovery_new_context'] is new_context
    assert intent['native_home']==str(home) and intent['native_home_mode']=='retained'
    assert intent['native_profile']==source['native_profile']
    assert intent['budget_slice']['previous_tokens']==14
    assert intent['budget_slice']['previous_seconds']>0
    assert 'session' not in intent and execution.home(root,1,1)==home
    assert execution.validate_records(root,1)==[first,successor]
    continuation.reenter(root,1,explicit=True,expected_attempt=0,
        native_intent_ref=original_ref,new_context=new_context)
    assert launched==[(root,1,1)]
    with pytest.raises(continuation.ResumeUnavailable,match='source_changed'):
        continuation.reenter(root,1,explicit=True,expected_attempt=0,
            native_intent_ref=original_ref,new_context=not new_context)
    assert sentinel.read_text()=='public home fixture; no credentials'
    assert all(path.read_bytes()==data for path,data in saved.items())


def test_final_unknown_original_never_acquires_a_reentry(tmp_path,monkeypatch):
    root,_=interrupted_instance(tmp_path,monkeypatch,closed_clock=True,final=True)
    record=execution.origin(root,1)
    receipt=c.read(record/'runner-process.json')
    c.write(record/'runner-process.json',dict(receipt,task_ref=dict(path='/another/original.json')))
    assert runtime.node_state(root,1)=='unknown'
    grant=budget.final_a_barrier(root)
    before={path:path.read_bytes() for path in (record/'native-intent.json',record/'runner-process.json',record/'usage.json')}
    now=[0.]
    monkeypatch.setattr(native.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(native.time,'sleep',lambda seconds:now.__setitem__(0,now[0]+seconds))
    monkeypatch.setattr(runtime,'start',lambda *args:pytest.fail('Unknown original must not relaunch'))
    result=controller.run(root)
    assert result['status']=='closeout_native_unsealed',result
    assert budget.final_a_barrier(root)==grant
    assert all(path.read_bytes()==data for path,data in before.items())
    assert not (record/'continuations').exists() and not (root/'jobs/002.json').exists()


def test_saved_startup_successor_cannot_enter_supported_continuation_chain(tmp_path, monkeypatch):
    from scidiscovery.research_loop import native_usage
    accept_node = budget.accept_node
    def accept_original(root, job):
        anchor = accept_node(root, job)
        record = execution.origin(root, job['step'])
        intent = dict(step=job['step'], task_ref=c.record_ref(root/'jobs/001.json'),
            budget_slice=anchor, operator_interrupt_version=native.OPERATOR_INTERRUPT_VERSION,
            **profiles.binding(c.settings(root, job), job))
        c.write(record/'native-intent.json', intent)
        accepted_budget.accept_native(root, job['step'], record, intent)
        return anchor
    # Publish the exact original while the reboot fixture still owns its
    # launch clock; its later identity consumer must observe this acceptance.
    with monkeypatch.context() as fixture:
        fixture.setattr(budget, 'accept_node', accept_original)
        root, originals = interrupted_instance(tmp_path, monkeypatch)
    # Retain hook metadata for the fixture's actual original transcript. The
    # supported reentry path validates this binding and the original thread event.
    record = execution.origin(root, 1)
    home = execution.home(root, 1)
    session = native_usage.stream_binding(home/'sessions/original.jsonl')
    session_binding = dict(source='native_metadata_hooks', thread_id=THREAD,
        home=str(home), workspace=str(c.workspace(root, 1)),
        path=session['path'], identity=session['identity'], offset=session['size_bytes'])
    observation = record/'usage-observation.json'
    c.write(observation, dict(coverage='unknown', session_binding=session_binding))
    originals[observation] = observation.read_bytes()
    monkeypatch.setattr(runtime, 'start', lambda *args: None)
    retained = continuation.reenter(root, 1)
    assert retained['continuation_kind'] == 'reentry'
    assert retained['session'] == session_binding
    current = execution.record(root, 1)
    assert execution.validate_records(root, 1) == [record, current]
    intent = c.read(current / 'native-intent.json')
    intent['continuation_kind'] = 'startup_successor'
    c.write(current / 'native-intent.json', intent)
    with pytest.raises(ValueError, match='kind differs from its frozen policy'):
        execution.validate_records(root, 1)
    assert all(path.read_bytes() == value for path, value in originals.items())
