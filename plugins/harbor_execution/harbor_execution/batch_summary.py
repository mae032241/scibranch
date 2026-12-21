"""Retained original-call JSON, usage and verifier-reward summaries."""
from __future__ import annotations

import csv
from datetime import datetime
import json
import math
from pathlib import Path
import re

MAX_JSON_BYTES = 8 * 1024 * 1024
CSV_FIELDS = ('group', 'case', 'trial_name', 'status', 'scientific_reward',
              'infra_exception', 'input_tokens', 'cached_input_tokens',
              'output_tokens', 'total_tokens', 'usage_status', 'usage_source',
              'research_seconds', 'research_time_source', 'trial_seconds',
              'runner_seconds', 'shell_returncode', 'native_first_task_ready',
              'result_path', 'stdout_log', 'config_path', 'max_tokens', 'max_seconds',
              'original_work', 'verifier_status', 'verifier_infra_exception')


def read_json(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError('JSON exceeds finite read bound: ' + str(path))
    return json.loads(raw)


def write_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')
    temporary.replace(path)


def duration(phase):
    try:
        elapsed = (datetime.fromisoformat(phase['finished_at'].replace('Z', '+00:00'))
                   - datetime.fromisoformat(phase['started_at'].replace('Z', '+00:00'))).total_seconds()
        return elapsed if elapsed >= 0 else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def integer(value):
    return value if type(value) is int and value >= 0 else None


def usage_fields(context, source):
    context = context if isinstance(context, dict) else {}
    values = {key: integer(context.get(field)) for key, field in (
        ('input_tokens', 'n_input_tokens'), ('cached_input_tokens', 'n_cache_tokens'),
        ('output_tokens', 'n_output_tokens'))}
    incoming, outgoing = values['input_tokens'], values['output_tokens']
    values['total_tokens'] = incoming + outgoing if incoming is not None and outgoing is not None else None
    values['usage_status'] = 'observed' if values['total_tokens'] is not None else 'unknown'
    values['usage_source'] = source if any(value is not None for value in values.values() if not isinstance(value, str)) else None
    return values


def infrastructure_errors(error):
    errors = [error]
    if getattr(error, 'cleanup_error', None) is not None:
        errors.append(error.cleanup_error)
    return [dict(exception_type=type(item).__name__, exception_message=str(item)) for item in errors]


def initial_row(job):
    row = {key: None for key in CSV_FIELDS}
    row.update({key: job[key] for key in ('group', 'case', 'trial_name', 'result_path',
        'stdout_log', 'config_path', 'max_tokens', 'max_seconds')})
    row.update(status='not_started', usage_status='unknown')
    return row


def summarize(job, terminal, *, records=None):
    """Summarize a call, or only supplied verified records for an older seal.

    An absent supplied record is unknown, rather than evidence of absence.
    """
    def record(key, path):
        if records is None:
            return read_json(path)
        value = records.get(key)
        if isinstance(value, Exception):
            raise value
        return value

    row = initial_row(job)
    row.update(status='infra_error', shell_returncode=(terminal or {}).get('returncode'),
               runner_seconds=(terminal or {}).get('runner_seconds'))
    failures = []
    if terminal and terminal.get('outer_interrupted'):
        failures.append(dict(exception_type='OuterInterruption', exception_message='Original trial state requires manual same-call reconciliation; no retry.'))
    if terminal is not None and terminal.get('returncode') != 0:
        failures.append(dict(exception_type='HarborProcessError', exception_message='Harbor launcher did not exit with code zero.'))
    try:
        result = record('result', job['result_path'])
        if result.get('trial_name') != job['trial_name'] or not result.get('finished_at'):
            raise ValueError('Original Harbor result lacks the exact completed trial identity')
        if result.get('exception_info'):
            failures.append(result['exception_info'])
        for step in result.get('step_results') or []:
            if step.get('exception_info'):
                failures.append(step['exception_info'])
        row.update(usage_fields(result.get('agent_result'), 'harbor.agent_result'))
        row.update(research_seconds=duration(result.get('agent_execution')),
                   research_time_source='harbor.agent_execution (includes bounded finalization)',
                   trial_seconds=duration(result))
        rewards = (result.get('verifier_result') or {}).get('rewards')
        if isinstance(rewards, dict) and rewards and all(
                type(value) in (int, float) and math.isfinite(value) for value in rewards.values()):
            row['scientific_reward'] = rewards
        elif not job.get('defer_verification'):
            failures.append(dict(exception_type='MissingOriginalReward', exception_message='No finite original verifier rewards are available.'))
    except (OSError, ValueError, TypeError, AttributeError) as error:
        failures.append(dict(exception_type=type(error).__name__, exception_message=str(error)))
    trial_root = Path(job['result_path']).parent
    if job.get('score'):
        pass
    elif job['group'] == 'native':
        try:
            ready = record('native_ready', trial_root / 'agent/native-codex/task-first-ready.json')
            if ready is None and records is not None:
                row['infra_exception'] = failures or None
                row['status'] = 'infra_error' if failures else 'unknown'
                return row
            admitted = (isinstance(ready, dict) and re.fullmatch(r'[0-9a-f]{32}', str(ready.get('call_id', '')))
                and ready.get('server') == 'original_task' and ready.get('tool') == 'task_exec'
                and ready.get('cleanup_confirmed') is True and type(ready.get('returncode')) is int
                and ready['returncode'] == 0 and type(ready.get('confirmed_at')) in (int, float)
                and math.isfinite(ready['confirmed_at']))
            row['native_first_task_ready'] = bool(admitted)
            if not admitted:
                raise ValueError('Native trial lacks a real successful first task command')
        except (OSError, ValueError, TypeError, AttributeError) as error:
            row['native_first_task_ready'] = False
            failures.append(dict(exception_type='NativeAdmissionError', exception_message=str(error)))
    else:
        status_path = trial_root / 'agent/scidiscovery-host/final-status.json'
        if records is not None or status_path.is_file():
            try:
                status = record('framework_status', status_path)
                if status is not None:
                    usage = status.get('usage', {})
                    original = {target: usage.get(source) for source, target in (
                        ('input_tokens', 'n_input_tokens'), ('cached_input_tokens', 'n_cache_tokens'),
                        ('output_tokens', 'n_output_tokens'))}
                    row.update(usage_fields(original, 'scidiscovery-host/final-status.json:usage'))
            except (OSError, ValueError, TypeError, AttributeError) as error:
                failures.append(dict(exception_type='UsageRecordError', exception_message=str(error)))
    row['infra_exception'] = failures or None
    if not failures:
        row['status'] = ('unknown' if terminal is None else
            'awaiting_verification' if job.get('defer_verification') else 'graded')
    return row


def retain_original_work(row, original_work):
    """Keep verifier success separate from the immutable work outcome."""
    row.update(verifier_status=row['status'], verifier_infra_exception=row['infra_exception'],
        original_work=original_work)
    for key in ('input_tokens', 'cached_input_tokens', 'output_tokens', 'total_tokens',
            'usage_status', 'usage_source', 'research_seconds', 'research_time_source',
            'native_first_task_ready'):
        row[key] = original_work.get(key)
    row['infra_exception'] = [*(original_work.get('infra_exception') or []),
        *(row['verifier_infra_exception'] or [])] or None
    if row['status'] == 'graded':
        if original_work['status'] == 'infra_error':
            row['status'] = 'infra_error'
        elif original_work['status'] != 'awaiting_verification':
            row['status'] = 'original_work_unknown'
    return row


def publish_summary(run_root, rows):
    write_json(Path(run_root) / 'summary.json', dict(version=1, cases=rows,
        token_semantics='input includes cached input; total = input + output; null means unknown'))
    with (Path(run_root) / 'summary.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
                             for key, value in row.items()})
