"""Host receipt projection and bounded mechanical correction regressions."""
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from execution_fixtures import execution_registry
from test_native_execution_inputs import chain, _reviewed_execution
from scidiscovery.research_loop import contracts as c, experiments as e, submission_ledger
from scidiscovery.research_loop import worker_delivery, worker_execution_bridge as bridge


def _record_submission(
    ledger,
    config,
    reference,
    arguments,
    result,
    *,
    step=2,
    attempt=0,
    state=None,
    code=None,
    call_id=None,
    result_ref=None,
):
    request = dict(submission_ref=reference, arguments=arguments)
    command = bridge._request_command(arguments)
    created, row = ledger.reserve(
        step,
        reference,
        attempt=attempt,
        command=command,
        request_bytes=bridge._encoded(request),
        config_sha256=submission_ledger.canonical_sha256(config),
    )
    assert created
    if result is None:
        return row
    if state is None:
        state = (
            'caller_error'
            if result.get('status') == 'caller_error' and result.get('accepted') is False
            else 'completed'
        )
    if code is None:
        code = 2 if state == 'caller_error' else 0
    return ledger.record_response(
        step,
        reference,
        state=state,
        response_code=code,
        response_json=submission_ledger._dumps_json(result),
        call_id=call_id,
        result_ref=result_ref,
    )


@pytest.fixture
def refusal_originals(tmp_path, monkeypatch):
    root = tmp_path
    record = root / 'attempt'
    record.mkdir()
    config = dict(
        native_attempt=dict(number=0, execution_key='original'),
        scope=dict(step=2),
        record_dir=str(root / 'experiments' / 'records'),
    )
    c.write(record / 'experiment-config.json', config)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    calls = root / 'calls'
    calls.mkdir()
    monkeypatch.setattr(bridge, '_verify_calls', lambda *args, **kwargs: True)
    monkeypatch.setattr('scidiscovery.research_loop.execution.record', lambda *args: record)
    monkeypatch.setattr(c, 'settings', lambda *args: {})
    monkeypatch.setattr('scidiscovery.research_loop.public_output.cleaner', lambda *args: lambda text, limit: text[:limit])
    monkeypatch.setattr(e, 'Records', lambda config: SimpleNamespace(
        calls=lambda: list(calls.iterdir()),
        scientific_calls=lambda: [call for call in calls.iterdir() if not call.name.startswith('probe-')],
        accepted=lambda reference: dict(native_attempt=config['native_attempt']),
    ))
    monkeypatch.setattr(bridge, '_call_evidence', lambda config, reference: dict(
        call_id=reference, observation={'original': 'verified'}, retirement=None,
    ))
    return root, record, config, ledger, calls


def test_terminal_caller_error_is_strictly_readonly_when_ledger_missing(refusal_originals):
    root, record, _, ledger, _ = refusal_originals
    assert not ledger.path.exists()
    assert not ledger.path.parent.exists()
    assert bridge.terminal_caller_error(root, dict(step=2), record) is None
    assert not ledger.path.exists()
    assert not Path(str(ledger.path) + '-wal').exists()
    assert not Path(str(ledger.path) + '-shm').exists()
    assert not ledger.path.parent.exists()


def test_terminal_caller_error_orders_strictly_by_submission_seq(refusal_originals):
    root, record, config, ledger, _ = refusal_originals
    first = _record_submission(
        ledger, config, 'S001', ['run'],
        dict(status='caller_error', accepted=False, note='Earlier refusal.'),
    )
    second = _record_submission(
        ledger, config, 'S002', ['run'],
        dict(status='caller_error', accepted=False, note='Later refusal.'),
    )
    assert first['submission_seq'] == 1 and second['submission_seq'] == 2
    # Push S001 timestamps far ahead of S002; ordering remains strictly by submission_seq.
    future = time.time() + 10_000.0
    conn = sqlite3.connect(str(ledger.path))
    try:
        with conn:
            conn.execute(
                'UPDATE submissions SET created_at = ?, updated_at = ? WHERE step = 2 AND submission_ref = ?',
                (future, future, 'S001'),
            )
    finally:
        conn.close()
    assert bridge.terminal_caller_error(root, dict(step=2), record) == dict(
        diagnostic='Later refusal.', arguments=['run'],
    )
    # A later non-error effect supersedes the prior caller_error.
    _record_submission(
        ledger, config, 'S003', ['run'],
        dict(status='known_success', accepted=True, call_id='call-after'),
        call_id='call-after',
        result_ref=dict(kind='calls', calls=[dict(call_id='call-after')]),
    )
    assert bridge.terminal_caller_error(root, dict(step=2), record) is None


