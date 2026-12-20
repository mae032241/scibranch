"""Codex discovery and preflight boundaries without a native process."""
import subprocess

import pytest

from scidiscovery.research_loop import budget_notice, mac_codex


SELECTED = dict(name='alpha', path='/library/alpha/SKILL.md')
REPO = dict(SELECTED, enabled=True, scope='repo')
SYSTEM = dict(name='builtin', path='/fixture/skills/.system/builtin/SKILL.md', enabled=True, scope='system')


@pytest.mark.parametrize('selected,observed', [
    ((), [REPO]),
    ((), [dict(REPO, scope='user')]),
    ((SELECTED,), []),
    ((SELECTED,), [dict(REPO, scope='user')]),
    ((SELECTED,), [REPO, REPO]),
    ((SELECTED,), [REPO, dict(SYSTEM, name='alpha')]),
    ((SELECTED,), [REPO, dict(SYSTEM, scope='user')]),
    ((SELECTED,), [REPO, dict(SYSTEM, scope='repo')]),
])
def test_rejects_unexpected_enabled_skills(tmp_path, monkeypatch, selected, observed):
    row = dict(cwd=str(tmp_path), errors=[], skills=observed)
    monkeypatch.setattr(budget_notice, '_metadata_request', lambda *a, **kw: dict(data=[row]))
    with pytest.raises(mac_codex.UnsupportedExecution, match='discover'):
        mac_codex._check_skills([], tmp_path, {}, selected, 5)


@pytest.mark.parametrize('selected', [(), (SELECTED,)])
def test_allows_distinct_system_and_disabled_personal_skills(tmp_path, monkeypatch, selected):
    observed = [SYSTEM, dict(REPO, scope='user', enabled=False)]
    if selected:
        observed.append(REPO)
    row = dict(cwd=str(tmp_path), errors=[], skills=observed)
    monkeypatch.setattr(budget_notice, '_metadata_request', lambda *a, **kw: dict(data=[row]))
    mac_codex._check_skills([], tmp_path, {}, selected, 5)


@pytest.mark.parametrize('error', [
    ValueError('Invalid response; stderr=private'),
    ValueError('Native hook inventory RPC error: {"message":"private"}'),
    ValueError('bad token=private\n/private/credentials ' + 'x'*1500),
    subprocess.TimeoutExpired(['codex', 'private'], 5),
])
def test_preflight_diagnostic_is_bounded_and_redacted(error):
    diagnostics = []
    mac_codex.report_preflight(diagnostics.append, error)
    message, = diagnostics
    prefix = b'Budget notice preflight: '
    assert message.startswith(prefix + type(error).__name__.encode() + b': ')
    assert b'private' not in message and len(message) <= len(prefix) + 1025
    assert message.endswith(b'\n') and message.count(b'\n') == 1
