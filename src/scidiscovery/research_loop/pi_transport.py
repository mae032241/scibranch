"""One-prompt RPC engine. Exact model/thinking precede submission.

The original v3 header precedes work in the retained stream. Settlement requires
accepted prompt, exact idle state, orderly stdin close, drain and clean exit.
No credential/config copying and no retry of an uncertain prompt.
"""
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time

from .native_stall import (
    DEFAULT_STALL_SECONDS, DEFAULT_STALL_GRACE_SECONDS,
    STALL_SECONDS_ENV, STALL_GRACE_SECONDS_ENV,
    StallClock, diagnostic_event as _stall_diagnostic,
    parse_stall_interval, stall_error_event as _stall_error_event,
)
from .pi_sessions import (CONTEXT_EVENT, LINE_BYTES, LFRecords, context_boundary, decode,
    exact_path, session_context, validate_header)

HANDSHAKE_SECONDS = 15
SHUTDOWN_SECONDS = 5
# Prompt/handoff control limit, never a native event or session quota.
REQUEST_BYTES = 64 * 1024 * 1024
CONTEXT_SECONDS = 2
ACCOUNTING_EVENTS = frozenset({'message_end', 'message_update', 'compaction_start', 'compaction_end', 'entry_appended'})
CONTROLLED_EXIT = 'pi.controlled_exit'
STALL_COMMAND_IDS = frozenset({'stall-clear-queue', 'stall-abort-retry', 'stall-abort'})


def _stall_setting(value, name, default):
    try:
        return parse_stall_interval(value, name, default)
    except ValueError:
        raise TransportFault('invalid_stall_setting') from None


def _valid_tool_call_id(value):
    return (isinstance(value, str) and 1 <= len(value) <= 256
        and all(32 <= ord(char) != 127 for char in value))


class StallMonitor:
    """Bounded no-progress detector for active Pi RPC turns; paused during open tools or compaction."""
    def __init__(self, *, stall_seconds=DEFAULT_STALL_SECONDS, grace_seconds=DEFAULT_STALL_GRACE_SECONDS):
        self._clock = StallClock(stall_seconds=stall_seconds, grace_seconds=grace_seconds)
        self.open_tools = set()
        self.compacting = False
        self.retrying = False
        self.progress_limited = False
        self.turn_error = False
        self.saw_quota_error = False
        self.last_assistant_stop_reason = None

    @property
    def stall_seconds(self):
        return self._clock.stall_seconds

    @property
    def grace_seconds(self):
        return self._clock.grace_seconds

    @property
    def last_progress_at(self):
        return self._clock.last_progress_at

    @last_progress_at.setter
    def last_progress_at(self, value):
        self._clock.last_progress_at = value

    @property
    def stall_requested_at(self):
        return self._clock.stall_requested_at

    @property
    def stalled(self):
        return self._clock.stalled

    def start(self, now):
        self._clock.touch(now)

    def has_open_work(self):
        return bool(self.open_tools) or self.compacting

    def wait_timeout(self, now, *, default=0.1, active=True):
        return self._clock.wait_timeout(now, default=default, active=active)

    def _note_error(self, source):
        from . import native_recovery
        from .pi_backend import failure_projection
        self.turn_error = True
        try:
            failure = failure_projection(source if isinstance(source, dict) else {}, event_type='error')
        except (ValueError, TypeError, RecursionError):
            return
        if native_recovery.provider_quota_exhausted(failure):
            self.saw_quota_error = True

    def observe(self, value, now):
        kind = value.get('type')
        if not isinstance(kind, str):
            return
        if kind == 'tool_execution_start':
            call = value.get('toolCallId')
            if not _valid_tool_call_id(call) or call in self.open_tools or len(self.open_tools) >= 256:
                self.progress_limited = True
                self.open_tools.clear()
                return
            self.open_tools.add(call)
            self.last_progress_at = now
            return
        if kind == 'tool_execution_update':
            call = value.get('toolCallId')
            if isinstance(call, str) and call in self.open_tools:
                self.last_progress_at = now
            return
        if kind == 'tool_execution_end':
            call = value.get('toolCallId')
            if not _valid_tool_call_id(call) or call not in self.open_tools and value.get('isError') is not True:
                self.progress_limited = True
                self.open_tools.clear()
                return
            self.open_tools.discard(call)
            self.last_progress_at = now
            return
        if kind == 'compaction_start':
            if self.compacting:
                self.progress_limited = True
                return
            self.compacting = True
            self.last_progress_at = now
            return
        if kind == 'compaction_end':
            if not self.compacting:
                self.progress_limited = True
                return
            self.compacting = False
            self.last_progress_at = now
            if value.get('willRetry') is True:
                self.last_assistant_stop_reason = None
            if value.get('aborted') is not False or value.get('errorMessage'):
                self._note_error(value)
            return
        if kind == 'auto_retry_start':
            self.retrying = True
            self.turn_error = False
            self.last_assistant_stop_reason = None
            self.last_progress_at = now
            return
        if kind == 'auto_retry_end':
            self.retrying = False
            self.last_progress_at = now
            if value.get('success') is not True:
                self._note_error(value)
            return
        if kind == 'message_end':
            self.last_progress_at = now
            message = value.get('message')
            if isinstance(message, dict) and message.get('role') == 'assistant':
                reason = message.get('stopReason')
                self.last_assistant_stop_reason = reason if isinstance(reason, str) else None
                if reason == 'stop':
                    if not self.retrying:
                        self.turn_error = False
                elif reason in {'error', 'failed'}:
                    self._note_error(message)
            return
        if kind == 'message_update':
            self.last_progress_at = now
            update = value.get('assistantMessageEvent')
            if isinstance(update, dict) and update.get('type') == 'error':
                if update.get('reason') != 'aborted':
                    self._note_error(update.get('error') if isinstance(update.get('error'), dict) else {})
            return
        if kind in {'error', 'turn_failed', 'turn.failed'}:
            self._note_error(value)
            return
        if kind == 'message_start':
            self.last_progress_at = now
            message = value.get('message')
            if isinstance(message, dict) and message.get('role') == 'assistant':
                self.last_assistant_stop_reason = None
            return
        if kind in {'agent_start', 'turn_start', 'turn_end', 'agent_end',
                'entry_appended', 'summarization_retry_scheduled',
                'summarization_retry_attempt_start', 'summarization_retry_finished'}:
            self.last_progress_at = now

    def check(self, now, *, accepted, settled, failed, closing, session_id):
        if settled is not None or failed or closing:
            return 'continue'
        active = bool(accepted and session_id is not None
            and not self.progress_limited and not self.has_open_work())
        return self._clock.check(now, active=active)

    def completed_cleanly(self, settled):
        return (isinstance(settled, dict) and settled.get('aborted') is False
            and self.last_assistant_stop_reason == 'stop'
            and not self.turn_error and not self.saw_quota_error)