def test_terminal_caller_error_ignores_trailing_readonly_commands(refusal_originals):
    root, record, config, ledger, _ = refusal_originals
    refusal = dict(status='caller_error', accepted=False, note='Check required options.')
    _record_submission(ledger, config, 'S001', ['run'], refusal)
    _record_submission(
        ledger, config, 'S002', ['capabilities'],
        dict(executor='local', contracts=[]),
        result_ref=dict(kind='readonly'),
    )
    _record_submission(
        ledger, config, 'S003', ['describe'],
        dict(status='described'),
        result_ref=dict(kind='readonly'),
    )
    _record_submission(
        ledger, config, 'S004', ['lineage-status'],
        dict(status='ok'),
        result_ref=dict(kind='calls', calls=[]),
    )
    _record_submission(
        ledger, config, 'S005', ['resume', '--submission-ref', 'S001'],
        refusal,
        state='completed',
        code=2,
        result_ref=dict(kind='resume', target_ref='S001', origin_attempt=0),
    )
    # An unsealed pending readonly submission is also ignored.
    _record_submission(ledger, config, 'S006', ['capabilities'], None)
    assert bridge.terminal_caller_error(root, dict(step=2), record) == dict(
        diagnostic='Check required options.', arguments=['run'],
    )


@pytest.mark.parametrize('mode', ['untracked_call', 'non_run_ledger_only', 'run_seq_ge_winning', 'unresolved_call'])
def test_untracked_late_or_unresolved_accepted_call_suppresses_correction(refusal_originals, monkeypatch, mode):
    root, record, config, ledger, calls = refusal_originals
    refusal = dict(status='caller_error', accepted=False, note='Check required options.')
    call = calls / 'original-call'
    call.mkdir()
    c.write(call / 'accepted.json', {})
    if mode == 'untracked_call':
        _record_submission(ledger, config, 'S001', ['run'], refusal)
        # Even an older filesystem mtime cannot substitute for a ledger binding.
        os.utime(call / 'accepted.json', ns=(1_000_000, 1_000_000))
    elif mode == 'non_run_ledger_only':
        _record_submission(
            ledger, config, 'S001', ['query', '--call-id', 'original-call'],
            dict(status='known_success', call_id='original-call'),
            call_id='original-call',
            result_ref=dict(kind='calls', calls=[dict(call_id='original-call')]),
        )
        _record_submission(ledger, config, 'S002', ['run'], refusal)
    elif mode == 'run_seq_ge_winning':
        _record_submission(ledger, config, 'S001', ['run'], refusal)
        _record_submission(
            ledger, config, 'S002', ['run'],
            dict(status='known_success', accepted=True, call_id='original-call'),
            call_id='original-call',
            result_ref=dict(kind='calls', calls=[dict(call_id='original-call')]),
        )
    else:  # unresolved_call
        _record_submission(
            ledger, config, 'S001', ['run'],
            dict(status='known_success', accepted=True, call_id='original-call'),
            call_id='original-call',
            result_ref=dict(kind='calls', calls=[dict(call_id='original-call')]),
        )
        _record_submission(ledger, config, 'S002', ['run'], refusal)
        monkeypatch.setattr(bridge, '_call_evidence', lambda config, reference: dict(
            call_id=reference, observation=None, retirement=None,
        ))
    assert bridge.terminal_caller_error(root, dict(step=2), record) is None


def test_prior_host_ledger_binds_acceptance_before_refusal_despite_file_mtime(refusal_originals):
    root, record, config, ledger, calls = refusal_originals
    _record_submission(
        ledger, config, 'S001', ['run'],
        dict(status='known_success', accepted=True, call_id='original-call'),
        call_id='original-call',
        result_ref=dict(kind='calls', calls=[dict(call_id='original-call')]),
    )
    _record_submission(
        ledger, config, 'S002', ['run'],
        dict(status='caller_error', accepted=False, note='Check required options.'),
    )
    call = calls / 'original-call'
    call.mkdir()
    c.write(call / 'accepted.json', {})
    future_ns = time.time_ns() + 10_000_000_000
    os.utime(call / 'accepted.json', ns=(future_ns, future_ns))
    assert bridge.terminal_caller_error(root, dict(step=2), record) == dict(
        diagnostic='Check required options.', arguments=['run'],
    )


@pytest.mark.parametrize('search', [None, dict(focus=dict(action='improve', mechanism_ref='h001.m1'))])
def test_non_screen_without_typed_refusal_does_not_capture_facts(tmp_path, monkeypatch, search):
    job = dict(role='W', search=search)
    monkeypatch.setattr(worker_delivery, '_caller_correction', lambda *args: None)
    monkeypatch.setattr(worker_delivery, 'validate', lambda *args, **kwargs: pytest.fail('Unneeded fact validation'))
    inventory = SimpleNamespace(caller_correction=None, file_correction=None)
    assert worker_delivery._capture(tmp_path, job, tmp_path, inventory=inventory) is None
    assert worker_delivery.assessment(tmp_path, job, dict(stage_intent='decision'), tmp_path, inventory=inventory)['status'] == 'not_applicable'
    assert not (tmp_path / worker_delivery.FACT_NAME).exists()


