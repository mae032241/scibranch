"""No real memory pressure: inject /proc samples into the serial supervisor."""
import json
import os
import resource
import sys

import pytest

from scripts import run_tests as guard


def limits():
    return json.loads(guard.DEFAULT_CONFIG.read_text())['limits']


def snapshot(config, *, dirty=0, available=None):
    return dict(Dirty=dirty, MemAvailable=available if available is not None else config['minimum_available_bytes']+4_000_000_000)


def test_memory_sampling_does_not_require_dirty(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(guard, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(guard.Path, 'read_text', lambda _: 'MemAvailable: 12000000 kB\n')
    assert guard.memory()=={'MemAvailable':12_000_000*1024}


def test_ram_shortage_and_drop_are_immediate():
    config=limits();baseline=snapshot(config)
    watch=guard.MemoryPressure(baseline,config)
    assert watch.sample(snapshot(config,dirty=4_000_000_000))==[]
    low=snapshot(config,available=config['minimum_available_bytes']-1)
    assert 'available_below_minimum' in watch.sample(low)
    drop=snapshot(config,available=baseline['MemAvailable']-config['available_drop_stop_bytes']-1)
    assert watch.sample(drop)==['available_drop']


def test_legacy_AS_config_warns_and_is_ignored_but_unknown_limits_still_reject(tmp_path,monkeypatch):
    config=tmp_path/'resources.json'
    config.write_text(json.dumps({'limits':{'address_space_bytes':1}}))
    monkeypatch.setattr(sys,'argv',['run_tests.py','--config',str(config),'--output',str(tmp_path/'out'),
        'tests/nonexistent-guard-target.py'])
    with pytest.raises(SystemExit):guard.main()
    config.write_text(json.dumps({'limits':{'unexpected_limit':1}}))
    with pytest.raises(SystemExit):guard.main()
    assert not (tmp_path/'out').exists()


@pytest.mark.process_e2e
def test_supervision_preserves_inherited_AS_without_applying_legacy_limit(tmp_path, monkeypatch):
    config=limits();assert 'address_space_bytes' not in config
    config['address_space_bytes']=64*1024*1024  # Old direct caller dictionary is inert too.
    # The outer supervisor owns real memory admission. The nested guard here
    # checks inherited RLIMIT_AS even on hosts below the default RAM threshold.
    monkeypatch.setattr(guard, 'memory', lambda: snapshot(config))
    script='import json,resource;print(json.dumps(resource.getrlimit(resource.RLIMIT_AS)))'
    with (tmp_path/'inherited').open('w') as lock:
        result=guard.run_one([sys.executable,'-c',script],dict(os.environ),config,tmp_path,lock.fileno())
    assert result['returncode']==0 and result['stop_reason']=='exited', result
    assert json.loads((tmp_path/'pytest.log').read_text())==list(resource.getrlimit(resource.RLIMIT_AS))
    assert result['address_space_limit_enabled'] is False


@pytest.mark.process_e2e
@pytest.mark.parametrize('scenario', ['sustained_dirty','dirty_at_start','rss','timeout','log','low_available','runtime_low_available','runtime_drop'])
def test_guard_process_limits_remain_effective(tmp_path,monkeypatch,scenario):
    config=limits();config.update(sample_interval_seconds=.01,timeout_seconds=3)
    clean=snapshot(config);high=snapshot(config,dirty=4_000_000_000)
    count=0
    def memory():
        nonlocal count
        count+=1
        if scenario=='dirty_at_start':return high
        if scenario=='low_available':return snapshot(config,available=config['minimum_available_bytes']-1)
        if count==1:return clean
        if scenario=='runtime_low_available':return snapshot(config,available=config['minimum_available_bytes']-1)
        if scenario=='runtime_drop':return snapshot(config,available=clean['MemAvailable']-config['available_drop_stop_bytes']-1)
        return high
    monkeypatch.setattr(guard,'memory',memory)
    if scenario=='rss':
        monkeypatch.setattr(guard,'_descendant_rss_kib',lambda _,diagnostic=None: (set(),config['observed_tree_rss_stop_bytes']//1024+1))
    if scenario=='timeout':config['timeout_seconds']=.03
    marker=tmp_path/'child_started'
    script="import sys,time;from pathlib import Path;Path(sys.argv[1]).touch();time.sleep(.25)"
    if scenario=='log':
        config['log_bytes']=64
        script="import sys,time;from pathlib import Path;Path(sys.argv[1]).touch();print('x'*1000,flush=True);time.sleep(.25)"
    with (tmp_path/'inherited').open('w') as lock:
        result=guard.run_one([sys.executable,'-c',script,str(marker)],dict(os.environ),config,tmp_path,lock.fileno())
    if scenario in {'sustained_dirty','dirty_at_start'}:
        assert result['returncode']==0 and result['stop_reason']=='exited'
        assert result['memory_stop_triggers']==[]
        assert marker.exists()
        assert 'dirty_pressure' not in result
    elif scenario=='low_available':
        assert result['stop_reason']=='system_memory_admission'
        assert not marker.exists()
        assert result['memory_stop_triggers']==['available_below_minimum']
    elif scenario in {'runtime_low_available','runtime_drop'}:
        assert result['stop_reason']=='system_memory_stop'
        expected=['available_below_minimum','available_drop'] if scenario=='runtime_low_available' else ['available_drop']
        assert result['memory_stop_triggers']==expected
    else:
        assert result['stop_reason']=={'rss':'observed_tree_rss_limit','timeout':'timeout','log':'log_limit'}[scenario]
        assert result['memory_stop_triggers']==[]
        if scenario=='log':assert (tmp_path/'pytest.log').stat().st_size==64


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin memory accounting')
def test_darwin_available_memory_is_in_bytes(monkeypatch):
    from types import SimpleNamespace
    import psutil
    monkeypatch.setattr(psutil, 'virtual_memory', lambda: SimpleNamespace(available=123456789))
    assert guard.memory() == {'MemAvailable': 123456789}


def test_sampler_admission_error_prevents_launch(monkeypatch, tmp_path):
    def denied():
        raise PermissionError('no process list')
    monkeypatch.setattr(guard, '_preflight_sampler', denied)
    monkeypatch.setattr(guard, 'memory', lambda: snapshot(limits()))
    with (tmp_path / 'lock').open('w') as lock, pytest.raises(PermissionError, match='no process list'):
        guard.run_one([], {}, limits(), tmp_path, lock.fileno())
    result = json.loads((tmp_path / 'resource.json').read_text())
    assert result['child_pid'] is None and result['stop_reason'] == 'supervisor_error'


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process API')
def test_darwin_sampler_observes_self_and_rejects_incomplete_table(monkeypatch):
    import psutil
    from scripts import compiled_worker_process_guard as sampler
    pid = os.getpid()
    monkeypatch.setattr(psutil, 'pids', lambda: [0, pid])
    row = sampler._darwin_table('test')[pid]
    assert row.identity == sampler._process_record(pid, 'test').identity
    assert row.resident_kib is None and row.parent_pid == os.getppid()
    assert sampler._tree_sample({pid: row}, {row.identity})[1] > 0
    monkeypatch.setattr(psutil, 'pids', lambda: [])
    with pytest.raises(PermissionError):
        sampler._darwin_table('test')


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin exit observation')
@pytest.mark.parametrize('reused', [False, True])
@pytest.mark.parametrize('missing', [False, True])
@pytest.mark.parametrize('child_start', [51, 49])
def test_session_children_are_captured_before_reaping(monkeypatch, reused, missing, child_start):
    import psutil
    from types import SimpleNamespace
    from scripts import compiled_worker_process_guard as sampler
    root = sampler.ProcessIdentity(10, 'test', 50)
    child = sampler.ProcessIdentity(11, 'test', child_start)
    observed = {root}
    leader = root._replace(start_ticks=51) if reused else root
    table = {10: sampler._ProcessRecord(leader, 5, 0, -1, -1),
             11: sampler._ProcessRecord(child, 1, 10, 11, 10)}
    if missing:
        table.pop(10)
    def direct(pid, boot):
        assert missing and pid == 10 and boot == 'test'
        return sampler._ProcessRecord(leader, 5, 0, -1, -1)
    monkeypatch.setattr(sampler, '_boot_id', lambda: 'test')
    monkeypatch.setattr(sampler, '_process_record', direct)
    monkeypatch.setattr(sampler, '_process_table', lambda: table)
    monkeypatch.setattr(psutil, 'Process', lambda pid: SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE))
    def reap():
        assert (child in observed) == (not reused)
        return 0
    assert sampler._poll_process(SimpleNamespace(pid=10, returncode=None, poll=reap), observed) == 0


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin exit observation')
@pytest.mark.parametrize('reused', [False, True])
def test_reap_restores_missing_detached_owner_before_tracking_child(monkeypatch, reused):
    import psutil
    from types import SimpleNamespace
    from scripts import compiled_worker_process_guard as sampler

    root = sampler.ProcessIdentity(10, 'test', 50)
    owner = sampler.ProcessIdentity(11, 'test', 51)
    child = sampler.ProcessIdentity(12, 'test', 53)
    observed = {root, owner}
    table = {10: sampler._ProcessRecord(root, 5, 0, -1, -1),
             12: sampler._ProcessRecord(child, 11, 10, 11, 11)}
    def direct(pid, boot):
        assert (pid, boot) == (11, 'test')
        identity = owner._replace(start_ticks=52) if reused else owner
        return sampler._ProcessRecord(identity, 1, None, 11, 11)
    monkeypatch.setattr(sampler, '_boot_id', lambda: 'test')
    monkeypatch.setattr(sampler, '_process_record', direct)
    monkeypatch.setattr(sampler, '_process_table', lambda: table)
    monkeypatch.setattr(psutil, 'Process', lambda pid: SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE))
    def reap():
        assert (child in observed) is not reused
        return 0
    assert sampler._poll_process(SimpleNamespace(pid=10, returncode=None, poll=reap), observed) == 0


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin session observation')
def test_darwin_reap_tracks_survivor_after_leader_exit():
    import subprocess
    import time
    from scripts import compiled_worker_process_guard as sampler

    # Bound the survivor's lifetime even if the assertion or supervisor fails.
    script = ('import subprocess; '
              'print(subprocess.Popen(["/bin/sleep", "5"], stdout=subprocess.DEVNULL).pid)')
    with subprocess.Popen([sys.executable, '-I', '-c', script], stdout=subprocess.PIPE,
                          start_new_session=True) as leader:
        observed = {sampler._process_identity(leader.pid)}
        pid = int(leader.stdout.readline())
        survivor = sampler._process_identity(pid)
        assert survivor is not None
        try:
            assert sampler._wait_process(leader, observed, timeout=3) == 0
            assert survivor in observed
        finally:
            sampler._cleanup_after_root_exit(observed | {survivor})
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if sampler._process_identity(pid) != survivor:
                return
            time.sleep(.01)
        pytest.fail('Observed survivor still running after cleanup')


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process identity')
@pytest.mark.parametrize('shift', [-2, 2])
def test_darwin_clock_adjustment_keeps_process_and_rss(monkeypatch, shift):
    from psutil import _psosx
    from scidiscovery.research_loop import darwin_process
    from scripts import compiled_worker_process_guard as sampler

    pid = os.getpid()
    # psutil versions with clock compensation consult boot_time on each read.
    monkeypatch.setattr(_psosx, 'INIT_BOOT_TIME', 1000, raising=False)
    monkeypatch.setattr(_psosx, 'boot_time', lambda: 1000)
    owner = sampler._darwin_record(pid, 'boot').identity
    assert owner.start_ticks == darwin_process.snapshot(pid)['start_ticks']
    monkeypatch.setattr(_psosx, 'boot_time', lambda: 1000 + shift)
    assert sampler._darwin_rss_kib(owner) > 0
    assert sampler._darwin_record(pid, 'boot').identity == owner
    assert darwin_process.snapshot(pid)['start_ticks'] == owner.start_ticks
    assert sampler._darwin_rss_kib(owner._replace(start_ticks=owner.start_ticks + 1)) == 0


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process identity')
def test_darwin_missing_birth_time_cannot_prove_exit(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process
    from scripts import compiled_worker_process_guard as sampler

    monkeypatch.setattr(psutil, 'Process', lambda pid: SimpleNamespace(pid=pid, _ident=(pid, None)))
    with pytest.raises(OSError, match='Cannot establish process identity'):
        darwin_process.snapshot(42)
    with pytest.raises(psutil.AccessDenied):
        sampler._darwin_rss_kib(sampler.ProcessIdentity(42, 'boot', 1))


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin wall-clock birth times')
@pytest.mark.parametrize('relation', ['parent', 'group', 'reparented'])
@pytest.mark.parametrize('change', ['none', 'child', 'owner', 'relation', 'gone'])
def test_darwin_clock_rollback_requires_current_ownership(monkeypatch, relation, change):
    from scripts import compiled_worker_process_guard as sampler

    root = sampler.ProcessIdentity(10, 'test', 50)
    child = sampler.ProcessIdentity(11, 'test', 49)
    parent = 1 if relation == 'group' else 10
    session = 11 if relation == 'parent' else 10
    table = {10: sampler._ProcessRecord(root, 1, 3, 10, 10),
             11: sampler._ProcessRecord(child, parent, 17, session, session)}

    def record(pid, boot):
        assert boot == 'test'
        row = table[pid]
        if (pid == 10 and change == 'owner') or (pid == 11 and change == 'child'):
            return row._replace(identity=row.identity._replace(start_ticks=60))
        if pid == 11 and change == 'relation':
            return row._replace(parent_pid=1, process_group=11, session=11)
        if pid == 11 and change == 'gone':
            return None
        if pid == 11 and relation == 'reparented':
            return row._replace(parent_pid=1)
        return row

    monkeypatch.setattr(sampler, '_boot_id', lambda: 'test')
    monkeypatch.setattr(sampler, '_process_record', record)
    expected = ({root, child}, 20) if change == 'none' else ({root}, 3)
    assert sampler._tree_sample(table, {root}) == expected
    monkeypatch.setattr(sampler, '_process_table', lambda: table)
    assert sampler._observed_members({root}) == expected[0]


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process snapshot')
@pytest.mark.parametrize('state', ['zombie', 'live', 'gone', 'reused', 'denied'])
def test_darwin_missing_owned_row_requires_positive_exit_evidence(monkeypatch, state):
    from scripts import compiled_worker_process_guard as sampler

    owner = sampler.ProcessIdentity(10, 'test', 50)
    child = sampler.ProcessIdentity(11, 'test', 51)
    table = {11: sampler._ProcessRecord(child, 10, 17, 10, 10)}

    def record(pid, boot):
        assert (pid, boot) == (10, 'test')
        if state == 'denied':
            raise PermissionError('cannot inspect peer')
        if state == 'gone':
            return None
        if state == 'zombie':
            return sampler._ProcessRecord(owner, 1, 0, -1, -1)
        identity = owner._replace(start_ticks=52) if state == 'reused' else owner
        return sampler._ProcessRecord(identity, 1, None, 10, 10)

    monkeypatch.setattr(sampler, '_boot_id', lambda: 'test')
    monkeypatch.setattr(sampler, '_process_record', record)
    monkeypatch.setattr(sampler, '_process_table', lambda: dict(table))
    if state == 'denied':
        with pytest.raises(PermissionError, match='cannot inspect peer'):
            sampler._observed_members({owner})
    else:
        assert sampler._observed_members({owner}) == ({owner, child} if state in ('zombie', 'live') else set())
    if state == 'zombie':
        assert sampler._tree_sample(table, {owner}) == ({owner, child}, 17)
    elif state in ('gone', 'reused'):
        assert sampler._tree_sample(table, {owner}) == (set(), 0)
    else:
        detail = 'cannot inspect peer' if state == 'denied' else 'owned process.*10'
        with pytest.raises(PermissionError, match=detail):
            sampler._tree_sample(table, {owner})


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin task permissions')
def test_darwin_rss_denied_only_blocks_owned_processes(monkeypatch):
    import psutil
    from scripts import compiled_worker_process_guard as sampler

    pid = os.getpid()
    other = pid + 1
    calls = []

    class Peer:
        def __init__(self, number):
            self.pid = number
            self._ident = (number, 1.)

        def ppid(self):
            return 1

        def memory_info(self):
            from types import SimpleNamespace
            calls.append(self.pid)
            if self.pid == other:
                raise psutil.AccessDenied(self.pid)
            return SimpleNamespace(rss=8192)

    monkeypatch.setattr(psutil, 'Process', Peer)
    monkeypatch.setattr(psutil, 'pids', lambda: [pid, other])
    monkeypatch.setattr(sampler, '_boot_id', lambda: 'test')
    from types import SimpleNamespace
    monkeypatch.setattr(sampler, 'os', SimpleNamespace(getpid=lambda: pid, kill=lambda *_: None,
                                                       getpgid=lambda n: n, getsid=lambda n: n))
    sampler._preflight_sampler()
    table = sampler._process_table()
    root = table[pid].identity
    assert sampler._tree_sample(table, {root}) == ({root}, 8)
    assert calls == [pid, pid]
    with pytest.raises(PermissionError, match='owned process'):
        sampler._tree_sample({}, {root})
    table[other] = table[other]._replace(parent_pid=pid)
    with pytest.raises(psutil.AccessDenied):
        sampler._tree_sample(table, {root})
    assert table[other].identity in sampler._tree_members(table, {root})
