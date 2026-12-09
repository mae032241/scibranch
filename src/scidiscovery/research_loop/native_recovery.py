"""Finite backend-independent recovery from native transport facts only."""
from __future__ import annotations

import json
import math
import re

from scidiscovery.plugin_runtime.diagnostics import redact

DEFAULT_POLICY = dict(enabled=True, max_attempts=8, max_continues=8, max_retries=8,
    initial_backoff_seconds=5, max_backoff_seconds=300,
    jitter_fraction=0, max_wait_seconds=1800)


def policy(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULT_POLICY):
        raise ValueError('Unsupported automatic recovery policy')
    result = dict(DEFAULT_POLICY, **value)
    # Explicit historical policies retain their independent action limits.
    # Fresh defaults opt into one shared cap across native failure categories.
    if value and 'max_attempts' not in value:result['max_attempts'] = None
    if type(result['enabled']) is not bool:
        raise ValueError('Automatic recovery enabled must be boolean')
    for key in ('max_continues', 'max_retries'):
        if type(result[key]) is not int or not 0 <= result[key] <= 100:
            raise ValueError('Automatic recovery attempts must be finite integers from 0 to 100')
    if result['max_attempts'] is not None and (type(result['max_attempts']) is not int
            or not 0 <= result['max_attempts'] <= 100):
        raise ValueError('Automatic recovery total attempts must be null or a finite integer from 0 to 100')
    for key in ('initial_backoff_seconds', 'max_backoff_seconds', 'max_wait_seconds', 'jitter_fraction'):
        if type(result[key]) not in (int, float) or not math.isfinite(result[key]) or result[key] < 0:
            raise ValueError('Automatic recovery waits must be finite nonnegative numbers')
    if (result['initial_backoff_seconds'] > result['max_backoff_seconds']
            or result['max_backoff_seconds'] > result['max_wait_seconds']
            or result['jitter_fraction'] > 1):
        raise ValueError('Automatic recovery wait bounds are inconsistent')
    return result


_HARD_QUOTA = {
    'insufficient_quota', 'quota_exceeded', 'billing_hard_limit_reached',
    'usage_limit_reached', 'credit_balance_exhausted',
    'organization_usage_limit_exceeded', 'usage_limit_exceeded',
}
_PERMANENT = _HARD_QUOTA | {
    'authentication_error', 'unauthorized', 'invalid_api_key', 'authentication_failed',
    'permission_denied', 'permission_error', 'forbidden',
    'invalid_request_error', 'invalid_json_schema', 'bad_request', 'model_not_found', 'unsupported_model',
    'invalid_model', 'invalid_configuration', 'configuration_error',
    'context_length_exceeded', 'unsupported_parameter', 'invalid_parameter',
    'resource_not_found', 'executor_version_incompatible', 'native_session_payload_invalid',
}
_TEMPORARY = {
    'rate_limit_exceeded', 'rate_limit_error', 'too_many_requests', 'capacity_exceeded',
    'overloaded_error', 'server_overloaded', 'service_unavailable', 'server_error',
    'server_is_overloaded', 'flex_unavailable', 'internal_error',
    'internal_server_error', 'connection_error', 'connection_failed', 'connection_reset',
    'stream_disconnected', 'stream_error', 'timeout', 'request_timeout',
}
_INCOMPLETE = {'turn_incomplete', 'turn_interrupted', 'response_incomplete', 'native_turn_stalled'}
_CONTEXT_RESET_CODES = frozenset({'native_turn_stalled', 'native_session_payload_invalid'})
AUTOMATIC_CONTEXT_RESET_REASONS = frozenset({'automatic_turn_stalled', 'automatic_context_poisoned'})
AUTOMATIC_NEW_CONTEXT_REASONS = frozenset({'automatic_session_unavailable'}) | AUTOMATIC_CONTEXT_RESET_REASONS
_JSON_ERROR_MESSAGE_LIMIT = 16 * 1024
_JSON_ERROR_MAX_DEPTH = 2
_JSON_ERROR_MAX_LAYERS = 16


