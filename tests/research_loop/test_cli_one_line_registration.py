"""One-line CLI mechanism and candidate registration without boilerplate JSON files."""
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from execution_fixtures import execution_registry
from scidiscovery.research_loop import (
    contracts as c,
    experiments as e,
    generic_results,
    local_experiments,
    protocol,
    worker_execution_bridge as bridge,
    worker_research,
)
from scidiscovery.research_loop.local_experiments import LocalExecution


@pytest.fixture
def trusted_local_launch():
    def trusted_callback(body, accepted, command, cwd):
        return command, cwd, None
    token = bridge._LOCAL_LAUNCH.set(trusted_callback)
    try:
        yield
    finally:
        bridge._LOCAL_LAUNCH.reset(token)


def _w_config(tmp_path, *, step=1):
    work = tmp_path / 'work'
    (work / 'code').mkdir(parents=True, exist_ok=True)
    (work / 'work').mkdir(parents=True, exist_ok=True)
    record_dir = tmp_path / 'records'
    config_path = tmp_path / 'experiment-config.json'
    config = e.freeze(
        dict(
            admission=dict(version=1, mode='hard'),
            record_dir=str(record_dir),
            research_strategy_version=3,
            worker_research_goal_id='one-line-fixture',
            breadth=None,
            run_argv=[sys.executable],
            max_seconds=30,
            scope=dict(
                step=step,
                role='W',
                job_ref=dict(path=str(tmp_path / 'jobs' / f'{step:03d}.json')),
                execution_key=dict(path=str(tmp_path / 'native-evidence' / f'{step:03d}' / 'native-intent.json')),
                mechanism_ref=None,
                handoff_protocol=protocol.CURRENT,
            ),
        ),
        'local_execution:command',
        path=config_path,
    )
    config_path.write_text(json.dumps(config), encoding='utf-8')
    return work, config, config_path


def test_bridge_preserves_one_line_registration_and_declaration_flags(tmp_path):
    work = tmp_path / 'task'
    (work / 'code').mkdir(parents=True)
    script = work / 'code/run.py'
    script.write_text('print("ok")\n', encoding='utf-8')
    argv = [
        'run',
        '--script', 'code/run.py',
        '--declare', 'baseline',
        '--question', 'Check baseline speed',
        '--criterion', 'Iterate if slower than reference',
        '--exploration',
        '--retain', 'artifacts/report.json',
        '--register', 'artifacts/model.tar',
        '--candidate-label=Baseline v1',
        '--metric', 'loss=0.125',
        '--metric=acc=0.95',
    ]
    parsed = bridge._arguments(argv, work)
    assert parsed[parsed.index('--register') + 1] == 'artifacts/model.tar'
    assert parsed[parsed.index('--retain') + 1] == 'artifacts/report.json'
    assert parsed[parsed.index('--declare') + 1] == 'baseline'
    assert '--exploration' in parsed
    assert '--candidate-label=Baseline v1' in parsed
    assert '--metric=acc=0.95' in parsed


@pytest.mark.parametrize('kwargs,match', [
    (dict(registers=['../escape.bin'], retains=[], metrics=[], label=None), 'artifacts/<path>'),
    (dict(registers=['artifacts/result.json'], retains=[], metrics=[], label=None), 'artifacts/result.json'),
    (dict(registers=['artifacts/a.bin', 'artifacts/a.bin'], retains=[], metrics=[], label=None), 'Duplicate --register'),
    (dict(registers=[], retains=['artifacts/a.bin'], metrics=[], label='Only label'), 'exactly one --register'),
    (dict(registers=['artifacts/a.bin', 'artifacts/b.bin'], retains=[], metrics=[], label='Two'), 'exactly one --register'),
    (dict(registers=['artifacts/a.bin'], retains=[], metrics=['badmetric'], label=None), 'NAME=VALUE'),
    (dict(registers=['artifacts/a.bin'], retains=[], metrics=['x=nan'], label=None), 'finite numeric'),
    (dict(registers=['artifacts/a.bin'], retains=[], metrics=['x=1', 'x=2'], label=None), 'Duplicate --metric'),
])
def test_cli_result_declaration_rejects_invalid_inputs(kwargs, match):
    with pytest.raises(e.CallerError, match=match):
        e._build_cli_result_declaration(**kwargs)


def test_cli_research_request_auto_prefixes_and_validates(tmp_path, execution_registry):
    _, config, _ = _w_config(tmp_path, step=3)
    built = e._build_cli_research_request(
        config, declare='fast_mg', question='Test multigrid setup', criterion='Keep if 2x faster', exploration=True
    )
    assert built['mechanism_ref'] == 'w003.fast_mg'
    assert built['declarations'] == [dict(
        action='declare', mechanism_ref='w003.fast_mg', question='Test multigrid setup', exploration=True
    )]
    assert built['experiment_question'] == dict(question='Test multigrid setup', change_criterion='Keep if 2x faster')

    # Without --criterion, declaration-only batch is still valid for one-line start.
    short = e._build_cli_research_request(config, declare='probe', question='Profile hotspots')
    assert short == dict(
        declarations=[dict(action='declare', mechanism_ref='w003.probe', question='Profile hotspots')],
        mechanism_ref='w003.probe',
    )

    # Updating an existing mechanism requires both --question and --criterion.
    updated = e._build_cli_research_request(
        config, mechanism='w003.fast_mg', question='Check 16 sources', criterion='Pass below 40s'
    )
    assert updated == dict(
        mechanism_ref='w003.fast_mg',
        experiment_question=dict(question='Check 16 sources', change_criterion='Pass below 40s'),
    )

    with pytest.raises(e.CallerError, match='--question'):
        e._build_cli_research_request(config, declare='fast_mg')
    with pytest.raises(e.CallerError, match='both --question and --criterion'):
        e._build_cli_research_request(config, mechanism='w003.fast_mg', question='Missing criterion')