class TurnInputs:
    """One-shot steering of the existing RPC run; acceptance means queued."""
    def __init__(self, inbox, emit):
        self.inbox, self.emit = inbox, emit
        self.pending = {}
        self.accepted = []

    def commands(self, binding):
        if not binding.accepted or binding.settled is not None: return
        # The host producer binds the original native-user ID after its existing
        # observation owner accepts it. This exact per-call channel supplies it;
        # the session ID is never substituted for a native turn identity.
        for request in self.inbox.bound_requests(binding.session_id):
            binding.turn_input_payloads.add(request['payload'])
            command = binding.command('steer', message=request['payload'])
            self.pending[command['id']] = request
            self.emit(self.inbox.receipt(request, 'submitting', payload=request['payload']))
            yield command

    def response(self, value, binding):
        request = self.pending.pop(value.get('id'), None)
        if request is None: return False
        binding.pending.pop(value['id'], None)
        accepted = (value.get('command') == 'steer' and value.get('success') is True
            and isinstance(value.get('data'), dict) and value['data'].get('disposition') == 'queued')
        receipt = self.inbox.receipt(request, 'accepted' if accepted else 'unknown')
        self.emit(receipt)
        if accepted: self.accepted.append(receipt)
        return True

    def finish(self):
        for request in self.pending.values(): self.emit(self.inbox.receipt(request, 'unknown'))
        self.pending.clear()



class TransportFault(ValueError): pass


# Only literal adapter-owned reasons may cross the private transport boundary.
# Exceptions from JSON, the provider, paths or settings never supply public prose.
FAULT_CODES = frozenset({
    'duplicate_settlement', 'invalid_launcher', 'invalid_resume_proof', 'invalid_rpc_record',
    'invalid_settlement_status', 'invalid_stall_setting',
    'model_binding_mismatch', 'pi_observer_proof_invalid', 'pi_observer_source_unavailable',
    'pi_observer_start_invalid', 'pi_observer_start_or_source_missing', 'prompt_not_started',
    'request_limit', 'resource_binding_invalid', 'resource_binding_mismatch',
    'resource_policy_invalid', 'resource_policy_missing_or_changed', 'resume_model_or_path_changed',
    'rpc_command_failed', 'rpc_metadata_or_shutdown_timeout', 'rpc_write_limit',
    'session_header_changed', 'session_header_incomplete', 'session_header_invalid',
    'session_header_path_unsafe', 'session_identity_changed', 'session_not_exact_idle',
    'session_not_fresh', 'thinking_binding_mismatch', 'unaccepted_settlement',
    'unexpected_rpc_response', 'unverified_rpc_exit', 'unverified_rpc_transport',
    'work_after_settlement', 'work_before_model_binding', 'incomplete_rpc_record',
})


def fault_event(error=None):
    # Do not stringify errors: they can contain private provider/config data.
    event = dict(type='pi_transport_fault')
    if (isinstance(error, TransportFault) and len(error.args) == 1
            and isinstance(error.args[0], str) and error.args[0] in FAULT_CODES):
        event['code'] = error.args[0]
    return event


def _header_line(path, *, with_identity=False):
    path = exact_path(path)
    if path.resolve() != path or any(p.is_symlink() for p in (path, *path.parents)):
        raise TransportFault('session_header_path_unsafe')
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(descriptor, 'rb') as stream:
            import stat
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1: raise TransportFault('session_header_invalid')
            line = stream.readline(LINE_BYTES + 1)
    except FileNotFoundError: return None
    if len(line) > LINE_BYTES: raise TransportFault('session_header_invalid')
    return (line, (info.st_dev, info.st_ino)) if with_identity else line


def record(line):
    if not line.endswith(b'\n'): raise TransportFault('invalid_rpc_record')
    value = decode(line.decode('utf-8'))
    if not isinstance(value, dict) or not isinstance(value.get('type'), str): raise TransportFault('invalid_rpc_record')
    return value


class ContextRequests:
    """Coalesced optional SDK estimates; no request ID is a native turn ID."""
    def __init__(self):
        self.number = self.epoch = 0
        self.pending = None
        self.dirty = self.closed = False
        self.value = dict(status='unavailable')

    def boundary(self, value):
        invalidate, query = context_boundary(value)
        if invalidate:
            self.epoch += 1; self.value = dict(status='unavailable'); self.dirty = query

    def request(self, *, enabled):
        if not enabled or self.closed or not self.dirty or self.pending is not None: return None
        self.number += 1
        identity = 'context-' + str(self.number)
        self.pending = (identity, self.epoch); self.dirty = False
        return dict(id=identity, type='get_session_stats')

    def response(self, value, thread, path, observed_at):
        identity = value.get('id')
        if not isinstance(identity, str) or not identity.startswith('context-'): return False
        number = identity[len('context-'):]
        if (not number.isascii() or not number.isdecimal() or number.startswith('0')
                or len(number) > len(str(self.number)) or not 0 < int(number) <= self.number):
            raise TransportFault('unexpected_rpc_response')
        if self.pending is None or identity != self.pending[0]: return True
        _, epoch = self.pending; self.pending = None
        if not self.closed and epoch == self.epoch:
            self.value = (session_context(value.get('data'), thread, path, observed_at)
                if value.get('command') == 'get_session_stats' and value.get('success') is True
                else dict(status='unavailable'))
        return True

    def expire(self):
        self.pending = None; self.dirty = False; self.value = dict(status='unavailable')

    def stop(self):
        self.pending = None; self.dirty = False; self.closed = True


