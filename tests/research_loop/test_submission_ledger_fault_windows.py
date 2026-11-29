"""Protocol 34 Batch 5: 9 Fault-Window Acceptance Suite for the SQLite submission ledger.

Covers all 9 required fault-window acceptance scenarios in the fast deterministic
source lane plus real forked bridge.serve() + subprocess exp CLI round-trips in
the process_e2e lane.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from execution_fixtures import DifferentExternalIdentity, execution_registry, remote_registry
from test_mutable_run_inputs import fixed_code

from scidiscovery.research_loop import (
    accepted_budget,
    atomic_files,
    budget,
    contracts as c,
    controller,
    delivery,
    execution,
    experiment_client,
    experiments as e,
    fork_runtime,
    fork_service,
    fork_sources,
    generic_delivery,
    generic_results,
    history,
    instance_archive,
    local_experiments,
    native,
    originals,
    submission_ledger,
    worker_execution_bridge as bridge,
)


class _SimulatedCrash(BaseException):
    """Uncaught abrupt process crash (bypasses bridge ``except Exception``)."""


def _local_launch(config, accepted, command, cwd):
    """Bind the call's retained outputs directory to ``<cwd>/artifacts``."""
    target = local_experiments.artifact_directory(config, accepted['call_id'])
    target.mkdir(parents=True, exist_ok=True)
    link = Path(cwd) / 'artifacts'
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)
    return command, cwd, lambda *args: link.unlink(missing_ok=True)


def _prepare_instance(
    tmp_path,
    *,
    name='instance',
    experiment_mode='local',
    execution_config=None,
    delivery_policy=None,
    resume_policy=None,
    max_tokens=200_000,
    max_seconds=3600,
    max_steps=12,
):
    root = tmp_path / name
    public = tmp_path / f'{name}-public'
    public.mkdir(parents=True, exist_ok=True)
    objective = public / 'objective.md'
    objective.write_text('Protocol 34 Batch 5 fault-window acceptance fixture.\n', encoding='utf-8')
    if execution_config is None and experiment_mode == 'local':
        execution_config = dict(
            executor='local_execution:command',
            configuration=dict(run_argv=[sys.executable], max_seconds=60),
        )
    node_budget_policy = (
        {role: dict(max_observed_tokens=20_000, max_seconds=120) for role in 'HWAE'}
        if (resume_policy is not None or delivery_policy is not None)
        else None
    )
    controller.prepare(
        root,
        objective,
        public,
        [sys.executable],
        max_tokens=max_tokens,
        max_seconds=max_seconds,
        max_steps=max_steps,
        model='fixture-model',
        reasoning_effort='medium',
        search_policy=None,
        experiment_mode=experiment_mode,
        execution_config=execution_config,
        node_budget_policy=node_budget_policy,
        delivery_policy=delivery_policy,
        resume_policy=resume_policy,
    )
    c.write(root / 'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'fault-window acceptance fixture')
    return root


def _bind_attempt(
    root,
    step,
    job,
    *,
    attempt=0,
    executor='local_execution:command',
    exec_config=None,
    prior_meter=None,
):
    work = c.workspace(root, step)
    origin = execution.origin(root, step)
    if exec_config is None:
        exec_config = (
            dict(run_argv=[sys.executable], max_seconds=60)
            if executor == 'local_execution:command'
            else dict(max_seconds=60)
        )
    if attempt == 0:
        origin.mkdir(parents=True, exist_ok=True)
        budget_slice = budget.accept_node(root, job)
        intent = dict(
            step=step,
            task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
            **(dict(budget_slice=budget_slice) if budget_slice is not None else {}),
            **native.profiles.binding(c.settings(root), job),
        )
        accepted_budget.accept_native(root, step, origin, intent)
    elif attempt == 1:
        meter = prior_meter or dict(input_tokens=120, cached_input_tokens=20, output_tokens=30)
        origin_intent = c.read(c.regular(origin / 'native-intent.json'))
        outcome_slice = (
            dict(budget.node_report(root, job, origin_intent, meter), usage_observed=True)
            if origin_intent.get('budget_slice') is not None
            else None
        )
        c.write(origin / 'usage.json', meter)
        c.write(
            origin / 'native-outcome.json',
            dict(
                returncode=1,
                stop_reason='interrupted',
                native_started=False,
                cleanup='observed_group_cleaned',
                usage=native.usage(root),
                **(dict(budget_slice=outcome_slice) if outcome_slice is not None else {}),
            ),
        )
        accepted_budget.accept_terminal(root, step, origin, meter=meter, unknown=False)
        cont_slice = (
            budget.accept_continuation(root, job, [origin])
            if origin_intent.get('budget_slice') is not None
            else None
        )
        record1 = origin / 'continuations' / '001'
        record1.mkdir(parents=True, exist_ok=True)
        intent1 = dict(
            step=step,
            attempt=1,
            task_ref=c.record_ref(root / 'jobs' / f'{step:03d}.json'),
            root_intent_ref=c.record_ref(c.regular(origin / 'native-intent.json')),
            previous=execution.proof(origin),
            continuation_kind='repair',
            **(dict(budget_slice=cont_slice) if cont_slice is not None else {}),
            **native.profiles.binding(c.settings(root), job),
        )
        accepted_budget.accept_native(root, step, record1, intent1)
    else:
        raise ValueError(f'Unsupported test attempt {attempt}')
    config_path = work / 'work/experiment-config.json'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config = e.configure(root, step, executor, exec_config, config_path)
    return work, config, config_path


def _make_bridge_server(root, step, attempt, config_path, config, *, launch=_local_launch):
    work = c.workspace(root, step)
    directory = work / bridge.SUBMISSION_DIRECTORY
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    client_stub = c.read(c.regular(config_path))
    resolved = experiment_client.resolve(config_path, client_stub)
    assert resolved == config
    private = Path(config['record_dir']).parent
    diagnostic = private / 'bridge-diagnostics'
    diagnostic.mkdir(mode=0o700, parents=True, exist_ok=True)
    ledger_file = submission_ledger.for_configuration(config, root=root)
    record = execution.record(root, step, attempt)
    identity = execution.identity(root, step, attempt)
    return SimpleNamespace(
        directory=directory,
        work=work,
        config_path=config_path,
        client=client_stub,
        configuration=config,
        root=root,
        ledger_path=ledger_file,
        config_sha256=submission_ledger.canonical_sha256(config),
        launch=launch,
        environment={},
        diagnostic_clean=lambda value, limit: value[:limit] if limit is not None else value,
        diagnostic=diagnostic / 'latest-error.json',
        record=record,
        identity=identity,
        stop=threading.Event(),
    )


def _send(server, submission_ref, arguments, *, retained=False):
    raw = bridge._encoded(dict(submission_ref=submission_ref, arguments=arguments))
    bridge._handle(server, raw, retained=retained)
    return raw, c.read(server.directory / 'response.json')


def _seal_w_step(root, step, payload, *, attempt=0):
    record = execution.record(root, step, attempt)
    job = c.read(c.regular(root / 'jobs' / f'{step:03d}.json'))
    cur_intent = c.read(c.regular(record / 'native-intent.json'))
    full = {
        'consultation_question': None,
        'implementation_selection': None,
        'mechanism_findings': None,
        'candidate_nominations': None,
        **payload,
    }
    meter = dict(input_tokens=10, cached_input_tokens=2, output_tokens=4)
    outcome_slice = (
        dict(budget.node_report(root, job, cur_intent, meter), usage_observed=True)
        if cur_intent.get('budget_slice') is not None
        else None
    )
    c.write(record / 'science-output.json', full)
    c.write(record / 'usage.json', meter)
    extra = {}
    if attempt >= 1:
        boot_id = budget.clock_stamp()['boot_id']
        binding = dict(path=str(record / 'native-intent.json'))
        processes = {}
        for index, name in enumerate(('runner-process.json', 'native-process.json'), 1):
            pid = 100000 + index
            c.write(
                record / name,
                dict(
                    task_ref=binding,
                    boot_id=boot_id,
                    pid=pid,
                    start_ticks=2000 + index,
                    pgid=pid,
                    sid=pid,
                    ppid=999,
                ),
            )
            processes[name] = dict(path=str(record / name))
        extra['execution_processes'] = processes
    c.write(
        record / 'native-outcome.json',
        dict(
            returncode=0,
            stop_reason=None,
            native_started=attempt >= 1,
            cleanup='observed_group_cleaned',
            usage=native.usage(root),
            raw_ref=c.file_ref(record / 'science-output.json'),
            **(dict(budget_slice=outcome_slice) if outcome_slice is not None else {}),
            **extra,
        ),
    )
    return c.seal_result(root, step)


def _run_exp_cli(submission_dir, arguments):
    cmd = [
        sys.executable,
        '-m',
        'scidiscovery.research_loop.worker_execution_bridge',
        '--submission-directory',
        str(submission_dir),
        '--',
        *arguments,
    ]
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=os.environ.copy(),
    )
    assert completed.stdout.strip(), f'Empty exp stdout (rc={completed.returncode}): {completed.stderr}'
    return completed.returncode, json.loads(completed.stdout)


