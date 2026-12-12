"""Real process failure injection at reusable supervision and pilot boundaries."""
import json


from scripts import run_tests as guard


def test_status_requires_evidence_and_never_claims_replay_safe(tmp_path):
    path = tmp_path / 'resource.json'
    assert guard.supervision_status(path)['state'] == 'unknown'
    path.write_text(json.dumps({'returncode': 0, 'stop_reason': 'exited'}))
    assert guard.supervision_status(path)['reason'] == 'supervision_heartbeat_unrecorded'
    for value in ('null', '[]', '{broken', 'x' * 65537):
        path.write_text(value)
        assert guard.supervision_status(path)['state'] == 'unknown'