def resource_policy(mode='closed'):
    """Public projection facts, not private settings or scientific permission."""
    from .pi_backend import resource_mode
    if resource_mode(mode) == 'configured':
        return dict(profile='pi_configured_extensions_v1', configured_packages='native',
            custom_package_resolution=False, automatic_resource_network='offline',
            provider_requests='unchanged', native_network='unrestricted', inherited_system_prompts='absent',
            observation_scope='primary_session', token_accounting='lower_bound', complete_native_authorship=False)
    return dict(profile='pi_explicit_resources_v1', configured_packages='absent_or_empty',
        custom_package_resolution=False, automatic_resource_network='offline',
        provider_requests='unchanged', native_network='unrestricted', inherited_system_prompts='absent')


def runtime_resource_mode(policy):
    """Accept only exact owner-projected policies, without selector fallback."""
    for mode in ('closed', 'configured'):
        expected = resource_policy(mode)
        if (isinstance(policy, dict) and policy == expected
                and all(type(policy[key]) is type(value) for key, value in expected.items())):
            return mode
    raise TransportFault('resource_policy_missing_or_changed')


def validate_resource_settings(global_settings, project_settings, *, mode='closed'):
    """Pure NativeRuntimeProfile admission, not an SDK capability assertion.

    DefaultResourceLoader.reload resolves configured packages BEFORE applying
    --no-* resource filters. PI_OFFLINE prevents refresh/install, but a missing
    user npm managed path can still execute npmCommand to locate legacy global
    storage. No supported CLI switch disables that resolution per invocation.
    Closed mode refuses packages in either scope; configured delegates packages
    to the offline native resolver. Both modes refuse a custom npmCommand.
    """
    from .pi_backend import resource_mode
    mode = resource_mode(mode)
    for settings in (global_settings, project_settings):
        if not isinstance(settings, dict):
            raise TransportFault('Pi NativeRuntimeProfile requires object settings')
        if mode == 'closed' and 'packages' in settings and settings['packages'] != []:
            raise TransportFault('Pi NativeRuntimeProfile does not support configured package references; --offline and --no-skills do not disable package resolution')
        if 'npmCommand' in settings and settings['npmCommand'] not in (None, []):
            raise TransportFault('Pi NativeRuntimeProfile does not support custom package resolution (npmCommand)')


def validate_prompt_sources(present):
    """Pure admission of the owner's four fixed SDK path observations.

    get_commands cannot attest SYSTEM.md or APPEND_SYSTEM.md. noContextFiles
    suppresses AGENTS/CLAUDE only; never substitute a custom system prompt to
    hide these sources, since that would also replace Pi's default tool rules.
    """
    if (not isinstance(present, tuple) or len(present) != 4
            or any(type(value) is not bool or value for value in present)):
        raise TransportFault('Pi NativeRuntimeProfile does not support inherited system prompt sources')


def load_prompt_sources(agent, work):
    """Observe only DefaultResourceLoader's four fixed prompt candidates.

    Both global and project candidates must be absent, irrespective of trust or
    precedence. lstat refuses any existing entry, including dangling symlinks,
    without opening it or disclosing its name/content. No ancestor/tree search.
    """
    present = []
    for directory in (Path(agent), Path(work) / '.pi'):
        for name in ('SYSTEM.md', 'APPEND_SYSTEM.md'):
            try: (directory / name).lstat()
            except FileNotFoundError: present.append(False)
            else: present.append(True)
    validate_prompt_sources(tuple(present))


