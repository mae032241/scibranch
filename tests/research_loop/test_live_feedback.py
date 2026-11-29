"""Read current managed receipts before W seals, without charging or granting work."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from scidiscovery.research_loop import accepted_budget, cli, contracts as c, controller, feedback, history
from cov_execution import lineage as cov_lineage
from test_cov_lineage import wrapper  # Real CLI fixture, never mocked transport.
from test_history_handoff import finish
from execution_fixtures import execution_registry


def hint(work, *, target='within', reserve='within'):
    path = Path(work) / 'work/budget-status.json'
    c.write(path, dict(scope='advice_only_not_authorization_or_scientific_evidence', updated_at_unix=123.,
        shared_observed_tokens_remaining_upper_bound=900, shared_active_seconds_remaining=100.,
        current_work_observed_tokens_remaining_upper_bound=700, current_work_active_seconds_available=80.,
        target_state=target, reserve_state=reserve, secret='not public feedback', raw_log='never forward'))
    return path


def live_scope(config):
    result = dict(config['scope'])
    result['execution_keys'] = [result.pop('execution_key')]
    return result


@pytest.mark.process_e2e
def test_running_call_is_visible_before_w_or_call_finishes_and_queries_are_readonly(wrapper):
    code = wrapper.backend.read_text().replace("if mode=='failed':row", "if mode=='slow':\n import time;time.sleep(2)\nif mode=='failed':row", 1)
    wrapper.backend.write_text(code)
    script = wrapper.script('inflight', 'slow')
    env = dict(os.environ, PYTHONPATH=str(Path(cov_lineage.__file__).parents[1])+os.pathsep+os.environ.get('PYTHONPATH',''), EXP_WALL_CAP_S='4')
    launch = ('import runpy,sys; from scidiscovery.research_loop import worker_execution_bridge as bridge; '
              'bridge._LOCAL_LAUNCH.set(lambda config,accepted,command,cwd:(command,cwd,None)); '
              'sys.argv=["cov_execution.lineage",*sys.argv[1:]]; '
              'runpy.run_module("cov_execution.lineage",run_name="__main__")')
    process = subprocess.Popen([sys.executable, '-c', launch,
        '--config', str(wrapper.config), 'run', '--script', str(script), '--new-plan'],
        cwd=wrapper.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        record = Path(json.loads(wrapper.config.read_text())['record_dir'])
        until = time.monotonic() + 10
        while process.poll() is None and not list(record.glob('calls/*/process.json')) and time.monotonic() < until:
            time.sleep(.01)
        if process.poll() is not None:
            out, err = process.communicate(timeout=5)
            pytest.fail(json.dumps(dict(returncode=process.returncode, stdout=out, stderr=err)))
        assert list(record.glob('calls/*/process.json')) and not list(record.glob('calls/*/completed.json'))
        # The live receipt owner can update its observation concurrently.
        before = {p: p.read_bytes() for p in record.glob('calls/*/accepted.json')}
        first = wrapper.cli('lineage-status')
        second = wrapper.cli('lineage-status')
        assert first['calls'][0]['status'] == second['calls'][0]['status'] == 'running'
        assert first['counts']['running'] == 1 and second['counts'] == first['counts']
        assert {p: p.read_bytes() for p in before} == before
        assert first['feedback']['budget']['inflight_usage_unknown'] is True
        out, err = process.communicate(timeout=10)
        assert process.returncode == 0, err
        assert json.loads(out)['status'] == 'known_success'
        done = wrapper.cli('lineage-status')
        assert done['counts']['known_success'] == 1 and done['counts']['running'] == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=10)


@pytest.mark.process_e2e
@pytest.mark.parametrize('name', ['accepted.json', 'completed.json'])
def test_torn_metadata_never_proves_success_or_reconciles_originals(wrapper, name):
    result = wrapper.run('initial', 'success', '--new-plan')
    directory = wrapper.directory(result)
    if name in {'accepted.json', 'process.json'}:
        (directory / 'completed.json').unlink()
    path = directory / name
    path.chmod(0o600)
    path.write_text('{')
    before = {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    if name == 'accepted.json':
        # Without a readable accepted binding, CURRENT cannot resolve even the
        # call's original configuration; it supplies no per-call observation.
        value = wrapper.cli('lineage-status', expected=2)
        assert value['status'] == 'unresolved'
        assert not {'calls', 'counts', 'coverage', 'candidate_id'} & value.keys()
        assert value['feedback']['budget']['inflight_usage_unknown'] is True
    else:
        value = wrapper.cli('lineage-status')
        assert value['calls'][0]['status'] == 'unknown' and value['counts']['known_success'] == 0
        assert value['coverage'] == 'partial' and value['calls'][0]['candidate_id'] is None
    assert before == {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    assert [p.name for p in directory.parent.iterdir()] == [directory.name]


@pytest.mark.process_e2e
@pytest.mark.parametrize('name', ['accepted.json', 'row.json', 'terminal.json'])
def test_published_metadata_mismatch_is_hard_error_not_optional_unknown(wrapper, name):
    result = wrapper.run('initial', 'success', '--new-plan')
    path = wrapper.directory(result) / name
    value = json.loads(path.read_text())
    value['tamper'] = True
    path.chmod(0o600)
    path.write_text(json.dumps(value))
    assert wrapper.cli('lineage-status', expected=3)['status'] == 'integrity_error'


@pytest.mark.parametrize('target,reserve,reason', [('reached', 'within', 'target_reached'), ('within', 'reached', 'reserve_reached')])
def test_fixed_budget_advice_has_observation_time_and_unknown_usage_without_authority(tmp_path, target, reserve, reason):
    work = tmp_path / 'node'
    path = hint(work, target=target, reserve=reserve)
    original = path.read_bytes()
    value = feedback.budget_hint(work)
    assert value['observed_at'] == 123. and value['inflight_usage_unknown'] is True
    assert value['review_request'] == dict(requested=True, reason=reason, enforced=False)
    assert value['current_work_observed_tokens_remaining_upper_bound'] == 700
    assert 'not public feedback' not in json.dumps(value) and 'never forward' not in json.dumps(value)
    assert path.read_bytes() == original
    path.unlink()
    assert feedback.budget_hint(work)['status'] == 'unavailable'
    assert feedback.budget_hint(work)['observed_at'] is None


def test_budget_hint_symlink_is_not_an_arbitrary_host_read(tmp_path):
    work = tmp_path / 'node'
    path = hint(work)
    external = tmp_path / 'private'
    external.write_text('must not be read or changed')
    path.unlink()
    path.symlink_to(external)
    with pytest.raises(history.ObserverIntegrityError):
        feedback.budget_hint(work)
    assert external.read_text() == 'must not be read or changed'


def test_budget_hint_preserves_unlimited_tokens_with_finite_time(tmp_path):
    work = tmp_path / 'node'
    path = hint(work, target='near')
    current = 'current_work_observed_tokens_remaining_upper_bound'
    shared = 'shared_observed_tokens_remaining_upper_bound'
    value = dict(c.read(path), **{shared: None, current: None})
    c.write(path, value)
    result = feedback.budget_hint(work)
    assert result['status'] == 'observed_advice'
    assert result[shared] is result[current] is None
    assert result['shared_active_seconds_remaining'] == 100.
    assert result['review_request']['requested'] is True
    del value[current]
    c.write(path, value)
    assert feedback.budget_hint(work)['status'] == 'unavailable'


@pytest.mark.parametrize('key,value', [('target_state', []), ('reserve_state', {}),
    ('shared_observed_tokens_remaining_upper_bound', 2**1024), ('updated_at_unix', 2**1024)])
def test_malformed_budget_advice_is_unavailable_without_raising(tmp_path, key, value):
    work = tmp_path / 'node'
    path = hint(work)
    content = c.read(path)
    content[key] = value
    c.write(path, content)
    result = feedback.budget_hint(work)
    assert result['status'] == 'unavailable' and result['inflight_usage_unknown'] is True
    assert result['observed_at'] is None and result['review_request'] is None


@pytest.mark.process_e2e
def test_tool_budget_symlink_reports_bounded_integrity_error(wrapper):
    wrapper.run('public-candidate', 'success', '--new-plan')
    path = hint(wrapper.root)
    private = wrapper.root / 'private'
    private.write_text('no disclosure')
    path.unlink()
    path.symlink_to(private)
    result = wrapper.cli('lineage-status', expected=3)
    assert result['status'] == 'integrity_error' and 'no disclosure' not in json.dumps(result)
    assert private.read_text() == 'no disclosure'


@pytest.mark.process_e2e
@pytest.mark.parametrize('data', [b'{', b'\xff', b' ' * 4097, b'[' * 1500 + b']' * 1500])
def test_tool_malformed_budget_bytes_are_unavailable_and_preserved(wrapper, data):
    wrapper.run('public-candidate', 'success', '--new-plan')
    path = hint(wrapper.root)
    path.write_bytes(data)
    value = wrapper.cli('lineage-status')['feedback']['budget']
    assert value['status'] == 'unavailable' and value['inflight_usage_unknown'] is True
    assert value['observed_at'] is None and value['review_request'] is None
    assert path.read_bytes() == data


@pytest.mark.process_e2e
def test_tool_budget_directory_is_a_bounded_integrity_error(wrapper):
    wrapper.run('public-candidate', 'success', '--new-plan')
    path = hint(wrapper.root)
    path.unlink()
    path.mkdir()
    result = wrapper.cli('lineage-status', expected=3)
    assert result['status'] == 'integrity_error' and str(path) not in json.dumps(result)
    assert path.is_dir() and not list(path.iterdir())


def test_budget_hint_read_error_is_typed_without_private_oserror(tmp_path, monkeypatch):
    work = tmp_path / 'node'
    path = hint(work)
    original = Path.open

    def denied(self, *args, **kwargs):
        if self == path:
            raise PermissionError('private filesystem detail')
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', denied)
    with pytest.raises(history.ObserverIntegrityError) as error:
        feedback.budget_hint(work)
    assert 'private filesystem detail' not in str(error.value)


def test_budget_notice_channel_is_projected_honestly_with_its_tool_boundary_limit(tmp_path):
    work=tmp_path/'node';path=hint(work)
    value=c.read(path)
    value['notification_channel']=dict(status='available',mechanism='codex_post_tool_use')
    c.write(path,value)
    channel=feedback.budget_hint(work)['notification_channel']
    assert channel['status']=='available' and channel['mechanism']=='codex_post_tool_use'
    value['notification_channel']=dict(status='unavailable',reason='hook_trust_unqualified')
    c.write(path,value)
    assert feedback.budget_hint(work)['notification_channel']==value['notification_channel']
    value['notification_channel']=dict(status='available',mechanism='custom_unverified')
    c.write(path,value)
    assert feedback.budget_hint(work)['notification_channel']['status']=='unavailable'


def test_budget_hint_ancestor_symlink_is_an_integrity_error(tmp_path):
    original = tmp_path / 'original'
    path = hint(original)
    contents = path.read_bytes()
    work = tmp_path / 'node'
    work.symlink_to(original, target_is_directory=True)
    with pytest.raises(history.ObserverIntegrityError):
        feedback.budget_hint(work)
    assert path.read_bytes() == contents


@pytest.mark.process_e2e
def test_large_public_metrics_remain_known_but_are_omitted_from_feedback(wrapper):
    code = wrapper.backend.read_text().replace('val_score=.5,val_acc=.5',
        'val_score=2**1024,val_acc=2**1024,wall_seconds=2**1024')
    wrapper.backend.write_text(code)
    result = wrapper.run('large-metrics', 'success', '--new-plan')
    assert result['status'] == 'known_success'
    assert not {'val_score', 'val_acc', 'wall_seconds'} & result.keys()
    directory = wrapper.directory(result)
    before = {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    status = wrapper.cli('lineage-status')
    assert status['counts']['known_success'] == 1
    assert status['calls'][0]['metric'] is status['calls'][0]['wall_seconds'] is None
    assert json.loads((directory / 'row.json').read_text())['val_score'] == 2**1024
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.process_e2e
@pytest.mark.parametrize('name,value', [('accepted.json', {'parent': []})])
def test_tool_malformed_live_metadata_is_bounded_integrity_error(wrapper, name, value):
    result = wrapper.run('public-candidate', 'success', '--new-plan')
    directory = wrapper.directory(result)
    (directory / 'completed.json').unlink()
    path = directory / name
    if isinstance(value, dict):
        value = dict(json.loads(path.read_text()), **value)
    path.chmod(0o600)
    path.write_text(json.dumps(value))
    before = {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    response = wrapper.cli('lineage-status', expected=3)
    assert response['status'] == 'integrity_error' and str(directory) not in json.dumps(response)
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.process_e2e
@pytest.mark.parametrize('name', ['accepted.json', 'completed.json'])
def test_tool_torn_utf8_live_metadata_is_unresolved_or_unknown(wrapper, name):
    result = wrapper.run('public-candidate', 'success', '--new-plan')
    directory = wrapper.directory(result)
    if name != 'completed.json':
        (directory / 'completed.json').unlink()
    path = directory / name
    path.chmod(0o600)
    path.write_bytes(b'\xff')
    before = {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    if name == 'accepted.json':
        value = wrapper.cli('lineage-status', expected=2)
        assert value['status'] == 'unresolved'
        assert not {'calls', 'counts', 'coverage', 'candidate_id'} & value.keys()
        assert value['feedback']['budget']['inflight_usage_unknown'] is True
    else:
        value = wrapper.cli('lineage-status')
        assert value['counts']['unknown'] == 1 and value['counts']['known_success'] == 0
        assert value['coverage'] == 'partial' and value['calls'][0]['candidate_id'] is None
    assert before == {p: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    assert [p.name for p in directory.parent.iterdir()] == [directory.name]


@pytest.mark.process_e2e
@pytest.mark.parametrize('intent', [None])
@pytest.mark.parametrize('name', ['native-intent.json', 'native-outcome.json'])
def test_host_status_malformed_live_original_reports_bounded_integrity_error(tmp_path, intent, name):
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'goal'
    objective.write_text('Original public goal')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['never-launched'], max_tokens=1000, max_seconds=60,
        max_steps=4, model='fixture', reasoning_effort='high', search_policy=None,
        history_observer=dict(adapter=cov_lineage.__file__, contract_version=2,
            config=dict(runs='data/runs', calls='project/nodes', evaluation_key='public-fixture-v1')))
    job = c.build_job(root, 1, 'H', [])
    record = c.host_record(c.workspace(root, 1))
    c.write(record / 'native-intent.json', dict(task_ref=c.record_ref(root / 'jobs/001.json')))
    accepted_budget.accept_native(root, 1, record, c.read(record / 'native-intent.json'))
    if (record / name).exists():(record / name).chmod(0o600)
    c.write(record / name, intent)
    before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    if name == 'native-intent.json':
        with pytest.raises((history.ObserverIntegrityError, ValueError)):
            feedback.live(root, job)
    env = dict(os.environ, PYTHONPATH=str(Path(cov_lineage.__file__).parents[1])+os.pathsep+os.environ.get('PYTHONPATH',''))
    reply = subprocess.run([sys.executable, '-m', 'scidiscovery.research_loop.cli', 'status', '--root', str(root)],
        env=env, capture_output=True, text=True, timeout=10)
    assert reply.returncode == 1 and not reply.stderr
    result = json.loads(reply.stdout)
    assert result['status'] == 'error' and 'original' in result['error'].lower()
    assert str(root) not in reply.stdout
    assert before == {p: p.read_bytes() for p in before}


def test_live_intent_excessive_json_depth_is_typed_integrity_error(tmp_path, monkeypatch):
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'goal'
    objective.write_text('Original public goal')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['never-launched'], max_tokens=1000, max_seconds=60,
        max_steps=4, model='fixture', reasoning_effort='high', search_policy=None,
        history_observer=dict(adapter=cov_lineage.__file__, contract_version=2,
            config=dict(runs='data/runs', calls='project/nodes', evaluation_key='public-fixture-v1')))
    job = c.build_job(root, 1, 'H', [])
    record = c.host_record(c.workspace(root, 1))
    record.mkdir(parents=True, exist_ok=True)
    path = record / 'native-intent.json'
    depth = sys.getrecursionlimit() + 100
    data = b'[' * depth + b']' * depth
    path.write_bytes(data)
    # This unit targets parsing after the execution owner has supplied its record.
    monkeypatch.setattr(feedback.execution, 'records', lambda root, step: [record])
    with pytest.raises(history.ObserverIntegrityError):
        feedback.live(root, job)
    original_read = c.read

    def recursive_read(original):
        if original == path:
            raise RecursionError('parser recursion limit')
        return original_read(original)

    monkeypatch.setattr(c, 'read', recursive_read)
    with pytest.raises(history.ObserverIntegrityError, match='^Live feedback original intent cannot be read$'):
        feedback.live(root, job)
    assert path.read_bytes() == data


def test_no_observer_is_explicitly_unavailable_not_zero_progress(tmp_path):
    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'goal'
    objective.write_text('Original goal')
    root = tmp_path / 'instance'
    controller.prepare(root, objective, public, ['never-launched'], max_tokens=1000, max_seconds=60,
                       max_steps=4, model='fixture', reasoning_effort='high')
    job = c.build_job(root, 1, 'H', [])
    assert 'live_feedback_version' not in c.settings(root) and 'live_feedback_version' not in job
    value = feedback.live(root, job)
    assert value['status'] == value['coverage'] == 'unavailable' and value['counts'] is None
    assert value['budget']['inflight_usage_unknown'] is True


def test_status_releases_publication_lock_before_calling_live_observer(tmp_path, monkeypatch):
    from scidiscovery.research_loop import experiments
    public = tmp_path/'public'
    public.mkdir()
    objective = public/'goal'
    objective.write_text('Original public goal')
    root = tmp_path/'instance'
    controller.prepare(root, objective, public, ['never-launched'], max_tokens=1000, max_seconds=60,
        max_steps=4, model='fixture', reasoning_effort='high', search_policy=None)
    c.build_job(root, 1, 'W', [])
    task = c.record_ref(root/'jobs/001.json')
    record = c.host_record(c.workspace(root, 1))
    accepted_budget.accept_native(root, 1, record, dict(task_ref=task))
    path = c.workspace(root, 1)/'work/local-config.json'
    experiments.configure(root, 1, 'local_execution:command', dict(run_argv=[sys.executable], max_seconds=10), path)
    observed = []

    def observe(config):
        with (root/'control-ledger.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        observed.append(config['scope'])
        counts = dict.fromkeys(('accepted', 'submitted', 'queued', 'running', 'cancelling',
            'known_success', 'known_failed', 'not_submitted', 'unknown'), 0)
        return dict(version=1, calls=[], omitted_count=0, coverage='complete', observed_at=123., counts=counts)

    monkeypatch.setattr(experiments, 'progress', observe)
    value = cli.status(root)['nodes'][0]['live_feedback']
    assert value['status'] == 'observed', value
    assert len(observed) == 1 and observed[0]['execution_key'] == task


@pytest.mark.process_e2e
def test_registered_local_host_feedback_requires_no_domain_observer(tmp_path):
    from scidiscovery.research_loop import experiments
    public=tmp_path/'public';public.mkdir();objective=public/'goal';objective.write_text('Original public goal')
    root=tmp_path/'instance'
    controller.prepare(root,objective,public,['never-launched'],max_tokens=1000,max_seconds=60,
        max_steps=4,model='fixture',reasoning_effort='high',search_policy=None)
    job=c.build_job(root,1,'W',[]);record=c.host_record(c.workspace(root,1))
    intent = dict(task_ref=c.record_ref(root/'jobs/001.json'))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,1,record,intent)
    path=c.workspace(root,1)/'work/local-config.json'
    experiments.configure(root,1,'local_execution:command',dict(run_argv=[sys.executable],max_seconds=10),path)
    from test_native_execution_inputs import research_file
    request = research_file(path, 1)
    source=c.workspace(root,1)/'code/ordinary.py'
    source.parent.mkdir(exist_ok=True)
    source.write_text('print("public output without domain metric")\n')
    env=dict(os.environ,PYTHONPATH=str(Path(cov_lineage.__file__).parents[1])+os.pathsep+os.environ.get('PYTHONPATH',''))
    # Explicit component host receiver; this fixture makes no native namespace claim.
    launch=('import runpy,sys; from scidiscovery.research_loop import worker_execution_bridge as bridge; '
        'bridge._LOCAL_LAUNCH.set(lambda config,accepted,command,cwd:(command,cwd,None)); '
        'sys.argv=["scidiscovery.research_loop.experiments",*sys.argv[1:]]; '
        'runpy.run_module("scidiscovery.research_loop.experiments",run_name="__main__")')
    reply=subprocess.run([sys.executable,'-c',launch,'--config',str(path),
        'run','--script',str(source),'--research',str(request)],env=env,capture_output=True,text=True,timeout=20)
    assert reply.returncode==0,(reply.stdout,reply.stderr)
    presentation=Path(c.read(record/'experiment-config.json')['record_dir'])/'live-status.json'
    assert c.read(presentation)['source']=='execution_receipt_owner'
    before={p:p.read_bytes() for p in root.rglob('*') if p.is_file() and p!=presentation}
    value=cli.status(root)['nodes'][0]['live_feedback']
    assert value['status']=='observed' and value['counts']['known_success']==1
    assert value['calls'][0]['candidate_id'] is value['calls'][0]['metric'] is None
    assert 'history_observer' not in c.settings(root)
    assert before=={p:p.read_bytes() for p in before}


def _published_notice_hint(work, notices, *, keys=None):
    path=hint(work,target='reached')
    value=dict(c.read(path),inflight_usage_unknown=True,closeout_notices=notices,
        current_work_boundary='node_slice',target_kind='soft_target')
    if keys is not None:value['notice_keys']=keys
    c.write(path,value)
    return path


def test_budget_hint_deduplicates_each_delivered_notice_without_losing_current_risk(tmp_path):
    work=tmp_path/'node'
    notices=dict(time=dict(cause='shared',text='Shared time risk.'),
        token=dict(cause='shared',text='Shared token risk.'))
    path=_published_notice_hint(work,notices,keys='time-shared-risk token-shared-risk')
    marker=path.parent/'.budget-notice-time-shared-risk';marker.touch()
    original=path.read_bytes()
    result=feedback.budget_hint(work)
    assert result['closeout_notices']==dict(time=dict(cause='shared',text_consumed=True),token=notices['token'])
    assert result['shared_active_seconds_remaining']==100.
    assert result['review_request']==dict(requested=True,reason='target_reached',enforced=False)
    assert path.read_bytes()==original and marker.is_file()
    (path.parent/'.budget-notice-token-shared-risk').touch()
    result=feedback.budget_hint(work)
    assert result['closeout_notices']=={key:dict(cause='shared',text_consumed=True) for key in notices}
    assert result['shared_observed_tokens_remaining_upper_bound']==900


@pytest.mark.parametrize('marker_kind', ['missing','directory','symlink','no_typed_key'])
def test_budget_hint_never_deduplicates_without_exact_regular_typed_marker(tmp_path, marker_kind):
    work=tmp_path/'node';notices=dict(time=dict(cause='shared',text='Keep this risk.'))
    path=_published_notice_hint(work,notices,keys=None if marker_kind=='no_typed_key' else 'time-shared-risk')
    marker=path.parent/'.budget-notice-time-shared-risk'
    if marker_kind=='directory':marker.mkdir()
    elif marker_kind=='symlink':
        external=tmp_path/'other-marker';external.touch();marker.symlink_to(external)
    elif marker_kind=='no_typed_key':marker.touch()
    assert feedback.budget_hint(work)['closeout_notices']==notices


def test_budget_hint_keeps_upgraded_notice_and_existing_soft_target_acknowledgement(tmp_path):
    work=tmp_path/'node';notices=dict(token=dict(cause='shared',text='Shared tokens exhausted.'))
    path=_published_notice_hint(work,notices,keys='token-shared-exhausted')
    (path.parent/'.budget-notice-token-shared-risk').touch()
    assert feedback.budget_hint(work)['closeout_notices']==notices
    notices=dict(time=dict(cause='node',text='Soft time target.'))
    _published_notice_hint(work,notices,keys='time-node')
    (path.parent/'.budget-notice-time-node').touch()
    result=feedback.budget_hint(work)
    assert result['soft_target_notice_consumed'] is True and 'closeout_notices' not in result


def test_neutral_review_observation_is_not_enforced_but_due_review_still_is():
    from scidiscovery.research_loop import experiments
    value=dict(deadline_boottime=None,valid_until_boottime=100.,pending=False,reason=None)
    stamp=dict(at_boottime=10.)
    assert experiments._review_observation(value,stamp)==dict(requested=False,reason=None,
        enforced=False,inflight_usage_unknown=True)
    value.update(pending=True,reason='worker_direction_review_due')
    assert experiments._review_observation(value,stamp)['enforced'] is True
    value.update(reason='target_time_reached')
    assert experiments._review_observation(value,stamp)['enforced'] is False


@pytest.mark.parametrize('fresh',[False,True])
def test_private_hard_execution_balance_never_appears_in_review_feedback(tmp_path,fresh):
    from scidiscovery.research_loop import budget, experiments
    stamp=budget.clock_stamp()
    scope=dict(role='W',step=1)
    attempt=dict(number=0,execution_key=dict(path='intent.json'))
    anchor=dict(path='job.json')
    bound=dict(boot_id=stamp['boot_id'],at_boottime=stamp['at_boottime']+30.)
    review=dict(scope=scope,native_attempt=attempt,stage_anchor=anchor,boot_id=stamp['boot_id'],
        deadline_boottime=bound['at_boottime'],
        valid_until_boottime=stamp['at_boottime']+(10. if fresh else -1.),pending=False,reason=None,
        research_budget_observation=dict(eligible=True,deadline=bound))
    c.write(tmp_path/'review.json',review)
    config=dict(default_timeout_seconds=20,scope=scope,native_attempt=attempt,
        admission=dict(version=experiments.ADMISSION_VERSION,mode='soft',
            directory=str(tmp_path),stage_anchor=anchor))
    original=(tmp_path/'review.json').read_bytes()
    internal=experiments.review_status(config)
    assert experiments._execution_budget_deadline(config,internal)==bound
    public=experiments.review_feedback(config)
    assert '_research_budget_observation' not in public
    assert 'research_budget_observation' not in public
    assert 'at_boottime' not in json.dumps(public)
    assert public['enforced'] is False
    assert public['reason']==(None if fresh else 'host_review_observation_expired')
    assert (tmp_path/'review.json').read_bytes()==original


def _routine_receipt_feedback(work):
    hint(work)
    return dict(version=1,review=dict(requested=False,reason=None,enforced=False,inflight_usage_unknown=True),
        budget=feedback.budget_hint(work))


def _worker_command_stdout(monkeypatch, capsys, work, arguments, response):
    from scidiscovery.research_loop import worker_execution_bridge as bridge
    directory=work/'work/experiment'

    def reply(selected, scientific, *, deadline=None):
        assert Path(selected)==directory and scientific==arguments
        return response

    monkeypatch.setattr(bridge,'_client_rpc',reply)
    code=bridge.main(['--submission-directory',str(directory),'--same-turn-wait','--allow-early-receipt','--',
        *arguments,'--wait-seconds','0'])
    captured=capsys.readouterr()
    assert code==response['code'] and not captured.err
    return json.loads(captured.out)


@pytest.mark.parametrize('arguments,public', [
    (['capabilities','--start','0'],dict(executor='local_execution:command',
        lifecycle=dict(query=True,collect=True),contracts=[])),
    (['describe','--key','public-contract','--output','work/public-contract.txt'],
        dict(key='public-contract',kind='public_contract',
            contract=dict(path='work/public-contract.txt',size_bytes=12))),
    (['lineage-status'],dict(version=1,calls=[],counts={},coverage='complete'))])
def test_worker_auxiliary_command_folds_neutral_feedback_with_wall(tmp_path, monkeypatch, capsys, arguments, public):
    from scidiscovery.research_loop import budget
    work=tmp_path/'node';advisory=_routine_receipt_feedback(work)
    advisory['review']['research_wall_deadline']=dict(boot_id='host-private-boot',at_boottime=1100.)
    response=dict(code=0,result=dict(public,feedback=advisory))
    original=json.loads(json.dumps(response))

    def forbidden_clock():raise AssertionError('Auxiliary rendering must not resample the host clock')

    monkeypatch.setattr(budget,'clock_stamp',forbidden_clock)
    assert _worker_command_stdout(monkeypatch,capsys,work,arguments,response)==public
    assert response==original


@pytest.mark.parametrize('variation', ['unknown','pending','other_command','failed_command',
    'malformed_wall','forced_review','reserve_risk','shared_notice','unknown_review'])
def test_worker_auxiliary_command_keeps_unknown_pending_warning_or_risk_feedback(tmp_path, monkeypatch, capsys, variation):
    work=tmp_path/'node';advisory=_routine_receipt_feedback(work)
    advisory['review']['research_wall_deadline']=dict(boot_id='host-private-boot',at_boottime=1100.)
    arguments=['capabilities'];result=dict(executor='local_execution:command',feedback=advisory);code=0
    if variation=='unknown':result['status']='unknown'
    elif variation=='pending':
        result.update(state='running',call_id='call-A',handoff=dict(action='poll_original',reason='same_turn_wait'))
    elif variation=='other_command':arguments=['query','--call-id','call-A']
    elif variation=='failed_command':code=3
    elif variation=='malformed_wall':advisory['review']['research_wall_deadline']['at_boottime']='unknown'
    elif variation=='forced_review':
        advisory['review'].update(requested=True,enforced=True,reason='worker_direction_review_due')
    elif variation=='reserve_risk':
        advisory['budget'].update(reserve_state='reached',
            review_request=dict(requested=True,reason='reserve_reached',enforced=False))
    elif variation=='shared_notice':
        advisory['budget']['closeout_notices']=dict(time=dict(cause='shared',text='Keep shared time risk.'))
    else:advisory['review']['extra_fact']='Keep unknown review fact.'
    response=dict(code=code,result=result)
    shown=_worker_command_stdout(monkeypatch,capsys,work,arguments,response)
    expected=json.loads(json.dumps(advisory))
    expected['review'].pop('research_wall_deadline')
    assert shown['feedback']==expected
    assert shown['feedback']['budget']['shared_active_seconds_remaining']==100.
    assert 'host-private-boot' not in json.dumps(shown)
    assert 'research_wall_deadline' in advisory['review']


@pytest.mark.parametrize('status,code,extra', [
    ('error',3,dict(diagnostic='Keep diagnostic.',public_error=dict(code='AdapterError'),returncode=5)),
    ('collected',0,dict(scientific_result_status='invalid')),
    ('capabilities',0,{}),('lineage_status',0,{})])
def test_worker_compacts_neutral_feedback_independently_of_result_state(tmp_path, status, code, extra):
    from scidiscovery.research_loop import worker_execution_bridge as bridge
    advisory=_routine_receipt_feedback(tmp_path/'node')
    result=dict(status=status,feedback=advisory,**extra)
    response=dict(code=code,result=result)
    original=json.loads(json.dumps(response))
    assert bridge._stdout_result(response,tmp_path/'not-a-submission-directory')==dict(status=status,**extra)
    assert response==original


@pytest.mark.parametrize('variation', ['legacy_enforced','forced_review','unknown_budget',
    'unknown_top','unknown_review','unknown_budget_field'])
def test_worker_keeps_contradictory_unknown_or_actionable_feedback(tmp_path, variation):
    from scidiscovery.research_loop import worker_execution_bridge as bridge
    advisory=_routine_receipt_feedback(tmp_path/'node')
    if variation=='legacy_enforced':advisory['review']['enforced']=True
    elif variation=='forced_review':advisory['review'].update(requested=True,enforced=True,reason='worker_direction_review_due')
    elif variation=='unknown_budget':advisory['budget']=dict(status='unavailable',inflight_usage_unknown=True,review_request=None)
    elif variation=='unknown_top':advisory['extra_fact']='Keep extra fact.'
    elif variation=='unknown_review':advisory['review']['extra_fact']='Keep extra fact.'
    else:advisory['budget']['extra_fact']='Keep extra fact.'
    result=dict(status='capabilities',feedback=advisory)
    assert bridge._stdout_result(dict(code=0,result=result),tmp_path/'not-a-submission-directory')['feedback']==advisory


def test_worker_keeps_consumed_shared_notice_numeric_risk_and_new_notices(tmp_path):
    from scidiscovery.research_loop import worker_execution_bridge as bridge
    work=tmp_path/'node';advisory=_routine_receipt_feedback(work)
    notices=dict(time=dict(cause='shared',text='Shared time risk.'),token=dict(cause='shared',text='New token risk.'))
    path=_published_notice_hint(work,notices,keys='time-shared-risk token-shared-risk')
    (path.parent/'.budget-notice-time-shared-risk').touch()
    advisory['budget']=feedback.budget_hint(work)
    result=bridge._stdout_result(dict(code=0,result=dict(status='capabilities',feedback=advisory)),tmp_path/'not-a-submission-directory')
    assert result['feedback']==advisory
    assert result['feedback']['budget']['shared_active_seconds_remaining']==100.
    assert result['feedback']['budget']['closeout_notices']['token']==notices['token']


@pytest.mark.parametrize('consumption', ['none','exact','different_call','different_cutoff'])
def test_worker_pending_cutoff_keeps_visible_budget_until_exact_consumption(tmp_path, monkeypatch, consumption):
    from scidiscovery.research_loop import budget, worker_execution_bridge as bridge
    advisory=_routine_receipt_feedback(tmp_path/'node')
    cutoff=dict(boot_id='host-private-boot',at_boottime=1100.)
    advisory['review']['research_wall_deadline']=cutoff
    result=dict(status='running',call_id='call-A',feedback=advisory,
        handoff=dict(action='poll_original',reason='same_turn_wait',same_turn_wait=True))
    consumed=consumption=='exact'
    facts={} if consumption=='none' else dict(wall=dict(call_id='call-A',research_wall_deadline=cutoff))
    if consumption=='different_call':facts['wall']['call_id']='call-B'
    elif consumption=='different_cutoff':facts['wall']['research_wall_deadline']=dict(cutoff,at_boottime=1101.)
    def forbidden_clock():raise AssertionError('The projection must not resample the host clock')
    monkeypatch.setattr(budget,'clock_stamp',forbidden_clock)
    shown=bridge._stdout_result(dict(code=0,result=result),tmp_path/'not-a-submission-directory',wait_facts=facts)
    assert ('feedback' not in shown)==consumed
    assert shown['handoff']['action']=='poll_original' and 'Never rerun' in shown['handoff']['instruction']
    assert 'host-private-boot' not in json.dumps(shown)
    if not consumed:
        assert shown['feedback']['budget']['shared_active_seconds_remaining']==100.
        assert 'research_wall_deadline' not in shown['feedback']['review']
    assert result['feedback']['review']['research_wall_deadline']==cutoff


def test_worker_soft_target_escalation_stays_visible_across_near_reached_and_overrun(tmp_path):
    from scidiscovery.research_loop import budget_notice as notice, worker_execution_bridge as bridge
    work = tmp_path / 'node'
    near = notice.closeout_notice(dict(role='W'), {}, dimension='token',
        target_near=True, target_reached=False, shared_reached=False)
    reached = notice.closeout_notice(dict(role='W'), {}, dimension='token',
        target_near=True, target_reached=True, shared_reached=False)
    overrun = notice.closeout_notice(dict(role='W'), {}, dimension='token',
        target_near=True, target_reached=True, target_overrun=True, shared_reached=False)

    def write_stage(target_state, alert):
        path = hint(work, target=target_state)
        key = notice.notice_key('token', alert)
        value = dict(c.read(path), notice_keys=key, inflight_usage_unknown=True,
            closeout_notices=dict(token=alert), current_work_boundary='node_slice', target_kind='soft_target')
        c.write(path, value)
        return path.parent, key

    work_dir, near_key = write_stage('near', near)
    assert near_key == 'token-node-near'
    (work_dir / ('.budget-notice-' + near_key)).touch()
    advisory = dict(version=1, review=dict(requested=False, reason=None, enforced=False, inflight_usage_unknown=True),
        budget=feedback.budget_hint(work))
    assert advisory['budget']['soft_target_notice_consumed'] is True
    assert 'feedback' not in bridge._stdout_result(dict(code=0, result=dict(status='capabilities', feedback=advisory)),
        tmp_path / 'not-a-submission-directory')

    # Escalating from near (80%) to reached (100%) must NOT be silenced by the near marker.
    _, reached_key = write_stage('reached', reached)
    assert reached_key == 'token-node'
    advisory['budget'] = feedback.budget_hint(work)
    assert 'soft_target_notice_consumed' not in advisory['budget']
    assert advisory['budget']['closeout_notices'] == dict(token=reached)
    shown = bridge._stdout_result(dict(code=0, result=dict(status='capabilities', feedback=advisory)),
        tmp_path / 'not-a-submission-directory')
    assert shown['feedback']['budget']['closeout_notices'] == dict(token=reached)

    # Once reached is consumed, escalating to >=2x overrun must surface again until its marker exists.
    (work_dir / ('.budget-notice-' + reached_key)).touch()
    _, overrun_key = write_stage('reached', overrun)
    assert overrun_key == 'token-node-overrun'
    advisory['budget'] = feedback.budget_hint(work)
    assert 'soft_target_notice_consumed' not in advisory['budget']
    assert advisory['budget']['closeout_notices'] == dict(token=overrun)
    shown = bridge._stdout_result(dict(code=0, result=dict(status='capabilities', feedback=advisory)),
        tmp_path / 'not-a-submission-directory')
    assert shown['feedback']['budget']['closeout_notices'] == dict(token=overrun)
    (work_dir / ('.budget-notice-' + overrun_key)).touch()
    advisory['budget'] = feedback.budget_hint(work)
    assert advisory['budget']['soft_target_notice_consumed'] is True
    assert 'feedback' not in bridge._stdout_result(dict(code=0, result=dict(status='capabilities', feedback=advisory)),
        tmp_path / 'not-a-submission-directory')


def test_budget_hint_forwards_valid_node_soft_target_even_with_unlimited_shared_tokens(tmp_path):
    work = tmp_path / 'node'
    path = hint(work, target='reached')
    soft_target = dict(observed_tokens=5_240_000, target_tokens=5_000_000, active_seconds=2052.8, target_seconds=3600)
    value = dict(c.read(path),
        shared_observed_tokens_remaining_upper_bound=None,
        current_work_observed_tokens_remaining_upper_bound=None,
        node_soft_target=soft_target)
    c.write(path, value)
    result = feedback.budget_hint(work)
    assert result['status'] == 'observed_advice'
    assert result['shared_observed_tokens_remaining_upper_bound'] is None
    assert result['current_work_observed_tokens_remaining_upper_bound'] is None
    assert result['node_soft_target'] == soft_target

    for bad in (
        dict(soft_target, extra='secret'),
        dict(soft_target, observed_tokens=-1),
        dict(soft_target, target_tokens=0),
        dict(soft_target, target_tokens=True),
        'not-a-dict',
    ):
        c.write(path, dict(value, node_soft_target=bad))
        filtered = feedback.budget_hint(work)
        assert filtered['status'] == 'observed_advice'
        assert 'node_soft_target' not in filtered
