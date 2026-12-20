"""Bounded budget advice at a native tool boundary; never an execution grant.

This file is also the staged hook executable. Its hook path uses only stdlib,
one fixed current hint and one exclusive marker per logical node and notice.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import time

SCOPE = 'advice_only_not_authorization_or_scientific_evidence'
MAX_NOTICE_BYTES = 200
DELIVERY_REVIEW_LOW_TIME_SECONDS = 120.0
WORKER_PROGRESS_TEXT = ('W time handoff due. Reconcile in-flight originals; never replay unknown calls. '
    'Save partial results for a fresh W. Direction supervision follows ledger/control due state.')
WORKER_CONTEXT_TEXT = ('W context handoff due. Reconcile originals; never replay unknown calls. '
    'Save partial results for a fresh W. Direction supervision follows ledger/control due state. Native may overshoot.')
WORKER_CONTEXT_UNKNOWN_TEXT = ('W context observation lost; windows are a lower bound. Reconcile originals; '
    'never replay unknown calls. Save partial results for a fresh W. Direction supervision follows ledger/control due state.')
WORKER_CONTEXT_NEAR_TEXT = ('W final context window is at least 85% full. Prepare a safe checkpoint; reconcile originals, never replay unknown calls. '
    'Advice only; original permissions and count-based handoff still hold.')
WORKER_DIRECTION_TEXT = ('W direction review due. Finish/reconcile bounded existing work; never replay unknown calls. '
    'Save a checkpoint and return for independent A. No new work or scientific verdict; permissions hold.')
WORKER_REFLECTION_TEXT = ('W reflection opportunity: reconcile existing originals; never replay unknown calls. '
    'Save question, clues and evidence; return for independent A. No progress verdict; original permissions hold.')
WORKER_INVESTMENT_TEXT = ('Repeated calls under this mechanism: inspect retained evidence and choose continuation or H/A. '
    'Counts measure effort, not scientific stagnation. Original permissions and budgets hold.')
WORKER_INVESTMENT_NO_REVIEW_TEXT = ('Repeated calls under this mechanism: inspect retained evidence and choose continuation or H. '
    'Counts measure effort, not scientific stagnation. Original permissions and budgets hold.')
WORKER_CONTEXT_90_TEXT = ('W context >=90%: prepare a safe checkpoint; compaction may continue. '
    'Handoff only after current post-compaction occupancy >70%. Reconcile originals; never replay.')
WORKER_SHARED_TOKEN_NEAR_TEXT = ('Shared cumulative tokens >=90% of configured total. Preserve progress; '
    'continue useful work within original permissions/shared limits. No handoff required; unknown usage != 0.')
_WORKER_NODE_NEAR_SUFFIX = (
    ' Near node soft target: compare progress vs shared balance; choose useful next work. '
    'No forced handoff/delivery; permissions hold; unknown usage != 0.')
_WORKER_NODE_OVERRUN_SUFFIX = (
    ' >=2x node soft target. Wrap up once objective/review is met or hand off to a fresh W; '
    'no forced stop. Permissions hold; unknown usage != 0.')
_WORKER_NODE_TOKEN_NEAR_SUFFIX = (
    ' Near advisory token target (includes cached input); check shared remaining time and context window. '
    'No forced stop; permissions hold; unknown usage != 0.')
_WORKER_NODE_TOKEN_REACHED_SUFFIX = (
    ' Advisory node token target (includes cached input); check shared remaining time and context window. '
    'No forced stop; permissions hold; unknown usage != 0.')
_WORKER_NODE_TOKEN_OVERRUN_SUFFIX = (
    ' >=2x advisory token target (includes cached input); check shared remaining time and context window. '
    'No forced stop; permissions hold; unknown usage != 0.')
_DELIVERY_REVIEW_NODE_REWORK_CLOSED_SUFFIX = (
    ' A: stop routine probes; decide now from originals via deliver or finish. No rework; permissions hold.')
_DELIVERY_REVIEW_NODE_RESUME_CLOSED_SUFFIX = (
    ' A: stop routine probes; decide now. Return via continue_w for a material gap; else deliver/finish. '
    'No resume_research.')
# Retained current hints can outlive the producer's wording. Keep their typed
# receipt levels and state validation when this newer helper consumes them.
_LEGACY_WORKER_NODE_NEAR_SUFFIX = (
    ' Approaching node soft target: compare retained progress and shared balance. '
    'Choose useful next work; no forced handoff/delivery. Permissions hold; unknown usage != 0.')
_LEGACY_WORKER_NODE_OVERRUN_SUFFIX = (
    ' >=2x node soft target. Wrap up once current objective or review request is met, '
    'or hand off to a fresh W; no forced stop. Permissions hold; unknown usage != 0.')
HELPER = '.scid-budget-notice.py'
METADATA_HOOK_TIMEOUT_SECONDS = 30
EMPTY_CONFIG = '.scid-budget-notice-empty-config.toml'
METADATA = '.native-metadata-'
UNAVAILABLE_REASONS = {'not_preflighted', 'unsupported_backend', 'undeclared_native_permissions',
    'unsupported_namespace', 'hook_preflight_unavailable', 'hook_trust_unqualified', 'helper_unavailable'}


def public_channel(value):
    if isinstance(value, dict) and value in (dict(status='available', mechanism='codex_post_tool_use'),
            dict(status='available', mechanism='pi_tool_result')):
        return dict(value, limitation='This notice reaches the next local tool boundary. It cannot interrupt running requests or hosted web.')
    reason = value.get('reason') if isinstance(value, dict) else None
    return dict(status='unavailable', reason=reason if reason in UNAVAILABLE_REASONS else 'not_preflighted')


def ordinary_worker(job, intent, *, author=False, final_return=False):
    """Identify ordinary W advice without changing an accepted scope or grant."""
    return (job.get('role') == 'W' and not author and not final_return
        and intent.get('continuation_kind') != 'author_closeout'
        and intent.get('author_closeout') is None
        and (intent.get('budget_slice') or {}).get('final_return') is None
        and not intent.get('output_repair') and not intent.get('work_repair')
        and not job.get('formal_review')
        and job.get('purpose') not in {'closeout', 'worker_consultation', 'delivery_review', 'delivery_correction'}
        and (job.get('evidence_return') or {}).get('kind') not in {'delivery_review', 'delivery_correction'}
        and not job.get('final_report') and not job.get('final_only'))


def _format_node_usage(dimension, used, target):
    if not (_finite(used) and _finite(target) and target > 0):
        return None
    if dimension == 'time':
        text = f'{int(round(used))}s/{int(round(target))}s'
    else:
        def _compact(value):
            if value >= 1_000_000:
                return f'{value / 1_000_000:.1f}M'
            if value >= 1_000:
                return f'{value / 1_000:.0f}k'
            return str(int(value))
        text = f'{_compact(used)}/{_compact(target)}'
    return text if len(text) <= 24 else None


def closeout_notice(job, intent, *, dimension, target_reached, shared_reached, target_near=False,
        target_overrun=False, shared_risk=False, shared_early=False, shared_expired=False, shared_exhausted=False, followup_tokens=None,
        author=False, final_return=False, wall_deadline=False, used=None, target=None, shared_remaining=None,
        delivery_rework_closed=False, delivery_rework_time_closed=None, delivery_resume_closed=False,
        shared_risk_percent=10, shared_early_percent=25):
    """Render only already-loaded observations; unknown usage is never zero."""
    if dimension not in {'token', 'time'}:
        raise ValueError('Unknown budget advice dimension')
    time_rework_closed = delivery_rework_closed if delivery_rework_time_closed is None else delivery_rework_time_closed
    target_overrun = bool(target_overrun and target_reached)
    author = author or intent.get('continuation_kind') == 'author_closeout' or intent.get('author_closeout') is not None
    ordinary_w = ordinary_worker(job, intent, author=author, final_return=final_return)
    if ordinary_w:
        # Node targets remain advice, without changing execution permission.
        # Shared reminders do not reserve suggested follow-up work.
        shared_risk = shared_risk and (dimension == 'token' or wall_deadline)
        followup_tokens = None
    review_time = (job.get('role') == 'A' and dimension == 'time'
        and (job.get('evidence_return') or {}).get('kind') == 'delivery_review')
    # Approaching a review target alone does not call for a decision.
    near_trigger = target_near and (not review_time or shared_expired or shared_exhausted)
    # Global exhaustion changes ordinary A's advice, not this dimension's trigger.
    if not (target_reached or near_trigger or shared_reached or shared_risk or shared_early
            or dimension=='time' and (time_rework_closed or delivery_resume_closed and not delivery_rework_closed)):
        return None
    cause = 'shared' if shared_reached or shared_risk or ordinary_w and (shared_early or shared_expired or shared_exhausted) else 'node'
    risk = dimension.capitalize()+' budget risk.'
    if intent.get('output_repair'):
        text = (risk+' Finish output repair now; keep science/plans/limits/future action. '
            'No work/rerun/replay; permissions hold; unknown usage != 0.')
    elif intent.get('work_repair'):
        text = (risk+' Finish accepted missing work or report gaps now. '
            'Keep original authorization/action; no expansion/unknown replay; unknown usage != 0.')
    elif job.get('formal_review'):
        text = (risk+' Finish this exact independent review now from existing evidence; retain gaps and verdict authority. '
            'No new work; unknown usage != 0.')
    elif author:
        text = (risk+' Return author-only JSON from existing results now; retain gaps. '
            'No new work/replay; permissions hold; unknown usage != 0.')
    elif final_return:
        text = (risk+' Complete accepted final return now from existing results; retain gaps. '
            'No extra FINAL/new work; permissions hold; unknown usage != 0.')
    elif job.get('purpose')=='worker_consultation':
        text=(risk+' Return bounded advice for the exact W request now; retain evidence gaps. '
            'No verdict/new work/grant; original permissions and shared budgets hold; unknown usage != 0.')
    elif (job.get('evidence_return') or {}).get('kind') in {'delivery_review','delivery_correction'}:
        # This module is also a stdlib-only staged executable. The producer
        # supplies the already-validated frozen task binding, never a new grant.
        binding=job['evidence_return']
        exhausted=shared_expired or shared_reached or shared_exhausted
        if binding['kind']=='delivery_correction' and exhausted:
            cause='shared'
            text=(risk+' W: return retained correction/gaps for protected FINAL. '
                'No new work/replay; original permissions/budgets hold; unknown usage != 0.')
        elif binding['kind']=='delivery_correction':
            text=(risk+' W: save the exact correction/gaps; return for final reassessment. '
                'No scope expansion/replay; original permissions/budgets hold; unknown usage != 0.')
        elif dimension=='time' and not exhausted and shared_risk:
            cause='shared'
            left=_format_remaining_seconds(shared_remaining)
            prefix=f'Time budget risk ({left}).' if left else risk
            if delivery_rework_closed or delivery_rework_time_closed:
                suffix=(' Stop new probes; conclude from originals and return deliver or finish JSON now. '
                    'No rework/extra FINAL; permissions hold.')
            elif delivery_resume_closed and binding.get('corrections_used')==0:
                suffix=(' Stop new probes; return deliver, finish, or one bounded continue_w JSON now. '
                    'No resume_research; permissions hold.')
            else:
                suffix=(' Stop new probes; return deliver/finish or bounded return JSON now. '
                    'Permissions hold; unknown usage != 0.')
            text=prefix+suffix
            if len(text.encode('utf-8'))>MAX_NOTICE_BYTES:
                text=risk+suffix
        elif exhausted or (dimension!='time' and (delivery_rework_closed or delivery_rework_time_closed)):
            cause='shared'
            text=(risk+' A: conclude from originals; exact deliver or reject all with finish. '
                'No correction/new W/E/extra FINAL; permissions hold; unknown usage != 0.')
        elif review_time and target_reached:
            cause = 'node'
            usage = _format_node_usage('time', used, target)
            prefix = f'Time soft target ({usage}).' if usage else 'Time soft target.'
            corrections_used = binding.get('corrections_used')
            if delivery_rework_closed or time_rework_closed or (delivery_resume_closed and corrections_used != 0):
                text = prefix + _DELIVERY_REVIEW_NODE_REWORK_CLOSED_SUFFIX
            elif delivery_resume_closed:
                text = prefix + _DELIVERY_REVIEW_NODE_RESUME_CLOSED_SUFFIX
            else:
                actions = 'resume_research' if corrections_used == 1 else 'resume_research/continue_w'
                text = (prefix + ' A: stop routine probes; decide now. Return via ' + actions
                    + ' for a material gap; else deliver/finish. Permissions hold.')
        elif delivery_rework_closed or delivery_rework_time_closed:
            cause='shared'
            text=('Rework window closed. A: finish independent probes and compare eligible candidates '
                'from originals, then deliver or finish. No rework/new W/E; permissions hold.')
        elif delivery_resume_closed and binding.get('corrections_used')==0:
            cause='shared'
            text=(risk+' A: deliver, reject all with finish, or continue_w for one bounded check in remaining budgets. '
                'resume_research window closed; no grant.')
        elif binding.get('corrections_used')==1:
            text=(risk+' A: deliver, reject all with finish, or resume_research in remaining budgets. '
                'No second correction/grant; permissions hold; unknown usage != 0.')
        else:
            text=(risk+' A: deliver, reject all with finish, resume_research, or continue_w for one concrete correction in remaining budgets. '
                'No grant; permissions hold; unknown usage != 0.')
    elif (job['role']=='A' and not any(job.get(key) for key in
                ('purpose','final_report','final_only','engineering_repair','author_correction','correction_request'))):
        text=(risk+' A: return advice with continue_w and decision_request=null. W judges it; no direct work or finalization. '
            'Shared limits and original permissions hold; unknown usage != 0.')
    elif job['role'] == 'A' and not (job.get('purpose') == 'closeout' or job.get('final_report') or job.get('final_only')):
        if shared_expired or shared_reached or shared_exhausted:
            cause = 'shared'
            timing = ('Shared time expired.' if shared_expired else
                f'Shared {dimension} budget reached.' if shared_reached else risk+' Shared budget exhausted.')
            text=(timing+' A: conclude now; deliver/finish requests protected Final A. '
                'No new H/W/E; permissions hold; unknown usage != 0.')
        else:
            text = (risk+' A: end this assessment; retain unmet goals. '
                'Choose normal next_action by evidence/shared balance. '
                'Soft targets do not end research; permissions hold; unknown usage != 0.')
    elif ordinary_w and dimension == 'time' and wall_deadline and shared_risk and not shared_reached:
        text = worker_shared_time_near_text(shared_remaining,
            worker_delivery_owner=job.get('worker_delivery_owner') is True, percent=shared_risk_percent)
    elif ordinary_w and dimension == 'time' and wall_deadline and shared_early and not shared_reached:
        text = worker_shared_time_early_text(shared_remaining, percent=shared_early_percent)
    elif ordinary_w and dimension == 'token' and shared_risk and not shared_reached:
        text = WORKER_SHARED_TOKEN_NEAR_TEXT
    elif (job['role'] == 'W' and not (job.get('purpose') == 'closeout'
            or job.get('final_report') or job.get('final_only'))
            and not (shared_reached or shared_risk or shared_expired or shared_exhausted)):
        usage = _format_node_usage(dimension, used, target)
        node_risk = f'{dimension.capitalize()} budget risk ({usage}).' if usage else risk
        if dimension == 'token':
            text = node_risk + (_WORKER_NODE_TOKEN_OVERRUN_SUFFIX if target_overrun else
                _WORKER_NODE_TOKEN_REACHED_SUFFIX if target_reached else _WORKER_NODE_TOKEN_NEAR_SUFFIX)
        elif target_overrun:
            text = node_risk + _WORKER_NODE_OVERRUN_SUFFIX
        elif target_reached:
            text = (node_risk+' Advisory node time target reached; check shared remaining time and prioritize high-value work. '
                'No forced stop; permissions hold; unknown usage != 0.')
        else:
            text = node_risk + _WORKER_NODE_NEAR_SUFFIX
    elif followup_tokens:
        roles = '+'.join(followup_tokens)
        text = (risk+f' Wrap up for suggested {roles} token targets. '
            'No reservation/grant; return JSON with gaps; permissions hold; unknown usage != 0.')
    elif shared_reached:
        text = (f'Shared {dimension} budget reached. Return scientific JSON from existing results now; retain gaps. '
            'No new work/replay; permissions hold; unknown usage != 0.')
    else:
        text = (risk+' Finish bounded actions and return scientific JSON now with limits. '
            'Soft target; permissions hold; unknown usage != 0.')
    if len(text.encode('utf-8')) > MAX_NOTICE_BYTES:
        raise ValueError('Budget closeout notice exceeds its fixed response allowance')
    return dict(cause=cause, text=text)


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _format_remaining_seconds(remaining):
    return (f'~{int(math.floor(remaining))}s left'
        if type(remaining) is not bool and _finite(remaining) and remaining >= 0 else None)


def worker_shared_time_early_text(remaining=None, *, percent=25):
    """Remind W to balance shared time without changing permissions."""
    if type(percent) is not int or not 0 < percent < 100:
        raise ValueError('Shared time early percent must be an integer between 0 and 100')
    generic_lead = f'Shared time <={percent}% remaining.'
    lead = (f'Shared time <={percent}% (~{int(math.floor(remaining))}s left).'
        if type(remaining) is not bool and _finite(remaining) and remaining >= 0 else generic_lead)
    suffix = (' Prioritize decisive checks, register your best verified candidate, and avoid oversized runs near cutoff. '
        'Permissions hold; unknown usage != 0.')
    text = lead + suffix
    return text if len(text.encode('utf-8')) <= MAX_NOTICE_BYTES else generic_lead + suffix


WORKER_SHARED_TIME_EARLY_TEXT = worker_shared_time_early_text()


def worker_shared_time_near_text(remaining=None, *, worker_delivery_owner=False, percent=10):
    """Keep wall-deadline advice bounded and never round remaining time up."""
    if type(percent) is not int or not 0 < percent < 100:
        raise ValueError('Shared time risk percent must be an integer between 0 and 100')
    generic_lead = f'Shared time <={percent}% remaining.'
    lead = (f'Shared time <={percent}% (~{int(math.floor(remaining))}s left).'
        if _finite(remaining) and remaining >= 0 else generic_lead)
    suffix = (' Host stops at wall deadline. Stop new checks/consultations; submit retained candidate, '
        'evidence and gaps via stage_intent=decision now. Never replay unknown calls.'
        if worker_delivery_owner else
        ' Host stops at wall deadline. Skip heavy checks; save candidate, evidence and gaps '
        'for A handoff and return scientific JSON now. Never replay unknown calls.')
    text = lead + suffix
    return text if len(text.encode('utf-8')) <= MAX_NOTICE_BYTES else generic_lead + suffix


WORKER_SHARED_TIME_NEAR_TEXT = worker_shared_time_near_text()


def _worker_progress_eligible(job, intent, *, fragment_enabled=False, author=False, final_return=False):
    """Preserve the accepted cadence scope independently of its observations."""
    return (fragment_enabled and job.get('role') == 'W' and not author and not final_return
        and intent.get('continuation_kind') != 'author_closeout'
        and intent.get('author_closeout') is None
        and (intent.get('budget_slice') or {}).get('final_return') is None
        and not job.get('formal_review') and job.get('purpose') != 'closeout'
        and not job.get('final_report') and not job.get('final_only'))


def worker_progress_due(job, intent, *, active_seconds, target_seconds, fragment_enabled=False,
        author=False, final_return=False, max_context_windows=None, context_observation=None, context_handoff_version=None):
    """Use loaded cadence and scope only; never infer scientific progress."""
    if not _worker_progress_eligible(job, intent, fragment_enabled=fragment_enabled,
            author=author, final_return=final_return):
        return False
    if max_context_windows is not None:
        return worker_context_reason(max_context_windows, context_observation,version=context_handoff_version) is not None
    return False  # Missing context telemetry never creates an elapsed-time loop.


def worker_context_reason(maximum, observation, *, version=None):
    """One initial window plus completed native compactions; no fullness scan."""
    if version==2:return worker_context_status(maximum,observation,version=version)['reason']
    observation = observation if isinstance(observation, dict) else {}
    windows = observation.get('context_windows') or {}
    started = windows.get('windows_started')
    if type(started) is int and started > maximum:
        return 'worker_context_review_due'
    if windows.get('reason') == 'context_capability_unavailable':
        return None  # Optional provider telemetry cannot schedule fresh W loops.
    if windows.get('coverage') == 'unknown':
        return 'worker_context_observation_unknown'
    if windows.get('coverage') != 'live' or type(started) is not int:
        return None  # The first native session/report has not arrived yet.
    return None


def worker_progress_notice(job, intent, **facts):
    """Render the already-loaded logical W review cadence, never a work grant."""
    if intent.get('output_repair') or intent.get('work_repair'):
        return None
    due = worker_progress_due(job, intent, **facts)
    if not due:
        # Eligibility is independent of a handoff trigger: a 90% checkpoint
        # notice remains valid before post-compaction handoff becomes due.
        if (not _worker_progress_eligible(job, intent, fragment_enabled=facts.get('fragment_enabled', False),
                    author=facts.get('author', False),
                    final_return=facts.get('final_return', False))
                or not worker_context_near(facts.get('max_context_windows'), facts.get('context_observation'),version=facts.get('context_handoff_version'))):
            return None
        return dict(cause='node', text=WORKER_CONTEXT_90_TEXT if facts.get('context_handoff_version')==2 else WORKER_CONTEXT_NEAR_TEXT)
    reason = worker_context_reason(facts['max_context_windows'], facts.get('context_observation'),version=facts.get('context_handoff_version')) if facts.get('max_context_windows') is not None else None
    return dict(cause='node', text=(WORKER_CONTEXT_UNKNOWN_TEXT if reason == 'worker_context_observation_unknown'
        else WORKER_CONTEXT_TEXT if reason else WORKER_PROGRESS_TEXT))


def worker_context_near(maximum, observation, *, version=None):
    """Optional last-window advice from current native occupancy, never billing."""
    if version==2:return worker_context_status(maximum,observation,version=version)['near']
    observation = observation if isinstance(observation, dict) else {}
    windows = observation.get('context_windows') or {}
    current = observation.get('context') or {}
    if not isinstance(windows, dict) or not isinstance(current, dict):
        return False
    used, capacity = current.get('total_tokens'), current.get('model_context_window')
    return (type(maximum) is int and maximum > 0
        and windows.get('coverage') == 'live' and type(windows.get('windows_started')) is int
        and windows['windows_started'] == maximum
        and current.get('status') == 'last_reported' and current.get('current_window') is True
        and _finite(current.get('observed_at'))
        and type(used) is int and 0 <= used <= 2 ** 53 - 1
        and type(capacity) is int and 0 < capacity <= 2 ** 53 - 1
        and used * 100 >= capacity * 85)


def worker_context_status(maximum, observation, *, version=None):
    """One pure snapshot fact shared by notices, admission and continuation.

    V2 allows ``maximum`` complete windows plus the next current window up to
    70% occupancy. A compaction count never supplies missing current occupancy.
    Native producers own current-window freshness; this consumer never scans.
    """
    if version in (None,1):
        return dict(reason=worker_context_reason(maximum,observation),
            near=worker_context_near(maximum,observation),ratio=None)
    if type(version) is not int or version!=2:
        raise ValueError('Unsupported context handoff version')
    observation=observation if isinstance(observation,dict) else {}
    windows=observation.get('context_windows') or {};current=observation.get('context') or {}
    started=windows.get('windows_started') if isinstance(windows,dict) else None
    used=current.get('total_tokens') if isinstance(current,dict) else None
    capacity=current.get('model_context_window') if isinstance(current,dict) else None
    valid=(type(maximum) is int and maximum>0 and isinstance(windows,dict)
        and windows.get('coverage')=='live' and type(started) is int and started>0
        and isinstance(current,dict) and current.get('status')=='last_reported'
        and current.get('current_window') is True and _finite(current.get('observed_at'))
        and type(used) is int and 0<=used<=2**53-1
        and type(capacity) is int and 0<capacity<=2**53-1)
    return dict(reason='worker_context_review_due' if valid and started>maximum and used*100>capacity*70 else None,
        near=bool(valid and started<=maximum and used*100>=capacity*90),
        ratio=used/capacity if valid else None)


def worker_direction_notice(review):
    """Render the producer's independent direction checkpoint, without reads."""
    if review is None:return None
    text=(WORKER_REFLECTION_TEXT if isinstance(review,dict)
        and review.get('review_kind')=='ordinary_reflection' else WORKER_DIRECTION_TEXT)
    return dict(cause='node',text=text)