def test_one_line_run_declares_mechanism_and_registers_candidate_without_json_files(
        tmp_path, monkeypatch, capsys, execution_registry, trusted_local_launch):
    work, config, config_path = _w_config(tmp_path, step=1)
    exp_dir = work / 'code'
    script = exp_dir / 'train.py'
    script.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"candidate-bytes-v1")\n'
        'pathlib.Path("artifacts/notes.txt").write_text("diagnostic", encoding="utf-8")\n',
        encoding='utf-8',
    )
    code = e.main([
        '--config', str(config_path),
        'run',
        '--experiment-dir', str(exp_dir),
        '--script', str(script),
        '--declare', 'baseline',
        '--question', 'Build runnable baseline',
        '--criterion', 'Keep if public checks pass',
        '--register', 'artifacts/model.bin',
        '--retain', 'artifacts/notes.txt',
        '--candidate-label', 'Baseline v1',
        '--metric', 'score=0.91',
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['status'] == 'known_success'
    assert payload['candidate_ids'] == [f"local-001-{payload['call_id']}-001"]
    assert payload['result']['status'] == 'available'
    assert payload['result']['metrics'] == [dict(name='score', value=0.91)]
    assert payload['result']['metric_sources'] == [dict(name='score', source='cli_declared')]
    live=json.loads((Path(config['record_dir'])/'live-status.json').read_text(encoding='utf-8'))
    assert live['calls'][payload['call_id']]['display']['metrics'] == [
        dict(name='score',value=0.91,unit=None,source='cli_declared')]
    assert [row['path'] for row in payload['result']['outputs']] == ['artifacts/notes.txt', 'artifacts/model.bin']
    assert payload['result']['candidates'] == [dict(artifact='artifacts/model.bin', label='Baseline v1')]
    assert not (work / 'work/research.json').exists()

    # Mechanism w001.baseline is persisted in immutable research state and reusable on follow-up runs.
    state = worker_research.load(config)
    assert 'w001.baseline' in state['mechanisms']
    assert state['mechanisms']['w001.baseline']['status'] == 'active'

    # Follow-up run updates question in one line and retains an output WITHOUT registering a candidate.
    script2 = exp_dir / 'check.py'
    script2.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/profile.txt").write_text("profile", encoding="utf-8")\n',
        encoding='utf-8',
    )
    code2 = e.main([
        '--config', str(config_path),
        'run',
        '--experiment-dir', str(exp_dir),
        '--script', str(script2),
        '--mechanism', 'w001.baseline',
        '--question', 'Profile runtime hotspots',
        '--criterion', 'Optimize top bottleneck if >50% of runtime',
        '--retain', 'artifacts/profile.txt',
    ])
    assert code2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2['status'] == 'known_success'
    assert payload2.get('candidate_ids', []) == []
    assert payload2['result']['outputs'] == [dict(path='artifacts/profile.txt')]
    assert payload2['result'].get('candidates', []) == []


@pytest.mark.parametrize('declaration', [
    ['--declare','new'], ['--revise','w001.base'], ['--merge','new','--from','w001.base','--from','w001.alternative'],
])
def test_invalid_local_registration_preserves_declared_research(tmp_path,capsys,execution_registry,trusted_local_launch,declaration):
    work,config,path=_w_config(tmp_path)
    script=work/'code/baseline.py'
    script.write_text('print("baseline")')
    def command(*args):
        code=e.main(['--config',str(path),*args])
        return code,json.loads(capsys.readouterr().out)
    assert command('research-declare','--declare','base','--question','Baseline?')[0]==0
    assert command('research-declare','--declare','alternative','--question','Alternative?')[0]==0
    directory=Path(config['record_dir'])
    before=(directory/'research.json').read_bytes()
    code,value=command('run','--script',str(script),*declaration,'--question','New?',
        '--register','artifacts/model.bin')
    assert code==2 and value['accepted'] is False and value['status']=='caller_error'
    assert '--experiment-dir' in value['note']
    assert (directory/'research.json').read_bytes()==before
    assert not (directory/'research/000003.json').exists()
    assert e.Records(config).calls()==[]


def test_cli_metric_sources_are_required_and_static_values_cannot_supply_candidate_measurement():
    declared=dict(version=1,outputs=[],metrics=[dict(name='loss',value=1)])
    with pytest.raises(ValueError,match='metric sources'):
        e.validate_result_declaration(declared)
    cli=e._build_cli_result_declaration(registers=[],retains=[],metrics=['loss=1'],label=None)
    file_value=dict(version=1,metrics=[],outputs=[dict(path='artifacts/model.bin')],
        candidates=[dict(artifact='artifacts/model.bin',metric='loss')])
    merged,errors=LocalExecution.merge_result_declarations(file_value,cli)
    assert not errors
    parsed=LocalExecution.parse_result(merged,[dict(name='model.bin')])
    assert parsed['diagnostics']==[dict(field='candidates[0].metric',code='candidate_metric_mapping_unknown')]
    assert parsed['metric_sources']==[dict(name='loss',source='cli_declared')]
    e.validate_result_declaration(declared,retained=True)
    legacy,_=LocalExecution.merge_result_declarations(file_value,declared)
    assert legacy['metric_sources']==parsed['metric_sources']


def test_one_line_run_without_criterion_and_missing_registered_file_fails_closed(
        tmp_path, capsys, execution_registry, trusted_local_launch):
    work, config, config_path = _w_config(tmp_path, step=2)
    exp_dir = work / 'code'
    script = exp_dir / 'empty.py'
    script.write_text('print("did not write artifact")\n', encoding='utf-8')
    code = e.main([
        '--config', str(config_path),
        'run',
        '--experiment-dir', str(exp_dir),
        '--script', str(script),
        '--declare', 'probe',
        '--question', 'Quick probe without criterion',
        '--register', 'artifacts/missing.tar',
    ])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload['status'] == 'known_success'
    assert payload['execution_status'] == 'known_success'
    assert payload['returncode'] == 0
    assert payload['registration'] == dict(status='incomplete',
        requested_count=1,registered_count=0,terminal_data='available',missing_artifacts=['artifacts/missing.tar'])
    assert payload.get('candidate_ids', []) == []
    assert payload['result']['candidates'] == []
    assert payload['result']['diagnostics']
    for operation in ('query','collect','reconcile'):
        assert e.main(['--config',str(config_path),operation,'--call-id',payload['call_id']])==0
        view=json.loads(capsys.readouterr().out)
        assert view['registration']==payload['registration']
        assert view['execution_status']=='known_success'


def test_first_registration_binds_observed_metric_and_preserves_original(
        tmp_path, capsys, execution_registry, trusted_local_launch):
    work, config, config_path = _w_config(tmp_path)
    script = work / 'code/train.py'
    script.write_text('from pathlib import Path\nimport json\n'
        'd=Path("artifacts"); d.mkdir(exist_ok=True)\n'
        '(d/"model.bin").write_bytes(b"model")\n'
        '(d/"result.json").write_text(json.dumps({"version":1,"metrics":'
        '[{"name":"loss","value":0.25,"direction":"min"}],"outputs":[]}))\n', encoding='utf-8')
    assert e.main(['--config', str(config_path), 'run', '--experiment-dir', str(script.parent),
        '--script', str(script), '--declare', 'base', '--question', 'Measure loss',
        '--register', 'artifacts/model.bin', '--candidate-metric', 'loss']) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['result']['candidates'] == [dict(artifact='artifacts/model.bin', metric='loss')]
    assert payload['registration']['status'] == 'complete'
    directory = Path(config['record_dir']) / 'calls' / payload['call_id']
    original = (directory / 'completed.json').read_bytes()
    completed = json.loads(original)
    row = dict(call_id=payload['call_id'], scope=config['scope'], status='known_success',
        result_protocol=e.LOCAL_RESULT_PROTOCOL, execution=dict(result=completed['result']),
        outputs=completed['outputs'], completed={})
    assert generic_results.candidates([row])[0]['metric'] == 0.25
    assert generic_results.candidates([row])[0]['direction'] == 'min'
    assert e.main(['--config', str(config_path), 'register', '--call-id', 'C001',
        '--artifact', 'artifacts/model.bin', '--metric', 'loss']) == 0
    assert json.loads(capsys.readouterr().out)['already_registered'] is True
    assert e.main(['--config', str(config_path), 'register', '--call-id', 'C001',
        '--artifact', 'artifacts/model.bin', '--metric', 'other']) == 2
    capsys.readouterr()
    assert (directory / 'completed.json').read_bytes() == original
    assert not (directory / 'registrations').exists()


@pytest.mark.parametrize('candidate_metric,metrics,registers', [
    ('score', ['score=1'], ['artifacts/a.bin']),
    ('', [], ['artifacts/a.bin']),
    ('score', [], []),
    ('score', [], ['artifacts/a.bin', 'artifacts/b.bin']),
])
def test_first_registration_metric_requires_one_candidate_and_observed_value(candidate_metric, metrics, registers):
    with pytest.raises(e.CallerError):
        e._build_cli_result_declaration(registers=registers, retains=[], metrics=metrics,
            label=None, candidate_metric=candidate_metric)


@pytest.mark.parametrize('file_metrics,sources,script_metric', [
    ([], [], None),
    ([dict(name='loss', value=1), dict(name='loss', value=2)], [], None),
    ([dict(name='loss', value=float('inf'))], [], None),
    ([dict(name='loss', value=1)], [dict(name='loss', source='cli_declared')], None),
    ([dict(name='loss', value=1), dict(name='other', value=3)], [], 'other'),
    ([], [], 'loss'),
    ([dict(name='loss', value=1)], [dict(name='loss', source='cli_declared')], 'loss'),
])
def test_first_registration_rejects_unresolved_static_or_conflicting_metric(file_metrics, sources, script_metric):
    cli = e._build_cli_result_declaration(registers=['artifacts/model.bin'], retains=[],
        metrics=[], label=None, candidate_metric='loss')
    value = dict(version=1, metrics=file_metrics, metric_sources=sources, outputs=[])
    if script_metric is not None:
        value['candidates'] = [dict(artifact='artifacts/model.bin', metric=script_metric)]
    merged, diagnostics = local_experiments.LocalExecution.merge_result_declarations(value, cli)
    parsed = local_experiments.LocalExecution.parse_result(merged, [dict(name='model.bin')])
    assert parsed['candidates'] == ([] if script_metric is None else
        [dict(artifact='artifacts/model.bin', metric=script_metric)])
    assert diagnostics[0]['code'] in {'cli_candidate_metric_unavailable', 'cli_candidate_metric_conflict'}
    accepted = dict(call_id='0001-a', scope=dict(step=1),
        interface=dict(result_protocol=e.LOCAL_RESULT_PROTOCOL), result_declaration=cli)
    completed = dict(result=parsed, outputs=[dict(name='model.bin')])
    registration = e._requested_registration(accepted, completed, status='known_success')
    assert registration['status'] == 'incomplete'
    if script_metric == 'other':
        row = dict(call_id='0001-a', scope=dict(step=1), result_protocol=e.LOCAL_RESULT_PROTOCOL,
            execution=dict(result=parsed), status='known_success', outputs=completed['outputs'], completed={})
        assert generic_results.candidates([row])[0]['metric'] == 3


@pytest.mark.parametrize('command', ['query', 'collect'])
def test_lookup_reports_missing_registration_without_replaying_run(
        tmp_path, capsys, execution_registry, trusted_local_launch, command):
    work, config, config_path = _w_config(tmp_path)
    script = work / 'code/run.py'
    script.write_text('from pathlib import Path\n'
        'd=Path("artifacts"); d.mkdir(exist_ok=True)\n'
        '(d/"model.bin").write_bytes(b"model")\n', encoding='utf-8')
    assert e.main(['--config', str(config_path), 'run', '--experiment-dir', str(script.parent),
        '--script', str(script), '--declare', 'base', '--question', 'Build two models',
        '--register', 'artifacts/model.bin', '--register', 'artifacts/missing.bin']) == 1
    first = json.loads(capsys.readouterr().out)
    directory = Path(config['record_dir']) / 'calls' / first['call_id']
    original = (directory / 'completed.json').read_bytes()
    assert e.main(['--config', str(config_path), command, '--call-id', 'C001']) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['registration']['missing_artifacts'] == ['artifacts/missing.bin']
    assert payload['execution_status'] == 'known_success'
    assert payload['returncode'] == 0
    assert len(e.Records(config).calls()) == 1
    assert (directory / 'completed.json').read_bytes() == original


def test_registration_request_is_not_a_failure_before_terminal():
    accepted = dict(result_declaration=dict(candidates=[dict(artifact='artifacts/model.bin')]))
    for status in ('running', 'submitted', 'unknown', 'authorization_required'):
        assert e._requested_registration(accepted, {}, status=status) is None


def test_terminal_registration_receipt_is_bounded_and_missing_completion_is_incomplete():
    accepted = dict(call_id='0001-a', scope=dict(step=1),
        interface=dict(result_protocol=e.LOCAL_RESULT_PROTOCOL),
        result_declaration=dict(candidates=[dict(artifact=f'artifacts/{index}.bin') for index in range(12)]))
    result = e._requested_registration(accepted, None, status='known_success')
    assert result == dict(status='incomplete', requested_count=12, registered_count=0,
        terminal_data='unavailable', missing_artifacts=[f'artifacts/{index}.bin' for index in range(8)],
        missing_artifacts_omitted_count=4)


def test_one_line_register_merges_with_script_result_json(tmp_path, capsys, execution_registry, trusted_local_launch):
    work, config, config_path = _w_config(tmp_path, step=1)
    exp_dir = work / 'code'
    script = exp_dir / 'merge.py'
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"merged-bytes")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps('
        '{"version":1,"metrics":[{"name":"loss","value":0.25}],"outputs":[]}))\n',
        encoding='utf-8',
    )
    code = e.main([
        '--config', str(config_path),
        'run',
        '--experiment-dir', str(exp_dir),
        '--script', str(script),
        '--declare', 'merged',
        '--question', 'Test merge with result.json',
        '--register', 'artifacts/model.bin',
        '--metric', 'wall_s=1.5',
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['candidate_ids'] == [f"local-001-{payload['call_id']}-001"]
    names = {m['name']: m['value'] for m in payload['result']['metrics']}
    assert names == {'loss': 0.25, 'wall_s': 1.5}
    assert payload['result']['metric_sources'] == [dict(name='wall_s', source='cli_declared')]


def test_one_line_research_declare_command(tmp_path, capsys, execution_registry):
    _, config, config_path = _w_config(tmp_path, step=4)
    code = e.main([
        '--config', str(config_path),
        'research-declare',
        '--declare', 'solver_a',
        '--question', 'Evaluate solver A',
        '--exploration',
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['status'] == 'research_declared'
    assert payload['mechanism_ref'] == 'w004.solver_a'
    state = worker_research.load(config)
    assert state['mechanisms']['w004.solver_a']['exploration'] is True


def test_docker_execution_compiles_cli_result_declaration_without_result_json(tmp_path):
    from docker_execution.docker_backend import FileMissing
    from docker_execution.experiments import DockerExecution

    record_dir = tmp_path / 'records'
    config = dict(
        record_dir=str(record_dir),
        max_seconds=60,
        max_output_files=8,
        container_id='a' * 64,
        container_root='/tmp/scid-fixture',
        docker_argv=['docker'],
        python_argv=['/usr/bin/python3'],
        runner_mode='python',
        environment={},
        user='0',
        deadline_epoch=time.time() + 3600,
        scope=dict(
            step=1,
            role='W',
            job_ref=dict(path=str(tmp_path / 'jobs/001.json')),
            execution_key=dict(path=str(tmp_path / 'native-evidence/001/native-intent.json')),
            mechanism_ref=None,
            handoff_protocol=protocol.CURRENT,
        ),
    )

    class _FakeBackend:
        def __init__(self, files):
            self.files = files

        def read_file(self, call_id, relative, destination, *, max_bytes=None, timeout_seconds=None):
            if relative not in self.files:
                raise FileMissing(relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self.files[relative])
            destination.chmod(0o400)

    adapter = DockerExecution(config)
    adapter.backend = _FakeBackend({
        'control/stdout.raw': b'ok\n',
        'control/stderr.raw': b'',
        'work/artifacts/model.tar': b'tar-payload',
    })
    decl = e._build_cli_result_declaration(
        registers=['artifacts/model.tar'], retains=[], metrics=['speed=12.5'], label='Docker baseline'
    )
    meta = adapter.acceptance_metadata(
        SimpleNamespace(local_path=str(tmp_path / 'script.py'), size_bytes=1),
        command_options=dict(arguments=[], result_declaration=decl),
    )
    assert meta['result_declaration'] == decl

    call_id = '0001-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    call_dir = record_dir / 'calls' / call_id
    call_dir.mkdir(parents=True)
    accepted = dict(
        meta,
        call_id=call_id,
        scope=config['scope'],
        result_protocol=e.LOCAL_RESULT_PROTOCOL,
    )
    (call_dir / 'accepted.json').write_text(json.dumps(accepted), encoding='utf-8')
    (call_dir / 'docker-dispatch.json').write_text(json.dumps(dict(call_id=call_id)), encoding='utf-8')
    (call_dir / 'terminal.json').write_text(json.dumps(dict(call_id=call_id, state='succeeded')), encoding='utf-8')

    completed = adapter._completion(accepted, dict(state='succeeded', returncode=0, elapsed_seconds=1.2))
    assert completed['status'] == 'known_success'
    assert completed['result']['status'] == 'available'
    assert completed['result']['metrics'] == [dict(name='speed', value=12.5)]
    assert completed['result']['metric_sources'] == [dict(name='speed', source='cli_declared')]
    assert completed['result']['outputs'] == [dict(path='artifacts/model.tar')]
    assert completed['result']['candidates'] == [dict(artifact='artifacts/model.tar', label='Docker baseline')]
    row = dict(
        call_id=call_id,
        scope=config['scope'],
        status='known_success',
        result_protocol=e.LOCAL_RESULT_PROTOCOL,
        completed=dict(retention='archived'),
        execution=dict(result=completed['result']),
        outputs=completed['outputs'],
    )
    candidates = generic_results.candidates([row])
    assert len(candidates) == 1
    assert candidates[0]['id'] == f'local-001-{call_id}-001'
    assert candidates[0]['label'] == 'Docker baseline'


def test_post_hoc_exp_register_promotes_retained_output_without_rerunning(
        tmp_path, capsys, execution_registry, trusted_local_launch):
    work, config, config_path = _w_config(tmp_path, step=1)
    exp_dir = work / 'code'
    script = exp_dir / 'train.py'
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/model.tar").write_bytes(b"promoted-model-v1")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({"version":1,"metrics":[{"name":"score","value":0.88}],"outputs":[]}))\n',
        encoding='utf-8',
    )
    # Run once retaining output WITHOUT registering as candidate.
    code = e.main([
        '--config', str(config_path),
        'run',
        '--experiment-dir', str(exp_dir),
        '--script', str(script),
        '--declare', 'baseline',
        '--question', 'Train initial model',
        '--retain', 'artifacts/model.tar',
    ])
    assert code == 0
    run_out = json.loads(capsys.readouterr().out)
    call_id = run_out['call_id']
    assert run_out.get('candidate_ids', []) == []

    # Post-hoc register via short call handle C001 without rerunning!
    completed_path = Path(config['record_dir']) / 'calls' / call_id / 'completed.json'
    completed_before = completed_path.read_bytes()
    reg_code = e.main([
        '--config', str(config_path),
        'register',
        '--call-id', 'C001',
        '--artifact', 'artifacts/model.tar',
        '--label', 'Promoted baseline',
        '--metric', 'score',
    ])
    assert reg_code == 0
    reg_out = json.loads(capsys.readouterr().out)
    assert reg_out['status'] == 'registered'
    assert reg_out['call_id'] == call_id
    assert reg_out['candidate_id'] == f'local-001-{call_id}-001'
    assert reg_out['reference'] == 'W001-C001/artifacts/model.tar'
    assert reg_out['already_registered'] is False
    # Immutable completed.json is untouched!
    assert completed_path.read_bytes() == completed_before

    # Idempotent repeat returns the exact same candidate_id without duplicate sidecar.
    reg_code2 = e.main([
        '--config', str(config_path),
        'register',
        '--call-id', call_id,
        '--artifact', 'artifacts/model.tar',
    ])
    assert reg_code2 == 0
    reg_out2 = json.loads(capsys.readouterr().out)
    assert reg_out2['already_registered'] is True
    assert reg_out2['candidate_id'] == reg_out['candidate_id']
    assert reg_out2['reference'] == reg_out['reference']
    assert reg_out2['label'] == reg_out['label']
    assert e.main(['--config', str(config_path), 'register', '--call-id', call_id,
                   '--artifact', 'artifacts/model.tar', '--label', 'Different label']) == 2
    assert json.loads(capsys.readouterr().out)['status'] == 'caller_error'
    assert completed_path.read_bytes() == completed_before

    assert e.main(['--config', str(config_path), 'query', '--call-id', 'C001']) == 0
    assert json.loads(capsys.readouterr().out)['candidate_ids'] == [reg_out['candidate_id']]

    # Projection via generic_results.candidates & source_from_originals works seamlessly.
    call_dir = Path(config['record_dir']) / 'calls' / call_id
    regs = e.call_registrations(call_dir, call_id=call_id, scope=config['scope'])
    assert len(regs) == 1
    completed = json.loads(completed_path.read_text(encoding='utf-8'))
    accepted = json.loads((call_dir / 'accepted.json').read_text(encoding='utf-8'))
    row = dict(
        call_id=call_id,
        scope=config['scope'],
        status='known_success',
        result_protocol=e.LOCAL_RESULT_PROTOCOL,
        completed=dict(retention='archived', snapshot=str(completed_path), size_bytes=completed_path.stat().st_size),
        execution=dict(result=completed['result']),
        outputs=[dict(item, retention='archived', snapshot=item['path']) for item in completed['outputs']],
        originals=[dict(path=str(call_dir / 'inputs' / item['name']), snapshot=str(call_dir / 'inputs' / item['name']),
                        size_bytes=item['size_bytes'], retention='archived')
                   for item in accepted.get('snapshot_files', [])],
        candidate_registrations=[dict(sequence=1, declaration=regs[0]['declaration'],
            proof=dict(retention='archived', snapshot=str(regs[0]['path']),
                **{key:value for key,value in e.proof(regs[0]['path']).items() if key!='path'}))],
    )
    projected = generic_results.candidates([row])
    assert len(projected) == 1
    assert projected[0]['id'] == reg_out['candidate_id']
    assert projected[0]['label'] == 'Promoted baseline'
    assert projected[0]['metric'] == 0.88
    src = generic_results.source_from_originals(row, regs[0]['declaration'], projected[0]['id'], accepted, completed, original_root=str(tmp_path))
    assert src['candidate_id'] == reg_out['candidate_id']


def test_registration_public_receipt_keeps_exact_reference_on_repeat(
        tmp_path,monkeypatch,capsys,execution_registry,trusted_local_launch):
    from scidiscovery.research_loop import experiment_client
    work,config,config_path=_w_config(tmp_path)
    script=work/'code/train.py'
    script.write_text('from pathlib import Path\nPath("artifacts").mkdir(exist_ok=True)\n'
        'Path("artifacts/model.bin").write_bytes(b"model")\n',encoding='utf-8')
    assert e.main(['--config',str(config_path),'run','--experiment-dir',str(work/'code'),
        '--script',str(script),'--declare','baseline','--question','Build baseline',
        '--retain','artifacts/model.bin'])==0
    call_id=json.loads(capsys.readouterr().out)['call_id']
    completed=Path(config['record_dir'])/'calls'/call_id/'completed.json'
    original=completed.read_bytes()
    c.write(tmp_path/'jobs/001.json',dict(step=1,role='W'))
    # Isolate public projection from lifecycle admission, using the completed
    # call originals produced above.
    monkeypatch.setattr(e,'_require_new_execution',lambda *args,**kwargs:None)
    monkeypatch.setattr(e.instance_owner,'configuration_root',lambda config:tmp_path)
    monkeypatch.setattr(experiment_client,'root_for_configuration',lambda config,**kwargs:tmp_path)
    publish=e.publish_registration.__wrapped__
    first=publish(config,call_id='C001',artifact='artifacts/model.bin',label='Baseline')
    repeated=publish(config,call_id=call_id,artifact='artifacts/model.bin')
    reference='W001-C001/artifacts/model.bin'
    assert first['candidate_id']==repeated['candidate_id']==reference
    assert first['reference']==repeated['reference']==reference
    assert dict(first,already_registered=True)==repeated
    assert completed.read_bytes()==original
    assert len(e.call_registrations(completed.parent,call_id=call_id,scope=config['scope']))==1


def test_complete_one_line_mechanism_evolution_lifecycle(
        tmp_path, capsys, execution_registry, trusted_local_launch):
    work, config, config_path = _w_config(tmp_path, step=2)
    exp_dir = work / 'code'
    script = exp_dir / 'step.py'
    script.write_text('print("ok")\n', encoding='utf-8')

    # 1. declare m1 & m2
    assert e.main(['--config', str(config_path), 'research-declare', '--declare', 'm1', '--question', 'Approach 1']) == 0
    capsys.readouterr()
    assert e.main(['--config', str(config_path), 'research-declare', '--declare', 'm2', '--question', 'Approach 2']) == 0
    capsys.readouterr()
    # 2. revise m1
    assert e.main(['--config', str(config_path), 'research-declare', '--revise', 'w002.m1', '--question', 'Approach 1 revised']) == 0
    capsys.readouterr()
    # 3. merge m1 + m2 -> hybrid
    assert e.main(['--config', str(config_path), 'research-declare', '--merge', 'hybrid',
                   '--from', 'w002.m1', '--from', 'w002.m2', '--question', 'Combined approach']) == 0
    merged_out = json.loads(capsys.readouterr().out)
    assert merged_out['mechanism_ref'] == 'w002.hybrid'
    # 4. retire hybrid
    assert e.main(['--config', str(config_path), 'research-declare', '--retire', 'w002.hybrid']) == 0
    capsys.readouterr()
    state = worker_research.load(config)
    assert state['mechanisms']['w002.hybrid']['status'] == 'retired'
    # 5. resume hybrid and run in ONE line!
    assert e.main([
        '--config', str(config_path),
        'run',
        '--experiment-dir', str(exp_dir),
        '--script', str(script),
        '--resume', 'w002.hybrid',
        '--question', 'Validate resumed hybrid',
        '--criterion', 'Keep if the hybrid converges',
    ]) == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out['status'] == 'known_success'
    assert worker_research.load(config)['mechanisms']['w002.hybrid']['status'] == 'active'
    assert worker_research.load(config)['mechanisms']['w002.hybrid']['experiment_question'] == dict(
        question='Validate resumed hybrid', change_criterion='Keep if the hybrid converges')


def test_catalog_number_question_update_keeps_exact_mechanism_binding(tmp_path):
    scope=dict(step=2, role='W', job_ref=dict(path='job.json'))
    original=dict(path='mechanism.json')
    row=dict(mechanism_ref='h001.control',question='Control',label='Control',status='active',
        exploration=False,revision=0,source_step=1,source_role='H',source_ref=original,
        original_ref=original,predecessors=[])
    state=dict(version=1,scope=scope,goal_id='goal',revision=0,mechanisms={row['mechanism_ref']:row})
    config=dict(scope=scope,record_dir=str(tmp_path),breadth=dict(mechanisms=[dict(ordinal=1,mechanism_ref=row['mechanism_ref'])]))
    current,binding=worker_research.prepare(config,state,dict(mechanism_ref='1',
        experiment_question=dict(question='Observe control',change_criterion='Change if slower')))
    assert binding['mechanism_ref']=='h001.control'
    assert binding['research_binding']['experiment_question']['question']=='Observe control'
    assert current['mechanisms']['h001.control']['question']=='Control'


def test_post_hoc_registration_rejects_static_metric_and_unknown_original(
        tmp_path,capsys,execution_registry,trusted_local_launch):
    work,config,config_path=_w_config(tmp_path)
    script=work/'code'/'run.py'
    script.write_text('from pathlib import Path\nPath("artifacts").mkdir(exist_ok=True)\n'
        'Path("artifacts/model.bin").write_bytes(b"model")\n',encoding='utf-8')
    assert e.main(['--config',str(config_path),'run','--experiment-dir',str(work/'code'),
        '--script',str(script),'--declare','probe','--question','Build a probe',
        '--retain','artifacts/model.bin','--metric','score=1'])==0
    call_id=json.loads(capsys.readouterr().out)['call_id']
    register=['--config',str(config_path),'register','--call-id',call_id,
        '--artifact','artifacts/model.bin']
    assert e.main([*register,'--metric','score'])==2
    assert json.loads(capsys.readouterr().out)['status']=='caller_error'
    directory=Path(config['record_dir'])/'calls'/call_id
    completed_path=directory/'completed.json'
    completed=json.loads(completed_path.read_text())
    completed['status']='unknown'
    completed_path.chmod(0o600)
    completed_path.write_text(json.dumps(completed))
    original=completed_path.read_bytes()
    assert e.main(register)==2
    assert json.loads(capsys.readouterr().out)['status']=='caller_error'
    assert completed_path.read_bytes()==original
    assert not (directory/'registrations').exists()
    assert len(e.Records(config).calls())==1


@pytest.mark.parametrize('command',['query','collect'])
def test_bridge_handle_resolves_short_call_and_keeps_claim_bytes(
        tmp_path,monkeypatch,capsys,execution_registry,trusted_local_launch,command):
    from scidiscovery.research_loop import experiment_client, submission_ledger
    work,config,config_path=_w_config(tmp_path)
    config['native_attempt']=dict(number=0)
    script=work/'code'/'run.py'
    script.write_text('from pathlib import Path\nPath("artifacts").mkdir(exist_ok=True)\n'
        'Path("artifacts/report.txt").write_text("original")\n',encoding='utf-8')
    assert e.main(['--config',str(config_path),'run','--experiment-dir',str(work/'code'),
        '--script',str(script),'--declare','probe','--question','Observe the original',
        '--retain','artifacts/report.txt'])==0
    call_id=json.loads(capsys.readouterr().out)['call_id']
    directory=work/'work'/'experiment';directory.mkdir()
    ledger_path=tmp_path/'submission-ledger.sqlite'
    record=tmp_path/'native-record';record.mkdir()
    server=SimpleNamespace(work=work,directory=directory,ledger_path=ledger_path,record=record,
        configuration=config,config_path=config_path,client=dict(step=1,attempt=0),
        stop=threading.Event(),environment={},launch=lambda body,accepted,argv,cwd:(argv,cwd,None),
        diagnostic=record/'diagnostic.json',diagnostic_clean=lambda text,limit:text if limit is None else text[:limit])
    monkeypatch.setattr(bridge,'_configuration',lambda selected:config)
    monkeypatch.setattr(bridge,'_bridge_deadline',lambda root,selected:None)
    original_root=experiment_client.root_for_configuration
    monkeypatch.setattr(experiment_client,'root_for_configuration',
        lambda selected,**options:original_root(selected,allow_standalone=True))
    request=dict(submission_ref='S001',arguments=[command,'--call-id','C001'])
    raw=bridge._encoded(request)
    bridge._handle(server,raw)
    response=json.loads((directory/'response.json').read_text())
    assert response['code']==0, (response,
        server.diagnostic.read_text(encoding='utf-8') if server.diagnostic.exists() else None)
    assert response['result'].get('error')!='call_outside_current_task'
    assert response['result']['handoff']['call_id']==call_id
    ledger=submission_ledger.SubmissionLedger(ledger_path)
    original_row=ledger.get(1,'S001')
    assert original_row is not None and original_row['state']=='completed' and original_row['call_id']==call_id
    assert original_row['request_json'].encode('utf-8')==raw
    assert response['request']==request
    assert original_row['result_ref']['kind']=='calls'
    assert [call['call_id'] for call in original_row['result_ref']['calls']]==[call_id]
    assert not (tmp_path/'worker-submissions').exists()
    assert not (Path(config['record_dir']).parent/'worker-submissions').exists()
    monkeypatch.setattr(bridge,'_execute',lambda *args,**options:pytest.fail('Cached claims must never replay'))
    bridge._handle(server,raw)
    cached=json.loads((directory/'response.json').read_text())
    assert cached['code']==0, (cached,
        server.diagnostic.read_text(encoding='utf-8') if server.diagnostic.exists() else None)
    if command=='collect':
        output=response['result']['outputs'][0]
        retained=Path(output.get('path',output.get('local_path')))
        retained.chmod(0o600)
        retained.write_bytes(bytes(byte ^ 1 for byte in retained.read_bytes()) or b'!')
        bridge._handle(server,raw)
        rejected=json.loads((directory/'response.json').read_text())
        assert rejected['code']==3 and rejected['result']['status']=='integrity_error'
        assert ledger.get(1,'S001')==original_row


def test_declare_idempotency_rejects_retirement_and_predecessor_conflicts(tmp_path):
    scope=dict(step=1,role='W',job_ref=dict(path='job.json'))
    state=dict(version=1,scope=scope,goal_id='goal',revision=0,mechanisms={})
    original=dict(path=str(tmp_path/'research.json'))
    declared=[dict(action='declare',mechanism_ref=ref,question=ref) for ref in ('w001.a','w001.b')]
    state=worker_research.evolve(state,declared,scope=scope,original_ref=original)
    assert worker_research.evolve(state,declared,scope=scope,original_ref=original)==state
    with pytest.raises(ValueError,match='Existing identity'):
        worker_research.evolve(state,[dict(declared[0],predecessors=['w001.b'])],scope=scope,original_ref=original)
    retired=worker_research.evolve(state,[dict(action='retire',mechanism_ref='w001.a')],scope=scope,original_ref=original)
    with pytest.raises(ValueError,match='Existing identity'):
        worker_research.evolve(retired,[declared[0]],scope=scope,original_ref=original)


def test_exp_fetch_imports_container_file_writable_with_provenance_and_blocks_unsafe_paths(
        tmp_path, monkeypatch, capsys):
    from docker_execution.docker_backend import DockerBackend
    from docker_execution.experiments import DockerExecution

    record_dir = tmp_path / 'records'
    work = tmp_path / 'work'
    (work / 'code').mkdir(parents=True)
    config = dict(
        record_dir=str(record_dir),
        max_seconds=60,
        max_output_files=8,
        container_id='b' * 64,
        container_root='/tmp/scid-fixture',
        docker_argv=['docker'],
        python_argv=['/usr/bin/python3'],
        runner_mode='python',
        environment={},
        user='0',
        deadline_epoch=time.time() + 3600,
        scope=dict(
            step=1,
            role='W',
            job_ref=dict(path=str(tmp_path / 'jobs/001.json')),
            execution_key=dict(path=str(tmp_path / 'native-evidence/001/native-intent.json')),
            mechanism_ref=None,
            handoff_protocol=protocol.CURRENT,
        ),
    )

    # Security checks on DockerBackend.read_container_file
    backend = DockerBackend(config)
    for bad in ('relative/path.py', '/proc/self/environ', '/sys/kernel/notes', '/dev/zero',
                '/tmp/scid-fixture/secret', '/app/../etc/passwd'):
        with pytest.raises(ValueError):
            backend.read_container_file(bad, work / 'code/out.py', timeout_seconds=5)

    # Mock fetch_file through exp fetch CLI
    adapter = DockerExecution(config)
    def fake_read(absolute_path, destination, *, timeout_seconds):
        assert absolute_path == '/app/solver/demo.py'
        dest = Path(destination)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b'def solve():\n    return 42\n')
        dest.chmod(0o644)
    adapter.backend.read_container_file = fake_read

    config_path = tmp_path / 'docker-config.json'
    config_path.write_text(json.dumps(config), encoding='utf-8')
    monkeypatch.setattr(e, 'load', lambda cfg, path=None: adapter)
    from scidiscovery.research_loop import experiment_client
    monkeypatch.setattr(experiment_client, 'load_client_facts', lambda cfg: dict(work=work))

    dest = work / 'code/demo.py'
    code = e.main(['--config', str(config_path), 'fetch', '--source', '/app/solver/demo.py', '--to', str(dest)])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out['status'] == 'fetched'
    assert out['source'] == '/app/solver/demo.py'
    assert dest.read_text(encoding='utf-8') == 'def solve():\n    return 42\n'
    assert dest.stat().st_mode & 0o200  # Writable without chmod u+w!
    receipt = record_dir / 'fetches/0001.json'
    assert receipt.exists()
    assert json.loads(receipt.read_text(encoding='utf-8'))['sha256'] == out['sha256']

    # Bridge allows --to inside workspace without requiring target to pre-exist.
    parsed = bridge._arguments(['fetch', '--source', '/app/solver/demo.py', '--to', 'code/new_copy.py'], work)
    assert parsed[parsed.index('--to') + 1] == str(work / 'code/new_copy.py')


def test_exp_memo_compiles_research_memory_and_short_handles_resolve(
        tmp_path, capsys, execution_registry, trusted_local_launch):
    from scidiscovery.research_loop import candidate_refs

    work, config, config_path = _w_config(tmp_path, step=1)
    exp_dir = work / 'code'
    script = exp_dir / 'run.py'
    script.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts").mkdir(exist_ok=True)\n'
        'pathlib.Path("artifacts/metrics.json").write_text("{\\"t\\": 12.0}")\n',
        encoding='utf-8',
    )
    assert e.main([
        '--config', str(config_path),
        'run',
        '--experiment-dir', str(exp_dir),
        '--script', str(script),
        '--declare', 'mg',
        '--question', 'Benchmark MG',
        '--retain', 'artifacts/metrics.json',
    ]) == 0
    call_id = json.loads(capsys.readouterr().out)['call_id']

    # Record memos using short call handle C001!
    assert e.main([
        '--config', str(config_path), 'memo',
        '--kind', 'negative',
        '--text', 'Old smoother diverged',
        '--applicability', 'coarse grid',
        '--ref', 'C001',
    ]) == 0
    m1 = json.loads(capsys.readouterr().out)
    assert m1['memo_id'] == 'M001'
    assert m1['status'] == 'memo_recorded' and m1['evidence_binding'] == 'pending_seal'
    assert m1['refs'] == [f'work/retained-experiments/{call_id}/outputs/metrics.json']

    assert e.main([
        '--config', str(config_path), 'memo',
        '--kind', 'finding',
        '--text', 'Fixed smoother converged in 12s',
        '--ref', 'C001',
        '--supersedes', 'M001',
        '--question', 'Optimize Poisson batch runtime',
    ]) == 0
    capsys.readouterr()

    assert e.main([
        '--config', str(config_path), 'memo',
        '--kind', 'next',
        '--text', 'Verify memory footprint on 16 sources',
        '--action', 'validate',
    ]) == 0
    assert 'evidence_binding' not in json.loads(capsys.readouterr().out)

    compiled = e.compile_memo_memory(config['record_dir'], scope=config['scope'])
    assert compiled['question'] == 'Optimize Poisson batch runtime'
    # M001 was superseded by M002, so only M002 remains active in clues.
    assert len(compiled['clues']) == 1
    assert compiled['clues'][0]['observed_fact'] == 'Fixed smoother converged in 12s'
    assert compiled['clues'][0]['evidence'][0]['ref'] == f'work/retained-experiments/{call_id}/outputs/metrics.json'
    assert compiled['next_step'] == dict(action='validate', reason='Verify memory footprint on 16 sources')

    # Short candidate handles W001-C001 and C001 resolve unambiguously and fail closed on ambiguity.
    cand_a = 'local-001-0001-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-001'
    cand_b = 'local-001-0002-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-001'
    cand_a2 = 'local-001-0001-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-002'
    job_unique = dict(
        worker_view_version=1,
        history=dict(candidate_references={
            cand_a: 'W001-C001/artifacts/model_a.tar',
            cand_b: 'W001-C002/artifacts/model_b.tar',
        }),
    )
    assert candidate_refs.resolve_reference(None, job_unique, 'W001-C001') == cand_a
    assert candidate_refs.resolve_reference(None, job_unique, 'C001') == cand_a
    assert candidate_refs.resolve_reference(None, job_unique, 'C002') == cand_b

    job_ambig = dict(
        worker_view_version=1,
        history=dict(candidate_references={
            cand_a: 'W001-C001/artifacts/model_a.tar',
            cand_a2: 'W001-C001/artifacts/model_b.tar',
        }),
    )
    with pytest.raises(ValueError, match='ambiguous'):
        candidate_refs.resolve_reference(None, job_ambig, 'W001-C001')
    with pytest.raises(ValueError, match='ambiguous'):
        candidate_refs.resolve_reference(None, job_ambig, 'C001')


def test_memo_rejects_directory_and_probe_in_mixed_refs_before_writing(tmp_path, capsys, execution_registry):
    from test_cli_end_to_end_continuity import _bind_local_config, _prepare_w_instance

    root = _prepare_w_instance(tmp_path)
    work, config, config_path = _bind_local_config(root, 1, c.build_job(root, 1, 'W', []))
    file = 'artifacts/observations/outputs'
    (work / file).parent.mkdir(parents=True)
    (work / file).write_text('data')
    probe = 'work/retained-experiments/probe-0001-' + 'a' * 32 + '/outputs/execution-logs/stdout.txt'
    (work / probe).parent.mkdir(parents=True)
    (work / probe).write_text('visible diagnostic')
    command = ['--config', str(config_path), 'memo', '--kind', 'finding', '--text', 'Observation',
        '--ref', file, '--ref']
    for reference, reason in [('artifacts/observations', 'directory'),
            ('artifacts/observations/', 'directory'),
            ('work/retained-experiments/0001-original/outputs/', 'directory'),
            ('work/retained-experiments/0001-original/outputs', 'directory'), (probe, 'diagnostic probe')]:
        assert e.main([*command, reference]) == 2
        error = json.loads(capsys.readouterr().out)
        assert error['status'] == 'caller_error' and not error['accepted']
        assert reference in error['note'] and reason in error['note'] and 'C001/artifacts/<name>' in error['note']
    assert e.load_memos(config['record_dir'], scope=config['scope']) == []

    future = 'artifacts/experiments/probe-analysis/artifacts/execution-logs/stdout.txt'
    assert e.main([*command, future]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['memo_id'] == 'M001' and receipt['refs'] == [file, future]
    assert receipt['status'] == 'memo_recorded' and receipt['evidence_binding'] == 'pending_seal'
    assert 'evidence_binding' not in e.load_memos(config['record_dir'], scope=config['scope'])[0]


def test_memo_superseded_next_does_not_survive_as_active_question(tmp_path):
    _, config, _ = _w_config(tmp_path)
    e.publish_memo(config, kind='next', text='Retry old branch', action='rerun', question='Old question')
    e.publish_memo(config, kind='finding', text='New result', refs=['artifacts/a.json'],
        supersedes='M001', applicability='tested split')
    memory = e.compile_memo_memory(config['record_dir'], scope=config['scope'])
    assert memory['question'] == ''
    assert 'next_step' not in memory
    assert memory['clues'][0]['applicability'] == 'tested split'


def test_memo_requires_exact_artifact_when_handle_has_multiple_outputs(tmp_path):
    _, config, _ = _w_config(tmp_path)
    call = Path(config['record_dir']) / 'calls/0001-a'
    call.mkdir(parents=True)
    original = [dict(name=name) for name in ('a.json', 'b.json', 'result.json')]
    (call / 'completed.json').write_text(json.dumps(dict(outputs=original)))
    with pytest.raises(e.CallerError, match='exact output path'):
        e.publish_memo(config, kind='finding', text='Two results', refs=['C001'])
    assert e.load_memos(config['record_dir'], scope=config['scope']) == []


def test_memo_call_output_handle_binds_one_exact_retained_output(tmp_path):
    _, config, _ = _w_config(tmp_path)
    call = Path(config['record_dir']) / 'calls/0001-a'
    call.mkdir(parents=True)
    (call / 'completed.json').write_text(json.dumps(dict(
        outputs=[dict(name=name) for name in ('nested/a.json', 'b.json', 'result.json')])))
    recorded = e.publish_memo(config, kind='finding', text='Exact output',
        refs=['C001/artifacts/nested/a.json'])
    assert recorded['refs'] == ['work/retained-experiments/0001-a/outputs/nested/a.json']
    assert e.load_memos(config['record_dir'], scope=config['scope'])[0]['refs'] == recorded['refs']


@pytest.mark.parametrize('reference,names', [
    ('C001/artifacts/missing.json', ['a.json', 'b.json']),
    ('C001/artifacts/a.json', ['a.json', 'artifacts/a.json']),
    ('C001/artifacts/../a.json', ['a.json']),
    ('C002/artifacts/a.json', ['a.json']),
])
def test_memo_call_output_handle_rejects_missing_ambiguous_or_escaping_output(tmp_path, reference, names):
    _, config, _ = _w_config(tmp_path)
    call = Path(config['record_dir']) / 'calls/0001-a'
    call.mkdir(parents=True)
    (call / 'completed.json').write_text(json.dumps(dict(outputs=[dict(name=name) for name in names])))
    with pytest.raises(e.CallerError):
        e.publish_memo(config, kind='finding', text='Do not save an unresolved handle', refs=[reference])
    assert e.load_memos(config['record_dir'], scope=config['scope']) == []


def test_memo_log_before_observation_names_the_collection_command(tmp_path):
    _,config,_=_w_config(tmp_path)
    call=Path(config['record_dir'])/'calls/0001-probe'
    call.mkdir(parents=True)
    (call/'completed.json').write_text(json.dumps(dict(outputs=[])))
    (call/'stderr.raw').write_text('private raw stream')
    for reference in ('C001','C001/execution-logs/stderr.txt'):
        with pytest.raises(e.CallerError,match='exp collect --call-id C001'):
            e.publish_memo(config,kind='finding',text='Check logs',refs=[reference])
    assert e.load_memos(config['record_dir'],scope=config['scope'])==[]


def test_memo_resolves_stdout_probe_log_and_rejects_candidate_or_unrecognized_refs(tmp_path):
    _, config, _ = _w_config(tmp_path)
    call = Path(config['record_dir']) / 'calls/0001-probe'
    call.mkdir(parents=True)
    (call / 'completed.json').write_text(json.dumps(dict(outputs=[])))
    (call / 'execution-observation.json').write_text(json.dumps(dict(
        scientific_outputs=[dict(name='execution-logs/stdout.txt'), dict(name='execution-logs/stderr.txt')])))
    recorded = e.publish_memo(config, kind='negative', text='Coarse probe diverged',
        applicability='coarse mesh', refs=['C001'])
    assert recorded['refs'] == ['work/retained-experiments/0001-probe/outputs/execution-logs/stdout.txt']
    explicit = e.publish_memo(config, kind='finding', text='Stderr trace',
        refs=['C001/execution-logs/stderr.txt'])
    assert explicit['refs'] == ['work/retained-experiments/0001-probe/outputs/execution-logs/stderr.txt']
    scoped = e.publish_memo(config, kind='finding', text='Scoped current handle',
        refs=['W001-C001'])
    assert scoped['refs'] == ['work/retained-experiments/0001-probe/outputs/execution-logs/stdout.txt']
    for bad_ref in ('W002-C001', 'W002-C001/artifacts/model.bin', 'local-001-call-001', 'nonexistent.txt'):
        with pytest.raises(e.CallerError):
            e.publish_memo(config, kind='finding', text='Bad ref', refs=[bad_ref])
    assert len(e.load_memos(config['record_dir'], scope=config['scope'])) == 3


def test_memo_delta_bounds_carried_non_negative_clues():
    from scidiscovery.research_loop import research_memory
    prior_clues = [
        dict(observed_fact=f'fact-{i}', evidence=[dict(ref='inputs/history/nodes/g/001/artifacts/a.txt',
            relation='supports', note='n')], source=dict(original='inputs/history/nodes/g/001/memo-memory.json', pointer=f'/research_memory/clues/{i}'))
        for i in range(research_memory.MAX_MERGED_CLUES + 5)
    ]
    previous = dict(source=dict(source_step=1, source_role='W', science='s', original='o'),
        question='Keep me', candidates=[], clues=prior_clues)
    result = dict(source=dict(source_step=2, source_role='W', science='s2', original='o2'),
        question='', candidates=[], clues=[
            dict(observed_fact='newest-fact', evidence=[dict(ref='inputs/history/nodes/g/002/artifacts/b.txt',
                relation='supports', note='n')], source=dict(original='inputs/history/nodes/g/002/memo-memory.json', pointer='/research_memory/clues/0'))
        ])
    research_memory._merge_memo_delta(previous, result)
    assert len(result['clues']) == research_memory.MAX_MERGED_CLUES
    assert result['clues'][-1]['observed_fact'] == 'newest-fact'
    assert result['question'] == 'Keep me'


def test_merge_result_declarations_fills_explicit_null_candidate_metric():
    cli = e._build_cli_result_declaration(
        registers=['artifacts/model.bin'], retains=[], metrics=[], label='Baseline', candidate_metric='loss'
    )
    file_value = dict(
        version=1,
        metrics=[dict(name='loss', value=0.25)],
        outputs=[dict(path='artifacts/model.bin')],
        candidates=[dict(artifact='artifacts/model.bin', metric=None, label=None)],
    )
    merged, diagnostics = LocalExecution.merge_result_declarations(file_value, cli)
    assert diagnostics == []
    assert merged['candidates'] == [dict(artifact='artifacts/model.bin', metric='loss', label='Baseline')]
    parsed = LocalExecution.parse_result(merged, [dict(name='model.bin')])
    assert parsed['candidates'] == [dict(artifact='artifacts/model.bin', metric='loss', label='Baseline')]
    assert not parsed.get('diagnostics')


def test_non_authority_local_w_registration_without_experiment_dir_rejects_before_code_capture(
        tmp_path, monkeypatch, capsys, execution_registry, trusted_local_launch):
    from scidiscovery.research_loop import code_versions, experiment_client, shared_input_views
    work, config, config_path = _w_config(tmp_path)
    assert config.get('host_execution_authority') is None
    script = work / 'code/train.py'
    script.write_text('print("train")\n', encoding='utf-8')
    monkeypatch.setattr(experiment_client, 'load_client_facts',
        lambda cfg: dict(root=tmp_path, work=work, job=dict(step=1, role='W')))
    monkeypatch.setattr(experiment_client, '_observe_code_path', lambda path, *, facts: Path(path).absolute())
    monkeypatch.setattr(experiment_client, '_observe_input_reference', lambda cfg, path, *, facts: e.proof(path))
    monkeypatch.setattr(experiment_client, '_observe_payload_path', lambda cfg, path, *, facts: Path(path).absolute())
    monkeypatch.setattr(experiment_client, '_observe_code_selection',
        lambda cfg, logical, *, resolved, experiment_directory, code_directory=None, debug_probe=False, facts: dict(
            selection='directory', code_root=work / 'code', entry='train.py'))
    monkeypatch.setattr(shared_input_views, 'dynamic_root', lambda *args, **kwargs: None)
    monkeypatch.setattr(e, '_require_new_execution', lambda *args, **kwargs: None)
    monkeypatch.setattr(code_versions, 'capture',
        lambda *args, **kwargs: pytest.fail('code_versions.capture must not run before check_registration_runtime'))
    code = e.main([
        '--config', str(config_path), 'run',
        '--script', str(script),
        '--declare', 'probe', '--question', 'Check runtime',
        '--register', 'artifacts/model.bin',
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload['status'] == 'caller_error' and payload['accepted'] is False
    assert '--experiment-dir' in payload['note']
    assert not (Path(config['record_dir']) / 'research.json').exists()
    assert e.Records(config).calls() == []
