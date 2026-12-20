"""Local Harbor supervisors. No task images, account or model required."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from harbor_execution import process_guard


@pytest.mark.process_e2e
@pytest.mark.parametrize('runner', ['host_runner', 'process_guard'])
@pytest.mark.parametrize('mode', ['exit', 'deadline', 'cancel'])
def test_host_supervisor(tmp_path, runner, mode):
    receipt = tmp_path/'terminal.json'
    ready = tmp_path/'ready'
    args = [sys.executable, str(Path(process_guard.__file__).with_name(runner+'.py')),
            '--receipt', str(receipt)]
    if runner == 'process_guard':
        (tmp_path/'prompt').write_text('')
        args.extend(['--cwd', str(tmp_path), '--stdin', str(tmp_path/'prompt'),
                     '--stdout', str(tmp_path/'out'), '--stderr', str(tmp_path/'err')])
    if mode == 'deadline':
        args.extend(['--deadline-epoch', str(time.time()+2)])
    program = 'raise SystemExit(7)' if mode == 'exit' else """
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(20)
"""
    with subprocess.Popen([*args, '--', sys.executable, '-c', program, str(ready)]) as guard:
        if mode == 'cancel':
            end = time.monotonic()+5
            while not ready.exists() and guard.poll() is None and time.monotonic() < end:
                time.sleep(.03)
            assert ready.exists()
            time.sleep(.5)
            guard.send_signal(signal.SIGTERM)
        assert guard.wait(timeout=14) == (7 if mode == 'exit' else 124)
    record = json.loads(receipt.read_text())
    assert record['reason'] == dict(exit='exited', deadline='deadline', cancel='cancelled')[mode]
    assert record['cleanup_confirmed'] is True
    if mode != 'exit':
        with pytest.raises(ProcessLookupError):
            os.kill(int(ready.read_text()), 0)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin process ownership')
def test_unobserved_group_never_confirms_cleanup(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process
    monkeypatch.setattr(psutil.Process, 'children', lambda *a, **kw: [])
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: False)
    tracker = process_guard.host_children()
    assert not tracker.stop(SimpleNamespace(returncode=0, pid=1234), signal.SIGTERM)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin group visibility')
def test_group_denial_requires_later_positive_absence(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process

    def denied(pgid):
        raise PermissionError

    monkeypatch.setattr(psutil.Process, 'children', lambda *args, **kwargs: [])
    tracker = process_guard.host_children()
    child = SimpleNamespace(returncode=0, pid=1234)
    monkeypatch.setattr(darwin_process, 'group_absent', denied)
    assert not tracker.stop(child, signal.SIGKILL)
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: True)
    assert tracker.stop(child, signal.SIGKILL)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin peer observation')
@pytest.mark.parametrize('phase', ['status', 'send'])
def test_inaccessible_peer_cannot_confirm_cleanup(monkeypatch, phase):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process

    class Peer:
        def is_running(self):
            return True

        def status(self):
            if phase == 'status':
                raise psutil.AccessDenied(42)
            return psutil.STATUS_RUNNING

        def send_signal(self, number):
            raise psutil.AccessDenied(42)

    peer = Peer()
    monkeypatch.setattr(psutil.Process, 'children', lambda *args, **kwargs: [peer])
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: True)
    tracker = process_guard.host_children()
    assert not tracker.stop(SimpleNamespace(returncode=0, pid=1234), signal.SIGKILL)
    assert peer in tracker.peers


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin peer observation')
def test_denied_descendant_scan_must_be_rechecked(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from scidiscovery.research_loop import darwin_process

    def children(owner, *, recursive=False):
        if recursive:
            raise psutil.AccessDenied(42)
        return []

    monkeypatch.setattr(psutil.Process, 'children', children)
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: True)
    tracker = process_guard.host_children()
    child = SimpleNamespace(returncode=None, pid=1234)
    signals = []
    monkeypatch.setattr(darwin_process, 'owns_child', lambda pid: pid == child.pid)
    monkeypatch.setattr(os, 'killpg', lambda pid, sig: signals.append((pid, sig)))
    assert not tracker.stop(child, signal.SIGTERM)
    child.returncode = -signal.SIGTERM
    assert not tracker.stop(child, signal.SIGKILL)
    assert signals == [(child.pid, signal.SIGTERM)]
    monkeypatch.setattr(psutil.Process, 'children', lambda *args, **kwargs: [])
    assert tracker.stop(child, signal.SIGKILL)