def worker_investment_notice(*, worker_review_consultation=True):
    """A bounded advisory checkpoint; it neither stops work nor requests A."""
    return dict(cause='node',
        text=WORKER_INVESTMENT_TEXT if worker_review_consultation else WORKER_INVESTMENT_NO_REVIEW_TEXT)


def _node_notice_level(notice):
    text = notice.get('text') if isinstance(notice, dict) else None
    if isinstance(text, str):
        if text.endswith(_DELIVERY_REVIEW_NODE_REWORK_CLOSED_SUFFIX):
            return 'rework-closed'
        if text.endswith(_DELIVERY_REVIEW_NODE_RESUME_CLOSED_SUFFIX):
            return 'resume-closed'
        if text.endswith((_WORKER_NODE_TOKEN_OVERRUN_SUFFIX, _WORKER_NODE_OVERRUN_SUFFIX, _LEGACY_WORKER_NODE_OVERRUN_SUFFIX)):
            return 'overrun'
        if text.endswith((_WORKER_NODE_TOKEN_NEAR_SUFFIX, _WORKER_NODE_NEAR_SUFFIX, _LEGACY_WORKER_NODE_NEAR_SUFFIX)):
            return 'near'
    return 'reached'


def _valid_closed_node_notice(dimension, notice, target_state):
    """Keep A close-state wording bound to its reached time-node notice."""
    return (_node_notice_level(notice) not in {'resume-closed', 'rework-closed'}
        or dimension == 'time' and notice['cause'] == 'node' and target_state == 'reached')


