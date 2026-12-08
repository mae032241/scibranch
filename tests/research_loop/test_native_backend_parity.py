"""Cross-backend parity contracts for stall, metadata timeout, diagnostic, and quota handling."""
import inspect
from pathlib import Path
import subprocess
import sys

import pytest

from scidiscovery.research_loop import (
    backends,
    budget_notice,
    native_app_server,
    native_recovery,
    native_stall,
    pi_backend,
    pi_observation,
    pi_transport,
)
from test_pi_backend_v2 import adapter as pi_adapter


def _codex_adapter():
    return backends.Codex(dict(native_launcher_argv=['codex']))


def _protocol_adapter():
    return backends.Protocol(dict(native_launcher_argv=['/bin/true']))


def test_stall_defaults_and_interval_parser_are_shared_across_transports(monkeypatch):
    assert native_app_server.DEFAULT_STALL_SECONDS == native_stall.DEFAULT_STALL_SECONDS == 600.0
    assert pi_transport.DEFAULT_STALL_SECONDS == native_stall.DEFAULT_STALL_SECONDS == 600.0
    assert native_app_server.DEFAULT_STALL_GRACE_SECONDS == native_stall.DEFAULT_STALL_GRACE_SECONDS == 30.0
    assert pi_transport.DEFAULT_STALL_GRACE_SECONDS == native_stall.DEFAULT_STALL_GRACE_SECONDS == 30.0

    monkeypatch.setenv(native_stall.STALL_SECONDS_ENV, '12.5')
    monkeypatch.setenv(native_stall.STALL_GRACE_SECONDS_ENV, '3.5')
    assert native_app_server._stall_setting(None, native_stall.STALL_SECONDS_ENV, native_stall.DEFAULT_STALL_SECONDS) == 12.5
    assert pi_transport._stall_setting(None, native_stall.STALL_SECONDS_ENV, native_stall.DEFAULT_STALL_SECONDS) == 12.5
    assert native_app_server._stall_setting(None, native_stall.STALL_GRACE_SECONDS_ENV, native_stall.DEFAULT_STALL_GRACE_SECONDS) == 3.5
    assert pi_transport._stall_setting(None, native_stall.STALL_GRACE_SECONDS_ENV, native_stall.DEFAULT_STALL_GRACE_SECONDS) == 3.5

    for invalid in ('-1', 'nan', 'inf', 'bogus', True):
        with pytest.raises(ValueError, match='Native stall interval must be finite and nonnegative'):
            native_app_server._stall_setting(invalid, native_stall.STALL_SECONDS_ENV, native_stall.DEFAULT_STALL_SECONDS)
        with pytest.raises(pi_transport.TransportFault, match='^invalid_stall_setting$'):
            pi_transport._stall_setting(invalid, native_stall.STALL_SECONDS_ENV, native_stall.DEFAULT_STALL_SECONDS)


def test_stall_clock_enforces_fixed_grace_deadline_and_wait_timeout():
    clock = native_stall.StallClock(stall_seconds=10.0, grace_seconds=2.5)
    assert clock.check(100.0, active=True) == 'continue'
    assert clock.wait_timeout(100.0, default=0.1) == 0.1
    clock.touch(100.0)
    assert clock.check(109.9, active=True) == 'continue'
    assert clock.check(150.0, active=False) == 'continue'
    assert clock.check(110.0, active=True) == 'interrupt'
    assert clock.stalled is True and clock.stall_requested_at == 110.0
    # Late progress touches cannot extend an already-issued stall grace deadline.
    clock.touch(112.0)
    assert clock.wait_timeout(112.45, default=0.1) == pytest.approx(0.05)
    assert clock.check(112.49, active=True) == 'continue'
    assert clock.check(112.5, active=True) == 'abort'