def load_resource_settings(agent, work, *, mode='closed'):
    """Effect-boundary owner: fixed SDK prompt paths and two settings originals.

    No settings copy, auth read, ancestor search, package/cache discovery, or
    SDK launcher. Absence means SDK defaults. Unsafe/malformed originals refuse
    rather than letting native parse failure silently discard a package policy.
    Same-user concurrent mutation remains trusted, as with native auth/runtime.
    """
    import stat
    load_prompt_sources(agent, work)
    values = []
    for path in (Path(agent) / 'settings.json', Path(work) / '.pi/settings.json'):
        path = exact_path(str(path))
        if path.resolve() != path or any(p.is_symlink() for p in (path, *path.parents)):
            raise TransportFault('Pi NativeRuntimeProfile requires exact ordinary settings paths')
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            values.append({}); continue
        with os.fdopen(descriptor, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > LINE_BYTES:
                raise TransportFault('Pi NativeRuntimeProfile settings must be bounded ordinary files')
            data = stream.read(LINE_BYTES + 1)
            after = os.fstat(stream.fileno())
        if (len(data) > LINE_BYTES or len(data) != before.st_size
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
                    (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise TransportFault('Pi NativeRuntimeProfile settings changed during acquisition')
        # SDK frontmatter/settings readers strip a UTF-8 BOM too.
        values.append(decode(data.decode('utf-8-sig')) if data else {})
    validate_resource_settings(*values, mode=mode)
    # Return only the explicit resource policy, never private settings contents.
    return resource_policy(mode)


def resource_proof(value):
    """Pure exact selected-manual identity, never a file/catalog read."""
    if not isinstance(value, list) or len(value) > 256:
        raise TransportFault('resource_binding_invalid')
    paths = set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {'path'}:
            raise TransportFault('resource_binding_invalid')
        path = exact_path(row['path'])
        if path.name != 'SKILL.md' or str(path) in paths:
            raise TransportFault('resource_binding_invalid')
        paths.add(str(path))
    return tuple(dict(row) for row in value)


def validate_resources(data, resources, *, observation=None, mode='closed'):
    """Native inventory must equal the exact live owner selection before prompt.

    No command name, argv flag or user extension establishes permission. The
    controlled internal observer is the one exact original-source exception;
    it still requires a separate private startup frame before the sole prompt.
    """
    from .pi_backend import resource_mode
    mode = resource_mode(mode)
    if (not isinstance(data, dict) or set(data) != {'commands'} or not isinstance(data['commands'], list)
            or len(data['commands']) > 4096):
        raise TransportFault('resource_binding_mismatch')
    expected = {row['path'] for row in resources}
    seen, names = set(), set()
    internal = False
    from .pi_observation import command_proof
    observer_command = command_proof(observation['extension']) if observation is not None else None
    for command in data['commands']:
        if not isinstance(command, dict): raise TransportFault('resource_binding_mismatch')
        if observation is not None:
            if command == observer_command:
                if internal: raise TransportFault('resource_binding_mismatch')
                internal = True
                continue
        name = command.get('name'); description = command.get('description')
        source = command.get('sourceInfo')
        if mode == 'configured' and (not isinstance(source, dict) or source.get('path') not in expected):
            # Native extensions may register commands without sourceInfo. This
            # inventory is not an assertion that every package/hook/tool loaded.
            # An extension may not impersonate the internal observer or a Skill.
            if (not isinstance(name, str) or not name.strip() or name in names
                    or name.startswith('skill:') or command.get('source') != 'extension'
                    or observer_command is not None and (name == observer_command['name']
                        or isinstance(source, dict) and source.get('path') == observation['extension'])):
                raise TransportFault('resource_binding_mismatch')
            names.add(name)
            continue
        if (not isinstance(name, str) or not name.startswith('skill:') or name in names
                or not isinstance(description, str) or not description.strip()
                or not isinstance(source, dict) or not isinstance(source.get('path'), str)
                or source['path'] not in expected or source['path'] in seen):
            raise TransportFault('resource_binding_mismatch')
        from .skill_supply import _name
        try: _name(name[len('skill:'):])
        except ValueError: raise TransportFault('resource_binding_mismatch') from None
        path = source['path']
        if (command.get('source') != 'skill'
                # skills.js creates local/temporary/top-level source info for
                # an explicit file outside the user/project discovery roots;
                # resource-loader preserves it with the manual's own baseDir.
                # --skill does NOT label this source "cli". Configured/package
                # metadata overriding this exact source is not our selection.
                or source != dict(path=path, source='local', scope='temporary',
                    origin='top-level', baseDir=str(Path(path).parent))):
            raise TransportFault('resource_binding_mismatch')
        seen.add(path); names.add(name)
    if observer_command is not None and observer_command['name'] in names:
        raise TransportFault('resource_binding_mismatch')
    if seen != expected: raise TransportFault('resource_binding_mismatch')
    if observation is not None and observation['required'] and not internal:
        raise TransportFault('pi_observer_source_unavailable')
    return internal


class Binding:
    """Pure command correlation. Neither rc=0 nor agent_end is completion."""
    def __init__(self, provider, model, thinking, path, prompt, *, expected_session=None, resources=(), observation=None,
            resource_mode='closed'):
        self.provider, self.model, self.thinking = provider, model, thinking
        self.path, self.prompt = path, prompt
        self.pending = {}; self.number = 0; self.session_id = expected_session
        self.resumed = expected_session is not None
        self.prompt_sent = self.accepted = self.idle = False
        self.settled = None
        self.resources = resource_proof(list(resources))
        from .pi_backend import resource_mode as validate_mode
        self.resource_mode = validate_mode(resource_mode)
        self.resources_bound = False
        self.observation = observation
        self.observer_start = None
        self.observer_bound = False
        self.turn_input_payloads = set()
        self.queued_steering = []

    def command(self, kind, **fields):
        self.number += 1; identity = str(self.number); self.pending[identity] = kind
        return dict(id=identity, type=kind, **fields)

    def start(self): return self.command('get_state')

    def _model(self, value):
        if (not isinstance(value, dict) or value.get('provider') != self.provider
                or value.get('id') != self.model or not isinstance(value.get('api'), str)
                or not value['api'] or value.get('type') == 'virtual'
                or value['api'] in {'virtual', 'pi-virtual'}): raise TransportFault('model_binding_mismatch')

    def _state(self, state, *, bound):
        pending = len(self.queued_steering) if self.settled is not None else 0
        if (not isinstance(state, dict) or state.get('isStreaming') is not False
                or state.get('isCompacting') is not False or type(state.get('pendingMessageCount')) is not int
                or state['pendingMessageCount'] != pending
                or state.get('sessionFile') != self.path or not isinstance(state.get('sessionId'), str)
                or not state['sessionId']): raise TransportFault('session_not_exact_idle')
        if self.session_id is not None and self.session_id != state['sessionId']: raise TransportFault('session_identity_changed')
        self.session_id = state['sessionId']
        if bound:
            self._model(state.get('model'))
            if state.get('thinkingLevel') != self.thinking: raise TransportFault('thinking_binding_mismatch')

    def response(self, value):
        identity = value.get('id')
        if not isinstance(identity, str): raise TransportFault('unexpected_rpc_response')
        kind = self.pending.pop(identity, None)
        if kind is None or value.get('command') != kind or value.get('success') is not True:
            raise TransportFault('rpc_command_failed')
        data = value.get('data')
        if kind == 'get_state':
            self._state(data, bound=self.resumed or self.prompt_sent or self.number > 1)
            if self.prompt_sent:
                if not self.accepted or self.settled is None: raise TransportFault('unaccepted_settlement')
                self.idle = True; return None
            if self.number == 1: return self.command('set_model', provider=self.provider, modelId=self.model)
            return self.command('get_commands')
        if kind == 'get_commands':
            if self.resources_bound or self.prompt_sent: raise TransportFault('resource_binding_mismatch')
            internal = validate_resources(data, self.resources, observation=self.observation, mode=self.resource_mode)
            if (internal != (self.observer_start is not None)
                    or internal and self.observer_start['session_id'] != self.session_id):
                raise TransportFault('pi_observer_start_or_source_missing')
            self.observer_bound = internal
            self.resources_bound = True; self.prompt_sent = True
            return self.command('prompt', message=self.prompt)
        if kind == 'set_model':
            self._model(data)
            return self.command('set_thinking_level', level=self.thinking)
        if kind == 'set_thinking_level': return self.command('get_state')
        if kind == 'prompt':
            if not isinstance(data, dict) or data.get('disposition') != 'started': raise TransportFault('prompt_not_started')
            self.accepted = True
            return self.command('get_state') if self.settled is not None else None
        raise TransportFault('unexpected_rpc_response')

    def event(self, value):
        kind = value['type']
        from .pi_observation import START, BOUND, validate_start
        if kind == START:
            if self.observation is None or self.observer_start is not None or self.prompt_sent:
                raise TransportFault('pi_observer_start_invalid')
            self.observer_start = validate_start(value, self.observation, session=self.session_id)
            return None
        if kind in {CONTEXT_EVENT, BOUND, CONTROLLED_EXIT, 'turn.input', 'pi_transport_fault', 'session', 'pi.session_bound', 'transport.diagnostic'}: raise TransportFault('invalid_rpc_record')
        if kind == 'thinking_level_changed' and not self.prompt_sent: return None
        if not self.prompt_sent: raise TransportFault('work_before_model_binding')
        if kind == 'agent_settled':
            if self.settled is not None: raise TransportFault('duplicate_settlement')
            if type(value.get('aborted')) is not bool: raise TransportFault('invalid_settlement_status')
            self.settled = value
            return self.command('get_state') if self.accepted else None
        if kind == 'queue_update':
            steering = value.get('steering')
            if (not isinstance(steering, list) or value.get('followUp') != []
                    or any(not isinstance(text, str) or text not in self.turn_input_payloads for text in steering)):
                raise TransportFault('invalid_rpc_record')
            self.queued_steering = list(steering)
        if self.settled is not None and kind not in {'entry_appended', 'queue_update'}: raise TransportFault('work_after_settlement')
        return None

    def finish(self, returncode):
        if returncode != 0 or not self.idle or not self.accepted or self.settled is None or self.pending:
            raise TransportFault('unverified_rpc_exit')
        return self.settled


def observation_start_frame(value):
    """Unwrap only our bounded private startup notification, never model text."""
    from .pi_observation import START
    if value.get('method') != 'notify' or not isinstance(value.get('message'), str): return None
    message = value['message']
    if not message.startswith('{') or len(message.encode('utf-8')) > 8192: return None
    try: frame = decode(message)
    except (ValueError, UnicodeError, RecursionError): return None
    if not isinstance(frame, dict) or frame.get('type') != START: return None
    if (set(value) != {'type', 'id', 'method', 'message', 'notifyType'}
            or value.get('notifyType') != 'info' or not isinstance(value.get('id'), str)
            or not 1 <= len(value['id']) <= 256):
        raise TransportFault('pi_observer_start_invalid')
    return frame


def observation_proof(value):
    """Pure exact internal-path exception, never arbitrary user extensions."""
    if (not isinstance(value, dict) or set(value) != {'nonce', 'path', 'workspace', 'metadata', 'extension', 'required'}
            or not isinstance(value.get('nonce'), str) or len(value['nonce']) != 64
            or any(c not in '0123456789abcdef' for c in value['nonce']) or type(value.get('required')) is not bool):
        raise TransportFault('pi_observer_proof_invalid')
    path, work, metadata, extension = (exact_path(value[k]) for k in ('path', 'workspace', 'metadata', 'extension'))
    if (metadata != path.parent / ('.pi-observation-' + value['nonce'] + '.json')
            or extension != path.parent / ('.scid-pi-observation-' + value['nonce'] + '.ts')):
        raise TransportFault('pi_observer_proof_invalid')
    return dict(value)


def _arguments(argv, *, observation=None, resource_mode='closed'):
    if not argv or argv[0] != '--' or len(argv) < 2: raise TransportFault('invalid_launcher')
    child = list(argv[1:])
    def option(flag):
        if child.count(flag) != 1 or child.index(flag) + 1 >= len(child): raise TransportFault('invalid_launcher')
        return child[child.index(flag) + 1]
    if option('--mode') != 'rpc': raise TransportFault('invalid_launcher')
    provider, model, thinking = option('--provider'), option('--model'), option('--thinking')
    from .pi_backend import (validate_profile, RESOURCE_FLAGS, resource_flags, BASE_TOOLS, PATCH_TOOLS,
        ALLOWED_TOOL_BATCHING_GUIDANCES)
    from . import pi_tools
    flags = resource_flags(resource_mode)
    validate_profile(dict(model=provider + '/' + model, reasoning_effort=thinking))
    if (any(child.count(flag) != 1 for flag in flags)
            or any(flag in child for flag in set(RESOURCE_FLAGS) - set(flags))
            or any(flag in child for flag in ('--continue', '--resume', '--no-session', '--session-id'))):
        raise TransportFault('invalid_launcher')
    path = exact_path(option('--session'))
    if option('--session-dir') != str(path.parent): raise TransportFault('invalid_launcher')
    skills = []
    singles = {'--mode', '--tools', '--append-system-prompt', '--session', '--session-dir', '--provider', '--model', '--thinking'}
    allowed_tools_ext = pi_tools.extension_path(observation['extension']) if observation is not None else None
    seen = set(); seen_extensions = set(); index = 1
    while index < len(child):
        flag = child[index]; index += 1
        if flag in flags: continue
        if flag not in singles | {'--skill', '--extension'} or index >= len(child):
            raise TransportFault('invalid_launcher')
        value = child[index]; index += 1
        if flag == '--extension':
            if observation is None or value in seen_extensions:
                raise TransportFault('invalid_launcher')
            if value == observation['extension']:
                seen_extensions.add(value)
                seen.add(flag)
            elif value == allowed_tools_ext:
                seen_extensions.add(value)
            else:
                raise TransportFault('invalid_launcher')
        elif flag == '--append-system-prompt':
            if flag in seen or value not in ALLOWED_TOOL_BATCHING_GUIDANCES:
                raise TransportFault('invalid_launcher')
            seen.add(flag)
        elif flag == '--skill':
            manual = exact_path(value)
            if manual.name != 'SKILL.md' or value in skills: raise TransportFault('invalid_launcher')
            skills.append(value)
        elif flag in seen: raise TransportFault('invalid_launcher')
        else: seen.add(flag)
    if observation is not None and ('--extension' not in seen or str(path) != observation['path']):
        raise TransportFault('pi_observer_proof_invalid')
    tools = option('--tools')
    if tools != BASE_TOOLS and not (tools == PATCH_TOOLS and allowed_tools_ext in seen_extensions):
        raise TransportFault('invalid_launcher')
    return child, provider, model, thinking, str(path), tuple(skills)


def run(argv, prompt, emit, *, popen=subprocess.Popen, clock=time.monotonic,
        stall_seconds=None, stall_grace_seconds=None):
    try:
        stall_seconds = _stall_setting(stall_seconds, STALL_SECONDS_ENV, DEFAULT_STALL_SECONDS)
        stall_grace_seconds = _stall_setting(stall_grace_seconds, STALL_GRACE_SECONDS_ENV, DEFAULT_STALL_GRACE_SECONDS)
    except TransportFault as error:
        emit(_stall_diagnostic('launch_or_declaration', 'launch_option_unsupported', 'not_submitted',
            thread_bound=False, turn_bound=False))
        emit(fault_event(error))
        return 1
    original = session = runtime_policy = observation = None
    resources = ()
    if argv and argv[0] == '--resource-policy':
        if len(argv) < 4: raise TransportFault('resource_policy_invalid')
        runtime_policy = decode(argv[1]); argv = argv[2:]
    if argv and argv[0] == '--resource-proof':
        if len(argv) < 4: raise TransportFault('resource_binding_invalid')
        resources = resource_proof(decode(argv[1])); argv = argv[2:]
    if argv and argv[0] == '--observation-proof':
        if len(argv) < 4: raise TransportFault('pi_observer_proof_invalid')
        observation = observation_proof(decode(argv[1])); argv = argv[2:]
        if observation['workspace'] != str(Path.cwd()): raise TransportFault('pi_observer_proof_invalid')
    if argv and argv[0] == '--resume-proof':
        if len(argv) < 4:raise TransportFault('invalid_resume_proof')
        session = decode(argv[1]); argv = argv[2:]
    mode = runtime_resource_mode(runtime_policy)
    child, provider, model, thinking, path, skills = _arguments(argv, observation=observation, resource_mode=mode)
    if skills != tuple(row['path'] for row in resources):
        raise TransportFault('resource_binding_mismatch')
    context = ContextRequests(); published_context = dict(status='unavailable')
    stall = StallMonitor(stall_seconds=stall_seconds, grace_seconds=stall_grace_seconds)
    from .turn_input import Inbox
    inputs = TurnInputs(Inbox(os.environ['SCID_TURN_INPUT']), lambda value: publish(value)) if os.environ.get('SCID_TURN_INPUT') else None
    try:
        if session is None:
            if _header_line(path) is not None: raise TransportFault('session_not_fresh')
        else:
            from .pi_sessions import load_resume_original
            if (not isinstance(session, dict) or session.get('path') != path
                    or session.get('profile') != dict(model=provider + '/' + model,
                        reasoning_effort=thinking, service_tier=None)):
                raise TransportFault('resume_model_or_path_changed')
            original = load_resume_original(session, Path.cwd(), session.get('home'), resource_mode=mode)
        # The namespace launch owner acquired and admitted current settings.
        # This consumer never rereads them or substitutes an offline-only grant.
        # The exact policy was validated before argv parsing or Popen.
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as error:
        emit(fault_event(error)); return 1
    binding = Binding(provider, model, thinking, path, prompt,
        expected_session=session['thread_id'] if session is not None else None, resources=resources,
        observation=observation, resource_mode=mode)
    process = popen(child, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    failed = emitted_header = closing = stdout_eof = stall_aborted = False
    invalid_settlement = prompt_submitted = False
    stdin_written = 0
    prompt_start_byte = None
    buffered = []
    framing = LFRecords()
    pending = framing.pending
    outgoing = bytearray()
    deadline = clock() + HANDSHAKE_SECONDS
    context_deadline = None

    def fault(error=None):
        nonlocal failed
        if not failed:
            emit(fault_event(error))
            for event in buffered:
                if event['type'] in ACCOUNTING_EVENTS: emit(event)
            buffered.clear()
        failed = True

    def publish(event):
        if emitted_header: emit(event); return
        buffered.append(event)

    def publish_context():
        nonlocal published_context
        if context.value != published_context:
            publish(dict(type=CONTEXT_EVENT, context=dict(context.value)))
            published_context = dict(context.value)

    def send(command):
        nonlocal outgoing, context_deadline, prompt_start_byte
        if command is not None and not stdout_eof:
            if command['type'] == 'get_session_stats': context_deadline = clock() + CONTEXT_SECONDS
            if command['type'] == 'prompt' and prompt_start_byte is None:
                prompt_start_byte = stdin_written + len(outgoing)
            outgoing.extend((json.dumps(command, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
            if len(outgoing) > REQUEST_BYTES + LINE_BYTES: raise TransportFault('rpc_write_limit')

    def write_stdin(limit=65536):
        nonlocal stdin_written, prompt_submitted
        count = os.write(process.stdin.fileno(), outgoing[:limit])
        if count > 0:
            del outgoing[:count]
            stdin_written += count
            if prompt_start_byte is not None and stdin_written > prompt_start_byte:
                prompt_submitted = True
        return count

    def flush_stdin():
        if stdout_eof or not outgoing:
            return
        try:
            while outgoing:
                if write_stdin(65536) <= 0:
                    break
        except (BlockingIOError, BrokenPipeError, OSError):
            pass

    def header(*, final=False):
        nonlocal emitted_header
        if binding.session_id is None or emitted_header and not final: return
        line = _header_line(path)
        if line is None or not line.endswith(b'\n'):
            if final: raise TransportFault('session_header_incomplete')
            return
        value = validate_header(line, binding.session_id, Path.cwd())
        if emitted_header:return
        emit(value)
        emitted_header = True
        for event in buffered: emit(event)
        buffered.clear()

    try:
        os.set_blocking(process.stdin.fileno(), False); os.set_blocking(process.stdout.fileno(), False)
        send(binding.start())
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stdin, selectors.EVENT_WRITE)
            while selector.get_map() or process.poll() is None:
                if context_deadline is not None and clock() >= context_deadline and not failed:
                    context.expire(); context_deadline = None; publish_context()
                if deadline is not None and clock() >= deadline: raise TransportFault('rpc_metadata_or_shutdown_timeout')
                if (stall.stall_requested_at is not None and stall.check(clock(), accepted=binding.accepted,
                        settled=binding.settled, failed=failed, closing=closing,
                        session_id=binding.session_id) == 'abort'):
                    stall_aborted = True; break
                wait_timeout = stall.wait_timeout(clock(), default=.1, active=not closing and binding.settled is None)
                ready = selector.select(wait_timeout)
                if (stall.stall_requested_at is not None and stall.check(clock(), accepted=binding.accepted,
                        settled=binding.settled, failed=failed, closing=closing,
                        session_id=binding.session_id) == 'abort'):
                    stall_aborted = True; break
                for key, _ in ready:
                    if key.fileobj is process.stdin:
                        if stdout_eof: continue
                        try: write_stdin(65536)
                        except BlockingIOError: continue
                        if not outgoing: selector.unregister(process.stdin)
                        continue
                    try: chunk = os.read(process.stdout.fileno(), 65536)
                    except BlockingIOError: continue
                    if not chunk:
                        stdout_eof = True; selector.unregister(process.stdout)
                        context.stop(); context_deadline = None; outgoing.clear()
                        if process.stdin in [item.fileobj for item in selector.get_map().values()]: selector.unregister(process.stdin)
                        if stall.stalled and not binding.idle and not failed:
                            stall_aborted = True; break
                        if pending: fault(TransportFault('incomplete_rpc_record'))
                        if not binding.idle: fault()
                        continue
                    for line in framing.feed(chunk):
                        value = None; retained = False
                        try:
                            value = record(line)
                            if value['type'] == 'agent_end':
                                # SDK 1.5 repeats every new message here. Individual
                                # originals/session bytes are already retained; only
                                # willRetry is consumed from this lifecycle event.
                                value = {key: value[key] for key in ('type', 'willRetry') if key in value}
                            if failed:
                                if value['type'] in ACCOUNTING_EVENTS: emit(value)
                                continue
                            if value['type'] == 'response':
                                if value.get('id') in STALL_COMMAND_IDS:
                                    if value.get('id') == 'stall-clear-queue' and value.get('success') is True:
                                        binding.queued_steering.clear()
                                elif inputs is not None and inputs.response(value, binding):
                                    pass
                                elif context.response(value, binding.session_id, path, time.time()):
                                    if context.pending is None: context_deadline = None
                                    publish_context()
                                else:
                                    was_accepted = binding.accepted
                                    command = binding.response(value)
                                    if binding.accepted and not was_accepted:
                                        prompt_submitted = True
                                        stall.start(clock())
                                    if command is not None and command['type'] == 'prompt':
                                        deadline = clock() + HANDSHAKE_SECONDS
                                        if original is not None:
                                            from .pi_sessions import recheck_prefix
                                            # The SDK owns mutable context. Recheck stable
                                            # identity after its exact idle/profile handshake.
                                            recheck_prefix(original, phase='native_setup')
                                        if binding.observer_bound:
                                            publish(binding.observer_start)
                                        publish(dict(type='pi.session_bound', thread_id=binding.session_id,
                                            path=path, workspace=str(Path.cwd()),
                                            profile=dict(model=provider + '/' + model,
                                                reasoning_effort=thinking, service_tier=None)))
                                    send(command)
                                    if binding.idle: context.stop(); context_deadline = None
                                header()
                            elif value['type'] == 'extension_ui_request':
                                frame = observation_start_frame(value)
                                if frame is not None:
                                    binding.event(frame)
                                elif value.get('method') in {'select', 'confirm', 'input', 'editor'}:
                                    send(dict(type='extension_ui_response', id=value.get('id'), cancelled=True))
                            else:
                                from .pi_observation import START
                                if value['type'] == START: raise TransportFault('pi_observer_start_invalid')
                                if value['type'] == 'agent_settled' and not stall.stalled:
                                    send(context.request(enabled=binding.prompt_sent))
                                send(binding.event(value))
                                stall.observe(value, clock())
                                context.boundary(value); publish_context(); header()
                                from .pi_observation import START
                                if value['type'] not in {'agent_settled', START}:
                                    retained = True; publish(value)
                            if binding.prompt_sent and not closing:
                                if binding.settled is not None:
                                    deadline = deadline or clock() + HANDSHAKE_SECONDS
                                elif binding.accepted:
                                    deadline = None
                                else:
                                    deadline = deadline or clock() + HANDSHAKE_SECONDS
                        except (ValueError, TypeError, UnicodeError, RecursionError) as error:
                            if isinstance(error, TransportFault) and error.args == ('invalid_settlement_status',):
                                invalid_settlement = True
                            fault(error)
                            if not retained and value is not None and value['type'] in ACCOUNTING_EVENTS: emit(value)
                    if not failed and not stall.stalled:
                        send(context.request(enabled=binding.prompt_sent and binding.settled is None))
                if stall_aborted:
                    break
                if not failed and not closing:
                    action = stall.check(clock(), accepted=binding.accepted, settled=binding.settled,
                        failed=failed, closing=closing, session_id=binding.session_id)
                    if action == 'interrupt':
                        if binding.queued_steering or inputs is not None and (inputs.pending or inputs.accepted):
                            send(dict(id='stall-clear-queue', type='clear_queue'))
                        if stall.retrying:
                            send(dict(id='stall-abort-retry', type='abort_retry'))
                        send(dict(id='stall-abort', type='abort'))
                        flush_stdin()
                    elif action == 'abort':
                        stall_aborted = True; break
                if not failed and not emitted_header: header()
                if inputs is not None and not failed and not closing and not stall.stalled:
                    for command in inputs.commands(binding): send(command)
                if outgoing and not closing and process.stdin not in [key.fileobj for key in selector.get_map().values()]:
                    selector.register(process.stdin, selectors.EVENT_WRITE)
                if (binding.idle and not binding.pending or failed) and not closing:
                    closing = True
                    if process.stdin in [key.fileobj for key in selector.get_map().values()]: selector.unregister(process.stdin)
                    process.stdin.close()
                    deadline = clock() + SHUTDOWN_SECONDS
            if stall_aborted:
                if not emitted_header:
                    try: header()
                    except (OSError, ValueError, TypeError, UnicodeError, RecursionError): pass
                emit(_stall_diagnostic('event_stream', 'native_turn_stalled', 'unknown',
                    thread_bound=binding.session_id is not None, turn_bound=binding.accepted))
                emit(_stall_error_event())
                print('Pi RPC transport diagnostic: native_turn_stalled', file=sys.stderr)
                return 1
            process.wait(timeout=SHUTDOWN_SECONDS)
        header(final=True)
        if not emitted_header or failed: raise TransportFault('unverified_rpc_transport')
        settled = binding.finish(process.returncode)
        if stall.stalled and not stall.completed_cleanly(settled):
            aborted = settled.get('aborted') if isinstance(settled, dict) else None
            if type(aborted) is not bool:
                emit(_stall_diagnostic('turn_completion', 'terminal_status_unavailable', 'unknown',
                    thread_bound=True, turn_bound=True))
                emit(settled)
                return 1
            if stall.saw_quota_error or (aborted is False and (
                    stall.turn_error or stall.last_assistant_stop_reason == 'length')):
                emit(_stall_diagnostic('turn_completion', 'native_execution_stopped', 'terminal',
                    thread_bound=True, turn_bound=True))
                emit(settled)
                return 1
            if aborted is False and stall.last_assistant_stop_reason != 'aborted':
                emit(_stall_diagnostic('turn_completion', 'terminal_status_unavailable', 'unknown',
                    thread_bound=True, turn_bound=True))
                emit(settled)
                return 1
            emit(_stall_diagnostic('turn_completion', 'native_turn_stalled', 'terminal',
                thread_bound=True, turn_bound=True))
            emit(_stall_error_event())
            emit(settled)
            print('Pi RPC transport diagnostic: native_turn_stalled', file=sys.stderr)
            return 1
        emit(settled)
        if binding.observer_bound:
            # Bridge-owned receipt, never accepted from native stdout. Inventory
            # and startup were accepted before prompt; idle, LF/EOF drain and
            # actual clean child exit have now all been observed, not predicted.
            import hashlib
            from .pi_observation import command_proof
            receipt = dict(type=CONTROLLED_EXIT, version=1, argv=child,
                session_id=binding.session_id, path=path, workspace=str(Path.cwd()),
                profile=dict(model=provider + '/' + model, reasoning_effort=thinking, service_tier=None),
                resource_policy=runtime_policy, resources=list(resources),
                observer_start=binding.observer_start, observer_command=command_proof(observation['extension']),
                prompt_sha256=hashlib.sha256(prompt.encode('utf-8')).hexdigest(), disposition='started',
                settled=settled, idle=True, stdin_closed=process.stdin.closed,
                stdout_eof=stdout_eof, drained=not pending and not outgoing,
                pending_commands=len(binding.pending), returncode=process.returncode)
            if inputs is not None and inputs.accepted: receipt['turn_inputs'] = inputs.accepted
            emit(receipt)
        return 0
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, subprocess.TimeoutExpired) as error:
        fault(error)
        if invalid_settlement:
            emit(_stall_diagnostic(
                'turn_completion' if prompt_submitted else 'rpc_response',
                'terminal_status_unavailable',
                'unknown' if prompt_submitted else 'not_submitted',
                thread_bound=binding.session_id is not None, turn_bound=binding.accepted))
        elif stall.stalled:
            emit(_stall_diagnostic('event_stream', 'native_turn_stalled', 'unknown',
                thread_bound=binding.session_id is not None, turn_bound=binding.accepted))
        elif prompt_submitted:
            emit(_stall_diagnostic(
                'turn_response' if not binding.accepted else 'event_stream',
                'rpc_response_unavailable' if not binding.accepted else 'native_terminal_unreported',
                'unknown',
                thread_bound=binding.session_id is not None, turn_bound=binding.accepted))
        else:
            emit(_stall_diagnostic(
                'rpc_response' if binding.session_id is not None else 'initialization_response',
                'native_io_error' if isinstance(error, OSError) else 'launch_binding_mismatch',
                'not_submitted',
                thread_bound=binding.session_id is not None, turn_bound=False))
        return 1
    finally:
        if inputs is not None: inputs.finish()
        if not process.stdin.closed: process.stdin.close()
        if process.poll() is None:
            process.terminate()
            try: process.wait(timeout=SHUTDOWN_SECONDS)
            except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=SHUTDOWN_SECONDS)
        process.stdout.close()


def shell_path(agent):
    """Keep the task's exp alias first and let Pi's Bash inherit the framework Python."""
    from .experiment_client import venv_root
    from .shared_input_views import EXPERIMENT_BIN

    path = os.environ.get('PATH', os.defpath)
    root = venv_root()
    if root is None and sys.platform != 'darwin':
        return path
    paths = path.split(os.pathsep)
    if root is not None:
        index = 1 if paths[0] == str(Path.cwd() / EXPERIMENT_BIN) else 0
        paths.insert(index, str(root / 'bin'))
    # Pi prepends its own bin to Bash's PATH unless it's already present.
    paths.append(str(agent / 'bin'))
    return os.pathsep.join(dict.fromkeys(paths))


def _launch(child, **options):
    if sys.platform == 'darwin':
        from .mac_pi_host import launch
        return launch(child, **options)
    from .pi_namespace import agent_directory
    env = dict(os.environ, PATH=shell_path(agent_directory()))
    return subprocess.Popen(child, env=env, **options)


def main(argv=None):
    def emit(value):
        sys.stdout.buffer.write((json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
        sys.stdout.buffer.flush()
    try:
        prompt = sys.stdin.buffer.read(REQUEST_BYTES + 1)
        if len(prompt) > REQUEST_BYTES: raise TransportFault('request_limit')
        args = sys.argv[1:] if argv is None else argv
        return run(args, prompt.decode('utf-8'), emit, popen=_launch)
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as error:
        emit(fault_event(error)); return 1


if __name__ == '__main__': raise SystemExit(main())