def notice_key(dimension, notice, *, shared_exhausted=False):
    """One bounded receipt identity, retaining escalation within a dimension."""
    if dimension in {'time', 'token'}:
        if notice['cause'] == 'node':
            level = _node_notice_level(notice)
            if dimension == 'time' and level in {'resume-closed', 'rework-closed'}:
                return 'time-node-' + level
            if level == 'near':
                return dimension + '-node-near'
            if level == 'overrun':
                return dimension + '-node-overrun'
            return dimension + '-node'
        if dimension == 'time' and not shared_exhausted:
            text = notice['text']
            if (text.startswith('Time budget risk. A: deliver, reject all with finish, or continue_w')
                    or text.startswith('Shared time <=') and 'Prioritize decisive checks,' in text):
                return 'time-shared-early'
            if text.startswith(('Rework window closed. A:',
                    'Time budget risk. A: conclude from originals; exact deliver or reject all with finish.')):
                return 'time-rework-closed'
            if 'Stop new probes; conclude from originals and return deliver or finish JSON now.' in text:
                return 'time-shared-risk-closed'
            if 'Stop new probes; return deliver, finish, or one bounded continue_w JSON now.' in text:
                return 'time-shared-risk-resume-closed'
        return dimension + ('-shared-exhausted' if shared_exhausted else '-shared-risk')
    if dimension == 'progress':
        kind = {WORKER_PROGRESS_TEXT: 'time', WORKER_CONTEXT_TEXT: 'context',
            WORKER_CONTEXT_UNKNOWN_TEXT: 'context-unknown', WORKER_CONTEXT_NEAR_TEXT: 'context-near',
            WORKER_CONTEXT_90_TEXT: 'context-90'}[notice['text']]
        return 'progress-' + kind
    if dimension == 'review':
        return 'review-reflection' if notice['text'] == WORKER_REFLECTION_TEXT else 'review-direction'
    if dimension == 'investment':
        return 'investment'
    raise ValueError('Unknown notice dimension')


