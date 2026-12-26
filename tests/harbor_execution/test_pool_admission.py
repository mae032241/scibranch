"""Exercise the batch controller against real SQLite and the host admission client."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from docker_execution import pool_client
from scripts.acceptance import pool_admission as policy, run_holdout_pool as runner
from test_holdout_pool import Harness, task


class Meter:
    def __init__(self):
        self.vm = 14500
        self.host = 6000
        self.busy = .4
        self.rss = 128
        self.ids = {}
        self.usage = {}

    def sample(self, work, score):
        return dict(host_available_mb=self.host, vm_available_mb=self.vm, cpu_busy_fraction=self.busy,
            containers={k:dict(id=self.ids.get(k, k * 64), memory_mb=self.usage.get(k, self.rss), cpu=.5)
                        for k in [*work, *score]}, errors=[])


def cases():
    return [dict(task(k, cpus=4, memory_mb=mb, verifier=dict(cpus=4, memory_mb=4096)),
                 bounded_score=True, environment_id='image-' + k)
            for k, mb in zip('abc', (8192, 8192, 4096))]


def attach(gate, root, name):
    private = root / name
    private.mkdir()
    pool_client.register(private, name * 64, gate.path, name,
                         memory_bytes=gate.tasks[name]['environment']['memory_mb'] * 2**20, nano_cpus=4*10**9)
    return private / 'instance'


@pytest.fixture
def gate(tmp_path, request):
    settings = policy.policy(**getattr(request, 'param', {}))
    with closing(policy.Admission(tmp_path, cases(), settings, Meter(), 8, 15958)) as obj:
        for k in 'abc':
            attach(obj, tmp_path, k)
        yield obj


def tick(gate, work='ab', score='', *, sample=True, limits=None):
    if sample:
        if gate.pending is not None:
            gate.pending.result(timeout=1)
            gate.pending = None
        gate._start_sample(work, score, gate.clock())
        gate.pending.result(timeout=1)
    gate.tick(list(work), list(score), limits or {'a':(4,8192),'b':(4,8192),'c':(4,4096)},
              {k:(4,4096) for k in 'abc'})


def enqueue(gate, name, call, age=0):
    with gate.db:
        gate.db.execute("INSERT INTO tickets(task,call_id,requested,state) VALUES(?,?,?,'queued')",
                        (name,call,gate.clock()-age))


def states(gate):
    return dict(gate.db.execute("SELECT call_id,state FROM tickets"))


@pytest.mark.parametrize("close_directly", [True, False])
def test_last_work_sample_survives_retirement_without_charging_score_or_other_containers(tmp_path, close_directly):
    meter = Meter()
    meter.rss = 3456
    meter.ids['c'] = 'd' * 64  # mismatched work container
    with closing(policy.Admission(tmp_path, cases(), policy.policy(), meter, 8, 15958,
                                  clock=lambda: 10.)) as gate:
        for name in 'abc':
            attach(gate, tmp_path, name)
        enqueue(gate, 'a', 'original')
        with gate.db:
            gate.db.execute("UPDATE tickets SET state='running',granted=9")
        tick(gate, work='ac', score='b', sample=False)
        gate.retire('a')
        if not close_directly:
            gate.pending.result(timeout=1)
            tick(gate, work='', sample=False)
            assert not gate.readings
    with closing(sqlite3.connect(gate.path)) as db:
        assert dict(db.execute('SELECT call_id,peak_mb FROM tickets')) == {'original':None}
    assert json.loads((tmp_path / 'resource-history.json').read_text()) == {'image-a':3456}
    assert json.loads((tmp_path / 'resources.jsonl').read_text())['containers']['a']['memory_mb'] == 3456


def test_switching_calls_during_sample_retains_only_container_peak(gate):
    enqueue(gate, 'a', 'first')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running',granted=9")
    gate._start_sample('a', '', gate.clock())
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='finished' WHERE call_id='first'")
        gate.db.execute("INSERT INTO tickets(task,call_id,state,requested,granted) "
                        "VALUES('a','second','running',?,?)", (gate.clock(), gate.clock()))
    gate.pending.result(timeout=1)
    gate._flush()
    assert gate.db.execute("SELECT peak_mb FROM tasks WHERE name='a'").fetchone()[0] == 128
    assert dict(gate.db.execute("SELECT call_id,peak_mb FROM tickets")) == {'first':None, 'second':None}


def test_actual_pool_launches_two_idle_eight_gib_tasks_and_defers_unbounded_score(gate):
    tasks = cases()
    tasks[0]['bounded_score'] = False
    tasks[1]['bounded_score'] = False
    harness = Harness(durations={('a','work'):5,('b','work'):6,('c','work'):4})
    gate.clock = lambda: harness.now
    def step(seconds):
        if gate.pending is not None:
            gate.pending.result(timeout=1)
        harness.sleep(seconds)
    assert harness.run(tasks, host_cpus=8, host_memory_mb=15958, work_memory_mb=20480,
                       admission=gate, sleep=step) == 0
    active = {(n,p):others for n,p,others in harness.active_at_start}
    assert ('a','work') in active['b','work']
    assert not active['a','score'] and not active['b','score']
    assert harness.snapshots[-1][0]['phase'] == 'complete'


def test_pending_ack_expires_but_a_real_call_waits_for_terminal_and_fitting_requests_progress(gate):
    enqueue(gate,'a','lost',age=35)
    enqueue(gate,'a','original')
    enqueue(gate,'b','waiting')
    tick(gate)
    assert states(gate) == {'lost':'expired','original':'granted','waiting':'queued'}
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running',requested=0 WHERE call_id='original'")
    enqueue(gate,'a','another')
    tick(gate)
    assert states(gate)['another'] == 'granted' and states(gate)['waiting'] == 'queued'
    assert gate.db.execute("SELECT peak_mb FROM tickets WHERE call_id='original'").fetchone()[0] == 128
    with gate.db:
        gate.db.execute("UPDATE tickets SET granted=granted-35 WHERE call_id='another'")
    tick(gate)
    assert states(gate)['another']=='expired' and states(gate)['original']=='running'
    gate.retire('a')
    tick(gate, work='b')
    assert states(gate)['waiting']=='granted' and states(gate)['original']=='retired'


def test_live_client_keeps_one_ticket_over_many_checks_until_release(gate, tmp_path, monkeypatch):
    now = 100.
    gate.clock = lambda: now
    enqueue(gate, 'a', 'original')
    tick(gate)
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running' WHERE call_id='original'")

    def step(_):
        nonlocal now
        now += 2
        assert now <= 162
        if now == 160:
            gate.retire('a')
        tick(gate, work='ab' if now < 160 else 'b')

    monkeypatch.setattr(pool_client, 'time', SimpleNamespace(monotonic=gate.clock, sleep=step))
    client = pool_client.Admission(dict(container_id='b'*64))
    with client.reserve(tmp_path/'b/instance', 'pending') as refusal:
        assert refusal is None
        assert states(gate) == {'original':'retired','pending':'running'}
        assert tuple(gate.db.execute(
            "SELECT requested,granted,blocked_by FROM tickets WHERE call_id='pending'").fetchone()
        ) == (100,160,'memory_reservations')
        client.grant = None
        client.finished('pending')
    assert states(gate)['pending'] == 'finished'


def test_aged_waiter_allows_same_container_and_independent_work_and_score(gate):
    enqueue(gate,'a','first')
    tick(gate,work='abc')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running' WHERE call_id='first'")
    enqueue(gate,'b','large',age=12)
    enqueue(gate,'a','refill')
    tick(gate)
    assert states(gate)=={'first':'running','large':'queued','refill':'granted'}
    assert gate.can_start('c','work') and gate.can_start('c','score')
    # The younger call still holds the first container when its original ends.
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='finished' WHERE call_id='first'")
    enqueue(gate,'c','small')
    tick(gate,work='abc')
    assert states(gate)['large']=='queued' and states(gate)['small']=='granted'
    gate.retire('a')
    tick(gate,work='bc')
    assert states(gate)['large']=='granted'


def test_aged_waiter_prevents_rotating_smaller_reservations(gate):
    # Two 4 GiB calls fit, but would keep the 8 GiB waiter out.
    gate.memory = 11000
    limits = {'a':(2,4096),'b':(1,8192),'c':(2,4096)}
    enqueue(gate,'a','first')
    tick(gate,work='abc',limits=limits)
    enqueue(gate,'b','large',age=12)
    enqueue(gate,'c','backfill')
    tick(gate,work='abc',limits=limits)
    assert states(gate)=={'first':'granted','large':'queued','backfill':'queued'}
    assert gate.db.execute("SELECT blocked_by FROM tickets WHERE call_id='backfill'").fetchone()[0]=='older_request'
    gate.retire('a')
    tick(gate,work='bc',limits=limits)
    assert states(gate)['large']=='granted' and states(gate)['backfill']=='queued'


def test_granted_experiment_and_bounded_score_share_host_capacity(gate):
    enqueue(gate,'a','first')
    tick(gate,work='ac')
    assert gate.can_start('b','score')
    enqueue(gate,'c','cpu')
    tick(gate,work='ac',score='b')
    assert states(gate)['cpu']=='queued'
    assert gate.status()['pressure']=='cpu_reservations'
    tick(gate,work='ac')
    assert states(gate)['cpu']=='granted'


@pytest.mark.parametrize('pressure,value,reason', [
    ('host',500,'host_pressure'), ('vm',3500,'vm_pressure'), ('busy',.99,'cpu_pressure')])
def test_pressure_pauses_then_recovers_without_new_ticket(gate,pressure,value,reason):
    enqueue(gate,'a','work')
    setattr(gate.meter,pressure,value)
    tick(gate)
    assert states(gate)['work']=='queued' and gate.status()['pressure']==reason
    gate.meter = Meter()
    tick(gate)
    assert states(gate)['work']=='granted'


def test_incomplete_telemetry_blocks_more_overlap_but_not_independent_progress(gate):
    gate.meter.ids['a']='bad'
    tick(gate,work='a')
    assert not gate.can_start('b','work')
    assert gate.status()['pressure']=='incomplete_sample'
    gate.meter.vm = None
    enqueue(gate,'a','one')
    enqueue(gate,'b','two')
    tick(gate)
    assert states(gate)=={'one':'queued','two':'queued'}
    gate.meter = Meter()
    tick(gate)
    assert states(gate)=={'one':'granted','two':'queued'}


def test_history_only_raises_idle_floor_and_cannot_strand_large_task(gate):
    gate.memory = 11000
    tick(gate,work='a')
    assert gate.can_start('b','work')
    gate.settings['history']['image-b']=8192
    assert not gate.can_start('b','work')
    assert gate.status()['pressure']=='idle_capacity'
    gate.memory = 15958
    assert gate.can_start('b','work')
    assert gate._blocked({'a','b'},set()) == 'memory_reservations'


def test_frozen_policy_and_modified_component_refusal(tmp_path):
    plan = dict(waves=[dict(tasks=[dict(defer_verification=True)])], scheduler={})
    runner.freeze_scheduler(tmp_path, plan, elastic={'history':{'image-a':8000}})
    assert plan['admission']['work_memory_mb']==20480 and plan['admission']['work_slots']==4
    assert 'work_cpus' not in plan['admission']
    policy.validate_capacity(cases(),plan['admission']['elastic'],15958)
    with pytest.raises(ValueError,match='reserve'):
        policy.validate_capacity(cases(),plan['admission']['elastic'],9000)
    for key in ('pool_admission','pool_metrics'):
        Path(plan[key]['path']).write_text('changed')
        with pytest.raises(ValueError,match='Changed'):
            runner.load_module(plan[key],key)


def test_frozen_launch_requires_capability_and_only_work_receives_binding(tmp_path, monkeypatch):
    item = dict(cases()[0], defer_verification=True, sessions=['work-a','score-a'],
                verifier_id='score-image', batch_config='batch.json', trial_name='trial-a',
                research_seconds=100, verifier_seconds=50)
    manifest = runner.binding(Path(__file__))
    plan = dict(waves=[dict(tasks=[item])], scheduler={}, runtime={'pythonpath':[]},
                original_manifest=manifest, image_manifest=manifest)
    runner.freeze_scheduler(tmp_path, plan, elastic={})
    (tmp_path / 'schedule.json').write_text(json.dumps(plan))
    frozen = runner.load_module(plan['scheduler'], 'test_frozen_runner')
    job = dict(case='a', case_root=str(tmp_path), trial_name='trial-a', max_seconds=100,
               verifier_seconds=50, config=dict(verifier=dict(disable=True)), forbid_work_probe=True,
               role_resources={'work-a':item['environment'], 'score-a':item['verifier']},
               overlap_score_resources=item['verifier'])
    daemon = dict(ID=str(tmp_path), NCPU=8, MemTotal=15958 * 2**20, MemoryLimit=True, CpuCfsQuota=True, SwapLimit=True)
    driver = SimpleNamespace(
        digest=lambda path: runner.binding(path)['sha256'],
        docker=lambda cmd,*args: [json.dumps(daemon)] if cmd=='info' else list(args[-2:]),
        run_command=lambda runtime,task,flags: flags, require_idle=lambda tasks: None,
        work_status=lambda task: 'awaiting_verification', score_state=lambda *args: dict(status='graded'),
        clean_replay_copy=lambda task: None, write_json=lambda path,obj: path.write_text(json.dumps(obj)))
    def load(entry, name):
        if name == 'holdout_case_driver':
            return driver
        module = runner.load_module(entry, name)
        if name == 'pool_metrics':
            module.Meter = lambda tasks: Meter()
        return module
    calls = []
    def start(flags, *, env, **kwargs):
        fd, = kwargs['pass_fds']
        assert os.fstat(fd)
        calls.append((flags, {k:v for k,v in env.items() if k.startswith('SCIBRANCH_HOLDOUT_')}))
        if not flags:
            pool_client.register(tmp_path, 'a'*64, Path(env['SCIBRANCH_HOLDOUT_POOL']), 'a',
                                 memory_bytes=8192 * 2**20, nano_cpus=4*10**9)
        return SimpleNamespace(poll=lambda: 0, wait=lambda: 0)
    monkeypatch.setenv('SCIBRANCH_HOLDOUT_TASK','ambient')
    monkeypatch.setattr(frozen, 'load_module', load)
    monkeypatch.setattr(frozen, 'subprocess', SimpleNamespace(Popen=start, STDOUT=-2, DEVNULL=-3,
        check_output=lambda *args,**kwargs: json.dumps(dict(jobs=[job])), run=lambda *args,**kwargs: None))
    monkeypatch.setattr(sys,'argv',['launch.py'])
    with pytest.raises(ValueError, match='experiment admission'):
        frozen.main()
    assert not (tmp_path / 'launch.json').exists()
    for version in (1, 2, 3):
        job['experiment_admission'] = version
        with pytest.raises(ValueError, match='experiment admission'):
            frozen.main()
        assert not (tmp_path / 'launch.json').exists()
    job['experiment_admission'] = 4
    daemon['MemTotal'] = 4096 * 2**20
    job['role_resources'] = {'work-a': dict(cpus=1, memory_mb=2048),
                             'score-a': dict(cpus=1, memory_mb=1024)}
    small, _, memory, _ = frozen.resource_tasks(plan, driver, {})
    assert not small[0]['bounded_score']
    policy.validate_capacity(small, plan['admission']['elastic'], memory)
    daemon['MemTotal'] = 15958 * 2**20
    job['role_resources'] = {'work-a':item['environment'], 'score-a':item['verifier']}
    assert frozen.main() == 0
    assert calls == [([], dict(SCIBRANCH_HOLDOUT_POOL=str(tmp_path / 'admission.sqlite'),
                              SCIBRANCH_HOLDOUT_TASK='a')),
                     (['--score','--case','a','--bounded-score'], {})]
    assert json.loads((tmp_path / 'progress.json').read_text())['phase'] == 'complete'
    assert json.loads((tmp_path / 'resource-history.json').read_text()) == {}


@pytest.mark.process_e2e
@pytest.mark.parametrize("gate", [dict(wait_seconds=1)], indirect=True)
def test_real_process_queue_releases_only_after_owner_terminal(gate,tmp_path):
    # Real isolated client process; no SDK, Docker or scientific workload.
    program = """