def provider_quota_exhausted(failure):
    """Positive provider hard-limit codes, never HTTP 429 or diagnostic prose."""
    return isinstance(failure, dict) and any(
        code in _HARD_QUOTA or code.endswith('spend_limit_exceeded')
        for code in failure.get('codes', ()) if isinstance(code, str))


def quota_launch_refused(outcome, *, intent):
    """Positive native-owner refusal of this slot, not a missing receipt."""
    if not isinstance(intent,dict):return False
    source=outcome.get('provider_quota_source') or {}
    previous=intent.get('previous') or {}
    return (isinstance(intent.get('automatic_recovery'),dict)
        and (intent.get('continuation_kind')=='automatic_recovery'
            or intent.get('continuation_kind')=='reentry' and intent.get('context_mode')=='new_context')
        and outcome.get('stop_reason')=='provider_quota_exhausted'
        and outcome.get('native_started') is False and outcome.get('returncode') is None
        and outcome.get('terminal_observed') is False and outcome.get('native_activity_observed') is False
        and outcome.get('cleanup') is None and outcome.get('native_failure') is None
        and outcome.get('thread_id')==(intent.get('session') or {}).get('thread_id')
        and outcome.get('technical_diagnostic') is None
        and (outcome.get('native_stream') or {}).get('size_bytes')==0
        and (outcome.get('shared_inputs') or {}).get('enforcement')=='not_started'
        and all(isinstance(source.get(key),dict) and isinstance(source[key].get('path'),str)
            and source[key]['path'] and source[key]==previous.get(name)
            for key,name in (('outcome_ref','native-outcome.json'),('native_intent_ref','native-intent.json')))
        and provider_quota_exhausted(source.get('native_failure')))


def _error_layers(event):
    layers = [event]
    for key in ('error', 'response'):
        child = event.get(key)
        if isinstance(child, dict):
            layers.append(child)
            if isinstance(child.get('error'), dict):layers.append(child['error'])
    return layers


def _json_error_layers(layers):
    """Read bounded provider envelopes, without granting acceptance evidence.

    Only a complete JSON error envelope is eligible; arbitrary embedded JSON or
    prose is not a provider fact. Decoded classification fields are allowlisted;
    only the error's own redacted message is retained for troubleshooting.
    """
    pending = [(layer, 0) for layer in layers]
    projected = []
    known_codes = _PERMANENT | _TEMPORARY | _INCOMPLETE
    for layer, depth in pending:
        if depth >= _JSON_ERROR_MAX_DEPTH:continue
        message = layer.get('message')
        if not isinstance(message, str) or len(message) > _JSON_ERROR_MESSAGE_LIMIT:continue
        if not message.lstrip().startswith('{'):continue
        try:envelope = json.loads(message)
        except (ValueError, RecursionError):continue
        if (not isinstance(envelope, dict) or envelope.get('type') != 'error'
                or not isinstance(envelope.get('error'), dict)):
            continue
        for child in _error_layers(envelope):
            if len(projected) >= _JSON_ERROR_MAX_LAYERS:return projected
            fields = {}
            for key in ('code', 'type', 'error_type'):
                value = child.get(key)
                if isinstance(value, str) and value.lower() in known_codes:
                    fields[key] = value.lower()
                elif isinstance(value, str) and value.lower().endswith('spend_limit_exceeded'):
                    fields[key] = value.lower()
            for key in ('status', 'status_code', 'http_status_code'):
                value = child.get(key)
                if type(value) is int and 100 <= value <= 599:fields[key] = value
            message=child.get('message')
            if child is not envelope and isinstance(message,str) and not message.lstrip().startswith('{'):
                fields['message']=redact(message)
            projected.append(fields)
            pending.append((child, depth + 1))
    return projected


