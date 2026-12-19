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
