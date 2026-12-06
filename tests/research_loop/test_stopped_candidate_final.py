"""A final author can use exact completed calls without inventing a W conclusion."""
import hashlib
import json
from pathlib import Path
import shutil
import sys

import pytest

from execution_fixtures import execution_registry
from test_direct_delivery_final import publish
from test_local_result_contract import declaration
from test_worker_delivery import stopped_native
from scidiscovery.research_loop import (accepted_budget, budget, candidate_refs,
    contracts as c, continuation, controller, delivery, execution, experiments as e,
    generic_delivery, native, native_usage, runtime, shared_input_views, stopped_candidates,
    worker_execution_bridge as bridge)
from scidiscovery.research_loop.local_experiments import artifact_directory


def stopped_candidate(tmp_path, monkeypatch, *, fault=None, action='deliver', required_audit=False,
        stopped_attempt=None, followup=None, followup_observer=None, posthoc=False):
    """Produce real local calls and a W with no scientific output.

    The local callback is the existing explicit trusted fixture seam. It does
    not claim namespace isolation or scientific qualification.
    """
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Read retained original observations and preserve the unanswered scientific question.')
    target = tmp_path / 'delivered'
    target.mkdir()
    root = tmp_path / 'instance'
    start_clock = budget.clock_stamp()
    adapter = generic_delivery.descriptor(target)
    if required_audit:
        # Only the audit-gate test supplies this provider, at the existing leaf
        # seam. Its declared requirement must remain effective for stopped W.
        provider = tmp_path / 'audit-provider.py'
        provider.write_text('# Deterministic required-audit provider fixture.\n')
        adapter.update(adapter=str(provider), launcher_argv=[sys.executable, str(provider)], capabilities=['audit'])
    controller.prepare(root, objective, public, [sys.executable],
        max_tokens=100000, max_seconds=600, max_steps=8,
        wall_deadline=dict(boot_id=start_clock['boot_id'], at_boottime=start_clock['at_boottime'] + 600),
        model='fixture-no-model', reasoning_effort='high', search_policy=None,
        experiment_mode='local', selection_policy=dict(version=2),
        execution_config=dict(executor='local_execution:command',
            configuration=dict(run_argv=[sys.executable], max_seconds=10)),
        resume_policy=(dict(max_attempts=1, protocol='codex_exec_resume', usage_scope='turn',
            output_repair=True) if stopped_attempt is not None else None),
        node_budget_policy={role: dict(max_observed_tokens=1000, max_seconds=30) for role in 'HWAE'},
        candidate_audit_policy=dict(version=1) if required_audit else None,
        delivery_policy=dict(closeout_a=dict(max_observed_tokens=1000, max_seconds=30),
            inflight_tokens=100, cleanup_seconds=5, submit_seconds=20, confirm_seconds=10,
            adapter=adapter))
    job = c.build_job(root, 1, 'W', [])
    record = execution.origin(root, 1)
    intent = dict(step=1, task_ref=c.record_ref(root / 'jobs/001.json'),
        budget_slice=budget.accept_node(root, job))
    c.write(record / 'native-intent.json', intent)
    accepted_budget.accept_native(root, 1, record, intent)
    work = c.workspace(root, 1)
    config = e.configure(root, 1, 'local_execution:command',
        dict(run_argv=[sys.executable], max_seconds=10), work / 'work/experiment-config.json')
    experiment = work / 'experiments/retained'
    experiment.mkdir(parents=True)
    script = work / 'code/run.py'
    script.parent.mkdir(parents=True)
    declared = declaration()
    if fault == 'undeclared' or posthoc:
        declared.pop('candidates')
    script.write_text('import json,pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"exact completed experiment candidate")\n'
        'pathlib.Path("artifacts/result.json").write_text(' + repr(json.dumps(declared)) + ')\n')

    def trusted_callback(body, accepted, command, cwd):
        assert body == accepted['interface']['config_record']
        frozen = dict(body, execution_interface=accepted['interface'])
        assert e.Records(frozen).accepted(accepted['call_id']) == accepted
        # Simulate only the runtime artifact bind from the production launcher;
        # the backend still owns its detached output root and its exact seal.
        artifacts = Path(cwd) / 'artifacts'
        artifacts.symlink_to(artifact_directory(frozen, accepted['call_id']), target_is_directory=True)
        return command, cwd, lambda *args: artifacts.unlink()

    token = bridge._LOCAL_LAUNCH.set(trusted_callback)
    try:
        result = e.dispatch(config, script, new=True,
            command_options=dict(experiment_directory=str(experiment), arguments=[]), mechanism=dict(
                declarations=[dict(mechanism_ref='w001.m1', action='declare', exploration=False,
                    question='Does the retained implementation reproduce the public observation?')],
                mechanism_ref='w001.m1', experiment_question=dict(question='Run the declared check',
                    change_criterion='Revise the implementation if its output differs.')))
        selected_result = result
        selected_declared = declared
        selected_bytes = b'exact completed experiment candidate'
        if followup is not None:
            # A and B share the accepted W attempt and frozen executor. B is
            # a real local process; only the later outer W wall-stop is a
            # deterministic native fixture, as in the original helper.
            first_call = e.Records(config).directory(result['call_id'])
            first_originals = {path: path.read_bytes() for path in
                (first_call / 'accepted.json', first_call / 'completed.json',
                    first_call / 'execution-observation.json',
                    Path(next(row['path'] for row in result['outputs'] if row['name'] == 'model.bin')))}
            later_declared = declaration()
            later_declared['metrics'][0]['value'] = .75
            if followup == 'undeclared':
                later_declared.pop('candidates')
            later_script = work / 'code/followup.py'
            later_script.write_text('import json,pathlib,time\n'
                'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
                'pathlib.Path("artifacts/model.bin").write_bytes(b"later completed experiment candidate")\n'
                'pathlib.Path("artifacts/result.json").write_text(' + repr(json.dumps(later_declared)) + ')\n'
                'print("followup exploration started", flush=True)\n'
                + ('time.sleep(30)\n' if followup == 'timeout' else ''))
            later_experiment = work / 'experiments/followup'
            later_experiment.mkdir()
            followup_timeout = 2 if followup == 'timeout' else 10
            later = e.dispatch(config, later_script, parent=result['call_id'],
                change='Compare a later implementation with the retained baseline.',
                command_options=dict(experiment_directory=str(later_experiment), arguments=[], timeout_seconds=followup_timeout),
                mechanism=dict(mechanism_ref='w001.m1', experiment_question=dict(
                    question='Can the later implementation improve the declared observation?',
                    change_criterion='Prefer it only if the completed comparable observation improves.')))
            later_call = e.Records(config).directory(later['call_id'])
            assert later['call_id'] != result['call_id']
            assert len(e.Records(config).calls()) == 2
            assert all(path.read_bytes() == raw for path, raw in first_originals.items())
            assert 'followup exploration started' in (later_call / 'stdout.raw').read_text()
            terminal = c.read(later_call / 'terminal.json')
            assert terminal['call_id'] == later['call_id']
            assert terminal['cleanup_confirmed'] is True
            if followup == 'timeout':
                assert later['status'] == 'known_failed', json.dumps(later, indent=2)
                assert terminal['deadline_reached'] is True and terminal['timeout_seconds'] == followup_timeout
                assert e.local_process_error(terminal)['code'] == 'execution_time_limit'
            else:
                assert later['status'] == 'known_success', json.dumps(later, indent=2)
            if followup == 'success':
                selected_result, selected_declared = later, later_declared
                selected_bytes = b'later completed experiment candidate'
            if followup_observer is not None:
                followup_observer(dict(config=config, result=later, call=later_call, terminal=terminal))
    finally:
        bridge._LOCAL_LAUNCH.reset(token)
    fixture_clock = [budget.clock_stamp()]
    monkeypatch.setattr(budget, 'clock_stamp', lambda: dict(fixture_clock[0]))
    call = e.Records(config).directory(result['call_id'])
    if posthoc:
        before={path:path.read_bytes() for path in
            (call/'accepted.json',call/'completed.json',call/'execution-observation.json')}
        assert e.main(['--config',str(work/'work/experiment-config.json'),'register',
            '--call-id','C001','--artifact','artifacts/model.bin','--label','Post-hoc retained candidate',
            '--metric',declared['metrics'][0]['name']])==0
        assert all(path.read_bytes()==raw for path,raw in before.items())
    assert result['status'] == 'known_success', json.dumps(dict(result=result,
        stderr=(call / 'stderr.raw').read_text() if (call / 'stderr.raw').is_file() else 'missing'), indent=2)
    artifact = Path(next(row['path'] for row in result['outputs'] if row['name'] == 'model.bin'))
    selected_artifact = Path(next(row['path'] for row in selected_result['outputs'] if row['name'] == 'model.bin'))
    selected_reference = ('W001-C002/artifacts/model.bin' if followup == 'success'
        else 'W001-C001/artifacts/model.bin')
    if fault == 'unverified':
        (call / 'execution-observation.json').unlink()
    elif fault == 'missing':
        artifact.unlink()
    meter = dict(input_tokens=7, cached_input_tokens=2, output_tokens=3)
    c.write(record / 'usage.json', meter)
    c.write(record / 'usage-observation.json', dict(source='fixture_terminal', coverage='terminal', tokens=meter))
    c.write(record / 'native-outcome.json', dict(returncode=-15, stop_reason='wall_limit',
        terminal_observed=False, native_started=True, cleanup='observed_group_cleaned',
        usage=native.usage(root)))
    stopped_native(root, record, step=1)
    if stopped_attempt is not None:
        # The first accepted turn completed its experiment but lost its W
        # response. Admit an actual bounded output repair before wall expiry;
        # that successor never creates an experiment configuration or call.
        original = c.read(record / 'native-outcome.json')
        stream = record / 'native.jsonl'
        stream.write_text(json.dumps(dict(type='turn.completed', usage=meter)) + '\n')
        original.update(returncode=0, stop_reason=None, terminal_observed=True, output_status='missing',
            native_activity_observed=True, native_stream=native_usage.stream_binding(stream),
            budget_slice=dict(budget.node_report(root, job, intent, meter), usage_observed=True))
        c.write(record / 'native-outcome.json', original)
        accepted_budget.accept_terminal(root, 1, record, meter=meter, unknown=False)
        if stopped_attempt != 'continuation_wall':
            request = continuation.output_request(root, 1, record, inventory=None)
            current = record / 'continuations/001'
            repair = dict(step=1, attempt=1, task_ref=intent['task_ref'],
                root_intent_ref=c.record_ref(record / 'native-intent.json'), previous=execution.proof(record),
                continuation_kind='repair', context_mode='same_session', output_repair=request,
                budget_slice=budget.accept_continuation(root, job, [record], output_repair=request))
            c.write(current / 'native-intent.json', repair)
            accepted_budget.accept_native(root, 1, current, repair)
            if stopped_attempt == 'prelaunch_wall':
                c.write(current / 'usage.json', dict(input_tokens=0, cached_input_tokens=0, output_tokens=0))
                c.write(current / 'native-outcome.json', dict(returncode=None, stop_reason='wall_limit',
                    native_started=False, usage=native.usage(root), thread_id=None,
                    limitation='Budget stopped the original intent before native submission.'))
            else:
                c.write(current / 'usage.json', meter)
                c.write(current / 'usage-observation.json', dict(source='fixture_terminal', coverage='terminal', tokens=meter))
                c.write(current / 'native-outcome.json', dict(returncode=-15, stop_reason=stopped_attempt,
                    terminal_observed=False, native_started=True, cleanup='observed_group_cleaned',
                    usage=native.usage(root)))
                stopped_native(root, current, step=1)
    c.write(root / 'host-started.json', budget.clock_stamp())
    stamp = fixture_clock[0]
    fixture_clock[0] = dict(stamp, at_unix=stamp['at_unix'] + 1000, at_boottime=stamp['at_boottime'] + 1000)
    assert budget.snapshot(root)['seconds_remaining'] == 0
    monkeypatch.setattr(runtime, 'node_state', lambda *args: 'terminal')
    launches = []

    def final_author(root, step):
        final = c.read_job(root / 'jobs' / f'{step:03d}.json')
        assert step == 2 and final['role'] == 'A' and final['final_only']
        assert budget.closeout_state(root)['begin']['stopped_original']['step'] == 1
        # The author consumes the normal frozen public task and its exact files.
        c._validate_inputs(root, c.workspace(root, step), final)
        task = c.read(c.workspace(root, step) / 'science-task.json')
        assert task['role'] == 'A'
        launches.append(step)
        candidate = f'local-001-{selected_result["call_id"]}-001' if fault is None else None
        if candidate is not None:
            assert candidate_refs.is_available(root, final, candidate)
            assert candidate_refs.public_reference(root, final, candidate) == selected_reference
            visible = task['closeout']['stopped_worker']
            assert len(visible['candidates']) == (2 if followup == 'success' else 1)
            choice = next(row for row in visible['candidates'] if row['candidate'] == selected_reference)
            assert visible['source'] == 'W001'
            assert choice['artifact_path'].startswith('inputs/stopped-worker/')
            assert choice['result_path'].endswith('/artifacts/result.json')
            assert 'completed.json' not in json.dumps(visible)
            source = next(row for row in final['stopped_candidates']['items'] if row['candidate_id'] == candidate)
            assert Path(source['objects']['artifact']['path']).read_bytes() == selected_bytes
            assert any(row['candidate_id'] == candidate for row in final['delivery_sources']['items'])
        else:
            assert final.get('stopped_candidates', {}).get('candidates', []) == []
            assert final.get('delivery_sources', {}).get('items', []) == []
        chosen_action = action if candidate is not None else 'finish'
        recommendation = ('C001' if posthoc else selected_reference) if candidate is not None and chosen_action == 'deliver' else None
        publish(root, final, action=chosen_action, recommendation=recommendation)
        if candidate is not None:
            # Use the real namespace producer to resolve both public locators.
            # Mountpoint holders alone are not evidence that A can read bytes.
            mounts = shared_input_views.load_mount_facts(root, final, c.workspace(root, step), include_skills=False)
            artifact_source = mounts['mappings'][str(c.workspace(root, step) / choice['artifact_path'])]
            result_source = mounts['mappings'][str(c.workspace(root, step) / choice['result_path'])]
            assert artifact_source.samefile(selected_artifact)
            assert artifact_source.read_bytes() == selected_bytes
            assert c.read(result_source) == selected_declared
            stopped_inputs = [row for row in final['history']['inputs'] if row.get('kind') == 'stopped_experiment_original']
            assert {row['path'] for row in stopped_inputs} == {
                row[key] for row in visible['candidates'] for key in ('artifact_path', 'result_path')}
            assert all(not row['path'].endswith(('accepted.json', 'completed.json')) for row in stopped_inputs)
        return c.read(record.parent / '002/result-identity.json')

    monkeypatch.setattr(native, 'execute_native', final_author)
    monkeypatch.setattr(runtime, 'start', lambda *args, **kwargs:
        pytest.fail('Stopped W must never be relaunched'))
    return root, record, call, target, launches, artifact