def _native_message(layers):
    """Exact exec-JSON translations from retained native transport evidence.

    Codex exec discards the provider's structured error code for these shapes.
    Match only the complete native failure message, never ordinary model text.
    """
    matched = []
    for layer in layers:
        message = layer.get('message')
        if not isinstance(message, str):continue
        if message == 'Quota exceeded. Check your plan and billing details.':
            matched.append(('insufficient_quota', None, 'codex_exec_quota_v1'))
        elif message == 'Selected model is at capacity. Please try a different model.':
            matched.append(('capacity_exceeded', None, 'codex_exec_model_capacity_v1'))
        elif message == 'exceeded retry limit, last status: 429 Too Many Requests':
            matched.append(('rate_limit_exceeded', 429, 'codex_exec_http_429_v1'))
        elif re.fullmatch(r'unexpected status 503 Service Unavailable: [^\r\n]{1,4096}, url: https?://[^\s]{1,2048}', message):
            matched.append(('service_unavailable', 503, 'codex_exec_http_503_v1'))
        elif re.fullmatch(r'(?:workspace routing discovery (?:timed out|failed)|'
                r'Reconnecting\.\.\. [1-5]/5 \(workspace routing discovery (?:timed out|failed)\))', message):
            matched.append(('connection_error', None, 'codex_exec_workspace_routing_discovery_v1'))
    return matched


def classify(event):
    """Classify native failure facts and retain their redacted troubleshooting cause.

    Error prose never grants recovery authority. Agent messages/tool outputs are
    excluded, and arbitrary JSON envelope fields are not public diagnostics.
    """
    if not isinstance(event, dict) or event.get('type') not in {
            'error', 'turn.failed', 'turn.incomplete', 'turn.interrupted'}:
        return None
    native_layers = _error_layers(event)
    layers = list(native_layers)
    if event['type'] in {'error', 'turn.failed'}:
        layers.extend(_json_error_layers(native_layers))
    codes = {value.lower() for layer in layers for key in ('code', 'type', 'error_type')
             if isinstance(value := layer.get(key), str)}
    statuses = {value for layer in layers for key in ('status', 'status_code', 'http_status_code')
                if type(value := layer.get(key)) is int}
    messages = _native_message(native_layers) if event['type'] in {'error', 'turn.failed'} else []
    codes.update(code for code, _, _ in messages)
    statuses.update(status for _, status, _ in messages if status is not None)
    # Permanent codes always dominate a generic HTTP 429 or capacity code.
    category = ('permanent' if codes & _PERMANENT or any(code.endswith('spend_limit_exceeded') for code in codes)
                    or statuses & {400, 401, 403, 404, 422}
                else 'temporary' if codes & _TEMPORARY or statuses & {408, 429, 500, 502, 503, 504}
                else 'incomplete' if codes & _INCOMPLETE or event['type'] in {'turn.incomplete', 'turn.interrupted'}
                else 'unknown')
    retry = [value for layer in layers for key in ('retry_after_seconds', 'retry_after')
             if type(value := layer.get(key)) in (int, float) and math.isfinite(value) and value >= 0]
    result=dict(category=category, event_type=event['type'],
        codes=sorted(codes - {'error', 'turn.failed', 'turn.incomplete', 'turn.interrupted'}),
        statuses=sorted(statuses), retry_after_seconds=max(retry, default=None),
        message_patterns=sorted({pattern for _, _, pattern in messages}),
        not_accepted=any(layer.get('accepted') is False or layer.get('request_started') is False for layer in native_layers))
    diagnostic=list(dict.fromkeys(redact(message) for layer in layers
        if isinstance(message:=layer.get('message'),str) and message and not message.lstrip().startswith('{')))
    if diagnostic:
        original='\n'.join(diagnostic).encode('utf-8',errors='replace')
        result['message']=original[:2048].decode('utf-8',errors='ignore')
        if len(original)>2048:result['message_truncated']=True
    elif category=='unknown':
        result['message']='The native failure event supplies no public error message or recognized failure code; inspect the retained original transport before resolving this same call.'
    return result


