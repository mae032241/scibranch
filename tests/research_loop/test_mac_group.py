import sys

import pytest

from scidiscovery.research_loop import budget, runtime


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin group probe")
@pytest.mark.parametrize('absent', [True, False, None])
def test_darwin_delivery_recovery_requires_positive_absence(monkeypatch, absent):
    from scidiscovery.research_loop import darwin_process
    identity = dict(pid=33, pgid=33, sid=33, ppid=2, boot_id='boot', start_ticks=1, task_ref='operation')
    def probe(group):
        assert group == 33
        if absent is None:
            raise PermissionError
        return absent

    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(runtime, 'process_matches', lambda *args: False)
    monkeypatch.setattr(darwin_process, 'group_absent', probe)
    runtime.prepare_group_owner()
    assert budget._delivery_group_live(identity) is (absent is not True)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin child ownership')
def test_group_signal_refuses_already_reaped_leader(monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import darwin_process
    process = SimpleNamespace(pid=33, returncode=None)
    identity = dict(pid=33, sid=33, pgid=33)
    monkeypatch.setattr(darwin_process, 'owns_child', lambda pid: False)
    monkeypatch.setattr(runtime.os, 'killpg', lambda *_: pytest.fail('signalled an unowned group'))
    assert not runtime.signal_child_group(process, identity, 9)


@pytest.mark.process_e2e
@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin child ownership')
def test_session_poll_closes_unsampled_descendant_without_losing_exit_status():
    import subprocess
    import time
    from scidiscovery.research_loop import darwin_process
    code = 'import subprocess; subprocess.Popen(["/bin/sleep", "6"]); raise SystemExit(7)'
    with subprocess.Popen([sys.executable, '-c', code], start_new_session=True,
                          stdout=subprocess.PIPE) as child:
        deadline = time.monotonic() + 3
        while runtime.poll_session(child) is None:
            assert time.monotonic() < deadline
            time.sleep(.02)
        assert child.returncode == 7
        assert child.communicate(timeout=1)[0] == b''
        assert runtime.poll_session(child) == 7
        while time.monotonic() < deadline:
            try:
                if darwin_process.group_absent(child.pid):
                    return
            except PermissionError:
                pass
            time.sleep(.02)
        pytest.fail('Unobserved child still occupies the original group')