from pathlib import Path
import sys
from docker_execution.pool_client import Admission
name=sys.argv[1]
client=Admission(dict(container_id=name*64))
with client.reserve(Path(sys.argv[2]),name) as refusal:
    if refusal: raise RuntimeError(refusal)
    client.grant=None
    print('active',flush=True)
    assert sys.stdin.readline()=='finish\\n'
    client.finished(name)
"""
    children = []
    def until(name, expected):
        end=time.monotonic()+5
        while time.monotonic()<end:
            tick(gate)
            if states(gate).get(name)==expected:
                return
            time.sleep(.02)
        pytest.fail(str(states(gate)))
    try:
        for name,state in [('a','running'),('b','queued')]:
            children.append(subprocess.Popen([sys.executable,'-B','-c',program,name,str(tmp_path/name/'instance')],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=dict(os.environ)))
            until(name,state)
        # Outlive even the missed-heartbeat grace on one original request.
        until_release = time.monotonic() + 3.3
        while time.monotonic() < until_release:
            tick(gate)
            assert states(gate) == {'a':'running', 'b':'queued'}
            time.sleep(.05)
        assert gate.db.execute("SELECT client_seen > requested AND scheduler_seen > requested "
                               "FROM tickets WHERE call_id='b'").fetchone()[0]
        for child,name in zip(children,'ab'):
            until(name,'running')
            assert child.communicate('finish\n',timeout=5)[0]=='active\n'
            assert child.returncode==0
        assert states(gate)=={'a':'finished','b':'finished'}
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()


@pytest.mark.parametrize('phase', ['work', 'score'])
def test_empty_pool_awaits_first_sample_and_known_host_pressure(gate, phase):
    gate.meter.host = 512
    tick(gate, work='', sample=False)
    assert not gate.can_start('a', phase) and gate.block == 'initial_sample'
    tick(gate, work='')
    assert not gate.can_start('a', phase) and gate.block == 'host_pressure'
    gate.meter.host = 4096
    tick(gate, work='')
    assert gate.can_start('a', phase)


def test_startup_charges_full_limit_until_bound_and_measured(gate):
    enqueue(gate, 'a', 'first')
    tick(gate, work='a')
    assert not gate.can_start('b', 'work') and gate.block == 'memory_reservations'
    assert gate.can_start('c', 'work')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='finished',finished=?", (gate.clock(),))
    tick(gate, work='a', sample=False)
    assert not gate.can_start('b', 'work') and gate.block == 'incomplete_sample'
    tick(gate, work='a')
    assert gate.can_start('b', 'work')


def test_short_experiment_invalidates_inflight_sample_until_fresh_idle_read(gate):
    gate._start_sample('ab', '', gate.clock())
    gate.pending.result(timeout=1)
    with gate.db:
        gate.db.execute("INSERT INTO tickets(task,call_id,state,requested,granted,finished) "
                        "VALUES('a','short','finished',?,?,?)", (gate.clock(), gate.clock(), gate.clock()))
    enqueue(gate, 'b', 'next')
    tick(gate, sample=False)
    assert gate.status()['measured_tasks'] == ['b']
    assert states(gate)['next'] == 'queued'
    gate.meter.rss = 7200
    tick(gate)
    assert states(gate)['next'] == 'queued' and gate.block == 'memory_reservations'
    gate.meter.rss = 128
    tick(gate)
    assert states(gate)['next'] == 'granted'


def test_busy_usage_cannot_offset_later_vm_headroom(gate):
    enqueue(gate, 'a', 'running')
    tick(gate, work='ac')
    gate.meter.usage['a'] = 7168
    gate.meter.vm = 8192
    enqueue(gate, 'c', 'waiting')
    tick(gate, work='ac')
    assert states(gate)['waiting'] == 'queued' and gate.block == 'vm_pressure'
    tick(gate, work='a')
    assert not gate.can_start('c', 'score') and gate.block == 'vm_pressure'
    gate.meter.vm = 14000
    tick(gate, work='ac')
    assert states(gate)['waiting'] == 'granted'


def test_single_idle_task_can_reuse_resident_memory(gate):
    gate.memory = 10240
    gate.meter.rss = 2048
    gate.meter.vm = 8192
    enqueue(gate, 'a', 'next')
    tick(gate, work='a')
    assert states(gate)['next'] == 'granted'


def test_incomplete_sample_still_allows_full_fit_without_new_overlap(gate):
    gate.meter.vm = None
    enqueue(gate, 'a', 'original')
    enqueue(gate, 'c', 'independent')
    tick(gate, work='ac')
    assert states(gate) == {'original':'granted', 'independent':'granted'}
    gate.meter.host = 128
    enqueue(gate, 'a', 'same')
    tick(gate, work='ac')
    assert states(gate)['same'] == 'granted'


def test_impossible_verifier_reserve_fails_before_launch():
    task, *_ = cases()
    task['verifier']['memory_mb'] = 15000
    with pytest.raises(ValueError, match='verifier limit plus reserve'):
        policy.validate_capacity([task], policy.policy(), 15958)


def test_sample_started_before_binding_cannot_unlock_overlap(tmp_path):
    with closing(policy.Admission(tmp_path, cases(), policy.policy(), Meter(), 8, 15958)) as gate:
        gate._start_sample('a', '', gate.clock())
        attach(gate, tmp_path, 'a')
        gate.pending.result(timeout=1)
        tick(gate, work='a', sample=False)
        assert not gate.can_start('b', 'work') and gate.block == 'incomplete_sample'
        tick(gate, work='a')
        assert gate.can_start('b', 'work')


def test_cpu_warmup_alone_does_not_strand_single_experiment(gate):
    gate.meter.busy = None
    enqueue(gate, 'a', 'first')
    tick(gate)
    assert states(gate)['first'] == 'granted'
    assert not gate.can_start('c', 'work')


@pytest.mark.parametrize("restore", [True, False])
def test_lost_vm_observation_has_explicit_outcome_without_replay(gate, tmp_path, monkeypatch, restore):
    now = 100.
    gate.clock = lambda: now
    gate.meter.vm = None

    def step(_):
        nonlocal now
        now += 2
        assert now <= 132
        if restore and now == 130:
            gate.meter.vm = 14500
        tick(gate)

    monkeypatch.setattr(pool_client, 'time', SimpleNamespace(monotonic=gate.clock, sleep=step))
    client = pool_client.Admission(dict(container_id='a'*64))
    with client.reserve(tmp_path/'a/instance', 'original') as refusal:
        if restore:
            assert refusal is None and states(gate) == {'original':'running'}
        else:
            assert refusal['status'] == 'known_not_started' and not refusal['accepted']
            assert 'measurements' in refusal['note']
            assert states(gate) == {'original':'meter_unavailable'}
    assert gate.db.execute("SELECT count(*) FROM tickets").fetchone()[0] == 1


@pytest.mark.process_e2e
def test_direct_child_keeps_daemon_claim_after_parent_releases_it(tmp_path):
    from contextlib import ExitStack

    with ExitStack() as parent, ExitStack() as other:
        fd = runner.claim_daemon(parent, str(tmp_path))
        child = subprocess.Popen([sys.executable, '-B', '-c', 'import sys;sys.stdin.readline()'],
                                 stdin=subprocess.PIPE, pass_fds=(fd,))
        try:
            parent.close()
            with pytest.raises(RuntimeError, match="Another local holdout pool"):
                runner.claim_daemon(other, str(tmp_path))
        finally:
            child.communicate(b'finish\n', timeout=5)
        assert child.returncode == 0
        runner.claim_daemon(other, str(tmp_path))


def test_known_vm_pressure_keeps_ticket_despite_missing_host_sample(gate):
    gate.meter.host = None
    gate.meter.vm = 3500
    now = 100.
    gate.clock = lambda: now
    enqueue(gate, 'a', 'original')
    for now in (100., 110., 120., 130., 140.):
        with gate.db:
            gate.db.execute("UPDATE tickets SET client_seen=?", (now,))
        tick(gate)
        assert gate.block == 'vm_pressure' and states(gate) == {'original':'queued'}
    gate.meter = Meter()
    tick(gate)
    assert states(gate) == {'original':'granted'}


def test_unresolved_call_retains_grant_without_stranding_unrelated_meter_failure(gate):
    now = 100.
    gate.clock = lambda: now
    enqueue(gate, 'c', 'uncertain')
    tick(gate, work='abc')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running' WHERE call_id='uncertain'")
    gate.meter.vm = None
    enqueue(gate, 'a', 'independent')
    for now in (100., 110., 120., 130.):
        with gate.db:
            gate.db.execute("UPDATE tickets SET client_seen=? WHERE call_id='independent'", (now,))
        tick(gate, work='abc')
    assert states(gate) == {'uncertain':'running', 'independent':'meter_unavailable'}
    assert gate.granted == {'c'}
    gate.meter = Meter()
    enqueue(gate, 'b', 'other')
    tick(gate, work='abc')
    assert states(gate) == {'uncertain':'running', 'independent':'meter_unavailable', 'other':'granted'}


def test_running_only_tick_needs_no_writer(gate):
    enqueue(gate, 'a', 'unknown')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running'")
    tick(gate)
    statements = []
    gate.db.set_trace_callback(statements.append)
    with closing(sqlite3.connect(gate.path)) as other, other:
        other.execute('BEGIN IMMEDIATE')
        tick(gate, sample=False)
    assert gate.granted == {'a'}
    assert not any(s.startswith(('BEGIN IMMEDIATE', 'UPDATE')) for s in statements)


def test_deferred_completion_reconciles_once_before_reusing_memory(gate, tmp_path, monkeypatch):
    client = pool_client.Admission(dict(container_id='a' * 64))
    client._bind(tmp_path / 'a/instance')
    enqueue(gate, 'a', 'original')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running'")
    enqueue(gate, 'b', 'waiting')
    tick(gate)
    monkeypatch.setattr(pool_client, '_LOCK_TIMEOUT_SECONDS', .02)
    with closing(sqlite3.connect(gate.path)) as other, other:
        other.execute('BEGIN IMMEDIATE')
        client.finished('original')
        client.finished('original')
        assert states(gate) == {'original':'running', 'waiting':'queued'}
    marker, = gate.releases.iterdir()
    gate.meter.rss = 1024
    tick(gate)
    assert gate.db.execute("SELECT peak_mb FROM tasks WHERE name='a'").fetchone()[0] == 1024
    assert gate.db.execute("SELECT peak_mb FROM tickets WHERE call_id='original'").fetchone()[0] == 128
    assert not marker.exists()
    assert 'a' not in gate.readings
    assert states(gate) == {'original':'finished', 'waiting':'queued'}
    finished, deferred = gate.db.execute(
        "SELECT finished,release_deferred FROM tickets WHERE call_id='original'").fetchone()
    assert deferred == 1
    marker.touch()
    tick(gate)
    assert states(gate) == {'original':'finished', 'waiting':'granted'}
    assert gate.db.execute("SELECT finished FROM tickets WHERE call_id='original'").fetchone()[0] == finished
    assert not marker.exists()


def test_deferred_cancel_only_releases_unlaunched_original(gate, tmp_path, monkeypatch):
    enqueue(gate, 'b', 'unknown')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running'")
    client = pool_client.Admission(dict(container_id='a' * 64))
    monkeypatch.setattr(pool_client, '_LOCK_TIMEOUT_SECONDS', .02)
    with closing(sqlite3.connect(gate.path)) as other, other:
        def stop():
            other.execute('BEGIN IMMEDIATE')
            return True
        with client.reserve(tmp_path / 'a/instance', 'stop', cancelled=stop) as refusal:
            assert refusal['status'] == 'known_not_started'
        client.finished('unknown')  # mismatched task and container
        assert states(gate) == {'unknown':'running', 'stop':'queued'}
    tick(gate)
    assert states(gate) == {'unknown':'running', 'stop':'cancelled'}
    assert gate.granted == {'b'}
    assert not list(gate.releases.iterdir())


@pytest.mark.parametrize('invalid', [None, [], {}, {'history': {}}, dict(policy.policy(), extra=True),
                                     dict(policy.policy(), history=[])])
def test_malformed_frozen_policy_rejected_before_driver(tmp_path, monkeypatch, invalid):
    plan = dict(waves=[dict(tasks=[dict(defer_verification=True)])], scheduler={})
    runner.freeze_scheduler(tmp_path, plan, elastic={})
    plan['admission']['elastic'] = invalid
    (tmp_path / 'schedule.json').write_text(json.dumps(plan))
    frozen = runner.load_module(plan['scheduler'], 'test_frozen_runner')
    monkeypatch.setattr(sys, 'argv', ['launch.py', '--check'])
    with pytest.raises(ValueError, match='policy|historical'):
        frozen.main()
    assert not (tmp_path / 'launch.json').exists()


@pytest.mark.process_e2e
def test_registration_and_release_survive_short_writer_contention(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    with closing(policy.Admission(tmp_path, cases(), policy.policy(), Meter(), 8, 15958)) as gate, \
            ThreadPoolExecutor(max_workers=1) as executor:
        with gate.db:
            gate.db.execute('BEGIN IMMEDIATE')
            registration = executor.submit(attach, gate, tmp_path, 'a')
            time.sleep(.35)
            assert not registration.done()
        instance = registration.result(timeout=3)
        client = pool_client.Admission(dict(container_id='a' * 64))
        client._bind(instance)
        enqueue(gate, 'a', 'original')
        with gate.db:
            gate.db.execute("UPDATE tickets SET state='running'")
        with gate.db:
            gate.db.execute('BEGIN IMMEDIATE')
            release = executor.submit(client.finished, 'original')
            time.sleep(.35)
            assert not release.done()
        release.result(timeout=3)
        assert states(gate) == {'original':'finished'}
        assert not list(gate.releases.iterdir())


def test_busy_tick_keeps_sample_and_retirement_until_recovery(gate):
    enqueue(gate, 'a', 'original')
    with gate.db:
        gate.db.execute("UPDATE tickets SET state='running'")
    enqueue(gate, 'b', 'waiting')
    tick(gate)
    gate.meter.rss = 750
    gate._start_sample('ab', '', gate.clock())
    gate.pending.result(timeout=1)
    with closing(sqlite3.connect(gate.path)) as other, other:
        other.execute('BEGIN IMMEDIATE')
        gate.retire('a')
        tick(gate, work='b', sample=False)
        assert gate.status()['pressure'] == 'database_busy'
        assert not gate.can_start('c', 'score') and not gate.can_start('c', 'work')
        assert states(gate) == {'original':'running', 'waiting':'queued'}
    tick(gate, work='b', sample=False)
    assert states(gate) == {'original':'retired', 'waiting':'granted'}
    assert gate.db.execute("SELECT peak_mb FROM tasks WHERE name='a'").fetchone()[0] == 750
    assert gate.db.execute("SELECT peak_mb FROM tickets WHERE call_id='original'").fetchone()[0] == 128
    assert gate.busy_since is None


def test_busy_scheduler_does_not_grant_from_rolled_back_transaction(gate):
    enqueue(gate, 'a', 'waiting')
    tick(gate, work='')
    with closing(sqlite3.connect(gate.path)) as reader, reader:
        reader.execute('BEGIN')
        reader.execute('SELECT state FROM tickets').fetchall()
        tick(gate, sample=False)
        assert gate.status()['pressure'] == 'database_busy'
        assert not gate.can_start('b', 'work')
        assert states(gate) == {'waiting':'queued'}
        assert gate.status()['granted_tasks'] == []
    tick(gate)
    assert states(gate) == {'waiting':'granted'}


@pytest.mark.parametrize('regular', [False, True])
def test_daemon_lock_rejects_wrong_owner_or_special_file(tmp_path, monkeypatch, regular):
    from contextlib import ExitStack
    import stat
    info = SimpleNamespace(st_mode=stat.S_IFREG if regular else stat.S_IFIFO,
                           st_uid=os.getuid() + int(regular))
    with ExitStack() as stack:
        monkeypatch.setattr(runner, 'os', SimpleNamespace(**(vars(os) | {'fstat': lambda fd: info})))
        with pytest.raises(RuntimeError, match="regular file owned"):
            runner.claim_daemon(stack, str(tmp_path))


def test_persistent_lock_and_non_lock_errors_surface(gate, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError(reason)
    monkeypatch.setattr(gate, '_schedule', fail)
    reason = 'disk I/O error'
    with pytest.raises(sqlite3.OperationalError, match=reason):
        tick(gate, sample=False)
    reason = 'database is locked'
    gate.clock = lambda: 100.
    tick(gate, sample=False)
    assert gate.status()['pressure'] == 'database_busy'
    gate.clock = lambda: 130.
    with pytest.raises(sqlite3.OperationalError, match=reason):
        tick(gate, sample=False)


def test_last_child_retirement_commits_before_complete(gate):
    harness = Harness(exit_codes={('a', 'work'):1})
    gate.clock = lambda: harness.now
    with closing(sqlite3.connect(gate.path)) as other:
        def finish(item, code):
            result = harness.work_done(item, code)
            enqueue(gate, 'a', 'original')
            with gate.db:
                gate.db.execute("UPDATE tickets SET state='running'")
            other.execute('BEGIN IMMEDIATE')
            return result

        def step(seconds):
            if gate.pending is not None:
                gate.pending.result(timeout=1)
            if other.in_transaction:
                assert gate.status()['pressure'] == 'database_busy'
                assert all(snapshot['phase'] != 'complete' for snapshot, _ in harness.snapshots)
                other.rollback()
            harness.sleep(seconds)

        assert harness.run(cases()[:1], admission=gate, sleep=step, work_done=finish) == 1
        assert states(gate) == {'original':'retired'}
        final = harness.snapshots[-1][0]
        assert final['phase'] == 'complete'
        assert final['resources']['pressure'] is None
        assert not final['resources']['granted_tasks']