def format_rejection(event):
    """Positive provider request rejection, independent of error message prose."""
    if not isinstance(event, dict) or event.get('type') not in {'error','turn.failed'}:
        return False
    allowed = {'invalid_json_schema','invalid_request_error','unsupported_parameter','invalid_parameter'}
    failure = classify(event)
    if failure['statuses'] != [400] or set(failure['codes']) - allowed:
        return False
    pending = [(layer, 0) for layer in _error_layers(event)]
    for layer, depth in pending:
        error = layer.get('error')
        if isinstance(error, dict):
            status = layer.get('status', layer.get('status_code', layer.get('http_status_code')))
            status = error.get('status', error.get('status_code', error.get('http_status_code', status)))
            param = error.get('param')
            code = error.get('code') or error.get('type')
            if (type(status) is int and status == 400
                    and code in allowed
                    and isinstance(param, str)
                    and any(param == name or param.startswith(name + '.') for name in ('text.format','response_format'))):
                # Authentication, quota, and conflicting status facts dominate.
                codes = {value.lower() for child in _error_layers(layer) for key in ('code','type','error_type')
                    if isinstance(value := child.get(key), str)}
                if not codes & (_PERMANENT - allowed):
                    return True
        if depth >= _JSON_ERROR_MAX_DEPTH:continue
        message = layer.get('message')
        if not isinstance(message,str) or len(message)>_JSON_ERROR_MESSAGE_LIMIT:continue
        try:value=json.loads(message)
        except (ValueError,RecursionError):continue
        if isinstance(value,dict) and value.get('type')=='error' and isinstance(value.get('error'),dict):
            if len(pending) >= _JSON_ERROR_MAX_LAYERS:return False
            pending.extend((child,depth+1) for child in _error_layers(value))
    return False


def _attempt_limit_reached(limits, used):
    """One declared recovery allowance across all existing automatic modes."""
    return (limits.get('max_attempts') is not None
        and used['retries'] + used['continues'] >= limits['max_attempts'])


def format_decision(limits, used, *, session_available, already_fallback=False):
    """Negotiate once, charging the same original retry authorization."""
    result = dict(action='stop', reason='automatic_recovery_format_fallback_limit', counters=dict(used))
    if not limits['enabled']:return dict(result, action='none', reason='automatic_recovery_disabled')
    if _attempt_limit_reached(limits, used):return dict(result, reason='automatic_recovery_attempt_limit')
    if already_fallback:return result
    if used['retries'] >= limits['max_retries']:
        return dict(result, reason='automatic_recovery_retry_limit')
    return dict(result, action='retry', reason='native_format_unsupported', format_fallback=True,
        startup_retry=not session_available, delay_seconds=0., retry_after_seconds=None)


def combine(failures, *, completed_before=None):
    """Only a verified later completion supersedes intermediate stream errors.

    completed_before is the number of failures preceding the first completion;
    callers supply it only after the original process exits zero and cleans up.
    Failed/incomplete/interrupted turns and errors after completion remain.
    """
    if completed_before is not None:
        failures = [failure for index, failure in enumerate(failures)
            if index >= completed_before or failure.get('event_type') != 'error']
    if not failures:return None
    rank = dict(permanent=4, unknown=0, temporary=2, incomplete=1)
    selected = max(failures, key=lambda item:(rank[item['category']], provider_quota_exhausted(item)))
    retry = [item['retry_after_seconds'] for item in failures if item.get('retry_after_seconds') is not None]
    result=dict(selected, retry_after_seconds=max(retry, default=None),
                not_accepted=all(item.get('not_accepted') is True for item in failures))
    result['codes'] = list(dict.fromkeys([
        *selected.get('codes', ()),
        *(code for item in failures for code in item.get('codes', ())
            if code in _CONTEXT_RESET_CODES),
    ]))
    if 'submission_stage' in result and not all(
            'native_rpc_rejected' in (item.get('codes') or ())
            and item.get('submission_stage')==result['submission_stage']
            and item.get('not_accepted') is result['not_accepted'] for item in failures):
        # One selected rejection cannot establish non-submission for mixed
        # failures or incompatible RPC stages from the same invocation.
        result.pop('submission_stage')
    messages=list(dict.fromkeys(redact(item['message']) for item in failures
        if isinstance(item.get('message'),str) and item['message']))
    if messages:
        original='\n'.join(messages).encode('utf-8',errors='replace')
        result['message']=original[:2048].decode('utf-8',errors='ignore')
        if len(original)>2048 or any(item.get('message_truncated') for item in failures):result['message_truncated']=True
    return result