def test_codex_app_server_script_path_imports_shared_native_stall():
    script = Path(native_app_server.__file__).resolve()
    # Direct-script launch mirrors backends.Codex.launch() without package context.
    result = subprocess.run(
        [sys.executable, '-c',
         f'import sys; sys.path.insert(0, {str(script.parent)!r}); '
         'import native_app_server, native_stall; '
         'assert native_app_server.DEFAULT_STALL_SECONDS == native_stall.DEFAULT_STALL_SECONDS; '
         'assert native_app_server._stall_setting is native_stall.parse_stall_interval'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=True,
    )
    assert result.returncode == 0


@pytest.mark.parametrize('factory', [_codex_adapter, pi_adapter, _protocol_adapter], ids=['codex', 'pi', 'protocol'])
@pytest.mark.parametrize('state,expected_next', [
    ('terminal', 'inspect_terminal_original'),
    ('unknown', 'reconcile_original_without_replay'),
    ('not_submitted', 'recheck_before_same_task_restart'),
])
def test_all_backends_project_canonical_transport_diagnostic_identically(factory, state, expected_next):
    backend = factory()
    frame = native_stall.diagnostic_event(
        'turn_completion' if state == 'terminal' else 'event_stream',
        'native_turn_stalled',
        state,
        thread_bound=state != 'not_submitted',
        turn_bound=state != 'not_submitted',
    )
    projected = backend.event(frame)
    diag = projected['transport_diagnostic']
    assert diag['code'] == 'native_turn_stalled'
    assert diag['original_call_state'] == state
    assert diag['next_action'] == expected_next

    malformed = backend.event(dict(type='transport.diagnostic', diagnostic=dict(code='not_a_real_code')))
    assert 'transport_diagnostic' not in malformed


def test_metadata_delivery_timeout_is_shared_between_codex_and_pi(tmp_path):
    shared = budget_notice.METADATA_HOOK_TIMEOUT_SECONDS
    assert shared == 30
    codex_hooks = budget_notice.definition(tmp_path, 0)
    for event_name in ('PostToolUse', 'PostModelRequest', 'PostCompact'):
        assert codex_hooks[event_name][0]['hooks'][0]['timeout'] == shared
    assert inspect.signature(budget_notice.deliver_metadata).parameters['timeout'].default == shared
    pi_source = pi_observation.extension_source(tmp_path, {})
    assert f'timeout: {(shared + 5) * 1000}' in pi_source


@pytest.mark.parametrize('factory', [_codex_adapter, pi_adapter], ids=['codex', 'pi'])
def test_codex_and_pi_share_stall_single_reset_and_quota_stop_semantics(factory):
    backend = factory()
    assert backend.supports_resume is True
    assert backend.recovery_capability('automatic_recovery')['status'] == 'supported'
    assert backend.recovery_capability('resume')['status'] == 'supported'

    stall_event = backend.event(native_stall.stall_error_event())
    failure = stall_event['failure']
    assert failure['category'] == 'incomplete'
    assert 'native_turn_stalled' in failure['codes']

    limits = native_recovery.policy({})
    used = dict(continues=0, retries=0, wait_seconds=0.0)
    terminal_diag = native_stall.diagnostic_event(
        'turn_completion', 'native_turn_stalled', 'terminal', thread_bound=True, turn_bound=True)['diagnostic']
    unknown_diag = native_stall.diagnostic_event(
        'event_stream', 'native_turn_stalled', 'unknown', thread_bound=True, turn_bound=True)['diagnostic']

    terminal_decision = native_recovery.decision(
        dict(terminal_observed=False, native_failure=failure, technical_diagnostic=terminal_diag),
        limits, used, session_available=True, new_context_available=True, context_reset_used=False)
    assert terminal_decision['action'] == 'retry'
    assert terminal_decision['new_context'] == 'automatic_turn_stalled'

    unknown_decision = native_recovery.decision(
        dict(terminal_observed=False, native_failure=failure, technical_diagnostic=unknown_diag),
        limits, used, session_available=True, new_context_available=True, context_reset_used=False)
    assert unknown_decision['action'] == 'stop'
    assert unknown_decision['reason'] == 'automatic_recovery_original_call_unknown'

    quota_event = backend.event(dict(type='error', error=dict(code='insufficient_quota')))
    quota_decision = native_recovery.decision(
        dict(terminal_observed=False, native_failure=quota_event['failure']),
        limits, used, session_available=True, new_context_available=True)
    assert quota_decision['action'] == 'stop'
    assert quota_decision['reason'] == 'provider_quota_exhausted'