def fixture_transport(monkeypatch, target, expected):
    # Keep source-resolution, staging, qualification and action paths runnable
    # without namespaces. Only delivery transport is a deterministic fixture.
    def exact_leaf(spec, request, seconds, **kwargs):
        assert request['phase'] in {'promote', 'confirm'} and seconds > 0
        assert request['context']['kind'] == 'managed_local_result'
        assert request['object_refs']['artifact'] == request['artifact_ref']
        assert Path(request['artifact_ref']['path']).read_bytes() == expected
        destination = target / request['operation_id']
        if request['phase'] == 'promote':
            destination.mkdir()
            (destination / 'artifact').write_bytes(Path(request['artifact_ref']['path']).read_bytes())
            c.write(destination / 'manifest.json', dict(qualification='Fixture transport only; no scientific qualification.'))
        assert (destination / 'artifact').read_bytes() == expected
        return dict(operation_id=request['operation_id'], candidate_id=request['candidate_id'],
            artifact_ref=request['artifact_ref'], status='confirmed', note='deterministic_fixture_transport')
    monkeypatch.setattr(delivery, '_call', exact_leaf)


@pytest.mark.process_e2e
def test_final_a_delivers_posthoc_registered_stopped_original_via_short_reference(
        tmp_path,monkeypatch,execution_registry):
    root,record,call,target,launches,artifact=stopped_candidate(tmp_path,monkeypatch,posthoc=True)
    registration,=e.call_registrations(call,call_id=call.name,scope=c.read(call/'accepted.json')['scope'])
    raw=registration['path'].read_bytes()
    fixture_transport(monkeypatch,target,b'exact completed experiment candidate')
    result=controller.run(root)
    assert result['status']=='delivery_confirmed',json.dumps(result,indent=2)
    final=c.read_job(root/'jobs/002.json')
    source=final['stopped_candidates']['items'][0]
    assert Path(source['registration']['path']).samefile(registration['path'])
    assert c.validate(c.workspace(root,2))['candidate_recommendation']==source['candidate_id']
    assert launches==[2] and not (record/'result-identity.json').exists()
    assert registration['path'].read_bytes()==raw