def counters(intents):
    result = dict(continues=0, retries=0, wait_seconds=0.)
    for intent in intents:
        saved = intent.get('automatic_recovery')
        if saved is None:continue
        if not isinstance(saved, dict) or saved.get('action') not in {'continue', 'retry'}:
            raise ValueError('Automatic recovery attempt changed')
        result['continues' if saved['action'] == 'continue' else 'retries'] += 1
        wait = saved.get('wait_seconds', 0)
        if type(wait) not in (int, float) or not math.isfinite(wait) or wait < 0:
            raise ValueError('Automatic recovery wait accounting changed')
        result['wait_seconds'] += wait
    return result


def context_reset_reason(outcome):
    from .native_usage import transport_diagnostic
    codes=(outcome.get('native_failure') or {}).get('codes', ())
    diagnostic=transport_diagnostic(outcome.get('technical_diagnostic'))
    if ('native_turn_stalled' in codes
            or diagnostic is not None and diagnostic.get('code')=='native_turn_stalled'):
        return 'automatic_turn_stalled'
    if 'native_session_payload_invalid' in codes:
        return 'automatic_context_poisoned'
    return None


def completed_report_missing(outcome):
    """The native owner confirmed completion but received no scientific report."""
    from .native_usage import transport_diagnostic
    if not isinstance(outcome,dict):return False
    diagnostic=transport_diagnostic(outcome.get('technical_diagnostic'))
    return (outcome.get('terminal_observed') is True
        and type(outcome.get('returncode')) is int and outcome['returncode']==0
        and outcome.get('output_status') in {'missing','report_missing'}
        and not outcome.get('stop_reason') and outcome.get('native_failure') is None
        and outcome.get('cleanup')=='observed_group_cleaned'
        and (diagnostic is None or diagnostic['original_call_state']=='terminal'))


def completed_outcome(outcome):
    """A finished report boundary, retaining the historical terminal fallback."""
    return not completed_report_missing(outcome) and (
        outcome.get('terminal_observed') is True or (
            outcome.get('terminal_observed') is not False
            and outcome.get('returncode') == 0 and not outcome.get('stop_reason')))


def recoverable_source(outcome):
    from .native_usage import transport_diagnostic
    diagnostic=transport_diagnostic(outcome.get('technical_diagnostic')) if isinstance(outcome,dict) else None
    if isinstance(outcome,dict) and context_reset_reason(outcome) is not None:
        if diagnostic is None or diagnostic['original_call_state']!='terminal':return False
    if diagnostic is not None and diagnostic['original_call_state']=='unknown':return False
    return completed_report_missing(outcome) or (isinstance(outcome, dict) and outcome.get('terminal_observed') is False
        and ((outcome.get('native_failure') or {}).get('category') in {'temporary','incomplete','permanent','unknown'}
            or diagnostic is not None and diagnostic.get('code')=='native_turn_stalled'
                and diagnostic['original_call_state']=='terminal')
        and outcome.get('stop_reason') in {None,'native_failure_event'}
        and outcome.get('cleanup') == 'observed_group_cleaned')


PRELAUNCH_REASONS = frozenset({'native_metadata_unsupported', 'shared_input_view_unsupported',
    'native_launch_failed','watchdog_launch_failed','watchdog_attach_failed',
    'native_resume_session_unavailable'})


