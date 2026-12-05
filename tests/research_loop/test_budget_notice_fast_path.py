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


def publish(work, *, indent, alert=None, keys=None, dimension='token'):
    value = dict(scope=notice.SCOPE, updated_at_unix=123.,
        inflight_usage_unknown=True, target_state='reached')
    if alert is not None:
        value['closeout_notices'] = {dimension: alert}
    if keys is not None:
        value = dict(notice_keys=keys, **value)
    temporary = work / 'work/.budget-status.tmp'
    temporary.write_text(json.dumps(value, indent=indent,
        separators=(',', ':') if indent is None else None) + '\n')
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


def test_missing_advisory_status_skips_python(tmp_path):
    declared, marker = prepare(tmp_path)
    assert run_hook(declared).stdout == ''
    assert not marker.exists()


@pytest.mark.parametrize('uncertain', ['nonregular', 'symlink', 'dangling_symlink', 'read_error'])
def test_uncertain_prefilter_runs_python(tmp_path, uncertain):
    declared, marker = prepare(tmp_path)
    path = tmp_path / 'work/budget-status.json'
    env = None
    if uncertain == 'nonregular':
        path.mkdir()
    elif uncertain in {'symlink', 'dangling_symlink'}:
        if uncertain == 'symlink':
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


@pytest.mark.parametrize('indent', [None, 2])
def test_current_receipts_skip_python_and_preserve_shared_escalation(tmp_path, indent):
    declared, marker = prepare(tmp_path)
    for key, options in (
            ('token-node', dict(target_reached=True, shared_reached=False)),
            ('token-shared-risk', dict(target_reached=True, shared_reached=False, shared_risk=True)),
            ('token-shared-exhausted', dict(target_reached=True, shared_reached=True))):
        alert = notice.closeout_notice(dict(role='W'), {}, dimension='token', **options)
        publish(tmp_path, indent=indent, alert=alert, keys=key)
        assert json.loads(run_hook(declared).stdout)['hookSpecificOutput']['additionalContext']==alert['text']
        count=len(marker.read_text().splitlines())
        assert run_hook(declared).stdout==''
        assert len(marker.read_text().splitlines())==count
        assert (tmp_path/'work'/('.budget-notice-'+key)).is_file()
    assert marker.read_text().splitlines()==['run']*3


@pytest.mark.parametrize('indent', [None, 2])
@pytest.mark.parametrize('total,resume_window,correction_window,stages', [
    (3600., 900., 240., [(899., 'time-shared-early'), (300., 'time-shared-risk-resume-closed'),
        (239., 'time-shared-risk-closed'), (0., 'time-shared-exhausted')]),
    (2000., 900., 240., [(899., 'time-shared-early'), (239., 'time-rework-closed'),
        (199., 'time-shared-risk-closed'), (0., 'time-shared-exhausted')]),
    (10000., 700., 500., [(999., 'time-shared-risk'), (699., 'time-shared-risk-resume-closed'),
        (499., 'time-shared-risk-closed'), (0., 'time-shared-exhausted')]),
])
def test_delivery_rework_transitions_deliver_then_skip_python(
        tmp_path, indent, total, resume_window, correction_window, stages):
    declared, marker = prepare(tmp_path)
    job = dict(role='A', evidence_return=dict(kind='delivery_review', corrections_used=0))
    for index, (remaining, key) in enumerate(stages, 1):
        alert = notice.closeout_notice(job, {}, dimension='time', target_reached=False,
            shared_reached=remaining == 0, shared_expired=remaining == 0,
            shared_risk=0 < remaining < .1 * total, shared_remaining=remaining,
            delivery_resume_closed=remaining < resume_window,
            delivery_rework_closed=remaining < correction_window)
        assert notice.notice_key('time', alert, shared_exhausted=remaining == 0) == key
        text = alert['text']
        assert len(text.encode('utf-8')) <= notice.MAX_NOTICE_BYTES
        if key == 'time-rework-closed':
            assert text.startswith('Rework window closed. A: finish independent probes')
            assert 'Time budget risk' not in text and 'Stop new probes' not in text
            assert 'continue_w' not in text and 'resume_research' not in text
        elif key == 'time-shared-exhausted':
            assert text.startswith('Time budget risk. A: conclude from originals; '
                'exact deliver or reject all with finish.')
        elif key == 'time-shared-risk-closed':
            assert text.startswith(f'Time budget risk (~{int(remaining)}s left). Stop new probes; '
                'conclude from originals and return deliver or finish JSON now.')
        value = publish(tmp_path, indent=indent, alert=alert, keys=key, dimension='time')
        assert notice.typed_notice_keys(value, {'time': alert}) == {'time': key}
        assert json.loads(run_hook(declared).stdout)['hookSpecificOutput']['additionalContext'] == alert['text']
        assert len(marker.read_text().splitlines()) == index
        assert run_hook(declared).stdout == ''
        assert len(marker.read_text().splitlines()) == index
        assert (tmp_path / 'work' / ('.budget-notice-' + key)).is_file()