@pytest.mark.process_e2e
@pytest.mark.parametrize('transport', ['fixture', 'isolated'])
def test_final_a_delivers_declared_collected_candidate_without_w_final_output(tmp_path, monkeypatch, execution_registry, transport):
    if transport == 'isolated' and shutil.which('bwrap') is None:
        pytest.skip('Actual built-in directory adapter isolation required')
    root, record, call, target, launches, artifact = stopped_candidate(tmp_path, monkeypatch)
    if transport == 'fixture':
        fixture_transport(monkeypatch, target, b'exact completed experiment candidate')
    originals = {path: path.read_bytes() for path in (root / 'settings.json', root / 'jobs/001.json',
        record / 'native-intent.json', record / 'native-outcome.json', call / 'accepted.json',
        call / 'completed.json', call / 'execution-observation.json', artifact)}
    result = controller.run(root)
    assert result['status'] == 'delivery_confirmed', json.dumps(result, indent=2)
    final = c.read(root / 'jobs/002.json')
    assert c.validate(c.workspace(root, 2))['next_action'] == 'deliver'
    assert final['history']['prefix']['cutoff'] == 0
    assert not any(ref['path'] == 'inputs/parents/001/conclusion.json' for ref in final['direct_refs'])
    actions = budget.closeout_state(root)['actions']
    assert [row['intent']['action_kind'] for row in actions] == ['submit', 'confirm']
    selected = actions[0]['intent']['binding']['source']
    assert selected['audit_required'] is False
    assert selected['context']['kind'] == 'managed_local_result'
    destination = target / actions[0]['intent']['operation_id']
    assert (destination / 'artifact').read_bytes() == b'exact completed experiment candidate'
    assert 'no scientific' in c.read(destination / 'manifest.json')['qualification']
    assert launches == [2]
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    for name in ('science-output.json', 'result-identity.json', 'stage-end.json'):
        assert not (record / name).exists()
    assert not (record / 'continuations').exists() and not (root / 'jobs/003.json').exists()
    assert controller.run(root)['status'] == 'delivery_confirmed'
    assert launches == [2] and budget.closeout_state(root)['actions'] == actions