def test_non_screen_assessment_consumes_supplied_refusal_without_recapture(tmp_path, monkeypatch):
    job = dict(role='W')
    correction = dict(mechanism_ref='unaccepted run request', diagnostic='Check required options.')
    inventory = SimpleNamespace(caller_correction=correction, file_correction=None)

    def unexpected(*args, **kwargs):
        pytest.fail('The delivery consumer must not reacquire or publish facts')

    monkeypatch.setattr(worker_delivery, '_caller_correction', unexpected)
    monkeypatch.setattr(worker_delivery, '_capture', unexpected)
    c.write(tmp_path / worker_delivery.FACT_NAME, {})
    validated = []

    def validate(*args, **kwargs):
        assert kwargs['inventory'] is inventory
        validated.append(True)
        return dict(evidence=[], unknown=[], prior_unknown=False, capacity=False)

    monkeypatch.setattr(worker_delivery, 'validate', validate)
    result = worker_delivery.assessment(tmp_path, job, {}, tmp_path, inventory=inventory)
    assert result['status'] == 'incomplete' and result['caller_correction'] == correction
    assert validated == [True]


def test_real_transport_failure_gets_local_reconciliation_hint(tmp_path, capsys):
    missing = tmp_path / 'missing-submission-directory'
    assert bridge.main(['--submission-directory', str(missing), 'query', '--call-id', 'original-call']) == 3
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'unknown'
    assert result['handoff']['action'] == 'reconcile_or_stop'
    assert result['handoff']['reason'] == 'original_configuration_unavailable'


@pytest.mark.process_e2e
def test_host_verified_terminal_hint_survives_actual_client_and_cli_stdout(chain, monkeypatch, capsys):
    root, backend, output, path, config, _ = _reviewed_execution(chain, capsys)
    assert e.main(['--config', str(path), 'run', '--payload', str(output), '--research', str(Path(path).with_name('research.json'))]) == 2
    response = json.loads(capsys.readouterr().out)
    assert 'call_id' in response, response
    call = response['call_id']
    backend.state = 'succeeded'
    assert e.main(['--config', str(path), 'collect', '--call-id', call]) == 0
    capsys.readouterr()
    observed = e.Records(config).directory(call) / 'execution-observation.json'
    assert c.read(observed)['status'] == 'known_success'
    step = config['scope']['step']
    work = c.workspace(root, step)
    directory = work / bridge.SUBMISSION_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    server = SimpleNamespace(
        directory=directory,
        work=work,
        root=root,
        ledger=ledger,
        configuration=config,
        client=dict(step=step, attempt=config['native_attempt']['number']),
        diagnostic=Path(config['record_dir']).parent / 'bridge-diagnostic.json',
    )
    monkeypatch.setattr(bridge, '_configuration', lambda server: config)
    executions = []

    def execute(server, arguments, *, submission_ref=None, ledger_context=None, note_ack=None):
        assert submission_ref == 'S001'
        executions.append(arguments)
        # The operation response remains uncertain; verified retained terminal
        # originals still own the public consumption hint for this exact call.
        return dict(code=2, result=dict(status='unknown', accepted=True, call_id=call))

    monkeypatch.setattr(bridge, '_execute', execute)
    publish = bridge._publish

    def host_dispatch(path, raw):
        publish(path, raw)
        if Path(path) == directory / 'submit.json':
            bridge._handle(server, raw)

    monkeypatch.setattr(bridge, '_publish', host_dispatch)
    assert bridge.main(['--submission-directory', str(directory), 'collect', '--call-id', call]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['handoff']['action'] == 'consume_terminal'
    assert result['handoff']['reason'] == 'original_terminal_verified'
    assert result['handoff']['call_id'] == call
    row_before = ledger.get(step, 'S001', read_only=True)
    assert row_before is not None
    assert row_before['state'] == 'unknown'
    assert row_before['call_id'] == call
    assert row_before['response']['call_id'] == call
    bridge._handle(server, (directory / 'submit.json').read_bytes())
    raw_handoff = c.read(directory / 'response.json')['result']['handoff']
    assert {k: v for k, v in raw_handoff.items() if k != 'instruction'} == {
        k: v for k, v in result['handoff'].items() if k != 'instruction'
    }
    assert result['handoff']['instruction'] == 'Original call complete.'
    assert len(executions) == 1
    assert backend.submits == 1 and len(e.Records(config).calls()) == 1
    assert ledger.get(step, 'S001', read_only=True) == row_before