# ---------------------------------------------------------------------------
# Fault Window 1: Register interrupted after commit -> recover -> collect -> retry
# ---------------------------------------------------------------------------


def test_fw1_register_interrupted_after_commit_recovers_survives_collect_and_retry(
    tmp_path, monkeypatch, execution_registry, fixed_code
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    script = work / 'code/train.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"candidate-bytes-v1")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "loss", "value": 0.125, "direction": "min"}],\n'
        '    "outputs": [{"path": "artifacts/model.bin"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    # S001: Real Local exp run produces artifact and completed.json; defer
    # execution-observation.json so S003 exp collect writes it after register.
    real_record_observation = e.record_observation
    monkeypatch.setattr(e, 'record_observation', lambda *args, **kwargs: None)
    _, run_reply = _send(
        server,
        'S001',
        [
            'run',
            '--experiment-dir', 'experiments/baseline',
            '--script', 'code/train.py',
            '--declare', 'baseline',
            '--question', 'Measure baseline loss',
            '--criterion', 'Keep if loss < 0.5',
        ],
    )
    monkeypatch.setattr(e, 'record_observation', real_record_observation)
    assert run_reply['code'] == 0
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    call_dir = e.Records(config).directory(call_id)
    assert (call_dir / 'completed.json').is_file()
    assert not (call_dir / 'execution-observation.json').exists()

    # S002: exp register commits registrations/0001.json via staged os.link,
    # then crashes before sealing completed in the SQLite ledger.
    register_args = [
        'register',
        '--call-id', call_id,
        '--artifact', 'artifacts/model.bin',
        '--label', 'Baseline candidate',
        '--metric', 'loss',
    ]
    register_calls = []
    real_publish_registration = e.publish_registration

    def counted_publish_registration(*args, **kwargs):
        register_calls.append(1)
        return real_publish_registration(*args, **kwargs)

    real_record_response = submission_ledger.SubmissionLedger.record_response

    def crash_on_s002_seal(self, step, submission_ref, *args, **kwargs):
        if step == 1 and submission_ref == 'S002' and kwargs.get('state') == 'completed':
            raise _SimulatedCrash('interrupted after registrations/0001.json commit, before ledger seal')
        return real_record_response(self, step, submission_ref, *args, **kwargs)

    monkeypatch.setattr(e, 'publish_registration', counted_publish_registration)
    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'record_response', crash_on_s002_seal)
    raw_s002 = bridge._encoded(dict(submission_ref='S002', arguments=register_args))
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s002)
    monkeypatch.setattr(submission_ledger.SubmissionLedger, 'record_response', real_record_response)

    reg_file = call_dir / 'registrations/0001.json'
    assert reg_file.is_file()
    assert register_calls == [1]
    row_before = ledger.get(1, 'S002')
    assert row_before is not None
    assert row_before['state'] == 'dispatched'
    assert row_before['response_json'] is None

    # Forbid re-executing publish_registration during all recovery paths.
    monkeypatch.setattr(
        e,
        'publish_registration',
        lambda *args, **kwargs: pytest.fail('Registration recovery must not re-run publish_registration'),
    )

    # First retry (same ref S002) recovers and seals completed.
    bridge._handle(server, raw_s002)
    first_recovered = c.read(server.directory / 'response.json')
    assert first_recovered['code'] == 0
    first_result = first_recovered['result']
    assert first_result['status'] == 'registered'
    assert first_result['call_id'] == call_id
    assert first_result['artifact'] == 'artifacts/model.bin'
    assert first_result['already_registered'] is False
    assert first_result['candidate_id'] == 'W001-C001/artifacts/model.bin'
    assert ledger.get(1, 'S002')['state'] == 'completed'

    # S003: exp collect runs normally and writes execution-observation.json.
    _, collect_reply = _send(server, 'S003', ['collect', '--call-id', call_id])
    assert collect_reply['code'] == 0
    assert collect_reply['result']['status'] == 'collected'
    assert (call_dir / 'execution-observation.json').is_file()

    # Retry S002 AFTER collect via BOTH same-ref retry and exp resume.
    bridge._handle(server, raw_s002)
    second_same_ref = c.read(server.directory / 'response.json')
    assert second_same_ref['code'] == 0
    assert second_same_ref['result'] == first_result

    _, resume_reply = _send(server, 'S004', ['resume', '--submission-ref', 'S002'])
    assert resume_reply['code'] == 0
    resume_result = resume_reply['result']
    assert resume_result['status'] == 'registered'
    assert resume_result['submission_ref'] == 'S002'
    assert resume_result['recovery']['attempt'] == 0
    stripped_resume = {k: v for k, v in resume_result.items() if k not in {'submission_ref', 'recovery'}}
    assert stripped_resume == first_result

    # Strictly 1 registration file and strictly 1 projected candidate.
    regs = e.call_registrations(call_dir, call_id=call_id, scope=config['scope'])
    assert len(regs) == 1
    completed_doc = c.read(call_dir / 'completed.json')
    projected = generic_results.candidates([
        dict(
            call_id=call_id,
            scope=config['scope'],
            status='known_success',
            result_protocol=e.LOCAL_RESULT_PROTOCOL,
            execution=dict(result=completed_doc['result']),
            outputs=completed_doc['outputs'],
            completed={},
            candidate_registrations=regs,
        )
    ])
    assert len(projected) == 1
    assert register_calls == [1]


# ---------------------------------------------------------------------------
# Fault Window 2: Fetch installed, interrupted before ledger seal (+ pre-link guard)
# ---------------------------------------------------------------------------


