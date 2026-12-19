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