def attempt_not_submitted(outcome, *, intent=None):
    """Positive native-owner proof for this slot, including an inherited session."""
    if not isinstance(outcome, dict):return False
    from .native_usage import transport_diagnostic
    diagnostic=transport_diagnostic(outcome.get('technical_diagnostic'))
    if outcome.get('technical_diagnostic') is not None and (diagnostic is None
            or diagnostic['original_call_state']!='not_submitted' or diagnostic['turn_bound']):
        return False
    identity = outcome.get('native_identity')
    stream = outcome.get('native_stream')
    shared=outcome.get('shared_inputs')
    metering=outcome.get('metering') or {}
    if not isinstance(metering,dict) or not isinstance(metering.get('tokens',{}),dict):return False
    tokens=metering.get('tokens',{})
    thread=outcome.get('thread_id')
    if not (outcome.get('stop_reason') in PRELAUNCH_REASONS
        and outcome.get('native_started') is False
        and outcome.get('returncode') is None
        and outcome.get('terminal_observed') is False
        and outcome.get('native_activity_observed') is False
        and outcome.get('native_thread_event') is None and outcome.get('native_failure') is None
        and outcome.get('cleanup') is None and not outcome.get('execution_processes')
        and outcome.get('output_status') in (None,'missing') and outcome.get('raw_ref') is None
        and isinstance(identity,dict) and isinstance(stream,dict)
        and type(stream.get('size_bytes')) is int and stream['size_bytes']==0
        and isinstance(shared,dict) and shared.get('enforcement')=='not_started'
        and metering.get('has_observation') is not True and metering.get('turn_id') is None
        and not any(tokens.values())):
        return False
    if diagnostic is not None and diagnostic['thread_bound']!=(thread is not None):return False
    report=outcome.get('budget_slice')
    if report is not None and (not isinstance(report,dict) or report.get('usage_observed',False) is not False
            or any(report.get(key,0)!=0 for key in ('input_tokens','cached_input_tokens','output_tokens'))):
        return False
    terminal=outcome.get('terminal_evidence') or {}
    calls=metering.get('calls') or {}
    if (not isinstance(calls,dict) or any(calls.values()) or not isinstance(terminal,dict)
            or any(terminal.get(key) is not None for key in ('terminal','final','completed_before'))
            or terminal.get('failures') or terminal.get('ambiguous') or terminal.get('activity')
            or terminal.get('thread',thread)!=thread):
        return False
    if thread is None:
        return identity.get('path') is None and identity.get('session') is None
    # Only the accepted invocation's unchanged session can explain a retained
    # thread and rollout locator in an otherwise empty preflight outcome.
    retained=intent.get('session') if isinstance(intent,dict) else None
    return (diagnostic is not None and isinstance(retained,dict)
        and isinstance(thread,str) and bool(thread) and thread==retained.get('thread_id')
        and isinstance(retained.get('path'),str) and bool(retained['path'])
        and identity.get('path')==retained['path']
        and isinstance(retained.get('home'),str) and bool(retained['home'])
        and identity.get('home')==retained['home'] and identity.get('session') in (None,retained)
        and metering.get('thread_id',thread)==thread and metering.get('session_binding') in (None,retained)
        and metering.get('has_observation') is False
        and all(type(tokens.get(key)) is int and tokens[key]==0
            for key in ('input_tokens','cached_input_tokens','output_tokens')))


def never_started(outcome):
    """A restartable prefix has no thread or session from earlier science."""
    return attempt_not_submitted(outcome)


def work_decision(limits, used, *, session_available):
    """A verified delivery failure spends the same original continue budget."""
    result = dict(action='stop', reason='automatic_recovery_continue_limit', counters=dict(used))
    if not limits['enabled']:return dict(result, action='none', reason='automatic_recovery_disabled')
    if _attempt_limit_reached(limits, used):return dict(result, reason='automatic_recovery_attempt_limit')
    if used['continues'] >= limits['max_continues']:return result
    return dict(result, action='continue', reason='worker_delivery_incomplete', startup_retry=not session_available,
        delay_seconds=0., retry_after_seconds=None)


