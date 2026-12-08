"""Shared pure stall-detection primitives for native RPC transports.

Stdlib-only and IO-free so both package-launched and direct-script shims
(Codex app-server and Pi RPC) consume one authoritative set of defaults,
interval validation, grace-deadline math, and diagnostic frame builders.
"""
from __future__ import annotations

import math
import os

DEFAULT_STALL_SECONDS = 480.0
DEFAULT_STALL_GRACE_SECONDS = 10.0
STALL_SECONDS_ENV = 'SCID_NATIVE_STALL_SECONDS'
STALL_GRACE_SECONDS_ENV = 'SCID_NATIVE_STALL_GRACE_SECONDS'
STALL_ERROR_MESSAGE = 'Native turn stalled without observable model or tool progress'


def parse_stall_interval(value, name, default):
    """Parse one finite nonnegative stall/grace interval from option or env."""
    raw = os.environ.get(name) if value is None else value
    if raw is None or raw == '':
        return float(default)
    if isinstance(raw, bool):
        raise ValueError('Native stall interval must be finite and nonnegative')
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        raise ValueError('Native stall interval must be finite and nonnegative') from None
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError('Native stall interval must be finite and nonnegative')
    return parsed


def diagnostic_event(phase, code, original_call_state, *, thread_bound, turn_bound, public_error=None):
    """Build one canonical transport.diagnostic wire frame."""
    selected = dict(
        phase=phase,
        code=code,
        original_call_state=original_call_state,
        thread_bound=bool(thread_bound),
        turn_bound=bool(turn_bound),
    )
    if public_error is not None:
        selected['public_error'] = public_error
    return dict(type='transport.diagnostic', diagnostic=selected)


def stall_error_event():
    """Build one canonical native_turn_stalled wire error frame."""
    return dict(type='error', error=dict(message=STALL_ERROR_MESSAGE, code='native_turn_stalled'))


class StallClock:
    """Pure no-progress timer with a fixed grace deadline after interrupt.

    Late events may refresh ``last_progress_at`` before a stall is declared,
    but once ``stall_requested_at`` is recorded the grace deadline is fixed.
    """

    def __init__(self, *, stall_seconds=DEFAULT_STALL_SECONDS, grace_seconds=DEFAULT_STALL_GRACE_SECONDS):
        self.stall_seconds = float(stall_seconds)
        self.grace_seconds = float(grace_seconds)
        self.last_progress_at = None
        self.stall_requested_at = None
        self.stalled = False

    def touch(self, now):
        self.last_progress_at = now

    def check(self, now, *, active, stall_seconds=None, grace_seconds=None):
        limit = self.stall_seconds if stall_seconds is None else stall_seconds
        grace = self.grace_seconds if grace_seconds is None else grace_seconds
        if self.stall_requested_at is not None:
            return 'abort' if now - self.stall_requested_at >= grace else 'continue'
        if not (active and limit and limit > 0 and self.last_progress_at is not None):
            return 'continue'
        if now - self.last_progress_at >= limit:
            self.stall_requested_at = now
            self.stalled = True
            return 'interrupt'
        return 'continue'

    def wait_timeout(self, now, *, default=0.1, active=True, grace_seconds=None):
        if not active or self.stall_requested_at is None:
            return default
        grace = self.grace_seconds if grace_seconds is None else grace_seconds
        return min(default, max(0.0, grace - (now - self.stall_requested_at)))