def typed_notice_keys(value, notices):
    """Validate the optional current publisher projection; old hints stay old."""
    keys = value.get('notice_keys')
    if not isinstance(keys, str):
        return None
    dimensions = [dimension for dimension in ('time', 'token', 'review', 'progress', 'investment')
        if dimension in notices]
    parts = keys.split(' ')
    if len(parts) != len(dimensions):
        return None
    result = {}
    for dimension, key in zip(dimensions, parts):
        notice = notices[dimension]
        if not _valid_closed_node_notice(dimension, notice, value.get('target_state')):
            return None
        allowed = {notice_key(dimension, notice),
            notice_key(dimension, notice, shared_exhausted=True)}
        if key not in allowed:
            return None
        result[dimension] = key
    return result


def published_notices(value):
    """Accept the bounded current host projection from its sole producer."""
    if not isinstance(value, dict) or value.get('scope') != SCOPE:
        return None
    if not _finite(value.get('updated_at_unix')) or value.get('inflight_usage_unknown') is not True:
        return None
    notices = value.get('closeout_notices')
    if not isinstance(notices, dict) or not notices or not set(notices).issubset({'token', 'time', 'progress', 'review','investment'}):
        return None
    # Shared risk also includes the producer's follow-up advice and time ratio.
    # The hook consumes that bounded projection; it does not reload settings or
    # reconstruct the producer's plan to decide whether advice is warranted.
    for dimension, notice in notices.items():
        if not isinstance(notice, dict) or set(notice) != {'cause', 'text'}:
            return None
        if notice.get('cause') not in {'node', 'shared'} or not isinstance(notice.get('text'), str):
            return None
        if len(notice['text'].encode('utf-8')) > MAX_NOTICE_BYTES:
            return None
        if not _valid_closed_node_notice(dimension, notice, value.get('target_state')):
            return None
        if notice['cause'] == 'node' and dimension!='investment' and value.get('target_state') not in {'near', 'reached'}:
            return None
        if (notice['cause'] == 'node' and dimension in {'time', 'token'}
                and _node_notice_level(notice) == 'overrun'
                and value.get('target_state') != 'reached'):
            return None
        if dimension=='investment' and (notice not in (worker_investment_notice(), worker_investment_notice(worker_review_consultation=False))
                or not isinstance(value.get('research_investment'),dict)
                or value['research_investment'].get('mode')!='notice'
                or value['research_investment'].get('due') is not True):
            return None
        if dimension == 'review' and (notice != worker_direction_notice(value.get('direction_review'))
                or value.get('target_state') != 'reached'):
            # Historical hints carried only the original direction notice.
            if notice != dict(cause='node',text=WORKER_DIRECTION_TEXT) or value.get('target_state')!='reached':
                return None
        if dimension == 'progress':
            early = notice in [dict(cause='node', text=text)
                for text in (WORKER_CONTEXT_NEAR_TEXT, WORKER_CONTEXT_90_TEXT)]
            if (not early and (notice not in [dict(cause='node', text=text)
                    for text in (WORKER_PROGRESS_TEXT, WORKER_CONTEXT_TEXT, WORKER_CONTEXT_UNKNOWN_TEXT)]
                    or value.get('target_state') != 'reached')):
                return None
    if 'notice_keys' in value and typed_notice_keys(value, notices) is None:
        return None
    return notices