@pytest.mark.process_e2e
@pytest.mark.parametrize('followup', ['timeout', 'success', 'undeclared'])
def test_final_a_preserves_baseline_identity_after_actual_followup_process(
        tmp_path, monkeypatch, execution_registry, followup):
    """Real A/B execution and B timeout; outer W wall-stop remains a fixture."""
    later = {}
    root, record, call, target, launches, artifact = stopped_candidate(tmp_path, monkeypatch,
        followup=followup, followup_observer=later.update)
    assert c.read(call / 'accepted.json')['native_attempt'] == c.read(later['call'] / 'accepted.json')['native_attempt']
    assert c.read(call / 'completed.json')['status'] == 'known_success'
    assert c.read(later['call'] / 'completed.json')['status'] == later['result']['status']
    # Hash the exact registered originals before the controller admits Final A.
    originals = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in
        (call / 'accepted.json', call / 'completed.json', call / 'execution-observation.json', artifact,
            later['call'] / 'accepted.json', later['call'] / 'completed.json', later['call'] / 'terminal.json')}
    expected = (b'later completed experiment candidate' if followup == 'success'
        else b'exact completed experiment candidate')
    fixture_transport(monkeypatch, target, expected)
    result = controller.run(root)
    assert result['status'] == 'delivery_confirmed', json.dumps(result, indent=2)
    final = c.read_job(root / 'jobs/002.json')
    candidates = final['stopped_candidates']['candidates']
    assert candidates[0]['call_id'] == call.name
    assert candidates[0]['candidate_id'] == f'local-001-{call.name}-001'
    assert candidates[0]['reference'] == 'W001-C001/artifacts/model.bin'
    if followup == 'success':
        assert [(row['call_id'], row['metric']) for row in candidates] == [(call.name, .5), (later['call'].name, .75)]
        assert candidates[-1]['reference'] == 'W001-C002/artifacts/model.bin'
    else:
        assert len(candidates) == 1
    assert c.validate(c.workspace(root, 2))['candidate_recommendation'] == candidates[-1]['candidate_id']
    actions = budget.closeout_state(root)['actions']
    selected = actions[0]['intent']['binding']['source']
    assert selected['candidate_id'] == candidates[-1]['candidate_id']
    assert (target / actions[0]['intent']['operation_id'] / 'artifact').read_bytes() == expected
    assert launches == [2] and not (record / 'science-output.json').exists()
    assert all(hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in originals.items())
    assert controller.run(root)['status'] == 'delivery_confirmed'
    assert len(e.Records(later['config']).calls()) == 2
    assert launches == [2] and budget.closeout_state(root)['actions'] == actions


