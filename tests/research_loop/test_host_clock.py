import os
import sys
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import budget, host_clock, instance_owner, runtime, web_service


def test_boot_clock_advances():
    first = host_clock.boottime()
    assert 0 < first <= host_clock.boottime()


def test_linux_clock_uses_boottime(monkeypatch):
    monkeypatch.setattr(host_clock, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(host_clock, 'time', SimpleNamespace(CLOCK_BOOTTIME=7, clock_gettime=lambda key: key))
    assert host_clock.boottime() == 7


def test_no_substitute_for_missing_boot_identity(monkeypatch):
    def denied():
        raise PermissionError("kern.bootsessionuuid")
    monkeypatch.setattr(host_clock, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(host_clock, '_darwin_boot_id', denied)
    with pytest.raises(PermissionError):
        budget.clock_stamp()


def test_owner_gate_has_no_symlink_parent():
    parent = instance_owner._gate_directory().parent
    assert parent.resolve() == parent


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin process API")
def test_darwin_process_identity(monkeypatch):
    monkeypatch.setattr(host_clock, '_darwin_boot_id', lambda: 'boot-a')
    pid = os.getpid()
    owner = runtime.process_identity(pid, 'probe')
    assert owner['ppid'] == os.getppid()
    assert owner['pgid'] == os.getpgid(pid)
    assert owner['sid'] == os.getsid(pid)
    assert runtime.process_matches(owner, 'probe')
    assert not runtime.process_matches(dict(owner, start_ticks=owner['start_ticks'] + 1), 'probe')
    assert web_service._identity(pid) == {key: owner[key] for key in ('pid', 'boot_id', 'start_ticks')}
    monkeypatch.setattr(host_clock, '_darwin_boot_id', lambda: 'boot-b')
    assert not runtime.process_matches(owner, 'probe')


def test_publish_preserves_existing_empty_directory(tmp_path):
    from scidiscovery import archive_io
    from scidiscovery.research_loop import instance_archive
    stage, output = tmp_path / 'stage', tmp_path / 'output'
    stage.mkdir()
    output.mkdir()
    original = output.stat().st_ino
    with pytest.raises(archive_io.ArchiveError, match='already exists'):
        instance_archive._publish(stage, output)
    assert stage.is_dir() and output.stat().st_ino == original
    output.rmdir()
    instance_archive._publish(stage, output)
    assert output.is_dir() and not stage.exists()


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin platform identity')
def test_host_owner_is_stable_and_independent_of_boot(monkeypatch):
    monkeypatch.setattr(host_clock, '_darwin_boot_id', lambda: 'boot-a')
    first = instance_owner._host()
    monkeypatch.setattr(host_clock, '_darwin_boot_id', lambda: 'boot-b')
    assert len(bytes.fromhex(first)) == 32
    assert instance_owner._host() == first


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process API')
def test_turn_input_checks_actual_owner_birth_time():
    from scidiscovery.research_loop import turn_input
    pid = os.getpid()
    ticks = turn_input._owner_start(pid)
    assert turn_input._owner_alive(dict(owner_pid=pid, owner_start_ticks=ticks))
    assert not turn_input._owner_alive(dict(owner_pid=pid, owner_start_ticks='0'))


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin group observation')
@pytest.mark.parametrize('error, expected', [(PermissionError, 'cleanup_unknown'),
                                             (ProcessLookupError, 'observed_group_cleaned')])
def test_darwin_cleanup_requires_confirmed_absence(monkeypatch, error, expected):
    from types import SimpleNamespace
    now = [0.]
    monkeypatch.setattr(runtime, 'time', SimpleNamespace(monotonic=lambda: now[0],
                        sleep=lambda seconds: now.__setitem__(0, now[0] + 1)))
    calls = []
    def probe(pgid, sig):
        calls.append((pgid, sig))
        raise error()
    monkeypatch.setattr(runtime.os, 'killpg', probe)
    monkeypatch.setattr(host_clock, 'boot_id', lambda: 'a')
    child = dict(pid=42, pgid=42, sid=42, ppid=5, start_ticks=17, boot_id='a', task_ref='probe')
    assert runtime.cleanup_owned_group(dict(child, pgid=43)) == 'cleanup_unknown'
    assert runtime.cleanup_owned_group(child) == expected
    assert calls == [(42, 0)] * (3 if error is PermissionError else 1)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin group observation')
@pytest.mark.parametrize('error, expected', [(PermissionError, 'unknown'), (None, 'unknown'),
                                              (ProcessLookupError, 'stopped')])
def test_recovery_checks_group_after_leader_exit(monkeypatch, error, expected):
    import errno
    from scidiscovery.research_loop import darwin_process
    def missing(pid):
        raise darwin_process.psutil.NoSuchProcess(pid)
    def probe(pgid, sig):
        assert (pgid, sig) == (42, 0)
        if error:
            raise error()
    monkeypatch.setattr(darwin_process.psutil, 'Process', missing)
    monkeypatch.setattr(runtime.os, 'killpg', probe)
    monkeypatch.setattr(host_clock, 'boot_id', lambda: 'a')
    child = dict(pid=42, pgid=42, sid=42, ppid=5, start_ticks=17, boot_id='a', task_ref='probe')
    with pytest.raises(ProcessLookupError) as exc:
        darwin_process.snapshot(42)
    assert exc.value.errno == errno.ESRCH
    result = runtime.probe_owned_processes({'owner': child}, 'probe', current_boot='a')
    assert result['status'] == expected
    assert runtime.bound_group_stopped(child, 'probe') == (expected == 'stopped')