def test_fw2_fetch_installed_interrupted_before_seal_and_prelink_unrelated_file_guard(
    tmp_path, monkeypatch, execution_registry
):
    # --- Part A: os.link(staged, dest) succeeded, crash before fetches/0001.json & ledger seal ---
    root_a = _prepare_instance(tmp_path, name='fetch-installed')
    job_a = c.build_job(root_a, 1, 'W', [])
    work_a, config_a, config_path_a = _bind_attempt(root_a, 1, job_a, attempt=0)
    server_a = _make_bridge_server(root_a, 1, 0, config_path_a, config_a)
    ledger_a = submission_ledger.SubmissionLedger(server_a.ledger_path)

    payload_a = b'container imported source v1\n'
    sha_a = hashlib.sha256(payload_a).hexdigest()
    fetch_calls_a = []

    def transfer_a(source, staged_target):
        fetch_calls_a.append(source)
        staged = Path(staged_target)
        staged.write_bytes(payload_a)
        staged.chmod(0o644)
        return dict(source=source, path=str(staged), size_bytes=len(payload_a), sha256=sha_a)

    adapter_a = SimpleNamespace(fetch_file=transfer_a)
    monkeypatch.setattr(e, 'load', lambda cfg, **kw: adapter_a)

    real_publish_bytes = atomic_files.publish_bytes

    def crash_before_fetch_receipt(path, *args, **kwargs):
        if Path(path).parent.name == 'fetches':
            raise _SimulatedCrash('interrupted after os.link(staged, dest), before fetches/0001.json')
        return real_publish_bytes(path, *args, **kwargs)

    fetch_args_a = ['fetch', '--source', '/app/model.py', '--to', 'code/imported.py']
    raw_a = bridge._encoded(dict(submission_ref='S001', arguments=fetch_args_a))
    monkeypatch.setattr(atomic_files, 'publish_bytes', crash_before_fetch_receipt)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server_a, raw_a)
    monkeypatch.setattr(atomic_files, 'publish_bytes', real_publish_bytes)

    dest_a = work_a / 'code/imported.py'
    assert dest_a.is_file() and dest_a.read_bytes() == payload_a
    orig_ino_a = dest_a.stat().st_ino
    assert not (Path(config_a['record_dir']) / 'fetches').exists()
    row_a = ledger_a.get(1, 'S001')
    assert row_a['state'] == 'dispatched' and row_a['response_json'] is None
    assert row_a['staged_file_identity'][1] == orig_ino_a
    staged_a = Path(row_a['staged_path'])
    assert fetch_calls_a == ['/app/model.py']

    # Recovery must never contact the container adapter again.
    monkeypatch.setattr(
        e, 'load', lambda *args, **kwargs: pytest.fail('Fetch recovery must not re-load adapter')
    )

    _, resume_a = _send(server_a, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_a['code'] == 0
    assert resume_a['result']['status'] == 'fetched'
    assert resume_a['result']['source'] == '/app/model.py'
    assert resume_a['result']['path'] == 'code/imported.py'
    assert resume_a['result']['sha256'] == sha_a
    assert resume_a['result']['size_bytes'] == len(payload_a)

    receipt_a = Path(config_a['record_dir']) / 'fetches/0001.json'
    assert receipt_a.is_file()
    assert c.read(receipt_a)['sha256'] == sha_a
    assert ledger_a.get(1, 'S001')['state'] == 'completed'
    assert not staged_a.exists()
    assert dest_a.stat().st_ino == orig_ino_a

    # Same-ref retry returns the exact same fetched result with transfer count still 1.
    bridge._handle(server_a, raw_a)
    retry_a = c.read(server_a.directory / 'response.json')
    assert retry_a['code'] == 0
    assert retry_a['result'] == dict(
        status='fetched',
        source='/app/model.py',
        path='code/imported.py',
        size_bytes=len(payload_a),
        sha256=sha_a,
    )
    assert fetch_calls_a == ['/app/model.py']

    # --- Part B: Pre-link crash where a different file appears at dest before recovery ---
    root_b = _prepare_instance(tmp_path, name='fetch-prelink')
    job_b = c.build_job(root_b, 1, 'W', [])
    work_b, config_b, config_path_b = _bind_attempt(root_b, 1, job_b, attempt=0)
    server_b = _make_bridge_server(root_b, 1, 0, config_path_b, config_b)
    ledger_b = submission_ledger.SubmissionLedger(server_b.ledger_path)

    payload_b = b'staged container payload\n'
    sha_b = hashlib.sha256(payload_b).hexdigest()
    fetch_calls_b = []

    def transfer_b(source, staged_target):
        fetch_calls_b.append(source)
        staged = Path(staged_target)
        staged.write_bytes(payload_b)
        staged.chmod(0o644)
        return dict(source=source, path=str(staged), size_bytes=len(payload_b), sha256=sha_b)

    adapter_b = SimpleNamespace(fetch_file=transfer_b)
    monkeypatch.setattr(e, 'load', lambda cfg, **kw: adapter_b)

    real_install = e._install_container_fetch

    def crash_before_link(*args, **kwargs):
        raise _SimulatedCrash('interrupted after staging, before os.link(staged, dest)')

    fetch_args_b = ['fetch', '--source', '/app/other.py', '--to', 'code/target.py']
    raw_b = bridge._encoded(dict(submission_ref='S001', arguments=fetch_args_b))
    monkeypatch.setattr(e, '_install_container_fetch', crash_before_link)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server_b, raw_b)
    monkeypatch.setattr(e, '_install_container_fetch', real_install)

    dest_b = work_b / 'code/target.py'
    assert not dest_b.exists()
    assert fetch_calls_b == ['/app/other.py']

    # An unrelated file appears at dest before recovery.
    unrelated_bytes = b'unrelated author-created content\n'
    dest_b.parent.mkdir(parents=True, exist_ok=True)
    dest_b.write_bytes(unrelated_bytes)
    unrelated_ino = dest_b.stat().st_ino

    monkeypatch.setattr(
        e, 'load', lambda *args, **kwargs: pytest.fail('Pre-link recovery must not re-fetch')
    )
    assert e.recover_container_fetch(config_b, ledger_b.get(1, 'S001'), read_only=True) is None

    _, resume_b = _send(server_b, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_b['code'] != 0
    assert resume_b['result']['status'] != 'fetched'
    assert resume_b['result']['status'] == 'integrity_error'

    bridge._handle(server_b, raw_b)
    retry_b = c.read(server_b.directory / 'response.json')
    assert retry_b['code'] != 0
    assert retry_b['result']['status'] != 'fetched'
    assert retry_b['result']['status'] == 'integrity_error'

    # Unrelated file at dest was never overwritten and no receipt was published.
    assert dest_b.read_bytes() == unrelated_bytes
    assert dest_b.stat().st_ino == unrelated_ino
    assert not (Path(config_b['record_dir']) / 'fetches').exists()
    assert ledger_b.get(1, 'S001')['state'] == 'dispatched'
    assert fetch_calls_b == ['/app/other.py']


# ---------------------------------------------------------------------------
# Fault Window 3: Fetch installed, dest replaced with IDENTICAL-CONTENT new file
# ---------------------------------------------------------------------------


def test_fw3_fetch_destination_replaced_with_identical_content_refused(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    payload = b'identical content negative control bytes\n'
    expected_sha256 = hashlib.sha256(payload).hexdigest()
    fetch_calls = []

    def transfer(source, staged_target):
        fetch_calls.append(source)
        staged = Path(staged_target)
        staged.write_bytes(payload)
        staged.chmod(0o644)
        return dict(source=source, path=str(staged), size_bytes=len(payload), sha256=expected_sha256)

    adapter = SimpleNamespace(fetch_file=transfer)
    monkeypatch.setattr(e, 'load', lambda cfg, **kw: adapter)

    real_publish_bytes = atomic_files.publish_bytes

    def crash_before_receipt(path, *args, **kwargs):
        if Path(path).parent.name == 'fetches':
            raise _SimulatedCrash('interrupted after os.link, before fetches/0001.json')
        return real_publish_bytes(path, *args, **kwargs)

    fetch_args = ['fetch', '--source', '/app/model.py', '--to', 'code/model.py']
    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=fetch_args))
    monkeypatch.setattr(atomic_files, 'publish_bytes', crash_before_receipt)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s001)
    monkeypatch.setattr(atomic_files, 'publish_bytes', real_publish_bytes)

    dest = work / 'code/model.py'
    orig_ino = dest.stat().st_ino
    assert dest.read_bytes() == payload
    assert not (Path(config['record_dir']) / 'fetches').exists()

    # Replace dest with a brand-new inode carrying the EXACT SAME BYTES & SHA-256.
    replacement = dest.parent / '.replacement-same-bytes'
    replacement.write_bytes(payload)
    replacement.chmod(0o644)
    replacement_ino = replacement.stat().st_ino
    assert replacement_ino != orig_ino
    os.replace(replacement, dest)
    assert dest.stat().st_ino == replacement_ino != orig_ino
    assert hashlib.sha256(dest.read_bytes()).hexdigest() == expected_sha256

    monkeypatch.setattr(
        e, 'load', lambda *args, **kwargs: pytest.fail('Negative-control recovery must not re-fetch')
    )

    # Both read-only inspection and write recovery must refuse to adopt the replacement.
    row = ledger.get(1, 'S001')
    assert e.recover_container_fetch(config, row, read_only=True) is None
    with pytest.raises(e.IntegrityError, match='changed'):
        e.recover_container_fetch(config, row, same_attempt=True, read_only=False)

    _, resume_reply = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_reply['code'] != 0
    assert resume_reply['result']['status'] != 'fetched'
    assert resume_reply['result']['status'] == 'integrity_error'

    bridge._handle(server, raw_s001)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] != 0
    assert retry_reply['result']['status'] != 'fetched'
    assert retry_reply['result']['status'] == 'integrity_error'

    assert not (Path(config['record_dir']) / 'fetches').exists()
    assert ledger.get(1, 'S001')['state'] == 'dispatched'
    assert dest.stat().st_ino == replacement_ino
    assert dest.read_bytes() == payload
    assert fetch_calls == ['/app/model.py']


# ---------------------------------------------------------------------------
# Fault Window 4: Two different W steps both submit S001, cross-attempt recovery
# ---------------------------------------------------------------------------