@pytest.mark.process_e2e
@pytest.mark.parametrize('fault', ['missing', 'unverified', 'undeclared'])
def test_stopped_worker_artifacts_never_invent_an_available_candidate(tmp_path, monkeypatch, execution_registry, fault):
    root, record, _, target, launches, _ = stopped_candidate(tmp_path, monkeypatch, fault=fault)
    result = controller.run(root)
    if fault == 'missing':
        assert result['status'] == 'native_outcome_unsealed', json.dumps(result, indent=2)
        assert result['reason'] == 'Original execution lost its verified completion; preserved without replay'
        assert launches == [] and not (root / 'jobs/002.json').exists()
    else:
        assert result['status'] == 'final_a_completed', json.dumps(result, indent=2)
        assert c.validate(c.workspace(root, 2))['candidate_recommendation'] is None
        assert launches == [2]
    assert budget.closeout_state(root)['actions'] == [] and list(target.iterdir()) == []
    for name in ('science-output.json', 'result-identity.json', 'stage-end.json'):
        assert not (record / name).exists()
    assert not (record / 'continuations').exists() and not (root / 'jobs/003.json').exists()


@pytest.mark.process_e2e
def test_final_a_may_decline_stopped_workers_available_candidate(tmp_path, monkeypatch, execution_registry):
    root, record, _, target, launches, _ = stopped_candidate(tmp_path, monkeypatch, action='finish')
    result = controller.run(root)
    assert result['status'] == 'final_a_completed', json.dumps(result, indent=2)
    final = c.read_job(root / 'jobs/002.json')
    assert len(final['stopped_candidates']['candidates']) == 1
    assert c.validate(c.workspace(root, 2))['candidate_recommendation'] is None
    assert budget.closeout_state(root)['actions'] == [] and list(target.iterdir()) == []
    assert launches == [2] and not (record / 'result-identity.json').exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('stopped_attempt', ['wall_limit', 'prelaunch_wall'])