@pytest.mark.parametrize('indent', [None, 2])
def test_legacy_rework_closed_hint_delivers_then_skips_python(tmp_path, indent):
    declared, marker = prepare(tmp_path)
    alert = dict(cause='shared', text=('Time budget risk. A: conclude from originals; '
        'exact deliver or reject all with finish. No correction/new W/E/extra FINAL; '
        'permissions hold; unknown usage != 0.'))
    key = 'time-rework-closed'
    value = publish(tmp_path, indent=indent, alert=alert, keys=key, dimension='time')
    assert notice.notice_key('time', alert) == key
    assert notice.published_notices(value) == {'time': alert}
    assert notice.typed_notice_keys(value, {'time': alert}) == {'time': key}
    assert json.loads(run_hook(declared).stdout)['hookSpecificOutput']['additionalContext'] == alert['text']
    assert marker.read_text().splitlines() == ['run']
    assert run_hook(declared).stdout == ''
    assert marker.read_text().splitlines() == ['run']
    assert (tmp_path / 'work' / ('.budget-notice-' + key)).is_file()


def test_checkpoint_receipt_does_not_consume_later_context_handoff(tmp_path):
    declared, marker = prepare(tmp_path)
    for key, text in (('progress-context-90', notice.WORKER_CONTEXT_90_TEXT),
            ('progress-context', notice.WORKER_CONTEXT_TEXT)):
        publish(tmp_path, indent=2, alert=dict(cause='node', text=text), keys=key, dimension='progress')
        assert json.loads(run_hook(declared).stdout)['hookSpecificOutput']['additionalContext']==text
        assert run_hook(declared).stdout==''
    assert marker.read_text().splitlines()==['run']*2


def test_global_exhaustion_does_not_reuse_this_dimension_soft_receipt(tmp_path):
    declared, marker = prepare(tmp_path)
    for exhausted in (False, True):
        alert=notice.closeout_notice(dict(role='W'), {}, dimension='token',
            target_reached=True,shared_reached=False,shared_exhausted=exhausted)
        assert alert['cause']==('shared' if exhausted else 'node')
        key=notice.notice_key('token',alert,shared_exhausted=exhausted)
        publish(tmp_path,indent=2,alert=alert,keys=key)
        assert json.loads(run_hook(declared).stdout)['hookSpecificOutput']['additionalContext']==alert['text']
        assert run_hook(declared).stdout==''
    assert marker.read_text().splitlines()==['run']*2


@pytest.mark.parametrize('uncertain', ['unknown_key', 'symlink_receipt', 'missing_receipt'])
def test_current_receipt_uncertainty_keeps_python_validation(tmp_path, uncertain):
    declared, marker = prepare(tmp_path)
    alert = notice.closeout_notice(dict(role='W'), {}, dimension='token',
        target_reached=True, shared_reached=False)
    key='unknown' if uncertain=='unknown_key' else 'token-node'
    publish(tmp_path, indent=2, alert=alert, keys=key)
    if uncertain=='symlink_receipt':
        target=tmp_path/'receipt';target.touch()
        (tmp_path/'work/.budget-notice-token-node').symlink_to(target)
    run_hook(declared)
    assert marker.read_text().splitlines()==['run']


@pytest.mark.parametrize('indent', [None, 2])
def test_node_soft_target_escalates_distinctly_across_near_reached_and_overrun(tmp_path, indent):
    declared, marker = prepare(tmp_path)
    stages = (
        ('token-node-near', 'near', dict(target_near=True, target_reached=False, target_overrun=False)),
        ('token-node', 'reached', dict(target_near=True, target_reached=True, target_overrun=False)),
        ('token-node-overrun', 'reached', dict(target_near=True, target_reached=True, target_overrun=True)),
        ('token-shared-risk', 'reached', dict(target_near=True, target_reached=True, target_overrun=True, shared_risk=True)),
    )
    for index, (expected_key, target_state, options) in enumerate(stages, 1):
        alert = notice.closeout_notice(dict(role='W'), {}, dimension='token', shared_reached=False, **options)
        key = notice.notice_key('token', alert)
        assert key == expected_key
        value = dict(notice_keys=key, scope=notice.SCOPE, updated_at_unix=123.,
            inflight_usage_unknown=True, target_state=target_state, closeout_notices=dict(token=alert))
        temporary = tmp_path / 'work/.budget-status.tmp'
        temporary.write_text(json.dumps(value, indent=indent,
            separators=(',', ':') if indent is None else None) + '\n')
        os.replace(temporary, tmp_path / 'work/budget-status.json')
        assert json.loads(run_hook(declared).stdout)['hookSpecificOutput']['additionalContext'] == alert['text']
        assert len(marker.read_text().splitlines()) == index
        assert run_hook(declared).stdout == ''
        assert len(marker.read_text().splitlines()) == index
        assert (tmp_path / 'work' / ('.budget-notice-' + key)).is_file()