def test_fw4_two_w_steps_submit_s001_cross_attempt_recovery_without_crosstalk(
    tmp_path, monkeypatch, execution_registry
):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))

    # Step 1 (W), Attempt 0 submits S001.
    job1 = c.build_job(root, 1, 'W', [])
    work1, config1_a0, config_path1 = _bind_attempt(root, 1, job1, attempt=0)
    (work1 / 'artifacts').mkdir(exist_ok=True)
    (work1 / 'artifacts/step1.txt').write_text('step 1 evidence\n', encoding='utf-8')
    server1_a0 = _make_bridge_server(root, 1, 0, config_path1, config1_a0)
    s1_args = ['memo', '--kind', 'finding', '--ref', 'artifacts/step1.txt', '--text', 'Step 1 unique finding']
    raw_s1, reply1_a0 = _send(server1_a0, 'S001', s1_args)
    assert reply1_a0['code'] == 0
    assert reply1_a0['result']['status'] == 'memo_recorded'
    assert reply1_a0['result']['kind'] == 'finding'
    assert reply1_a0['result']['refs'] == ['artifacts/step1.txt']

    # Restart Step 1 into Attempt 1, then seal Step 1 so the instance can advance to Step 3.
    _, config1_a1, config_path1 = _bind_attempt(root, 1, job1, attempt=1)
    server1_a1 = _make_bridge_server(root, 1, 1, config_path1, config1_a1)
    _seal_w_step(
        root,
        1,
        dict(scientific_result='Step 1 completed.', limitations=['Fixture only.'], stage_intent='handoff'),
        attempt=1,
    )

    # Step 2 (W) quick intermediate sealed step so the second target W step is Step 3.
    job2 = c.build_job(root, 2, 'W', [1])
    _bind_attempt(root, 2, job2, attempt=0)
    _seal_w_step(
        root,
        2,
        dict(scientific_result='Step 2 completed.', limitations=['Fixture only.'], stage_intent='handoff'),
    )

    # Step 3 (W), Attempt 0 ALSO submits S001 in the exact same instance SQLite ledger.
    job3 = c.build_job(root, 3, 'W', [2])
    work3, config3_a0, config_path3 = _bind_attempt(root, 3, job3, attempt=0)
    (work3 / 'artifacts').mkdir(exist_ok=True)
    (work3 / 'artifacts/step3.txt').write_text('step 3 evidence\n', encoding='utf-8')
    server3_a0 = _make_bridge_server(root, 3, 0, config_path3, config3_a0)
    s3_args = ['memo', '--kind', 'open', '--ref', 'artifacts/step3.txt', '--text', 'Step 3 unique open question']
    raw_s3, reply3_a0 = _send(server3_a0, 'S001', s3_args)
    assert reply3_a0['code'] == 0
    assert reply3_a0['result']['status'] == 'memo_recorded'
    assert reply3_a0['result']['kind'] == 'open'
    assert reply3_a0['result']['refs'] == ['artifacts/step3.txt']

    # Restart Step 3 into Attempt 1.
    _, config3_a1, config_path3 = _bind_attempt(root, 3, job3, attempt=1)
    server3_a1 = _make_bridge_server(root, 3, 1, config_path3, config3_a1)

    # Both (step=1, S001) and (step=3, S001) coexist cleanly with distinct monotonic submission_seq.
    row1 = ledger.get(1, 'S001')
    row3 = ledger.get(3, 'S001')
    assert row1 is not None and row3 is not None
    assert row1['step'] == 1 and row3['step'] == 3
    assert row1['submission_ref'] == 'S001' and row3['submission_ref'] == 'S001'
    assert row1['original_attempt'] == 0 and row3['original_attempt'] == 0
    assert row1['submission_seq'] < row3['submission_seq']
    assert row1['result_ref']['path'] != row3['result_ref']['path']

    # Forbid re-executing e.main during cross-attempt recovery.
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail('Cross-attempt recovery must not redispatch'))

    # Step 1 Attempt 1 recovers Step 1's exact S001 (original_attempt=0), zero cross-talk.
    _, resume1 = _send(server1_a1, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume1['code'] == 0
    assert resume1['result']['status'] == 'memo_recorded'
    assert resume1['result']['memo_id'] == 'M001'
    assert resume1['result']['kind'] == 'finding'
    assert resume1['result']['refs'] == ['artifacts/step1.txt']
    assert resume1['result']['recovery'] == dict(
        submission_ref='S001',
        attempt=0,
        current_attempt_match=False,
        original_call_bound=False,
        same_turn_wait=False,
    )

    # Step 3 Attempt 1 recovers Step 3's exact S001 (original_attempt=0), zero cross-talk.
    _, resume3 = _send(server3_a1, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume3['code'] == 0
    assert resume3['result']['status'] == 'memo_recorded'
    assert resume3['result']['memo_id'] == 'M001'
    assert resume3['result']['kind'] == 'open'
    assert resume3['result']['refs'] == ['artifacts/step3.txt']
    assert resume3['result']['recovery'] == dict(
        submission_ref='S001',
        attempt=0,
        current_attempt_match=False,
        original_call_bound=False,
        same_turn_wait=False,
    )

    # Same-ref retry on each Attempt 1 also stays strictly scoped to its own step.
    bridge._handle(server1_a1, raw_s1)
    assert c.read(server1_a1.directory / 'response.json')['result']['refs'] == ['artifacts/step1.txt']
    bridge._handle(server3_a1, raw_s3)
    assert c.read(server3_a1.directory / 'response.json')['result']['refs'] == ['artifacts/step3.txt']

    assert [r['step'] for r in ledger.list_for_step(1)] == [1, 1]
    assert [r['step'] for r in ledger.list_for_step(3)] == [3, 3]


# ---------------------------------------------------------------------------
# Fault Window 5: memo and research-declare interrupted after publication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('command', ['memo', 'research-declare'])
def test_fw5_memo_and_research_declare_interrupted_after_publication(
    tmp_path, monkeypatch, execution_registry, command
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    _, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)
    record_dir = Path(config['record_dir'])

    arguments = (
        ['memo', '--kind', 'next', '--text', 'Inspect boundary condition next']
        if command == 'memo'
        else ['research-declare', '--declare', 'alpha', '--question', 'Does alpha improve convergence?']
    )

    # Interrupt immediately after staged os.link commits memos/M001.json or
    # research/000001.json (before research.json head update and ledger seal).
    real_link = e.os.link

    def crash_after_staged_link(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if Path(dst).parent.name in {'memos', 'research'}:
            raise _SimulatedCrash(f'interrupted right after os.link to {dst}')

    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=arguments))
    monkeypatch.setattr(e.os, 'link', crash_after_staged_link)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s001)
    monkeypatch.setattr(e.os, 'link', real_link)

    row_before = ledger.get(1, 'S001')
    assert row_before is not None
    assert row_before['state'] == 'dispatched'
    assert row_before['response_json'] is None
    staged_path = Path(row_before['staged_path'])
    if command == 'memo':
        assert (record_dir / 'memos/M001.json').is_file()
    else:
        assert (record_dir / 'research/000001.json').is_file()
        assert not (record_dir / 'research.json').exists()

    # Forbid re-executing e.main during recovery.
    monkeypatch.setattr(e, 'main', lambda *args: pytest.fail(f'Recovered {command} must not redispatch'))

    _, resume_reply = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_reply['code'] == 0
    result = resume_reply['result']
    if command == 'memo':
        assert result['status'] == 'memo_recorded'
        assert result['memo_id'] == 'M001'
        assert sorted(p.name for p in (record_dir / 'memos').iterdir()) == ['M001.json']
    else:
        assert result['status'] == 'research_declared'
        assert result['mechanism_ref'] == 'w001.alpha'
        assert result['research']['revision'] == 1
        assert (record_dir / 'research.json').is_file()
        assert c.read(record_dir / 'research.json')['revision'] == 1
        assert sorted(p.name for p in (record_dir / 'research').iterdir()) == ['000001.json']

    assert ledger.get(1, 'S001')['state'] == 'completed'
    assert not staged_path.exists()

    # Same-ref retry returns identical publication with zero duplicate files.
    bridge._handle(server, raw_s001)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] == 0
    if command == 'memo':
        assert retry_reply['result']['memo_id'] == 'M001'
        assert sorted(p.name for p in (record_dir / 'memos').iterdir()) == ['M001.json']
    else:
        assert retry_reply['result']['research']['revision'] == 1
        assert sorted(p.name for p in (record_dir / 'research').iterdir()) == ['000001.json']


# ---------------------------------------------------------------------------
# Fault Window 6: Native process restart, cross-attempt recovery preserving budget & call_id
# ---------------------------------------------------------------------------