def test_final_a_retains_prior_attempt_candidate_when_wall_stops_repair_without_config(
        tmp_path, monkeypatch, execution_registry, stopped_attempt):
    root, record, call, target, launches, artifact = stopped_candidate(
        tmp_path, monkeypatch, action='finish', stopped_attempt=stopped_attempt)
    current = record / 'continuations/001'
    assert not (current / 'experiment-config.json').exists()
    originals = {path: path.read_bytes() for path in (record / 'native-intent.json',
        record / 'native-outcome.json', current / 'native-intent.json', current / 'native-outcome.json',
        call / 'accepted.json', call / 'completed.json', artifact)}
    result = controller.run(root)
    assert result['status'] == 'final_a_completed', json.dumps(result, indent=2)
    final = c.read_job(root / 'jobs/002.json')
    assert len(final['stopped_candidates']['candidates']) == 1
    assert final['stopped_candidates']['candidates'][0]['reference'] == 'W001-C001/artifacts/model.bin'
    assert launches == [2] and budget.closeout_state(root)['actions'] == []
    assert list(target.iterdir()) == []
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    assert controller.run(root)['status'] == 'final_a_completed' and launches == [2]
    assert not (record / 'result-identity.json').exists() and not (root / 'jobs/003.json').exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('reason', ['token_limit', 'closeout_protected_time_limit', 'node_slice_time_limit'])