def decision(outcome, limits, used, *, session_available, activity_observed=False, jitter=0.,
        new_context_available=False, context_reset_used=False):
    """Choose one action after lifecycle, exact-process and managed-call gates.

    new_context_available means the caller verified that the only remaining
    obstacle is the original session or a bounded context reset; the same
    finite limits then admit an explicit new native context.
    """
    result = dict(action='stop', reason='automatic_recovery_unknown_failure', counters=dict(used))
    if not limits['enabled']:return dict(result, action='none', reason='automatic_recovery_disabled')
    failure = outcome.get('native_failure')
    report_missing=completed_report_missing(outcome)
    if outcome.get('terminal_observed') is True and not report_missing:
        return dict(result, action='none', reason='automatic_recovery_completed_turn')
    if report_missing:failure=dict(category='incomplete',retry_after_seconds=None)
    if provider_quota_exhausted(failure):
        return dict(result, reason='provider_quota_exhausted')
    from .native_usage import transport_diagnostic
    diagnostic=transport_diagnostic(outcome.get('technical_diagnostic'))
    reset_reason=context_reset_reason(outcome)
    if diagnostic is not None and diagnostic['original_call_state']=='unknown':
        return dict(result, reason='automatic_recovery_original_call_unknown')
    if reset_reason is not None:
        if diagnostic is None or diagnostic['original_call_state']!='terminal':
            return dict(result, reason='automatic_recovery_original_call_unknown')
        if context_reset_used:return dict(result, reason='automatic_recovery_context_reset_limit')
        if not new_context_available:return dict(result, reason='automatic_recovery_context_reset_unavailable')
        if _attempt_limit_reached(limits, used):return dict(result, reason='automatic_recovery_attempt_limit')
        if used['retries'] >= limits['max_retries']:return dict(result, reason='automatic_recovery_retry_limit')
        if used['wait_seconds'] > limits['max_wait_seconds']:return dict(result, reason='automatic_recovery_wait_limit')
        return dict(result, action='retry',
            reason='native_turn_stalled' if reset_reason=='automatic_turn_stalled' else 'native_context_poisoned',
            delay_seconds=0., startup_retry=False, new_context=reset_reason,
            retry_after_seconds=failure.get('retry_after_seconds') if isinstance(failure,dict) else None)
    if not isinstance(failure, dict):return result
    category = failure.get('category')
    if category not in {'temporary', 'incomplete', 'permanent', 'unknown'}:return result
    if _attempt_limit_reached(limits, used):
        return dict(result, reason='automatic_recovery_attempt_limit')
    # Diagnosis does not revoke the finite same-session recovery grant. A new
    # submission still needs the existing positive temporary rejection proof.
    fresh = False
    if category in {'permanent', 'unknown'} and not session_available:
        if not new_context_available:
            return dict(result, reason='automatic_recovery_' + category + '_failure')
        fresh = True
    action = 'continue' if category == 'incomplete' else 'retry'
    key = 'retries' if action == 'retry' else 'continues'
    cap = limits['max_retries' if action == 'retry' else 'max_continues']
    if used[key] >= cap:return dict(result, reason='automatic_recovery_' + action + '_limit')
    startup = not session_available and not fresh
    if startup and (category != 'temporary' or failure.get('not_accepted') is not True or activity_observed
                    or outcome.get('thread_id') is not None):
        if not new_context_available:
            return dict(result, reason='automatic_recovery_session_unavailable')
        startup, fresh = False, True
    backoff_index = (used['retries'] + used['continues']
        if limits.get('max_attempts') is not None else used[key])
    delay = min(limits['max_backoff_seconds'], limits['initial_backoff_seconds'] * 2 ** backoff_index)
    delay = min(limits['max_backoff_seconds'], max(0., delay * (1 + limits['jitter_fraction'] * max(-1., min(1., jitter)))))
    delay = max(delay, failure.get('retry_after_seconds') or 0.)
    if delay > limits['max_backoff_seconds']:
        return dict(result, reason='automatic_recovery_retry_after_limit')
    if used['wait_seconds'] + delay > limits['max_wait_seconds']:
        return dict(result, reason='automatic_recovery_wait_limit')
    result = dict(result, action=action, reason='native_report_missing' if report_missing else 'native_' + category, delay_seconds=delay,
                startup_retry=startup, retry_after_seconds=failure.get('retry_after_seconds'))
    if fresh:result['new_context'] = 'automatic_session_unavailable'
    return result
