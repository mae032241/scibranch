"""End-to-end continuity tests for one-line CLI registration, reuse, memo, and B4 rework gates."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

from execution_fixtures import execution_registry
from test_cli_one_line_registration import trusted_local_launch
from test_mutable_run_inputs import fixed_code

from scidiscovery.research_loop import (
    accepted_budget,
    accepted_prefix,
    accepted_search,
    budget,
    budget_notice,
    candidate_nominations,
    candidate_refs,
    contracts as c,
    controller,
    delivery,
    delivery_review,
    experiment_client,
    experiments as e,
    handoff_state,
    history,
    native,
    originals,
    protocol,
    research_memory,
)


def _prepare_w_instance(tmp_path, *, max_seconds=3600, delivery_review_policy=None,
        history_observer=None):
    root = tmp_path / 'instance'
    objective = tmp_path / 'objective.md'
    objective.write_text('Minimize error and deliver a verified artifact.\n', encoding='utf-8')
    public_root = tmp_path / 'public'
    public_root.mkdir(exist_ok=True)
    controller.prepare(
        root,
        objective,
        public_root,
        [sys.executable],
        max_tokens=200_000,
        max_seconds=max_seconds,
        max_steps=10,
        model='fixture-model',
        reasoning_effort='medium',
        search_policy=None,
        experiment_mode='local',
        execution_config=dict(
            executor='local_execution:command',
            configuration=dict(run_argv=[sys.executable], max_seconds=60),
        ),
        delivery_review_policy=delivery_review_policy,
        history_observer=history_observer,
    )
    return root


@pytest.mark.parametrize('args', [
    ['register','--call-id','C001','--artifact','artifacts/model.tar'],
    ['memo','--kind','finding','--text','A clue','--ref','artifacts/notes.txt'],
    ['fetch','--source','/app/source.py','--to','code/source.py'],
    ['research-declare','--declare','base','--question','A question?'],
])
def test_paused_metadata_command_reports_pre_admission_refusal(tmp_path,capsys,execution_registry,args):
    root=_prepare_w_instance(tmp_path)
    job=c.build_job(root,1,'W',[])
    _,config,config_path=_bind_local_config(root,1,job)
    (root/'pause.request').touch()
    assert e.main(['--config',str(config_path),*args])==2
    response=json.loads(capsys.readouterr().out)
    assert response['status']=='review_required' and response['accepted'] is False
    assert not (Path(config['record_dir'])/'research.json').exists()


def _bind_local_config(root, step, job):
    work = c.workspace(root, step)
    record = c.host_record(work)
    record.mkdir(parents=True, exist_ok=True)
    intent = dict(step=step, task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
        **native.profiles.binding(c.settings(root), job))
    accepted_budget.accept_native(root, step, record, intent)
    config_path = work / 'work/experiment-config.json'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config = e.configure(root, step, 'local_execution:command',
        dict(run_argv=[sys.executable], max_seconds=60), config_path)
    return work, config, config_path


def _seal_w_step(root, step, payload):
    work = c.workspace(root, step)
    record = c.host_record(work)
    full = {
        'consultation_question': None,
        'implementation_selection': None,
        'mechanism_findings': None,
        'candidate_nominations': None,
        **payload,
    }
    c.write(record / 'science-output.json', full)
    c.write(record / 'usage.json', dict(input_tokens=7, cached_input_tokens=2, output_tokens=3))
    c.write(record / 'native-outcome.json', dict(
        returncode=0, stop_reason=None, native_started=False,
        usage=native.usage(root), raw_ref=c.file_ref(record / 'science-output.json'),
    ))
    return c.seal_result(root, step)


def _registered_nomination_original(tmp_path, capsys, monkeypatch, *, generation, reference,
        history_observer=None):
    from scidiscovery.research_loop import local_experiments, worker_execution_bridge as bridge

    root = _prepare_w_instance(tmp_path, history_observer=history_observer)
    job = c.build_job(root, 1, 'W', [])
    work, _, config_path = _bind_local_config(root, 1, job)
    experiment = work / 'experiments/baseline'
    experiment.mkdir(parents=True)
    script = work / 'code/baseline.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('from pathlib import Path\nPath("artifacts/model.bin").write_bytes(b"model")\n')

    def local_launch(body, accepted, command, cwd):
        target = local_experiments.artifact_directory(body, accepted['call_id'])
        target.mkdir(parents=True, exist_ok=True)
        link = Path(cwd) / 'artifacts'
        link.symlink_to(target)
        return command, cwd, lambda *args: link.unlink(missing_ok=True)

    token = bridge._LOCAL_LAUNCH.set(local_launch)
    try:
        assert e.main([
            '--config', str(config_path), 'run', '--experiment-dir', str(experiment),
            '--script', str(script), '--declare', 'baseline', '--question', 'Does it work?',
            '--register', 'artifacts/model.bin',
        ]) == 0
        launched = json.loads(capsys.readouterr().out)
    finally:
        bridge._LOCAL_LAUNCH.reset(token)
    assert launched['candidate_ids'] == ['W001-C001/artifacts/model.bin']
    canonical = f'local-001-{launched["call_id"]}-001'
    authored = launched['candidate_ids'][0] if reference == 'exact' else reference
    payload = dict(scientific_result='Baseline produced.', limitations=['One case.'],
        stage_intent='decision', candidate_nominations=dict(
            representatives=[dict(mechanism_ref='w001.baseline', candidate=authored, reason='Baseline')],
            extras=[], gaps=[]))

    # Freeze historical formats at their first publication, never by migrating
    # or rewriting an existing sealed original. This is the 2b909466 string
    # resolver: only prior candidates, with no current-call candidate lookup.
    def legacy_resolve(root, job, declaration, *, source=None, **options):
        value = deepcopy(declaration)
        for kind in ('representatives', 'extras'):
            for row in value[kind]:
                try:
                    row['candidate'] = candidate_refs.resolve_reference(root, job, row['candidate'], source=source)
                except ValueError:
                    row['candidate'] = None
        return value

    prepare_node = accepted_prefix.prepare_node

    def historical_prepare(root, job, value, seal, **options):
        # The publisher binds the complete prepared seal. Historical producers
        # omitted these fields before preparation as well as first publication.
        seal.pop('candidate_reference_version', None)
        seal.pop('result_sha256', None)
        seal.pop('raw_sha256', None)
        return prepare_node(root, job, value, seal, **options)

    with monkeypatch.context() as legacy:
        if generation == '2b909466':
            legacy.setattr(candidate_nominations, 'resolve', legacy_resolve)
        if generation != 'current':
            legacy.setattr(accepted_prefix, 'prepare_node', historical_prepare)
        _seal_w_step(root, 1, payload)
    return root, work, authored, canonical


@pytest.mark.parametrize('generation', ['2b909466', '15a28765', 'current'])
@pytest.mark.parametrize('reference', ['exact', 'W001-C001', 'C001'])
def test_same_w_nomination_seal_survives_both_validation_entrypoints_and_successor(
        tmp_path, capsys, monkeypatch, execution_registry, fixed_code, generation, reference):
    # fixed_code owns synthetic Git pins only while this fixture is active;
    # these originals are not claims of valid cross-process Git persistence.
    root, work, authored, canonical = _registered_nomination_original(
        tmp_path, capsys, monkeypatch, generation=generation, reference=reference)
    source = originals.node(root, 1)
    assert not source.inherited
    seal_path = originals.source_record(source, 'result-identity.json')
    seal = c.read(seal_path)
    result_path = originals.resolve_ref(source, seal['result_ref'])
    raw_path = originals.resolve_ref(source, seal['raw_ref'])
    result = c.read(result_path)
    expected = (authored if reference == 'C001' else None) if generation == '2b909466' else canonical
    assert result['candidate_nominations']['representatives'][0]['candidate'] == expected
    assert c.read(raw_path)['candidate_nominations']['representatives'][0]['candidate'] == authored
    if generation == 'current':
        assert seal['candidate_reference_version'] == 2
        assert isinstance(seal['result_sha256'], str)
    else:
        assert 'candidate_reference_version' not in seal
        assert 'result_sha256' not in seal
    saved = {path: path.read_bytes() for path in (seal_path, result_path, raw_path)}

    assert c.validate(work) == result
    assert c.validate_original(source) == result
    successor = c.build_job(root, 2, 'W', [1])
    assert successor['step'] == 2
    assert c.validate(work) == result
    assert c.validate_original(source) == result
    assert all(path.read_bytes() == contents for path, contents in saved.items())

    # Same-length semantic corruption must fail author/envelope checks rather
    # than being hidden behind the seal's ordinary byte-count comparison.
    corrupted = deepcopy(result)
    corrupted['candidate_nominations']['representatives'][0]['reason'] = 'Tampered'
    c.write(result_path, corrupted)
    assert result_path.stat().st_size == seal['result_ref']['size_bytes']
    for validate in (lambda: c.validate(work), lambda: c.validate_original(source)):
        with pytest.raises(ValueError, match='Result envelope differs from author science|Sealed result envelope changed'):
            validate()

    # A new handoff operation must refuse a corrupted choice before using it.
    # Restore every other field so rejection cannot depend on the reason edit.
    corrupted_choice = deepcopy(result)
    corrupted_choice['candidate_nominations']['representatives'][0]['candidate'] = (
        'C9' if expected is None else expected[:-1] + '9')
    c.write(result_path, corrupted_choice)
    assert result_path.stat().st_size == seal['result_ref']['size_bytes']
    assert handoff_state.current(root) is None
    with handoff_state.scope(root):
        with pytest.raises(ValueError, match='Result envelope differs from author science|Sealed result envelope changed'):
            handoff_state.source_facts(root, 1, head=accepted_budget.read(root))

    if generation == 'current':
        # A revision-marked current seal must never accept the older null/bare
        # interpretation. JSON whitespace preserves its exact saved byte count.
        downgraded = deepcopy(result)
        downgraded['candidate_nominations']['representatives'][0]['candidate'] = (
            authored if reference == 'C001' else None)
        c.write(result_path, downgraded)
        changed = result_path.read_bytes()
        result_path.write_bytes(changed + b' ' * (seal['result_ref']['size_bytes'] - len(changed)))
        assert result_path.stat().st_size == seal['result_ref']['size_bytes']
        for validate in (lambda: c.validate(work), lambda: c.validate_original(source)):
            with pytest.raises(ValueError, match='Result envelope differs from author science|Sealed result envelope changed'):
                validate()


def test_equal_size_historical_nomination_generations_require_a_complete_projection():
    import hashlib

    prior = 'local-001-0001-' + 'a' * 32 + '-001'
    call_id = '0001-' + 'b' * 32
    current = f'local-002-{call_id}-001'
    job = dict(step=2, role='W', worker_view_version=1, direct_refs=[],
        history=dict(candidate_references={prior: 'W001-C001/artifacts/model.bin'}))
    call = dict(call_id=call_id, scope=dict(step=2, role='W'), status='known_success',
        result_protocol=e.LOCAL_RESULT_PROTOCOL, completed=dict(retention='archived'),
        outputs=[dict(name='model.bin')], execution=dict(result=dict(status='available',
            metrics=[], outputs=[dict(path='artifacts/model.bin')],
            candidates=[dict(artifact='artifacts/model.bin')])))
    facts = dict(job=job, observation=dict(managed_calls=[call]))
    original = dict(candidate_nominations=dict(representatives=[], gaps=[], extras=[
        dict(candidate=reference, reason='Compare') for reference in (
            'W001-C001/artifacts/model.bin', 'W002-C001/artifacts/model.bin', 'C001')]))
    payloads = [candidate_refs.control_payload(job, original, source_facts=facts, version=version)
        for version in (1, 2)]
    choices = [[row['candidate'] for row in payload['candidate_nominations']['extras']]
        for payload in payloads]
    assert choices == [[prior, None, prior], [prior, current, None]]
    old, new = [c.result_projection(job, payload) for payload in payloads]
    size = len(c._projection_bytes(old))
    assert old != new and size == len(c._projection_bytes(new))
    seal = dict(result_ref=dict(size_bytes=size))  # Neither revision nor nominations snapshot.

    for saved, payload in zip((old, new), payloads):
        assert c._sealed_control(job, original, seal, saved, source_facts=facts) == payload

    # A size-preserving splice of recognized candidates is neither complete
    # historical interpretation and cannot bind W2's exact reference to W1.
    spliced = deepcopy(new)
    spliced['candidate_nominations']['extras'][1]['candidate'] = prior
    assert len(c._projection_bytes(spliced)) == size
    with pytest.raises(ValueError, match='Result envelope differs from author science'):
        c._sealed_control(job, original, seal, spliced, source_facts=facts)

    # Marked publications select only the current whole interpretation, even
    # when an old projection has exactly the same byte count and valid choices.
    marked = dict(seal, candidate_reference_version=2,
        result_sha256=hashlib.sha256(c._projection_bytes(new)).hexdigest())
    assert c._sealed_control(job, original, marked, new, source_facts=facts) == payloads[1]
    with pytest.raises(ValueError, match='Result envelope differs from author science'):
        c._sealed_control(job, original, marked, old, source_facts=facts)


def test_golden_one_line_register_nominate_memo_cross_step_reuse_and_final_a_and_anticollision(
        tmp_path, capsys, execution_registry, fixed_code):
    from scidiscovery.research_loop import local_experiments, worker_execution_bridge as bridge
    root = _prepare_w_instance(tmp_path)

    def local_launch(body, accepted, command, cwd):
        # Bind exp_dir/artifacts -> retained-experiments/<call_id>/outputs just like the host bridge.
        target = local_experiments.artifact_directory(body, accepted['call_id'])
        target.mkdir(parents=True, exist_ok=True)
        link = Path(cwd) / 'artifacts'
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target)
        return command, cwd, lambda *a: link.unlink(missing_ok=True)

    token = bridge._LOCAL_LAUNCH.set(local_launch)
    try:
        _run_golden_scenario(root, capsys)
    finally:
        bridge._LOCAL_LAUNCH.reset(token)


def _run_golden_scenario(root, capsys):
    # --- Step 1 (W1): one-line declare + run --register ---
    job1 = c.build_job(root, 1, 'W', [])
    work1, config1, config_path1 = _bind_local_config(root, 1, job1)
    exp_dir1 = work1 / 'experiments/run1'
    exp_dir1.mkdir(parents=True)
    script1 = work1 / 'code/train.py'
    script1.parent.mkdir(parents=True, exist_ok=True)
    script1.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"v1-model-bytes")\n',
        encoding='utf-8',
    )
    code = e.main([
        '--config', str(config_path1),
        'run',
        '--experiment-dir', str(exp_dir1),
        '--script', str(script1),
        '--declare', 'baseline',
        '--question', 'Does baseline produce a usable model?',
        '--register', 'artifacts/model.bin',
    ])
    assert code == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1['candidate_ids'] == ['W001-C001/artifacts/model.bin']
    ref1 = out1['candidate_ids'][0]

    # W1 passes the exact returned reference verbatim into `exp memo --ref`!
    memo_code = e.main([
        '--config', str(config_path1),
        'memo',
        '--kind', 'finding',
        '--text', 'Baseline model artifact produced cleanly',
        '--ref', ref1,
    ])
    assert memo_code == 0
    memo_out = json.loads(capsys.readouterr().out)
    assert memo_out['refs'] == [f'work/retained-experiments/{out1["call_id"]}/outputs/model.bin']

    # W1 passes the exact returned reference verbatim into `candidate_nominations`!
    w1_payload = dict(
        scientific_result='Baseline registered and verified.',
        limitations=['Single split only.'],
        stage_intent='handoff',
        candidate_nominations=dict(
            representatives=[dict(mechanism_ref='w001.baseline', candidate=ref1, reason='Baseline candidate')],
            extras=[],
            gaps=[],
        ),
    )
    _seal_w_step(root, 1, w1_payload)

    # Verify W1 nomination resolved to the exact canonical candidate (NOT None!)
    prefix1 = accepted_prefix.current(root)
    nav1 = accepted_prefix.navigation(root, prefix1)
    assert nav1['research']['candidate_memory']['clues'][0]['observed_fact'] == 'Baseline model artifact produced cleanly'
    resolved_noms1 = candidate_nominations.resolve(root, job1, w1_payload['candidate_nominations'])
    assert resolved_noms1['representatives'][0]['candidate'] == f'local-001-{out1["call_id"]}-001'

    # --- Step 2 (W2): cross-step reuse via exact ref1 in implementation_selection + anti-collision C001 ---
    job2 = c.build_job(root, 2, 'W', [1])
    work2, config2, config_path2 = _bind_local_config(root, 2, job2)
    exp_dir2 = work2 / 'experiments/run2'
    exp_dir2.mkdir(parents=True)
    script2 = work2 / 'code/train2.py'
    script2.parent.mkdir(parents=True, exist_ok=True)
    script2.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/model2.bin").write_bytes(b"v2-model-bytes")\n',
        encoding='utf-8',
    )
    code2 = e.main([
        '--config', str(config_path2),
        'run',
        '--experiment-dir', str(exp_dir2),
        '--script', str(script2),
        '--declare', 'v2',
        '--question', 'Does v2 produce a usable model?',
        '--register', 'artifacts/model2.bin',
    ])
    assert code2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2['candidate_ids'] == ['W002-C001/artifacts/model2.bin']

    # W2 selects W1's exact candidate ref in `implementation_selection` (managed experiments/<call>/outputs/ path!),
    # AND tests anti-collision: bare `C001` in `candidate_nominations` must NOT silently bind to W1 when both W1 & W2 have C001!
    w2_payload = dict(
        scientific_result='Reused W1 artifact and ran v2.',
        limitations=['Still needs full check.'],
        stage_intent='decision',
        implementation_selection=[ref1],
        candidate_nominations=dict(
            representatives=[dict(mechanism_ref='w001.baseline', candidate='C001', reason='Ambiguous bare handle')],
            extras=[],
            gaps=[],
        ),
    )
    _seal_w_step(root, 2, w2_payload)
    # Anti-collision check: bare C001 on W2 resolved to None (unresolved), NOT silently to W1!
    resolved_noms2 = candidate_nominations.resolve(root, job2, w2_payload['candidate_nominations'])
    assert resolved_noms2['representatives'][0]['candidate'] is None

    # Final A builds cleanly, carries W2's cross-step reuse of W1's managed output,
    # accepts exact ref1 & ref2, and rejects ambiguous bare C001 without crashing!
    job3 = c.build_job(root, 3, 'A', [1, 2], evidence_return=delivery_review.make('delivery_review', 2, 0))
    assert len(job3['selected_inputs']) == 1
    assert job3['selected_inputs'][0]['material']['path'].endswith(f'/experiments/{out1["call_id"]}/outputs/model.bin')
    assert candidate_refs.is_available(root, job3, ref1) is True
    assert candidate_refs.is_available(root, job3, 'W002-C001/artifacts/model2.bin') is True
    assert candidate_refs.is_available(root, job3, 'C001') is False


def test_memo_bare_handle_prefers_nonempty_stderr_when_stdout_is_empty(tmp_path):
    from test_cli_one_line_registration import _w_config
    _, config, _ = _w_config(tmp_path)
    call = Path(config['record_dir']) / 'calls/0001-fail'
    call.mkdir(parents=True)
    (call / 'execution-observation.json').write_text(json.dumps(dict(
        scientific_outputs=[
            dict(name='execution-logs/stdout.txt', size_bytes=0),
            dict(name='execution-logs/stderr.txt', size_bytes=128),
        ])))
    recorded = e.publish_memo(config, kind='negative', text='Solver crashed with traceback',
        applicability='coarse mesh', refs=['C001'])
    assert recorded['refs'] == ['work/retained-experiments/0001-fail/outputs/execution-logs/stderr.txt']


@pytest.mark.parametrize('flat_available', [False, True])
def test_memo_qualified_output_reference_binds_one_artifacts_envelope(tmp_path, flat_available):
    from test_cli_one_line_registration import _w_config
    _, config, _ = _w_config(tmp_path)
    call = Path(config['record_dir']) / 'calls/0001-output'
    call.mkdir(parents=True)
    names = ['artifacts/a.json'] + (['a.json'] if flat_available else [])
    (call / 'execution-observation.json').write_text(json.dumps(dict(
        scientific_outputs=[dict(name=name, size_bytes=4) for name in names])))
    arguments = dict(kind='finding', text='Flat output observed', refs=['W001-C001/artifacts/a.json'])
    if not flat_available:
        with pytest.raises(e.CallerError, match='exact output path from exp collect'):
            e.publish_memo(config, **arguments)
    else:
        recorded = e.publish_memo(config, **arguments)
        assert recorded['refs'] == ['work/retained-experiments/0001-output/outputs/a.json']

    # Bare shorthand retains its existing aliases and ambiguity behavior.
    shorthand = dict(kind='finding', text='Legacy shorthand', refs=['C001/artifacts/a.json'])
    if flat_available:
        with pytest.raises(e.CallerError, match='multiple retained outputs') as error:
            e.publish_memo(config, **shorthand)
        assert all('W001-C001/artifacts/'+name in str(error.value) for name in names)
    else:
        recorded = e.publish_memo(config, **shorthand)
        assert recorded['refs'] == ['work/retained-experiments/0001-output/outputs/artifacts/a.json']


@pytest.mark.parametrize('with_prior', [False, True])
def test_memo_delta_keeps_valid_siblings_and_prior_when_one_reference_is_missing(
        tmp_path, capsys, execution_registry, with_prior):
    root = _prepare_w_instance(tmp_path)
    prior_memory = None
    current_step = 2 if with_prior else 1
    for step in range(1, current_step + 1):
        job = c.build_job(root, step, 'W', [step - 1] if step > 1 else [])
        work, _, config_path = _bind_local_config(root, step, job)
        (work / 'artifacts').mkdir(exist_ok=True)
        (work / 'artifacts/observed.txt').write_text(f'Observed datum at step {step}')
        memos = [['--kind', 'finding', '--text', f'valid-{step}', '--ref', 'artifacts/observed.txt']]
        if step == current_step:
            memos.append(['--kind', 'finding', '--text', 'unsupported statement', '--ref', 'artifacts/missing.txt'])
        else:
            memos.extend([
                ['--kind', 'negative', '--text', 'Prior limited negative', '--applicability', 'coarse grid',
                    '--ref', 'artifacts/observed.txt'],
                ['--kind', 'next', '--text', 'Collect finer evidence', '--action', 'refine'],
            ])
            memos[0].extend(['--question', 'Does refinement help?'])
        for arguments in memos:
            assert e.main(['--config', str(config_path), 'memo', *arguments]) == 0
            assert json.loads(capsys.readouterr().out)['status'] == 'memo_recorded'
        _seal_w_step(root, step, dict(scientific_result='Observed fixture evidence.', limitations=[], stage_intent='handoff'))
        memory = accepted_prefix.navigation(root, accepted_prefix.current(root))['research']['candidate_memory']
        if step != current_step:
            prior_memory = deepcopy(memory)

    assert any(row.get('observed_fact') == f'valid-{current_step}' for row in memory['clues'])
    assert all(row.get('observed_fact') != 'unsupported statement' for row in memory['clues'])
    assert memory['diagnostics'] == [dict(pointer='/research_memory/clues/1', reason='evidence_original_unavailable')]
    assert not memory.get('update_diagnostics')
    assert memory['source']['source_step'] == current_step
    assert memory['source']['original'].endswith(f'/{current_step:03d}/memo-memory.json')
    if with_prior:
        assert prior_memory['clues'][0] in memory['clues']
        assert prior_memory['clues'][1] in memory['retained_negatives']
        assert memory['question'] == prior_memory['question']
        assert memory['next_step'] == prior_memory['next_step']
        assert memory['question_source']['source_step'] == 1
        assert memory['next_step_source']['source_step'] == 1
    else:
        assert len(memory['clues']) == 1

    memo_original = (accepted_prefix.visibility(root, accepted_prefix.current(root))
        / memory['source']['original'].removeprefix('inputs/history/'))
    authored = c.read(memo_original)['research_memory']
    assert authored['clues'][1]['observed_fact'] == 'unsupported statement'


def test_invalid_authored_snapshot_keeps_prior_memory_instead_of_becoming_a_delta():
    prior_source = dict(source_step=1, source_role='W', science='prior-science', original='prior-original')
    previous = dict(source=prior_source, question='Prior question', candidates=[], clues=[dict(
        observed_fact='Prior fact', evidence=[dict(ref='prior-evidence', relation='supports', note='prior')],
        source=dict(prior_source, pointer='/research_memory/clues/0'))])
    source = dict(source_step=2, source_role='W', science='new-science', original='new-original')
    payload = dict(research_memory=dict(question='Replacement question', clues=[
        dict(observed_fact='New fact', evidence=[dict(ref='available', relation='supports', note='new')]),
        dict(observed_fact='Unsupported fact', evidence=[dict(ref='missing', relation='supports', note='bad')]),
    ]))
    retained = research_memory.retain(dict(candidate_memory=previous),
        dict(role='W', research_strategy_version=3), payload, source=source,
        facts=dict(candidates={}, references={'available': 'public-evidence'}))
    assert retained['source'] == prior_source
    assert retained['question'] == previous['question']
    assert retained['clues'] == previous['clues']
    assert retained['update_source'] == source
    assert retained['update_diagnostics'] == [dict(pointer='/research_memory/clues/1', reason='evidence_original_unavailable')]


def test_memo_delta_preserves_current_step_negative_and_records_omitted_clues():
    prior_clues = [
        dict(observed_fact=f'fact-{i}', evidence=[dict(ref='inputs/history/nodes/g/001/artifacts/a.txt',
            relation='supports', note='n')], source=dict(original='inputs/history/nodes/g/001/memo-memory.json', pointer=f'/research_memory/clues/{i}'))
        for i in range(research_memory.MAX_MERGED_CLUES)
    ]
    previous = dict(source=dict(source_step=1, source_role='W', science='s', original='o'),
        question='Main Q', candidates=[], clues=prior_clues)
    neg = dict(limited_negative='Diverged on coarse grid', applicability='coarse grid',
        evidence=[dict(ref='inputs/history/nodes/g/002/artifacts/b.txt', relation='opposes', note='n')],
        source=dict(original='inputs/history/nodes/g/002/memo-memory.json', pointer='/research_memory/clues/0'))
    extra_findings = [
        dict(observed_fact=f'new-fact-{i}', evidence=[dict(ref='inputs/history/nodes/g/002/artifacts/b.txt',
            relation='supports', note='n')], source=dict(original='inputs/history/nodes/g/002/memo-memory.json', pointer=f'/research_memory/clues/{i+1}'))
        for i in range(5)
    ]
    result = dict(source=dict(source_step=2, source_role='W', science='s2', original='o2'),
        question='', candidates=[], clues=[neg, *extra_findings])
    research_memory._merge_memo_delta(previous, result)
    # Current-step limited_negative MUST survive even when non-negative clues exceed MAX_MERGED_CLUES!
    assert any(row.get('limited_negative') == 'Diverged on coarse grid' for row in result['clues'])
    assert len(result['clues']) == research_memory.MAX_MERGED_CLUES
    assert result['omitted_clues'] == 6
    preview = research_memory.preview(dict(scientific_result='ok', limitations=[]), memory=result, source=dict(path='s'))
    assert preview['omitted_clues'] == 6


def test_exact_alias_beats_short_handle_on_legacy_prefix_without_version_marker(tmp_path, monkeypatch):
    from test_scientific_guidance import prepare
    from test_history_handoff import finish

    root = prepare(tmp_path, None, research_strategy_version=3)
    finish(root, 1, 'W', [], files={'a.bin': 'a'})
    prefix = accepted_prefix.current(root)
    # Simulate an older fork prefix with no candidate-short-alias-version.json,
    # where an inherited candidate's exact public reference is 'W001-C001'.
    marker = root / accepted_prefix.MEMBERS / accepted_prefix._view_key(prefix) / 'candidate-short-alias-version.json'
    marker.unlink()
    accepted_prefix._write_once(
        accepted_prefix._key_file(root / accepted_prefix.MEMBERS / accepted_prefix._view_key(prefix) / 'candidate-aliases', 'W001-C001'),
        dict(candidate_id='origin-cand-1'),
    )
    row = dict(first_step=1, origin_identity=prefix['branch'], public_reference='W001-C001',
               observation=dict(id='origin-cand-1'))
    monkeypatch.setattr(accepted_budget, 'search_row', lambda r, name, **kw: row if name == accepted_search.key('candidate', 'origin-cand-1') else None)
    found = accepted_prefix.candidate(root, prefix, 'W001-C001')
    assert found['observation']['id'] == 'origin-cand-1'


def test_b4_rework_window_survives_final_normal_resume_and_rework_limit_notice_forbids_rework(tmp_path):
    # 1. Verify freeze_state & _lineage use latest direct parent (not step-1) across a FINAL step
    job2 = dict(
        step=2,
        role='A',
        research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 1, 0),
        delivery_review_state=dict(
            version=1,
            lineage_known=True,
            resume_research_used=0,
            max_resume_research=2,
            window=dict(seconds_remaining=1000.0, total_seconds=3600.0, rework_seconds=900.0),
        ),
    )
    job4 = dict(
        step=4,  # Step 3 was FINAL A; Step 4 W resumes directly from parents [1, 2]
        role='W',
        research_strategy_version=3,
        direct_refs=[dict(path='inputs/parents/001/conclusion.json'), dict(path='inputs/parents/002/conclusion.json')],
    )
    sources = {
        1: dict(job=dict(step=1, role='W', research_strategy_version=3, delivery_review_state=dict(version=1, lineage_known=True, resume_research_used=0, max_resume_research=2)), payload=dict()),
        2: dict(job=job2, payload=dict(next_action='resume_research')),
    }
    state4 = delivery_review.freeze_state(job4, sources=sources, selected=dict(rework_enabled=True), limits=None)
    assert state4['resume_research_used'] == 1
    assert state4['rework_window_seconds'] == 900.0
    assert delivery_review.rework_reason(dict(job4, delivery_review_state=state4), seconds_remaining=810.0) == 'delivery_review_rework_window'

    sources[2]['payload']['next_action'] = 'continue_w'
    correction_state = delivery_review.freeze_state(job4, sources=sources,
        selected=dict(rework_enabled=True), limits=None)
    assert correction_state['resume_research_used'] == 0
    assert correction_state['rework_window_seconds'] == 240.0
    correction = dict(job4, delivery_review_state=correction_state)
    assert delivery_review.rework_reason(correction, seconds_remaining=810.0) is None
    assert delivery_review.rework_reason(correction, seconds_remaining=240.0) is None
    assert delivery_review.rework_reason(correction, seconds_remaining=239.9) == 'delivery_review_rework_window'

    # 2. Verify budget_notice does NOT emit spurious Time budget risk on rework_limit,
    #    AND DOES narrow actions to deliver/finish when a real node/token soft target fires!
    job_limit = dict(
        step=5,
        role='A',
        research_strategy_version=3,
        evidence_return=delivery_review.make('delivery_review', 4, 0),
    )
    intent = dict(continuation_kind='ordinary')
    # No soft target + rework_limit (time_closed=False): no spurious time notice
    assert budget_notice.closeout_notice(
        job_limit, intent, dimension='time', target_reached=False, shared_reached=False,
        delivery_rework_closed=True, delivery_rework_time_closed=False, delivery_resume_closed=True,
    ) is None
    # Token soft target hit + rework_limit (closed=True): must forbid resume_research / continue_w!
    notice = budget_notice.closeout_notice(
        job_limit, intent, dimension='token', target_reached=True, shared_reached=False,
        delivery_rework_closed=True, delivery_rework_time_closed=False,
    )
    assert notice is not None
    assert 'resume_research' not in notice['text'] and 'continue_w' not in notice['text']
    assert 'exact deliver or reject all with finish' in notice['text']