def read_hint(work, *, with_keys=False):
    """The hook's sole input read: fixed name, ordinary file, <=4096 bytes."""
    path = Path(work) / 'work/budget-status.json'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            data = stream.read(4097)
        if len(data) > 4096:
            return None
        value = json.loads(data.decode('utf-8'))
        notices = published_notices(value)
        if with_keys and notices is not None:
            return notices, typed_notice_keys(value, notices)
        return notices
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def hook_output(work, attempt):
    current = read_hint(work, with_keys=True)
    if current is None:
        return None
    notices, keys = current
    directory = Path(work) / 'work'
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            for dimension in ('time', 'token', 'review', 'progress','investment'):
                if dimension not in notices:
                    continue
                try:
                    item = os.open('.budget-notice-'+(keys[dimension] if keys is not None else dimension),
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400, dir_fd=fd)
                except FileExistsError:
                    continue
                os.close(item)
                return dict(hookSpecificOutput=dict(hookEventName='PostToolUse', additionalContext=notices[dimension]['text']))
        finally:
            os.close(fd)
    except OSError:
        return None
    return None


def metadata_path(work, attempt):
    return Path(work) / 'work' / (METADATA + str(attempt) + '.json')


def metadata_lock_path(path):
    return path.with_suffix('.lock')


def read_metadata(path):
    """Read the compact current hook projection, never its transcript pointer."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Native metadata is not an ordinary file')
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError('Native metadata projection is invalid')
    value = json.loads(data)
    if not isinstance(value, dict) or value.get('version') != 1:
        raise ValueError('Native metadata projection is invalid')
    return value


def _publish_metadata(path, value):
    temporary = path.with_name(path.name + '-' + os.urandom(8).hex())
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, separators=(',', ':'))
            # Ephemeral same-host IPC relies on atomic os.replace in the page cache;
            # physical disk fsync must not block hook callbacks under concurrent host I/O.
            stream.flush()
        os.replace(temporary, path)
    finally:
        try: temporary.unlink()
        except FileNotFoundError: pass


def start_metadata(work, attempt, *, session=None):
    """Initialize once before this exact native submission; never reset a receipt."""
    path = metadata_path(work, attempt)
    if path.exists() or path.is_symlink():
        raise ValueError('Native metadata attempt already exists')
    value = dict(version=1, attempt=attempt, cwd=str(work), session_id=session,
        transcript_path=None, root_observed=False, compactions=0, calls=dict(completed=0, failed=0, cancelled=0),
        tokens=dict(input_tokens=0, cached_input_tokens=0, output_tokens=0), reported_calls=0,
        usage_unknown=False, pending=False, pending_started_at=None, acknowledged=0, fault=None)
    _publish_metadata(path, value)
    return path


def _child_metadata(event):
    """Validate issuing-thread IDs without treating child rollouts as roots."""
    thread = event.get('thread_id')
    agent = event.get('agent_id')
    if ('thread_id' in event and (not isinstance(thread, str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', thread))
            or agent is not None and (not isinstance(agent, str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', agent))):
        raise ValueError('Native metadata producer identity is invalid')
    if agent is not None and (agent == event['session_id']
            or thread is not None and agent != thread):
        raise ValueError('Native metadata producer identities disagree')
    return agent is not None or thread is not None and thread != event['session_id']


def record_metadata(work, attempt, event=None, *, reader=None):
    """One synchronous native delivery updates only compact invocation facts.

    No hook retry is configured. Native supplies no compaction event ID, so a
    replay cannot be invented or deduplicated by guessing from a turn ID.
    """
    path = metadata_path(work, attempt)
    lock = os.open(metadata_lock_path(path), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = read_metadata(path)
        if value.get('pending') is not False or value.get('fault') is not None:
            value['fault'] = 'native_metadata_delivery_incomplete'
            _publish_metadata(path, value)
            raise ValueError('Native metadata delivery is already incomplete')
        # Preserve the legacy interpretation before a child can advance the
        # acknowledgement without establishing root proof.
        value.setdefault('root_observed', bool(value.get('acknowledged')))
        value['pending'] = True
        value['pending_started_at'] = time.monotonic()
        _publish_metadata(path, value)
        try:
            event = reader() if reader is not None else event
        except BaseException:
            value['fault'] = 'native_metadata_input_unavailable'
            _publish_metadata(path, value)
            raise
        valid = (isinstance(event, dict) and event.get('cwd') == str(work)
            and isinstance(event.get('session_id'), str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', event['session_id'])
            and value.get('attempt') == attempt and value.get('cwd') == str(work)
            and value.get('session_id') in (None, event['session_id']))
        if valid:
            try:
                child = _child_metadata(event)
            except ValueError:
                valid = False
        if not valid:
            value['fault'] = 'native_metadata_binding_invalid'
        else:
            value['session_id'] = event['session_id']
            transcript = event.get('transcript_path')
            if not child and transcript is not None:
                if (not isinstance(transcript, str) or not Path(transcript).is_absolute()
                        or value.get('transcript_path') not in (None, transcript)):
                    value['fault'] = 'native_metadata_binding_invalid'
                else:
                    value['transcript_path'] = transcript
            kind = event.get('hook_event_name')
            if kind == 'PostCompact' and event.get('trigger') in ('auto', 'manual'):
                if not child:
                    value['compactions'] += 1
            elif kind == 'PostModelRequest' and event.get('status') in value['calls']:
                value['calls'][event['status']] += 1
                usage = event.get('token_usage')
                fields = ('input_tokens', 'cached_input_tokens', 'output_tokens')
                if (not isinstance(usage, dict) or any(type(usage.get(k)) is not int or usage[k] < 0 for k in fields)
                        or usage['cached_input_tokens'] > usage['input_tokens']):
                    value['usage_unknown'] = True
                else:
                    for key in fields: value['tokens'][key] += usage[key]
                    value['reported_calls'] += 1
            else:
                value['fault'] = 'native_metadata_event_invalid'
            if not child and value.get('fault') is None:
                value['root_observed'] = True
        value['pending'] = False
        value['pending_started_at'] = None
        value['acknowledged'] += 1
        _publish_metadata(path, value)
    finally:
        os.close(lock)


def start_delivery(path, *, source, nonce, cwd, attempt):
    """Private compact source seam; not a second usage counter or authority."""
    path = Path(path)
    if path.exists() or path.is_symlink(): raise ValueError('Metadata attempt already exists')
    _publish_metadata(path, dict(version=1, source=source, nonce=nonce, cwd=str(cwd),
        attempt=attempt, pending=False, pending_started_at=None, acknowledged=0,
        sequence=0, event=None, fault=None))


def update_delivery(path, nonce, sequence, *, fault=None):
    """Parent acknowledgement AFTER acceptance/publication, or a sticky fault."""
    path = Path(path)
    lock = os.open(metadata_lock_path(path), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = read_metadata(path)
        if value.get('nonce') != nonce or value.get('sequence') != sequence:
            raise ValueError('Metadata watermark changed')
        if fault is not None:
            value['fault'] = value.get('fault') or fault
        elif value.get('fault') is None and value.get('pending') is True:
            value.update(pending=False, pending_started_at=None, acknowledged=sequence)
        else:
            raise ValueError('Metadata cannot be acknowledged')
        _publish_metadata(path, value)
        return value
    finally:
        os.close(lock)


def deliver_metadata(path, nonce, event, *, timeout=METADATA_HOOK_TIMEOUT_SECONDS):
    """Native->parent two-phase receipt. NEVER wait while holding the lock.

    The source supplies a compact observation, not authorization. Acceptance and
    shared review publication belong to the parent. Timeouts cannot be repaired
    by a late acknowledgement or another invocation of this helper.
    """
    path = Path(path)
    lock = os.open(metadata_lock_path(path), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = read_metadata(path)
        if (value.get('nonce') != nonce or value.get('pending') is not False
                or value.get('fault') is not None or value.get('sequence') != value.get('acknowledged')):
            raise ValueError('Metadata delivery incomplete')
        value.update(sequence=value['sequence'] + 1, pending=True,
            pending_started_at=time.monotonic(), event=event)
        _publish_metadata(path, value)
        sequence = value['sequence']
    finally:
        os.close(lock)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = read_metadata(path)
        if current.get('nonce') != nonce or current.get('sequence') != sequence or current.get('fault'):
            raise ValueError('Metadata delivery failed')
        if current.get('acknowledged') == sequence and current.get('pending') is False:
            return
        time.sleep(.01)
    update_delivery(path, nonce, sequence, fault='native_metadata_delivery_timeout')
    raise ValueError('Metadata delivery timeout')


def definition(work, attempt, *, python=None):
    command = shlex.join([python or sys.executable, str(Path(work) / 'work' / HELPER),
        '--work', str(work), '--attempt', str(attempt)])
    hint = Path(work) / 'work/budget-status.json'
    hint_arg = shlex.quote(str(hint) if hint.is_absolute() else './' + str(hint))
    # Only the current publisher's canonical first field permits the receipt
    # shortcut. Old layouts and uncertain reads keep Python validation.
    prefixes = ('{"notice_keys":"', '{\n  "notice_keys": "')
    key_prefixes = ' '.join(shlex.quote(prefix) + '*) scid_budget_tail=${scid_budget_payload#'
        + shlex.quote(prefix) + "}; scid_budget_keys=${scid_budget_tail%%'\"'*};;" for prefix in prefixes)
    known_keys = ('time-node|time-node-near|time-node-overrun|time-node-resume-closed|time-node-rework-closed|'
        'time-shared-early|time-shared-risk|'
        'time-rework-closed|time-shared-risk-closed|time-shared-risk-resume-closed|time-shared-exhausted|'
        'token-node|token-node-near|token-node-overrun|token-shared-risk|token-shared-exhausted|'
        'review-reflection|review-direction|progress-time|progress-context|'
        'progress-context-unknown|progress-context-near|progress-context-90|investment')
    post_tool_command = (
        f'if [ ! -e {hint_arg} ] && [ ! -L {hint_arg} ]; then exit 0; fi; '
        f'if [ -f {hint_arg} ] && [ ! -L {hint_arg} ] && [ -r {hint_arg} ] && '
        f'scid_budget_payload=$(head -c 4097 {hint_arg} 2>/dev/null); then '
        'case "$scid_budget_payload" in *\'"closeout_notices"\'*) ;; *) exit 0;; esac; '
        'scid_budget_keys=; case "$scid_budget_payload" in ' + key_prefixes + ' esac; '
        'if [ -n "$scid_budget_keys" ]; then scid_budget_consumed=1; '
        'case "$scid_budget_keys" in *\'  \'*|\' \'*|*\' \') scid_budget_consumed=0;; esac; '
        'set -f; for scid_budget_key in $scid_budget_keys; do case "$scid_budget_key" in '
        + known_keys + ') ;; *) scid_budget_consumed=0;; esac; '
        'scid_budget_receipt=' + shlex.quote(str(Path(work) / 'work/.budget-notice-')) + '"$scid_budget_key"; '
        'if [ ! -f "$scid_budget_receipt" ] || [ -L "$scid_budget_receipt" ]; then scid_budget_consumed=0; fi; '
        'done; if [ "$scid_budget_consumed" = 1 ]; then exit 0; fi; fi; fi; exec ' + command)
    def handler(argv, *, additional_context=False):
        hook = dict(type='command', command=argv, timeout=METADATA_HOOK_TIMEOUT_SECONDS, **{'async': False})
        # Metadata-only events cannot emit context; Codex warns even for zero.
        if additional_context:
            hook['additionalContextLimit'] = 0
        return [dict(hooks=[hook])]
    return dict(PostToolUse=handler(post_tool_command, additional_context=True), PostModelRequest=handler(command + ' --metadata'),
        PostCompact=handler(command + ' --metadata'))


def stage_helper(work, *, empty_config=True):
    """Publish this small stdlib executable before readonly namespace assembly."""
    directory = Path(work) / 'work'
    destination = directory / HELPER
    temporary = directory / (HELPER + '-' + os.urandom(8).hex())
    try:
        source = Path(__file__).read_bytes()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        if empty_config:
            empty = directory / EMPTY_CONFIG
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400)
            os.close(fd)
            os.replace(temporary, empty)
        return destination
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def inventory(value, work):
    """Validate required definitions and trust; warnings alone grant no facts."""
    if not isinstance(value, dict) or set(value) != {'data'} or not isinstance(value['data'], list) or len(value['data']) != 1:
        raise ValueError('Hook inventory is unavailable')
    entry = value['data'][0]
    if (not isinstance(entry, dict) or set(entry) != {'cwd', 'hooks', 'warnings', 'errors'}
            or entry['cwd'] != str(work) or not isinstance(entry['warnings'], list)
            or len(entry['warnings']) > 128 or any(not isinstance(item,str) for item in entry['warnings'])
            or entry['errors'] != []
            or not isinstance(entry['hooks'], list) or len(entry['hooks']) > 128):
        raise ValueError('Hook inventory has errors or an unsupported shape')
    hooks = {}
    for hook in entry['hooks']:
        if (not isinstance(hook, dict) or not isinstance(hook.get('key'), str) or hook['key'] in hooks
                or type(hook.get('enabled')) is not bool or type(hook.get('isManaged')) is not bool
                or hook.get('trustStatus') not in {'trusted', 'managed', 'untrusted', 'modified'}
                or not isinstance(hook.get('currentHash'), str)
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', hook['currentHash'])):
            raise ValueError('Hook inventory is ambiguous')
        hooks[hook['key']] = hook
    return hooks


def validate_hook_trust(before, after, declared, work, *, owned_config=False):
    """Qualify owned hooks strictly, or preserve inherited native hook trust."""
    owned_config = owned_config or before is None
    original = {} if before is None else inventory(before, work)
    candidate = inventory(after, work)
    if any(candidate.get(key) != hook for key, hook in original.items()):
        raise ValueError('Existing native hooks changed')
    added = [hook for key, hook in candidate.items() if key not in original and (before is not None or hook['enabled'])]
    expected = dict(PostToolUse=('post_tool_use', 'postToolUse'),
        PostModelRequest=('post_model_request', 'postModelRequest'), PostCompact=('post_compact', 'postCompact'))
    if len(added) != len(declared) or set(declared) != set(expected):
        raise ValueError('Internal hooks are absent or duplicated')
    own_keys = set()
    for name, (key_name, event_name) in expected.items():
        matches = [hook for hook in added if hook.get('eventName') == event_name]
        if len(matches) != 1:
            raise ValueError('Internal metadata hook is absent or duplicated')
        own = matches[0]
        handler = declared[name][0]['hooks'][0]
        required = {'key', 'currentHash', 'displayOrder', 'enabled', 'source', 'sourcePath',
            'isManaged', 'trustStatus', 'eventName', 'matcher', 'handlerType', 'command',
            'async', 'timeoutSec', 'additionalContextLimit'}
        optional = {'statusMessage', 'pluginId', 'environmentId'}
        if ((owned_config and (not required <= set(own) or set(own) - required - optional
                    or type(own['displayOrder']) is not int or own['displayOrder'] < 0
                    or type(own.get('timeoutSec')) is not int
                    or type(own.get('additionalContextLimit')) is not type(handler.get('additionalContextLimit'))))
                or own.get('source') != 'sessionFlags' or own.get('sourcePath') != '/<session-flags>/config.toml'
                or not re.fullmatch(r'/<session-flags>/config\.toml:' + key_name + r':[0-9]+:[0-9]+', own['key'])
                or own.get('matcher') is not None or own['enabled'] is not True or own['isManaged'] is not False
                or own['trustStatus'] not in {'untrusted', 'trusted'}
                or own.get('handlerType') != 'command' or own.get('command') != handler['command']
                or own.get('async', False) is not False or own.get('timeoutSec') != handler['timeout']
                or own.get('additionalContextLimit') != handler.get('additionalContextLimit')
                or own.get('statusMessage') is not None or own.get('pluginId') is not None
                or own.get('environmentId') is not None):
            raise ValueError('The internal hook definition did not qualify')
        own_keys.add(own['key'])
    for key, hook in candidate.items():
        if key in own_keys or not hook['enabled']:
            continue
        if owned_config and not (key in original and hook['isManaged'] and hook['trustStatus'] == 'managed'):
            raise ValueError('Another enabled hook is present in framework-owned config')
        if hook['trustStatus'] != 'trusted' and not (hook['trustStatus'] == 'managed' and hook['isManaged']):
            raise ValueError('Another enabled hook is not already trusted or managed')
    return True


def list_hooks(argv, work, env, *, pass_fds=(), timeout=5):
    return _metadata_request(argv, work, env, method='hooks/list', params=dict(cwds=[str(work)]),
                             pass_fds=pass_fds, timeout=timeout)


def read_config(argv, work, env, *, timeout):
    """Project config metadata without retaining MCP commands, environment or credentials."""
    from .native_app_server import metadata_json
    try:
        result = _metadata_request(argv, work, env, method='config/read', params=dict(cwd=str(work)),
                                   timeout=timeout, decode=metadata_json, request_id='profile')
    except (ValueError, TypeError, RecursionError):
        raise ValueError('Native configuration inventory unavailable') from None
    if not isinstance(result, dict) or not isinstance(result.get('config'), dict):
        raise ValueError('Native configuration inventory unavailable')
    return result['config']


def _stop_metadata_session(process):
    from scidiscovery.plugin_runtime.collection import _close_session, _exited

    # Preserve the waitable leader through TERM and the final group signal,
    # even when it exited on stdin EOF with helpers still running.
    if process.returncode is not None:
        return
    try:
        exited = _exited(process, True)
    except ChildProcessError:
        return
    if not exited:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            if sys.platform != 'darwin' or not _exited(process, True):
                raise
        else:
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and not _exited(process, True):
                time.sleep(.01)
            _close_session(process)
    else:
        _close_session(process)
    process.wait(timeout=1)


def _metadata_request(argv, work, env, *, method, params, timeout, pass_fds=(), decode=json.loads, request_id=2):
    """Bounded metadata-only app-server session; never create a thread or turn."""
    from .native_app_server import MAX_INVENTORY
    process = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, pass_fds=pass_fds)
    pending = b''
    stderr_tail = b''
    total = 0
    initialized = False
    deadline = time.monotonic() + timeout
    def send(value):
        process.stdin.write((json.dumps(value, separators=(',', ':')) + '\n').encode())
        process.stdin.flush()
    try:
        send(dict(id=1, method='initialize', params=dict(clientInfo=dict(name='scid-hook-capability', version='1'),
            capabilities=dict(experimentalApi=True))))
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            while selector.get_map() and time.monotonic() < deadline:
                events = selector.select(max(0, deadline - time.monotonic()))
                if not events:
                    break
                for key, _ in events:
                    chunk = os.read(key.fileobj.fileno(), 16384)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.fileobj is process.stderr:
                        stderr_tail = (stderr_tail + chunk)[-1024:]
                        continue
                    total += len(chunk)
                    if total > MAX_INVENTORY:
                        raise ValueError('Native hook inventory exceeded its byte bound')
                    pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    message = decode(line)
                    if isinstance(message, dict) and 'error' in message:
                        error=message['error']
                        detail=({key:error[key] for key in ('code','message') if key in error}
                            if isinstance(error,dict) else {'message':'Malformed native RPC error'})
                        raise ValueError('Native hook inventory RPC error: '+json.dumps(detail,ensure_ascii=False)[:768])
                    if not isinstance(message, dict):
                        raise ValueError('Native hook inventory RPC failed')
                    if message.get('id') == 1 and not initialized and 'result' in message:
                        initialized = True
                        send(dict(method='initialized'))
                        send(dict(id=request_id, method=method, params=params))
                    elif message.get('id') == request_id and initialized and 'result' in message:
                        return message['result']
                    elif 'id' in message:
                        raise ValueError('Unexpected native hook inventory RPC')
        raise ValueError('Native hook inventory timed out or ended early; stderr='
            +stderr_tail.decode('utf-8',errors='replace'))
    finally:
        try:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass  # The server exited before reading the last request.
            _stop_metadata_session(process)
        finally:
            process.stdout.close()
            process.stderr.close()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--attempt', type=int, required=True)
    parser.add_argument('--metadata', action='store_true')
    parser.add_argument('--delivery-path', type=Path)
    parser.add_argument('--nonce')
    args = parser.parse_args(argv)
    if not args.work.is_absolute() or not 0 <= args.attempt <= 1_000_000:
        return 0
    if args.delivery_path is not None:
        try:
            data = sys.stdin.buffer.read(8193)
            if len(data) > 8192: return 1
            deliver_metadata(args.delivery_path, args.nonce, json.loads(data))
        except (OSError, ValueError, TypeError, KeyError):
            return 1
        return 0
    if args.metadata:
        try:
            record_metadata(args.work, args.attempt, reader=lambda: json.load(sys.stdin))
        except (OSError, ValueError, TypeError, KeyError):
            return 1  # Preserve failed delivery; no resubmission or inferred count.
        return 0
    output = hook_output(args.work, args.attempt)
    if output is not None:
        print(json.dumps(output, ensure_ascii=False, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