def test_fw6_native_restart_cross_attempt_recovery_preserves_budget_and_call_id(
    tmp_path, execution_registry, fixed_code
):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job, attempt=0)

    launches = []

    def tracked_launch(cfg, accepted, command, cwd):
        launches.append(accepted['call_id'])
        return _local_launch(cfg, accepted, command, cwd)

    server_a0 = _make_bridge_server(root, 1, 0, config_path, config0, launch=tracked_launch)
    ledger = submission_ledger.SubmissionLedger(server_a0.ledger_path)

    script = work / 'code/sim.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import pathlib\n'
        'pathlib.Path("artifacts/out.txt").write_text("measured-once\\n", encoding="utf-8")\n',
        encoding='utf-8',
    )

    run_args = [
        'run',
        '--experiment-dir', 'experiments/run1',
        '--script', 'code/sim.py',
        '--declare', 'm1',
        '--question', 'Measure output once',
        '--criterion', 'Keep observed output',
        '--retain', 'artifacts/out.txt',
    ]
    raw_s001, run_reply = _send(server_a0, 'S001', run_args)
    assert run_reply['code'] == 0
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    assert launches == [call_id]
    assert len(e.Records(config0).calls()) == 1

    # Simulate native process restart into Attempt 1 with consumed Attempt 0 budget.
    prior_meter = dict(input_tokens=300, cached_input_tokens=50, output_tokens=75)
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1, prior_meter=prior_meter)

    usage_before = native.usage(root)
    budget_head_before = accepted_budget.read(root)
    ledger_files_before = {p.name: p.read_bytes() for p in (root / 'control-ledger').iterdir()}
    assert usage_before['observed_tokens'] > 0
    assert budget_head_before['dispatch_count'] == 2
    assert budget_head_before['continuation_count'] == 1

    def forbid_launch(*args, **kwargs):
        pytest.fail('Attempt 1 recovery must never launch a second execution')

    server_a1 = _make_bridge_server(root, 1, 1, config_path, config1, launch=forbid_launch)

    # Attempt 1 recovers S001 via exp resume --submission-ref S001.
    _, resume_reply = _send(server_a1, 'S002', ['resume', '--submission-ref', 'S001'])
    resume_result = resume_reply['result']
    assert resume_result['call_id'] == call_id
    assert resume_result['submission_ref'] == 'S001'
    assert resume_result['recovery'] == dict(
        submission_ref='S001',
        attempt=0,
        current_attempt_match=False,
        original_call_bound=True,
        same_turn_wait=False,
    )
    assert resume_result['handoff']['action'] == 'reconcile_or_stop'
    assert resume_result['handoff']['call_id'] == call_id

    # Attempt 1 same-ref retry of S001 also preserves original call_id without replay.
    bridge._handle(server_a1, raw_s001)
    retry_reply = c.read(server_a1.directory / 'response.json')
    assert retry_reply['result']['call_id'] == call_id

    # Original ledger row retains original_attempt=0 and bound call_id.
    row = ledger.get(1, 'S001')
    assert row['original_attempt'] == 0
    assert row['call_id'] == call_id

    # Explicit reconcile on Attempt 1 observes the original completed call without launching.
    _, reconcile_reply = _send(server_a1, 'S003', ['reconcile', '--call-id', call_id])
    assert reconcile_reply['code'] == 0
    assert reconcile_reply['result']['call_id'] == call_id
    assert reconcile_reply['result']['status'] == 'known_success'

    # Strictly 1 execution launched and exact consumed budget ledger preserved.
    assert launches == [call_id]
    assert len(e.Records(config1).calls()) == 1
    assert native.usage(root) == usage_before
    assert accepted_budget.read(root)['dispatch_count'] == budget_head_before['dispatch_count']
    assert accepted_budget.read(root)['continuation_count'] == budget_head_before['continuation_count']
    assert {p.name: p.read_bytes() for p in (root / 'control-ledger').iterdir()} == ledger_files_before


# ---------------------------------------------------------------------------
# Fault Window 7: External acceptance temporarily unknown -> pending reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('failure_mode', ['transport_error', 'crash_in_submit'])
def test_fw7_external_acceptance_temporarily_unknown_stays_pending_reconciliation(
    tmp_path, monkeypatch, remote_registry, fixed_code, failure_mode
):
    root = _prepare_instance(
        tmp_path,
        experiment_mode='local',
        execution_config=dict(executor='remote_execution:fixture', configuration=dict(max_seconds=60)),
    )
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(
        root,
        1,
        job,
        attempt=0,
        executor='remote_execution:fixture',
        exec_config=dict(max_seconds=60),
    )
    server = _make_bridge_server(root, 1, 0, config_path, config, launch=lambda *args: pytest.fail('remote only'))
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    payload_file = work / 'code/payload.json'
    payload_file.parent.mkdir(parents=True, exist_ok=True)
    payload_file.write_text(json.dumps(dict(message='remote-original')), encoding='utf-8')

    external_submits = []
    observed_pre_submit_row = {}

    def uncertain_submit(self, descriptor):
        # Verify call_id is ALREADY durably bound in state='dispatched' in SQLite
        # before entering the external provider call (no open write transaction).
        row_at_submit = ledger.get(1, 'S001', read_only=True)
        observed_pre_submit_row['row'] = row_at_submit
        external_submits.append(descriptor.name)
        if failure_mode == 'crash_in_submit':
            raise _SimulatedCrash('process terminated while awaiting external submit ack')
        raise RuntimeError('Uncertain provider transport timeout after dispatch')

    monkeypatch.setattr(DifferentExternalIdentity, 'submit', uncertain_submit)

    run_args = [
        'run',
        '--payload', 'code/payload.json',
        '--new-plan',
        '--declare', 'ext1',
        '--question', 'Submit external trial',
        '--criterion', 'Reconcile if outcome uncertain',
    ]
    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=run_args))

    if failure_mode == 'crash_in_submit':
        with pytest.raises(_SimulatedCrash):
            bridge._handle(server, raw_s001)
    else:
        bridge._handle(server, raw_s001)
        first_reply = c.read(server.directory / 'response.json')
        assert first_reply['code'] == 2
        assert first_reply['result']['status'] == 'unknown'

    assert len(external_submits) == 1
    call_id = external_submits[0]

    # Pre-submit ledger binding verified.
    assert observed_pre_submit_row['row'] is not None
    assert observed_pre_submit_row['row']['state'] == 'dispatched'
    assert observed_pre_submit_row['row']['call_id'] == call_id

    row_after = ledger.get(1, 'S001')
    assert row_after['call_id'] == call_id
    assert row_after['state'] == ('dispatched' if failure_mode == 'crash_in_submit' else 'unknown')

    # Same-ref retry reports unknown / pending reconciliation with original call_id; submit count == 1.
    bridge._handle(server, raw_s001)
    retry_reply = c.read(server.directory / 'response.json')
    assert retry_reply['code'] == 2
    assert retry_reply['result']['status'] == 'unknown'
    assert retry_reply['result']['call_id'] == call_id
    assert retry_reply['result']['handoff']['action'] == 'reconcile_or_stop'
    assert external_submits == [call_id]

    # exp resume --submission-ref S001 reports unknown / pending reconciliation with original call_id.
    _, resume_reply = _send(server, 'S002', ['resume', '--submission-ref', 'S001'])
    assert resume_reply['code'] == 2
    assert resume_reply['result']['status'] == 'unknown'
    assert resume_reply['result']['call_id'] == call_id
    assert resume_reply['result']['submission_ref'] == 'S001'
    assert resume_reply['result']['handoff']['action'] == 'reconcile_or_stop'
    assert external_submits == [call_id]


# ---------------------------------------------------------------------------
# Fault Window 8: Old success recovered later after newer caller error -> ordered by submission_seq
# ---------------------------------------------------------------------------


