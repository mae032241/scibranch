"""Execute the published-advice hook through its native shell command."""
import json
import os
import subprocess
import sys

import pytest

from scidiscovery.research_loop import budget_notice as notice

pytestmark = pytest.mark.process_e2e


def prepare(work):
    (work / 'work').mkdir(parents=True)
    notice.stage_helper(work)
    marker = work / 'python-runs'
    python = work / 'python marker'
    python.write_text(
        f'#!{sys.executable}\n'
        'import os, sys\n'
        f'with open({str(marker)!r}, "a") as stream: stream.write("run\\n")\n'
        f'os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n')
    python.chmod(0o700)
    declared = notice.definition(work, 0, python=str(python))
    return declared, marker


def publish(work, *, indent, alert=None):
    value = dict(scope=notice.SCOPE, updated_at_unix=123.,
        inflight_usage_unknown=True, target_state='reached')
    if alert is not None:
        value['closeout_notices'] = dict(token=alert)
    temporary = work / 'work/.budget-status.tmp'
    temporary.write_text(json.dumps(value, indent=indent, separators=(',', ':')) + '\n')
    os.replace(temporary, work / 'work/budget-status.json')
    return value


def run_hook(declared, *, event='PostToolUse', env=None):
    return subprocess.run(declared[event][0]['hooks'][0]['command'], shell=True,
        input='{}', text=True, capture_output=True, check=True, timeout=5, env=env)


@pytest.mark.parametrize('indent', [None, 2])
def test_quiet_published_status_skips_python_then_notice_runs_and_deduplicates(tmp_path, indent):
    work = tmp_path / "worker's workspace"
    declared, marker = prepare(work)
    publish(work, indent=indent)
    assert run_hook(declared).stdout == ''
    assert not marker.exists()

    alert = notice.closeout_notice(dict(role='A', research_strategy_version=3,
        advisory_scope_version=1), {}, dimension='token',
        target_reached=True, shared_reached=False)
    publish(work, indent=indent, alert=alert)
    assert json.loads(run_hook(declared).stdout) == dict(hookSpecificOutput=dict(
        hookEventName='PostToolUse', additionalContext=alert['text']))
    assert marker.read_text().splitlines() == ['run']
    assert run_hook(declared).stdout == ''
    assert marker.read_text().splitlines() == ['run', 'run']
    assert (work / 'work/.budget-notice-token').is_file()


@pytest.mark.parametrize('uncertain', ['missing', 'nonregular', 'symlink', 'read_error'])
def test_uncertain_prefilter_runs_python(tmp_path, uncertain):
    declared, marker = prepare(tmp_path)
    path = tmp_path / 'work/budget-status.json'
    env = None
    if uncertain == 'nonregular':
        path.mkdir()
    elif uncertain == 'symlink':
        publish(tmp_path, indent=2)
        path.rename(path.with_suffix('.original'))
        path.symlink_to(path.with_suffix('.original'))
    elif uncertain == 'read_error':
        publish(tmp_path, indent=2)
        tools = tmp_path / 'tools'
        tools.mkdir()
        head = tools / 'head'
        head.write_text('#!/bin/sh\nexit 2\n')
        head.chmod(0o700)
        env = dict(os.environ, PATH=str(tools))
    assert run_hook(declared, env=env).stdout == ''
    assert marker.read_text().splitlines() == ['run']


def test_prefilter_keeps_published_notice_validation(tmp_path):
    declared, marker = prepare(tmp_path)
    publish(tmp_path, indent=2, alert=dict(cause='invalid', text='Invalid notice'))
    assert run_hook(declared).stdout == ''
    assert marker.read_text().splitlines() == ['run']
    assert not (tmp_path / 'work/.budget-notice-token').exists()


def test_prefilter_reads_only_the_hint_size_limit(tmp_path):
    declared, marker = prepare(tmp_path)
    hint = tmp_path / 'work/budget-status.json'
    hint.write_text(json.dumps(dict(padding='x'*5000, closeout_notices={})))
    assert run_hook(declared).stdout == ''
    assert not marker.exists()