def test_overrun_notice_requires_reached_target_state(tmp_path):
    alert = notice.closeout_notice(dict(role='W'), {}, dimension='token',
        target_near=True, target_reached=True, target_overrun=True, shared_reached=False)
    bad = dict(notice_keys='token-node-overrun', scope=notice.SCOPE, updated_at_unix=123.,
        inflight_usage_unknown=True, target_state='near', closeout_notices=dict(token=alert))
    assert notice.published_notices(bad) is None


@pytest.mark.parametrize('dimension', ['token', 'time'])
@pytest.mark.parametrize('level,target_state,suffix', [
    ('near', 'near',
        ' Approaching node soft target: compare retained progress and shared balance. '
        'Choose useful next work; no forced handoff/delivery. Permissions hold; unknown usage != 0.'),
    ('overrun', 'reached',
        ' >=2x node soft target. Wrap up once current objective or review request is met, '
        'or hand off to a fresh W; no forced stop. Permissions hold; unknown usage != 0.'),
])
def test_legacy_node_notice_retains_typed_level_and_receipt(tmp_path, dimension, level, target_state, suffix):
    # Frozen HEAD 36af629d wording: a retained hint is not rewritten by the new helper.
    declared, marker = prepare(tmp_path)
    alert = dict(cause='node', text=dimension.capitalize() + ' budget risk.' + suffix)
    key = dimension + '-node-' + level
    value = publish(tmp_path, indent=2, alert=alert, keys=key, dimension=dimension)
    value['target_state'] = target_state
    (tmp_path / 'work/budget-status.json').write_text(json.dumps(value, indent=2))

    assert notice.notice_key(dimension, alert) == key
    assert notice.published_notices(value) == {dimension: alert}
    assert notice.typed_notice_keys(value, {dimension: alert}) == {dimension: key}
    assert json.loads(run_hook(declared).stdout)['hookSpecificOutput']['additionalContext'] == alert['text']
    assert run_hook(declared).stdout == ''
    assert marker.read_text().splitlines() == ['run']
    assert (tmp_path / 'work' / ('.budget-notice-' + key)).is_file()

    wrong_key = dict(value, notice_keys=dimension + '-node')
    assert notice.published_notices(wrong_key) is None
    if level == 'overrun':
        assert notice.published_notices(dict(value, target_state='near')) is None


@pytest.mark.parametrize('dimension,used,target,options,expected_key,expected_fragment', [
    ('token', 4_150_000, 5_000_000, dict(target_near=True, target_reached=False, target_overrun=False), 'token-node-near', '(4.2M/5.0M)'),
    ('token', 5_240_000, 5_000_000, dict(target_near=True, target_reached=True, target_overrun=False), 'token-node', '(5.2M/5.0M)'),
    ('token', 10_100_000, 5_000_000, dict(target_near=True, target_reached=True, target_overrun=True), 'token-node-overrun', '(10.1M/5.0M)'),
    ('time', 2053.4, 3600, dict(target_near=True, target_reached=False, target_overrun=False), 'time-node-near', '(2053s/3600s)'),
])
def test_worker_node_soft_target_notice_embeds_compact_usage_and_stays_within_byte_bound(
        dimension, used, target, options, expected_key, expected_fragment):
    alert = notice.closeout_notice(dict(role='W'), {}, dimension=dimension,
        shared_reached=False, used=used, target=target, **options)
    assert expected_fragment in alert['text']
    assert len(alert['text'].encode('utf-8')) <= notice.MAX_NOTICE_BYTES
    assert notice.notice_key(dimension, alert) == expected_key
    target_state = 'reached' if options['target_reached'] else 'near'
    published = notice.published_notices(dict(notice_keys=expected_key, scope=notice.SCOPE,
        updated_at_unix=123., inflight_usage_unknown=True, target_state=target_state,
        closeout_notices={dimension: alert}))
    assert published == {dimension: alert}