def test_fw8_old_success_recovered_later_preserves_newer_terminal_caller_error_by_seq(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    _, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    server = _make_bridge_server(root, 1, 0, config_path, config)
    ledger = submission_ledger.SubmissionLedger(server.ledger_path)

    clock = [1_700_000_000.0]
    monkeypatch.setattr(submission_ledger.time, 'time', lambda: clock[0])

    # T1: S001 (submission_seq=1) publishes memos/M001.json on disk, crashes before ledger seal.
    real_link = e.os.link

    def crash_after_memo_link(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if Path(dst).parent.name == 'memos':
            raise _SimulatedCrash('interrupted after memos/M001.json link')

    s1_args = ['memo', '--kind', 'next', '--text', 'Earlier committed memo']
    raw_s001 = bridge._encoded(dict(submission_ref='S001', arguments=s1_args))
    monkeypatch.setattr(e.os, 'link', crash_after_memo_link)
    with pytest.raises(_SimulatedCrash):
        bridge._handle(server, raw_s001)
    monkeypatch.setattr(e.os, 'link', real_link)

    row1_before = ledger.get(1, 'S001')
    assert row1_before['submission_seq'] == 1
    assert row1_before['state'] == 'dispatched'

    # T2 > T1: S002 (submission_seq=2) is a caller error (missing script).
    clock[0] = 1_700_000_100.0
    s2_args = ['run', '--script', 'code/does-not-exist.py']
    _, s2_reply = _send(server, 'S002', s2_args)
    assert s2_reply['code'] == 2
    assert s2_reply['result']['status'] == 'caller_error'
    assert s2_reply['result']['accepted'] is False

    row2 = ledger.get(1, 'S002')
    assert row2['submission_seq'] == 2
    assert row2['state'] == 'caller_error'

    # Before S001 recovery, terminal_caller_error already selects S002.
    before_recovery = bridge.terminal_caller_error(root, job, server.record)
    assert before_recovery is not None
    assert before_recovery['arguments'] == s2_args

    # T3 >> T2: Later, S001 is recovered via exp resume --submission-ref S001.
    # S001 transitions to completed with updated_at=T3 > row2['updated_at'],
    # while keeping submission_seq=1 < 2.
    clock[0] = 1_700_005_000.0
    _, s3_reply = _send(server, 'S003', ['resume', '--submission-ref', 'S001'])
    assert s3_reply['code'] == 0
    assert s3_reply['result']['status'] == 'memo_recorded'
    assert s3_reply['result']['memo_id'] == 'M001'

    row1_after = ledger.get(1, 'S001')
    assert row1_after['state'] == 'completed'
    assert row1_after['submission_seq'] == 1
    assert row1_after['updated_at'] > row2['updated_at']

    # terminal_caller_error MUST still return S002 (ordered strictly by submission_seq).
    after_recovery = bridge.terminal_caller_error(root, job, server.record)
    assert after_recovery == before_recovery
    assert after_recovery['arguments'] == s2_args

    # Positive contrast: a genuinely newer succeeding effect (S004, seq=4 > 2) clears it.
    clock[0] = 1_700_006_000.0
    _, s4_reply = _send(server, 'S004', ['memo', '--kind', 'next', '--text', 'Newer effect clears error'])
    assert s4_reply['code'] == 0
    assert ledger.get(1, 'S004')['submission_seq'] > row2['submission_seq']
    assert bridge.terminal_caller_error(root, job, server.record) is None


# ---------------------------------------------------------------------------
# Fault Window 9: Same-version fork containing SQLite scientific artifact
# ---------------------------------------------------------------------------


def test_fw9_same_version_fork_excludes_ledger_and_delivers_sqlite_scientific_artifact(
    tmp_path, monkeypatch, execution_registry
):
    delivery_target = tmp_path / 'delivery-target'
    delivery_target.mkdir()
    delivery_policy = dict(
        closeout_a=dict(max_observed_tokens=1000, max_seconds=30),
        inflight_tokens=100,
        cleanup_seconds=5,
        submit_seconds=20,
        confirm_seconds=10,
        adapter=generic_delivery.descriptor(delivery_target),
    )
    parent = _prepare_instance(tmp_path, name='parent', delivery_policy=delivery_policy)

    # Step 1 (W): produces a real SQLite database at artifacts/results.sqlite
    # and registers it as a managed candidate via real code_versions + Local run.
    job1 = c.build_job(parent, 1, 'W', [])
    work1, config1, config_path1 = _bind_attempt(parent, 1, job1, attempt=0)
    server1 = _make_bridge_server(parent, 1, 0, config_path1, config1)

    script = work1 / 'code/make_db.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib, sqlite3\n'
        'db = pathlib.Path("artifacts/results.sqlite")\n'
        'conn = sqlite3.connect(str(db))\n'
        'conn.execute("CREATE TABLE metrics (k TEXT PRIMARY KEY, v REAL)")\n'
        'conn.execute("INSERT INTO metrics VALUES (\'accuracy\', 0.9875)")\n'
        'conn.commit()\n'
        'conn.close()\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "accuracy", "value": 0.9875, "direction": "max"}],\n'
        '    "outputs": [{"path": "artifacts/results.sqlite", "label": "SQLite results"}],\n'
        '    "candidates": [{"artifact": "artifacts/results.sqlite", "label": "SQLite candidate", "metric": "accuracy"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    _, run_reply = _send(
        server1,
        'S001',
        [
            'run',
            '--experiment-dir', 'experiments/sqlite_run',
            '--script', 'code/make_db.py',
            '--declare', 'sqlite_mech',
            '--question', 'Produce SQLite scientific database',
            '--criterion', 'Keep valid SQLite candidate',
        ],
    )
    assert run_reply['code'] == 0
    assert run_reply['result']['status'] == 'known_success'
    call_id = run_reply['result']['call_id']
    assert run_reply['result']['candidate_ids'] == ['W001-C001/artifacts/results.sqlite']

    retained_db = work1 / 'work/retained-experiments' / call_id / 'outputs/results.sqlite'
    expected_db_bytes = retained_db.read_bytes()
    assert expected_db_bytes.startswith(b'SQLite format 3\x00')

    # Keep a live WAL reader open while submitting S002 so -wal and -shm companion
    # files exist genuinely on disk alongside host-runtime/submission-ledger.sqlite,
    # and also populate .submission-staging for archive exclusion coverage.
    ledger_file = submission_ledger.ledger_path(parent)
    assert ledger_file.is_file()
    wal_pin = sqlite3.connect(str(ledger_file))
    try:
        wal_pin.execute('SELECT count(*) FROM submissions').fetchone()
        _, memo_reply = _send(server1, 'S002', ['memo', '--kind', 'next', '--text', 'Keep WAL active'])
        assert memo_reply['code'] == 0
        wal_path = Path(str(ledger_file) + '-wal')
        shm_path = Path(str(ledger_file) + '-shm')
        assert wal_path.is_file()
        assert shm_path.is_file()

        staging = submission_ledger.SubmissionLedger(ledger_file).ensure_staging_dir()
        (staging / '.meta-leftover.staged').write_bytes(b'staged')

        # Seal Step 1 nominating the SQLite candidate, then seal Step 2 (W) as the fork cut.
        _seal_w_step(
            parent,
            1,
            dict(
                scientific_result='Produced verified SQLite results artifact.',
                limitations=['Deterministic fixture only.'],
                stage_intent='decision',
                candidate_nominations=dict(
                    representatives=[
                        dict(
                            mechanism_ref='w001.sqlite_mech',
                            candidate='W001-C001/artifacts/results.sqlite',
                            reason='SQLite scientific artifact',
                        )
                    ],
                    extras=[],
                    gaps=[],
                ),
            ),
        )
        job2 = c.build_job(parent, 2, 'W', [1])
        _bind_attempt(parent, 2, job2, attempt=0)
        _seal_w_step(
            parent,
            2,
            dict(scientific_result='Completed cut step.', limitations=['Fixture only.'], stage_intent='handoff'),
        )
        with controller._writer(parent):
            pass

        # instance_archive must cleanly exclude ledger / -wal / -shm / .submission-staging with zero ledger gaps.
        archive_entries = list(instance_archive._inventory(parent))
        excluded_reasons = {row['path']: row['reason'] for row in archive_entries if row['kind'] == 'excluded'}
        assert excluded_reasons['host-runtime/submission-ledger.sqlite'] == 'host_private_submission_ledger'
        assert excluded_reasons['host-runtime/submission-ledger.sqlite-wal'] == 'host_private_submission_ledger'
        assert excluded_reasons['host-runtime/submission-ledger.sqlite-shm'] == 'host_private_submission_ledger'
        assert excluded_reasons['host-runtime/.submission-staging'] == 'host_private_submission_staging'
        gap_paths = {row['path'] for row in archive_entries if row['kind'] == 'gap'}
        assert not (gap_paths & (set(submission_ledger.LEDGER_EXCLUDED_PATHS) | {submission_ledger.STAGING_RELATIVE_DIR}))

        # Fork child at Step 2 via real fork_service.create.
        child = tmp_path / 'child'
        fork_limits = dict(max_tokens=100_000, max_seconds=300, max_steps=6)
        preview = fork_service.preview(parent, 2, child, budget=fork_limits)
        fork_service.create(
            parent,
            2,
            child,
            budget=fork_limits,
            expected_preview_id=preview['preview_id'],
            operation_id='fork-sqlite-artifact',
        )
    finally:
        wal_pin.close()

    # Assert forked child (manifest + inherited/ + child host-runtime) excludes ledger, -wal, -shm, staging.
    child_manifest = fork_sources.validate_manifest(child, full=True)
    for entry in child_manifest['entries']:
        assert not submission_ledger.is_excluded_path(entry['path'])
        assert not Path(entry['storage_path']).name.startswith('submission-ledger.sqlite')
    for excluded in (*submission_ledger.LEDGER_EXCLUDED_PATHS, submission_ledger.STAGING_RELATIVE_DIR):
        assert not (child / excluded).exists()
    for origin_key in child_manifest['origins']:
        inherited_hr = child / originals.FORK_DIRECTORY / 'inherited' / origin_key / 'host-runtime'
        for name in (
            'submission-ledger.sqlite',
            'submission-ledger.sqlite-wal',
            'submission-ledger.sqlite-shm',
            '.submission-staging',
        ):
            assert not (inherited_hr / name).exists()

    # Assert fork_sources._Closure and _validate_manifest explicitly reject ledger paths.
    closure = fork_sources._Closure()
    parent_owner = originals.node(parent, 1)
    for forbidden_path in (
        'host-runtime/submission-ledger.sqlite',
        'host-runtime/submission-ledger.sqlite-wal',
        'host-runtime/submission-ledger.sqlite-shm',
        'host-runtime/.submission-staging/tmp.staged',
    ):
        with pytest.raises(ValueError, match='submission ledger'):
            closure.add(parent_owner, forbidden_path)
        with pytest.raises(ValueError, match='submission ledger'):
            closure.reference(parent_owner, forbidden_path, proof=dict(size_bytes=1))
        bad_manifest = copy.deepcopy(child_manifest)
        bad_manifest['entries'].append(
            dict(
                origin_identity=child_manifest['source']['origin_identity'],
                path=forbidden_path,
                size_bytes=1,
                mode=0o400,
                storage_path='inherited/forbidden/' + forbidden_path,
                visibility='host_proof',
            )
        )
        with pytest.raises(ValueError, match='submission ledger'):
            fork_sources._validate_manifest(child / originals.FORK_DIRECTORY, bad_manifest)

    # Removing parent's private submission ledger must not affect child resolution or delivery.
    for path in (ledger_file, Path(str(ledger_file) + '-wal'), Path(str(ledger_file) + '-shm')):
        path.unlink(missing_ok=True)

    # Child completes Step 2, resolves and delivers artifacts/results.sqlite with exact bytes preserved.
    child_job2 = fork_runtime.build_selected_job(child, 2)
    c.write(child / 'host-started.json', budget.clock_stamp())
    budget.transition(child, 'advance', 'child delivery fixture')
    _bind_attempt(child, 2, child_job2, attempt=0)
    _seal_w_step(
        child,
        2,
        dict(scientific_result='Child step 2 completed.', limitations=['Fixture only.'], stage_intent='handoff'),
    )

    child_sources = history.source_sequence(child, 3)
    receipts = [dict(step=j['step'], seal_ref=sha) for j, _, _, sha in child_sources]
    catalogue = delivery.catalogue_sources(child, receipts)
    assert len(catalogue['items']) == 1
    candidate_id = catalogue['items'][0]['candidate_id']

    frozen = delivery.freeze_sources(child, receipts, candidate_id=candidate_id)
    assert len(frozen['items']) == 1
    frozen_item = frozen['items'][0]
    assert frozen_item['candidate_id'] == candidate_id
    assert frozen_item['context']['candidate']['artifact'] == 'artifacts/results.sqlite'
    assert Path(frozen_item['objects']['artifact']['path']).read_bytes() == expected_db_bytes
    delivery.validate_sources(child, frozen)

    # Bind and invoke delivery on child (in-process promotion shim over real delivery._staged + delivery.invoke).
    budget.begin_closeout(child, 2, 3, 'deliver sqlite scientific artifact', delivery_sources=frozen)
    child_job3 = c.build_job(
        child, 3, 'A', [1, 2], purpose='closeout', source_cutoff=2, delivery_sources=frozen
    )
    record3 = execution.origin(child, 3)
    record3.mkdir(parents=True, exist_ok=True)
    slice3 = budget.accept_node(child, child_job3)
    intent3 = dict(
        step=3,
        task_ref=c.record_ref(child / 'jobs/003.json'),
        **(dict(budget_slice=slice3) if slice3 is not None else {}),
        **native.profiles.binding(c.settings(child), child_job3),
    )
    accepted_budget.accept_native(child, 3, record3, intent3)
    a_payload = dict(
        summary='Select inherited SQLite scientific candidate',
        scientific_result='Exact inherited SQLite artifact verified for local directory delivery.',
        limitations=['Deterministic fixture; no scientific qualification.'],
        implementation_selection=None,
        candidate_recommendation=candidate_id,
        selection_explanation=dict(
            criteria='Deliver the exact registered SQLite results artifact.',
            criteria_change=dict(
                status='unchanged',
                prior_criteria=None,
                changes=None,
                evidence=None,
                accepted_tradeoffs=None,
            ),
        ),
        progress_assessment=None,
        search_review=None,
        decision_request=None,
        portfolio_review=None,
        next_action='deliver',
        route_reason='Deliver SQLite scientific artifact from forked child',
    )
    meter3 = dict(input_tokens=8, cached_input_tokens=2, output_tokens=4)
    outcome_slice3 = (
        dict(budget.node_report(child, child_job3, intent3, meter3), usage_observed=True)
        if intent3.get('budget_slice') is not None
        else None
    )
    c.write(record3 / 'science-output.json', a_payload)
    c.write(record3 / 'usage.json', meter3)
    c.write(
        record3 / 'native-outcome.json',
        dict(
            returncode=0,
            stop_reason=None,
            native_started=False,
            cleanup='observed_group_cleaned',
            usage=native.usage(child),
            raw_ref=c.file_ref(record3 / 'science-output.json'),
            **(dict(budget_slice=outcome_slice3) if outcome_slice3 is not None else {}),
        ),
    )
    result3 = c.seal_result(child, 3)
    bound = delivery.binding(child, child_job3, result3)
    action_intent = budget.accept_action(
        child, 'submit', bound['operation_id'], bound['decision'], bound, 20
    )

    def local_directory_promote(spec, request, seconds, **kwargs):
        assert request['phase'] == 'promote'
        src_ref = request['object_refs']['artifact']
        src_path = Path(src_ref['path'])
        assert src_path.stat().st_size == src_ref['size_bytes']
        dest_dir = Path(request['target']['directory']) / request['operation_id']
        dest_dir.mkdir(parents=True, exist_ok=False)
        (dest_dir / 'artifact').write_bytes(src_path.read_bytes())
        return dict(
            operation_id=request['operation_id'],
            candidate_id=request['candidate_id'],
            artifact_ref=request['artifact_ref'],
            status='confirmed',
            note='exact_local_directory_delivery_confirmed',
        )

    monkeypatch.setattr(delivery, '_call', local_directory_promote)
    outcome = delivery.invoke(child, action_intent, 20)
    assert outcome['status'] == 'confirmed'
    assert outcome['cleanup_confirmed'] is True

    delivered_db = delivery_target / bound['operation_id'] / 'artifact'
    assert delivered_db.read_bytes() == expected_db_bytes
    verify_conn = sqlite3.connect(str(delivered_db))
    try:
        rows = verify_conn.execute("SELECT k, v FROM metrics WHERE k = 'accuracy'").fetchall()
    finally:
        verify_conn.close()
    assert rows == [('accuracy', 0.9875)]


# ---------------------------------------------------------------------------
# Process E2E Lane: Real forked worker_execution_bridge.serve() + subprocess exp CLI
# ---------------------------------------------------------------------------


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Bridge lifecycle uses Linux process identities')
def test_process_e2e_cli_run_register_collect_and_cross_attempt_resume(tmp_path, execution_registry):
    resume_policy = dict(
        max_attempts=2, protocol='codex_exec_resume', usage_scope='turn', output_repair=True
    )
    root = _prepare_instance(tmp_path, resume_policy=resume_policy)
    job = c.build_job(root, 1, 'W', [])
    work, config0, config_path = _bind_attempt(root, 1, job, attempt=0)

    script = work / 'code/experiment.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"e2e-candidate-bytes")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "loss", "value": 0.2, "direction": "min"}],\n'
        '    "outputs": [{"path": "artifacts/model.bin"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=_local_launch
    ) as submission_dir:
        rc1, decl = _run_exp_cli(
            submission_dir,
            ['research-declare', '--declare', 'baseline', '--question', 'Check E2E baseline'],
        )
        assert rc1 == 0 and decl['status'] == 'research_declared'
        assert decl['mechanism_ref'] == 'w001.baseline'

        rc2, run_out = _run_exp_cli(
            submission_dir,
            [
                'run',
                '--experiment-dir', 'experiments/e2e',
                '--script', 'code/experiment.py',
                '--mechanism', 'w001.baseline',
                '--question', 'Measure E2E loss',
                '--criterion', 'Keep if loss < 0.5',
            ],
        )
        assert rc2 == 0 and run_out['status'] == 'known_success'
        call_id = run_out['call_id']

        rc3, reg_out = _run_exp_cli(
            submission_dir,
            [
                'register',
                '--call-id', call_id,
                '--artifact', 'artifacts/model.bin',
                '--label', 'E2E Candidate',
                '--metric', 'loss',
            ],
        )
        assert rc3 == 0 and reg_out['status'] == 'registered'
        assert reg_out['candidate_id'] == 'W001-C001/artifacts/model.bin'

        rc4, col_out = _run_exp_cli(submission_dir, ['collect', '--call-id', call_id])
        assert rc4 == 0 and col_out['status'] == 'collected'

        rc5, res_reg = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S003'])
        assert rc5 == 0 and res_reg['status'] == 'registered'
        assert res_reg['candidate_id'] == reg_out['candidate_id']

        rc6, memo_out = _run_exp_cli(
            submission_dir,
            ['memo', '--kind', 'finding', '--ref', 'C001/artifacts/model.bin', '--text', 'E2E verified'],
        )
        assert rc6 == 0 and memo_out['status'] == 'memo_recorded'
        assert memo_out['memo_id'] == 'M001'

    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    rows_a0 = ledger.list_for_attempt(1, 0, read_only=True)
    assert [r['submission_ref'] for r in rows_a0] == ['S001', 'S002', 'S003', 'S004', 'S005', 'S006']
    assert [r['submission_seq'] for r in rows_a0] == [1, 2, 3, 4, 5, 6]
    call_dir = e.Records(config0).directory(call_id)
    assert len(e.call_registrations(call_dir, call_id=call_id, scope=config0['scope'])) == 1

    # Restart native process into Attempt 1 and verify cross-attempt CLI resume preserves budget & call_id.
    prior_meter = dict(input_tokens=200, cached_input_tokens=40, output_tokens=50)
    _, config1, config_path = _bind_attempt(root, 1, job, attempt=1, prior_meter=prior_meter)
    usage_before = native.usage(root)

    def forbid_launch(*args, **kwargs):
        raise AssertionError('Attempt 1 CLI resume must not launch a second execution')

    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=forbid_launch
    ) as submission_dir:
        rc_run, res_run = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S002'])
        assert rc_run == 2 and res_run['status'] == 'unknown'
        assert res_run['call_id'] == call_id
        assert res_run['handoff']['action'] == 'reconcile_or_stop'
        assert res_run['recovery']['attempt'] == 0
        assert res_run['recovery']['current_attempt_match'] is False
        assert res_run['recovery']['original_call_bound'] is True

        rc_r, res_reg_a1 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S003'])
        assert rc_r == 0 and res_reg_a1['status'] == 'registered'
        assert res_reg_a1['candidate_id'] == reg_out['candidate_id']
        assert res_reg_a1['recovery']['attempt'] == 0

        rc_m, res_memo_a1 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S006'])
        assert rc_m == 0 and res_memo_a1['status'] == 'memo_recorded'
        assert res_memo_a1['memo_id'] == 'M001'
        assert res_memo_a1['recovery']['attempt'] == 0

    assert len(e.Records(config1).calls()) == 1
    assert native.usage(root) == usage_before


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'linux', reason='Bridge lifecycle uses Linux process identities')
def test_process_e2e_cli_interrupted_publication_recovery_via_serve(
    tmp_path, monkeypatch, execution_registry
):
    root = _prepare_instance(tmp_path)
    job = c.build_job(root, 1, 'W', [])
    work, config, config_path = _bind_attempt(root, 1, job, attempt=0)
    record_dir = Path(config['record_dir'])

    script = work / 'code/run.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json, pathlib\n'
        'pathlib.Path("artifacts/model.bin").write_bytes(b"e2e-interrupted-model")\n'
        'pathlib.Path("artifacts/result.json").write_text(json.dumps({\n'
        '    "version": 1,\n'
        '    "metrics": [{"name": "score", "value": 0.9, "direction": "max"}],\n'
        '    "outputs": [{"path": "artifacts/model.bin"}],\n'
        '}), encoding="utf-8")\n',
        encoding='utf-8',
    )

    # S001: Real exp run via forked bridge.serve() + real subprocess exp CLI.
    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=_local_launch
    ) as submission_dir:
        rc1, run_out = _run_exp_cli(
            submission_dir,
            [
                'run',
                '--experiment-dir', 'experiments/run1',
                '--script', 'code/run.py',
                '--declare', 'first',
                '--question', 'Initial run',
                '--criterion', 'Keep valid artifact',
            ],
        )
        assert rc1 == 0 and run_out['status'] == 'known_success'
        call_id = run_out['call_id']

    # Inject three interrupted post-commit publications (register, memo, research-declare)
    # where staged os.link succeeds on disk before ledger seal & head update.
    server = _make_bridge_server(root, 1, 0, config_path, config)
    real_link = e.os.link

    def crash_after_link(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if Path(dst).parent.name in {'registrations', 'memos', 'research'}:
            raise _SimulatedCrash(f'interrupted right after os.link to {dst}')

    s2_raw = bridge._encoded(
        dict(
            submission_ref='S002',
            arguments=[
                'register',
                '--call-id', call_id,
                '--artifact', 'artifacts/model.bin',
                '--label', 'Recovered via serve',
                '--metric', 'score',
            ],
        )
    )
    s3_raw = bridge._encoded(
        dict(
            submission_ref='S003',
            arguments=['memo', '--kind', 'next', '--text', 'Recovered memo via serve'],
        )
    )
    s4_raw = bridge._encoded(
        dict(
            submission_ref='S004',
            arguments=['research-declare', '--declare', 'second', '--question', 'Recovered rev 2?'],
        )
    )

    monkeypatch.setattr(e.os, 'link', crash_after_link)
    for raw in (s2_raw, s3_raw, s4_raw):
        with pytest.raises(_SimulatedCrash):
            bridge._handle(server, raw)
    monkeypatch.setattr(e.os, 'link', real_link)

    # Leave S004 in submit.json as an unacknowledged retained request at bridge restart.
    bridge._publish(work / bridge.SUBMISSION_DIRECTORY / 'submit.json', s4_raw)
    assert c.read(record_dir / 'research.json')['revision'] == 1
    assert (record_dir / 'research/000002.json').is_file()

    # Restart real forked bridge.serve(): retained S004 settles at startup (repairing
    # research.json to revision 2), and real subprocess exp resume recovers S002/S003/S004.
    with bridge.serve(
        work / bridge.SUBMISSION_DIRECTORY, config_path, work, launch=_local_launch
    ) as submission_dir:
        assert c.read(record_dir / 'research.json')['revision'] == 2

        rc_s2, rec_s2 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S002'])
        assert rc_s2 == 0 and rec_s2['status'] == 'registered'
        assert rec_s2['candidate_id'] == 'W001-C001/artifacts/model.bin'

        rc_s3, rec_s3 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S003'])
        assert rc_s3 == 0 and rec_s3['status'] == 'memo_recorded'
        assert rec_s3['memo_id'] == 'M001'

        rc_s4, rec_s4 = _run_exp_cli(submission_dir, ['resume', '--submission-ref', 'S004'])
        assert rc_s4 == 0 and rec_s4['status'] == 'research_declared'
        assert rec_s4['mechanism_ref'] == 'w001.second'
        assert rec_s4['research']['revision'] == 2

    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    for ref in ('S002', 'S003', 'S004'):
        assert ledger.get(1, ref)['state'] == 'completed'
    call_dir = e.Records(config).directory(call_id)
    assert len(e.call_registrations(call_dir, call_id=call_id, scope=config['scope'])) == 1
    assert sorted(p.name for p in (record_dir / 'memos').iterdir()) == ['M001.json']
    assert sorted(p.name for p in (record_dir / 'research').iterdir()) == ['000001.json', '000002.json']