def test_stopped_candidate_handoff_keeps_non_wall_stop_excluded_despite_expired_wall(
        tmp_path, monkeypatch, execution_registry, reason):
    root, record, _, _, launches, _ = stopped_candidate(tmp_path, monkeypatch)
    outcome = c.read(record / 'native-outcome.json')
    c.write(record / 'native-outcome.json', dict(outcome, stop_reason=reason))
    stopped = budget.stopped_report_original(root, 1)
    assert budget.snapshot(root)['seconds_remaining'] == 0
    assert stopped_candidates.freeze_for_final(root, 2, stopped, context=None) is None
    assert launches == [] and not (root / 'host-delivery/stopped-candidates/002.json').exists()


@pytest.mark.process_e2e
@pytest.mark.parametrize('reason', ['wall_limit', 'worker_resume_budget_unavailable'])
def test_stopped_candidate_handoff_uses_exact_continuation_admission_refusal(
        tmp_path, monkeypatch, execution_registry, reason):
    root, record, _, _, launches, artifact = stopped_candidate(
        tmp_path, monkeypatch, stopped_attempt='continuation_wall')
    assert not (record / 'continuations').exists()
    originals = {path: path.read_bytes() for path in (record / 'native-intent.json',
        record / 'native-outcome.json', artifact)}
    stopped = budget.stopped_report_original(root, 1, continuation_reason=reason)
    assert stopped['continuation_stop']['reason'] == reason
    assert stopped['continuation_stop']['source_attempt'] == 0
    bundle = stopped_candidates.freeze_for_final(root, 2, stopped, context=None)
    if reason == 'wall_limit':
        assert len(bundle['candidates']) == 1
        assert bundle['candidates'][0]['reference'] == 'W001-C001/artifacts/model.bin'
        assert Path(bundle['items'][0]['objects']['artifact']['path']).samefile(artifact)
    else:
        assert bundle is None
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    assert launches == [] and not (record / 'continuations').exists()


@pytest.mark.process_e2e
def test_stopped_worker_source_does_not_bypass_required_delivery_audit(tmp_path, monkeypatch, execution_registry):
    root, record, _, target, launches, artifact = stopped_candidate(tmp_path, monkeypatch, required_audit=True)
    phases = []
    def reject(spec, request, seconds, **kwargs):
        phases.append(request['phase'])
        assert request['phase'] == 'audit' and seconds > 0
        assert Path(request['artifact_ref']['path']).samefile(artifact)
        return dict(operation_id=request['operation_id'], candidate_id=request['candidate_id'],
            artifact_ref=request['artifact_ref'], status='rejected', note='fixture_audit_rejection')
    monkeypatch.setattr(delivery, '_call', reject)
    result = controller.run(root)
    assert result['status'] == 'delivery_rejected', json.dumps(result, indent=2)
    actions = budget.closeout_state(root)['actions']
    assert len(actions) == 1 and actions[0]['intent']['binding']['source']['audit_required'] is True
    assert actions[0]['outcome']['result']['failure_phase'] == 'audit'
    assert phases == ['audit'] and list(target.iterdir()) == []
    assert controller.run(root)['status'] == 'delivery_rejected'
    assert phases == ['audit'] and launches == [2]
    assert not (record / 'result-identity.json').exists() and not (root / 'jobs/003.json').exists()
