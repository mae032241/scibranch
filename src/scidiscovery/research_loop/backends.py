"""Native agent adapters. Execution, budgets and scientific verdicts stay in control.

The protocol adapter runs exact operator argv, reads one JSON request from stdin,
and accepts JSONL ``session``, ``usage``, ``result`` and ``completed`` events.
Usage is cumulative for this invocation; absent counters remain unknown. A result
event contains ``result`` (the scientific JSON object). Completion is explicit.
This transport does not attest complete authorship or implement session resume.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import json
import hashlib
import copy
import shutil
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from .native_usage import BasicObservation, MetadataUnavailable, SessionUsage, tokens, transport_diagnostic

DEFAULT_BACKEND = 'codex'

_CODEX_EXPERIMENT_DIRECT_ONLY = 'features.code_mode.direct_only_tool_namespaces=["mcp__scid_experiment"]'

JSON_RESPONSE_INSTRUCTION = 'Return only one JSON object as your final response, with no Markdown fences or surrounding prose.'


def _preflight_reason(error):
    from scidiscovery.plugin_runtime.diagnostics import redact
    if isinstance(error, subprocess.TimeoutExpired):
        unit = 'second' if error.timeout == 1 else 'seconds'
        return f'Native inventory timed out after {error.timeout} {unit}'
    if isinstance(error, OSError) and error.errno is not None:
        return f'[Errno {error.errno}] {os.strerror(error.errno)}'
    reason = str(error).partition('; stderr=')[0].partition(' RPC error: ')[0]
    return redact(' '.join(reason.splitlines()))[:1024]


class MetadataPreflightError(MetadataUnavailable):
    """A metadata-only request failed before any thread or turn could start."""

    def __init__(self, error, operation):
        self.code = type(error).__name__
        self.session_cleanup_pid = getattr(error, 'session_cleanup_pid', None)
        super().__init__(f'Codex {operation} preflight: {_preflight_reason(error)}')


class Backend(ABC):
    """Complete provider boundary for one accepted native invocation.

    Host clocks, scientific decisions and experiment executors remain outside
    this interface. Unsupported interactions return explicit capability facts
    or raise before submission; optional telemetry remains unknown.
    Rendering and retained authorship methods are stateless class-dispatched
    hooks; invocation state remains on the instance methods.
    """
    def experiment_tool_path(self, args, path, *, launcher=None, review_probe=False, extract_probe=False):
        """Providers normally pass the launch owner's environment to tools."""
        return args

    def experiment_tool(self):
        """Optional blocking transport; it adds no scientific operation."""
        return None

    def output_repair_experiment_tool(self, args, *, workspace_shell=None, review_probe=False, extract_probe=False):
        """Retain an original tool's metadata without an execution client."""
        return args

    def subagent_capability(self):
        """Optional native capability; older providers remain unsupported."""
        return dict(status='unsupported', reason='native_subagents_unsupported')

    def begin_turn_input(self, root, job, work, attempt, *, task_ref, base):
        """Optional input into an existing native turn; never start another call."""
        return None

    def poll_turn_input(self, context, *, thread=None, turn=None, event=None):
        from . import turn_input
        try:
            return turn_input.poll(context, thread=thread, turn=turn, event=event)
        except turn_input.QueueArtifactError:
            return turn_input.disable(context)

    def retire_turn_input(self, context):
        from . import turn_input
        try:
            return turn_input.retire(context)
        except turn_input.QueueArtifactError:
            return turn_input.disable(context)

    def end_turn_input(self, context):
        from . import turn_input
        return turn_input.end(context)

    @staticmethod
    def resume_policy_defaults():
        """Pure provider grammar; launcher qualification remains a preparation check."""
        return None

    @classmethod
    def model_catalog_context(cls, *, launcher=None, native=None, base=None):
        """Optional edit-time metadata context, independent of invocation state."""
        return dict(launcher=cls.default_launcher() if launcher is None else launcher,
            native=native, base=str(Path(base or Path.cwd()).expanduser().resolve()))

    @classmethod
    def model_catalog(cls, context):
        """Read-only suggestions; unsupported providers retain exact text entry."""
        from .model_catalog import unavailable
        return unavailable('此后端不提供模型目录；请填写精确模型 ID。')

    @property
    @abstractmethod
    def name(self): ...
    @property
    @abstractmethod
    def standard(self): ...
    @property
    @abstractmethod
    def supports_resume(self): ...
    @property
    @abstractmethod
    def complete_authorship(self): ...
    @property
    @abstractmethod
    def instruction_transport(self): ...
    @abstractmethod
    def launch(self, profile, work, pending, schema, instruction): ...
    @abstractmethod
    def bind_attempt(self, home, work, session=None): ...
    @abstractmethod
    def load_launch_facts(self, root, job, work, *, home, args, context, selected_code, source_facts, policy): ...
    @abstractmethod
    def wrap_launch(self, args, view_facts): ...
    @abstractmethod
    def combine_failures(self, failures, *, completed_before=None): ...
    @abstractmethod
    def resume(self, args, profile, work, pending, schema, session): ...
    @abstractmethod
    def request(self, prompt, **context): ...
    @abstractmethod
    def meter(self, home, work, session=None, *, context_state=None):
        """Return a provider-owned opaque collector; control must not inspect its attributes."""
        ...
    @staticmethod
    def project_transport_diagnostic(value):
        selected = transport_diagnostic(value.get('diagnostic'))
        return dict(transport_diagnostic=selected) if selected is not None else None

    @abstractmethod
    def event(self, value):
        """Normalize owned protocol facts, optionally including ``progress``.

        Progress is bounded lifecycle metadata only: phase, state and observed
        identities. Its absence is unknown, not evidence of a stalled model or
        tool. It grants no idle-interrupt capability or timeout policy.
        """
        ...
    @abstractmethod
    def public_events(self, value): ...
    @abstractmethod
    def identity(self, meter, session): ...
    @abstractmethod
    def transport_args(self, args): ...
    @abstractmethod
    def event_selector(self,*,source): ...
    @abstractmethod
    def for_job(self, job): ...
    @abstractmethod
    def apply_home(self, env, home, *, isolated): ...
    @abstractmethod
    def actual_home(self, env, work, home, *, isolated): ...
    @abstractmethod
    def initial_notice(self, namespace_launcher): ...
    @abstractmethod
    def stage_notice(self, work): ...
    @abstractmethod
    def prepare_launch(self, args, work, attempt, env, view_facts, context, *, diagnostic=None): ...
    @abstractmethod
    def configure_observation(self, meter, work, attempt, thread, channel, *, required): ...
    def bind_metadata_callback(self, meter, callback):
        """Optional source seam: parent publication precedes native receipt ack.

        Adapters without synchronous metadata delivery retain their existing
        poll behavior without inspecting or mutating the opaque collector.
        This does not grant execution authority to a helper.
        """
        return None

    @abstractmethod
    def finish_observation(self, meter, *, required): ...
    @abstractmethod
    def terminal_usage(self, event, meter): ...
    @abstractmethod
    def retain_terminal(self, meter, observation, terminal): ...
    @abstractmethod
    def recovery_capability(self, kind): ...
    def retain_participant_evidence(self, outcome, intent, process):
        """Native owner supplies final attempt facts once; no acquisition fallback."""
        return None

    @staticmethod
    def validate_participant_process(outcome, process):
        """Provider-specific retained writer binding, from already loaded facts."""
        return None

    def acquire_participant_session(self, outcome, intent, workspace):
        """Acquire provider proof at the owner boundary from supplied originals.

        Unsupported providers must not borrow another provider's session/header
        format. Retained validation uses validate_participant_proof, never this
        live acquisition hook.
        """
        raise ValueError('Native authorship acquisition unsupported')

    @staticmethod
    def validate_participant_header(header_bytes, outcome, workspace):
        """Pure retained header semantics; unsupported formats stay unsupported."""
        raise ValueError('Native authorship header proof unsupported')

    @staticmethod
    def validate_participant_proof(row, metadata, outcome, intent, workspace):
        """Pure retained provider semantics; no reads or filesystem probes."""
        raise ValueError('Native authorship proof unsupported')

    @staticmethod
    @abstractmethod
    def authorship_scope(binding): ...
    @staticmethod
    @abstractmethod
    def validate_participant_event(event, outcome, intent, workspace): ...
    @staticmethod
    @abstractmethod
    def authorship_proof_kind(binding): ...
    @abstractmethod
    def prepare_execution(self, root, step, record, work, home, args, *, resume_position, job, intent, settings,
                          source_facts, selected_code, material_sources): ...
    @abstractmethod
    def validate_resume_session(self, session, workspace, home): ...
    @abstractmethod
    def format_rejection(self, event): ...
    @abstractmethod
    def format_observation(self, event): ...
    @abstractmethod
    def validate_session_event(self, event, thread, *, session=None): ...
    @abstractmethod
    def validate_configuration(self, options): ...
    @classmethod
    @abstractmethod
    def validate_declaration(cls, settings):
        """Pure early veto of explicit declarations, before preparation effects."""
        ...
    @abstractmethod
    def validate_preparation(self, settings):
        """Pure admission of the owner's complete, normalized prepared settings."""
        ...
    @abstractmethod
    def permissions(self, settings): ...
    @abstractmethod
    def launcher_contract(self, launcher, *, retained): ...
    @abstractmethod
    def project_skills(self, root, settings, job): ...
    @abstractmethod
    def namespace_launcher(self, settings): ...
    @abstractmethod
    def validate_profile(self, profile): ...
    @abstractmethod
    def observation_capability(self, fact): ...
    @abstractmethod
    def observe(self, meter, event): ...
    @abstractmethod
    def snapshot_observation(self, meter):
        """Expose public observation facts from the opaque collector.

        Control consumes turn identity through ``turn_id`` here. An absent or
        None value remains unbound and does not authorize original-call replay.
        """
        ...
    @abstractmethod
    def poll_observation(self, meter): ...
    @abstractmethod
    def observation_fault(self, meter): ...
    @staticmethod
    @abstractmethod
    def response_guidance(schema): ...
    @staticmethod
    @abstractmethod
    def compose_instructions(prompt, instruction, transport): ...
    @abstractmethod
    def terminal_message(self, event): ...
    @abstractmethod
    def terminal_binding(self, event): ...
    @abstractmethod
    def terminal_reconciliation_candidate(self, outcome): ...
    @abstractmethod
    def acquire_terminal_evidence(self, record, outcome, *, output_path=None): ...
    @abstractmethod
    def reconcile_terminal(self, outcome, *, meter, evidence, original_record): ...
    @abstractmethod
    def terminal_failure_evidence(self, failures): ...
    @property
    @abstractmethod
    def schema_transport(self): ...
    @property
    @abstractmethod
    def active_schema_transport(self): ...
    @property
    @abstractmethod
    def terminal_source(self): ...
    @property
    @abstractmethod
    def supports_native_schema_flag(self): ...
    @staticmethod
    @abstractmethod
    def default_launcher(): ...
    @staticmethod
    @abstractmethod
    def profile_defaults(): ...
    @staticmethod
    @abstractmethod
    def declaration_options(options, *, base): ...
    @abstractmethod
    def public_options(self, options): ...
    @staticmethod
    @abstractmethod
    def configuration_fields(): ...
    @classmethod
    @abstractmethod
    def readonly_capability(cls, settings): ...
    @abstractmethod
    def launch_readonly(self, profile, work, pending, schema, instruction): ...
    @abstractmethod
    def acquire_response_file(self, pending, *, max_bytes): ...
    @staticmethod
    @abstractmethod
    def default_home(): ...
    @abstractmethod
    def default_resume_policy(self): ...
    @abstractmethod
    def validate_resume_policy(self, value): ...
    @abstractmethod
    def project_policy(self, settings): ...
    @abstractmethod
    def default_experiment_mode(self): ...
    @abstractmethod
    def skill_loading_contract(self, launcher, *, retained=None): ...


def _native_options(supplied):
    supplied = {} if supplied is None else supplied
    if not isinstance(supplied, dict) or set(supplied)-{'workspace','network','web','subagents','sandbox_workspace_write','features'}:
        raise ValueError('Unsupported native agent option')
    options = dict(workspace='workspace-write', network=False, web='disabled', subagents=False)
    options.update(supplied)
    if not isinstance(options['workspace'],str) or options['workspace'] not in {'read-only','workspace-write','danger-full-access'}:
        raise ValueError('Unsupported native workspace permission mode')
    if type(options['network']) is not bool or type(options['subagents']) is not bool:
        raise ValueError('Native network and subagents declarations must be booleans')
    if not isinstance(options['web'],str) or options['web'] not in {'disabled','cached','live'}:
        raise ValueError('Native web must be disabled, cached or live')
    sandbox = options.get('sandbox_workspace_write', {})
    if (not isinstance(sandbox, dict) or set(sandbox)-{'writable_roots','network_access','exclude_tmpdir_env_var','exclude_slash_tmp'}
            or any(type(item) is not bool for key,item in sandbox.items() if key!='writable_roots')
            or ('writable_roots' in sandbox and (not isinstance(sandbox['writable_roots'],list)
                or any(not isinstance(p,str) or not Path(p).is_absolute() for p in sandbox['writable_roots'])))):
        raise ValueError('Unsupported native workspace configuration')
    if 'network_access' in sandbox and sandbox['network_access'] != options['network']:
        raise ValueError('Conflicting native network declarations')
    features = options.get('features', {})
    if not isinstance(features,dict) or set(features)-{'fast_mode'} or any(type(v) is not bool for v in features.values()):
        raise ValueError('Unsupported native feature declaration')
    return options


def configuration(backend='codex', launcher=None, native_options=None, *, existing=None):
    if not isinstance(backend,str) or backend not in _PROVIDERS:
        raise ValueError('Unsupported native backend')
    if launcher is None:
        launcher = provider(backend).default_launcher()
    if (not isinstance(launcher, (list, tuple)) or not launcher
            or any(not isinstance(item, str) or not item or '\0' in item for item in launcher)):
        raise ValueError('Native launcher must be a nonempty argv')
    options = provider(backend).validate_configuration(native_options)
    frozen = dict(native_backend=backend, native_launcher_argv=list(launcher),
                  native_options=options if native_options is not None else None)
    frozen['native_permissions'] = permission_summary(frozen)
    # Carry frozen provider capabilities through revisions/forks, including a
    # permission or launcher edit. A fresh declaration has no retained facts.
    retained_capabilities = ((existing or {}).get('native_capabilities')
        if existing is not None and existing.get('native_backend', DEFAULT_BACKEND) == backend else None)
    adapter = selected(dict(frozen, **(dict(native_capabilities=retained_capabilities)
        if retained_capabilities is not None else {})))
    retained=(existing or {}).get('native_capabilities',{}).get('native_launcher_contract',...)
    if existing is not None and retained is ...:
        raise ValueError('Frozen native namespace launcher contract is missing')
    namespace=adapter.launcher_contract(list(launcher),retained=retained)
    # Existing attempts still need their exact owner and the native runner's
    # pre-submission receipt when its readonly capability check fails.
    if namespace is not None and sys.platform == 'darwin':
        raise ValueError('Registered final namespace launchers require Linux readonly mounts, unavailable on macOS')
    frozen['native_capabilities'] = dict(native_launcher_contract=namespace,response_schema_transport=adapter.schema_transport,
        session_resume=adapter.supports_resume, complete_native_authorship=adapter.complete_authorship)
    return frozen


def permission_summary(settings):
    """Distinguish desired options from the access policy actually selected.

    These are native policy declarations, not a same-user security boundary or
    a promise that a tool, network destination or helper is available.
    """
    return selected(settings).permissions(settings)


def _codex_permissions(settings, *, research=True):
    options = settings.get('native_options')
    fields = ('workspace','network','web','subagents')
    requested = {key:options[key] for key in fields} if options is not None else {}
    launcher = settings['native_launcher_argv']
    native = len(launcher)==1 and Path(launcher[0]).name=='codex'
    if not native:
        return dict(requested=requested,effective=dict.fromkeys(fields,'unknown'),
                    enforcement=dict.fromkeys(fields,'hint_only'),
                    limitations=['The launcher owns access controls; declarations do not establish isolation.'])
    if options is None:
        return dict(requested=requested,effective=dict.fromkeys(fields,'unknown'),
                    enforcement=dict.fromkeys(fields,'inherited_native_configuration'),
                    limitations=['This retained instance has no frozen framework permission declaration.'])
    mode = options['workspace']
    mac_profile = research and sys.platform == 'darwin'
    extra_writes = options.get('sandbox_workspace_write', {}).get('writable_roots')
    if mac_profile and (mode == 'danger-full-access' or mode == 'read-only' and (options['network'] or extra_writes)):
        return dict(requested=requested, effective=dict.fromkeys(fields, None),
                    enforcement=dict.fromkeys(fields, 'unsupported'),
                    limitations=['The macOS Codex research profile cannot launch with these permissions.'])
    network = True if mode=='danger-full-access' else False if mode=='read-only' else options['network']
    effective = dict(requested,network=network)
    enforcement = dict(workspace='unrestricted' if mode=='danger-full-access' else 'native_sandbox',
                       network='unsupported' if mode=='danger-full-access' else 'native_sandbox',
                       web='native_configuration',subagents='native_configuration')
    limitations = []
    if mac_profile:
        limitations.append('macOS Codex research tasks use a per-task profile without implicit temporary directory writes.')
        if mode == 'read-only':
            limitations.append('Managed experiments require a writable macOS task workspace.')
    if mode=='danger-full-access':
        limitations.append('danger-full-access provides no filesystem or network sandbox.')
        if not options['network']:
            limitations.append('The requested offline setting is not enforced in danger-full-access mode.')
    if mode=='read-only' and options['network']:
        limitations.append('The workspace-write network option does not enable networking in read-only mode.')
    return dict(requested=requested,effective=effective,enforcement=enforcement,limitations=limitations)


def role_settings(settings, role=None, *, job=None):
    """Overlay one role's frozen backend configuration when per-role backends are declared."""
    effective_role = role if role is not None else (job.get('role') if isinstance(job, dict) else None)
    overrides = settings.get('role_backends') if isinstance(settings, dict) else None
    if effective_role is None or not isinstance(overrides, dict) or effective_role not in overrides:
        return settings
    scoped = {**settings, **overrides[effective_role]}
    scoped['_global_native_backend'] = settings.get('_global_native_backend', settings.get('native_backend', DEFAULT_BACKEND))
    if '_global_profile_defaults' in settings:
        scoped['_global_profile_defaults'] = settings['_global_profile_defaults']
    elif 'model' in settings:
        scoped['_global_profile_defaults'] = {
            'model': settings['model'],
            'reasoning_effort': settings.get('reasoning_effort'),
            'service_tier': settings.get('service_tier'),
        }
    if 'native_launcher_argv' in settings:
        scoped['_global_native_launcher_argv'] = settings.get('_global_native_launcher_argv', settings['native_launcher_argv'])
    role_row = (settings.get('role_profiles') or {}).get(effective_role)
    if isinstance(role_row, dict) and 'model' in role_row:
        scoped['model'] = role_row['model']
        scoped['reasoning_effort'] = role_row.get('reasoning_effort')
        scoped['service_tier'] = role_row.get('service_tier')
    return scoped


def role_configurations(base_settings, normalized_profiles, *, existing=None):
    """Freeze per-role backend configurations only for roles declaring backend overrides."""
    if not normalized_profiles:
        return {}
    base_backend = base_settings.get('native_backend', DEFAULT_BACKEND)
    base_opts = base_settings.get('native_options')
    permission_keys = ('workspace', 'network', 'web', 'subagents')
    base_perms = ({key: base_opts[key] for key in permission_keys if key in base_opts}
                  if isinstance(base_opts, dict) else {})
    base_extra = ({key: value for key, value in base_opts.items() if key not in permission_keys}
                  if isinstance(base_opts, dict) else {})
    existing_roles = (existing.get('role_backends') or {}) if isinstance(existing, dict) else {}
    result = {}
    for role, row in normalized_profiles.items():
        if not any(key in row for key in ('backend', 'launcher', 'native', 'permissions')):
            continue
        role_backend = row.get('backend', base_backend)
        same_backend = role_backend == base_backend
        role_launcher = row.get('launcher')
        if role_launcher is None:
            role_launcher = (base_settings['native_launcher_argv'] if same_backend
                             else provider(role_backend).default_launcher())
        role_perms = {**base_perms, **(row.get('permissions') or {})}
        if 'subagents' in row:
            role_perms['subagents'] = row['subagents']
        role_extra = ({**base_extra, **(row.get('native') or {})} if same_backend
                      else dict(row.get('native') or {}))
        role_opts = (None if same_backend and base_opts is None and 'native' not in row and 'permissions' not in row
                     else {**role_extra, **role_perms})
        existing_role = existing_roles.get(role)
        if existing_role is None and isinstance(existing, dict) and same_backend:
            existing_role = existing
        result[role] = configuration(role_backend, role_launcher, role_opts, existing=existing_role)
    return result


def selected(settings, *, schema_transport=None, role=None, job=None):
    scoped = role_settings(settings, role=role, job=job)
    backend=scoped.get('native_backend','codex')
    try:selected_provider=provider(backend)
    except ValueError as error:raise ValueError('Unsupported frozen native backend') from error
    return selected_provider(scoped,schema_transport=schema_transport)


def _toml(value):
    if isinstance(value,dict):
        return '{'+','.join(_toml(k)+'='+_toml(v) for k,v in value.items())+'}'
    if isinstance(value,(list,tuple)):
        return '['+','.join(_toml(item) for item in value)+']'
    # JSON's ASCII-only form emits surrogate pairs, which TOML rejects.
    return json.dumps(value, ensure_ascii=False).replace('\x7f', '\\u007f')


def _usage(value):
    return tokens(dict(cached_input_tokens=0, **value)) if isinstance(value,dict) and 'cached_input_tokens' not in value else tokens(value)


def _observe_meter(meter,event):
    if 'session' in event: meter.bind_thread(event['session'])
    if 'live_usage' in event: meter.observe(event['live_usage'])
    if 'turn' in event: meter.bind_turn(event['turn'])
    if event.get('compaction'): meter.invalidate_context(freshness_boundary=True)
    if 'native_call' in event: meter.observe_call(event['native_call'])
    if 'context' in event:
        meter.poll()
        meter.observe_context(event['context'])


class CodexEvents:
    """Select native tagged controls and compact public messages at their header.

    Command/tool bodies stay only in the original byte log. This selector never
    decodes, validates or searches their JSON. Native exec's tagged root and item
    headers are the producer contract; unrecognized controls confer no facts.
    """
    HEADER_BYTES = 512
    VIEW_BYTES = 65536
    _string = rb'"(?:[^"\\]|\\.)*"'
    _root = re.compile(rb'^\s*\{\s*"type"\s*:\s*"([a-z_.]+)"')
    _message = re.compile(rb'^\s*\{\s*"type"\s*:\s*"item\.completed"\s*,\s*"item"\s*:\s*\{\s*'
        rb'(?:"id"\s*:\s*' + _string + rb'\s*,\s*)?"type"\s*:\s*"agent_message"')

    def __init__(self):
        self.pending = b''
        self.selected = None
        self.kind = None
        self.nonempty=False

    def feed(self, data, *, final=False):
        events = []
        if final and (self.pending or self.selected is not None or self.kind):
            data += b'\n'
        for part in data.splitlines(keepends=True):
            complete = part.endswith(b'\n')
            if not self.nonempty and part.lstrip(b' \r\n\t'):self.nonempty=True
            if self.selected is not False:
                allowance = self.VIEW_BYTES if self.selected else self.HEADER_BYTES
                taken = min(len(part), max(0, allowance + 1 - len(self.pending)))
                self.pending += part[:taken]
                if self.selected is None:
                    root = self._root.match(self.pending)
                    if root:
                        self.kind = root[1].decode('ascii')
                        if self.kind.startswith('item.'):
                            if self._message.match(self.pending):
                                self.selected = True
                            elif len(self.pending) > self.HEADER_BYTES or complete:
                                self.selected = False
                        else:
                            self.selected = self.kind in {'thread.started', 'thread.observed', 'turn.completed',
                            'turn.failed', 'turn.incomplete', 'turn.interrupted', 'turn.started',
                            'context.reported', 'context.compacted', 'transport.diagnostic', 'turn.input', 'native.progress', 'native.progress_limited', 'error'}
                    elif len(self.pending) > self.HEADER_BYTES or complete:
                        self.selected = False
                    # The same chunk may contain a selected message/control.
                    if self.selected and taken < len(part):
                        self.pending += part[taken:taken + max(0, self.VIEW_BYTES + 1 - len(self.pending))]
                if self.selected and len(self.pending) > self.VIEW_BYTES:
                    self.selected = False
                if self.selected is False:
                    self.pending = b''
            if complete:
                if self.selected:
                    try:
                        value = json.loads(self.pending)
                        if isinstance(value, dict): events.append(value)
                        elif self.nonempty:events.append(dict(type='opaque.activity'))
                    except (ValueError, RecursionError):
                        if self.kind=='native.progress':events.append(dict(type='native.progress_limited'))
                        elif self.nonempty:events.append(dict(type='opaque.activity'))
                elif self.kind=='native.progress':events.append(dict(type='native.progress_limited'))
                elif self.kind and self.kind.startswith('item.'):
                    events.append(dict(type=self.kind))  # Activity only, with no behavioral body.
                elif self.nonempty:events.append(dict(type='opaque.activity'))
                self.pending, self.selected, self.kind = b'', None, None
                self.nonempty=False
        return events


class _CanonicalType:
    """Find only the root discriminator, independent of root key order."""
    def __init__(self):
        self.state='start';self.key=None;self.kind=None;self.invalid=False
        self.saw_type=False
        self.quoted=None;self.escape=False;self.word=bytearray();self.depth=0
        self.container_string=False;self.container_escape=False

    def feed(self,data):
        for char in data:
            if self.kind is not None and self.kind!='result' or self.invalid:return
            state=self.state
            if state=='start':
                if char in b' \r\n\t':continue
                if char!=123:self.invalid=True;return
                self.state='key';continue
            if state=='key':
                if char in b' \r\n\t':continue
                if char==125:self.state='done';continue
                if char!=34:self.invalid=True;return
                self.quoted='key';self.word=bytearray(b'"');self.escape=False;self.state='quoted';continue
            if state=='quoted':
                if self.quoted in ('key','type'):
                    self.word.append(char)
                    if len(self.word)>512:self.invalid=True;return
                if self.escape:self.escape=False;continue
                if char==92:self.escape=True;continue
                if char!=34:continue
                if self.quoted=='skip':self.state='after';continue
                try:word=json.loads(bytes(self.word))
                except (ValueError,RecursionError):self.invalid=True;return
                if self.quoted=='key':
                    self.key=word;self.state='colon'
                    if word=='type':
                        if self.saw_type:self.invalid=True;return
                        self.saw_type=True
                elif isinstance(word,str):self.kind=word;self.state='after'
                else:self.invalid=True
                continue
            if state=='colon':
                if char in b' \r\n\t':continue
                if char!=58:self.invalid=True;return
                self.state='value';continue
            if state=='value':
                if char in b' \r\n\t':continue
                if self.key=='type':
                    if char!=34:self.invalid=True;return
                    self.quoted='type';self.word=bytearray(b'"');self.escape=False;self.state='quoted';continue
                if char==34:self.quoted='skip';self.escape=False;self.state='quoted';continue
                if char in (123,91):
                    self.depth=1;self.container_string=False;self.container_escape=False;self.state='container';continue
                if char in (44,125):self.invalid=True;return
                self.state='scalar';continue
            if state=='container':
                if self.container_string:
                    if self.container_escape:self.container_escape=False
                    elif char==92:self.container_escape=True
                    elif char==34:self.container_string=False
                elif char==34:self.container_string=True
                elif char in (123,91):self.depth+=1
                elif char in (125,93):
                    self.depth-=1
                    if not self.depth:self.state='after'
                continue
            if state=='scalar':
                if char in b' \r\n\t':self.state='after'
                elif char==44:self.state='key'
                elif char==125:self.state='done'
                continue
            if state=='after':
                if char in b' \r\n\t':continue
                if char==44:self.state='key'
                elif char==125:self.state='done'
                else:self.invalid=True;return
            elif state=='done' and char not in b' \r\n\t':self.invalid=True;return


class CanonicalEvents:
    """Protocol-owned observer: opaque tools never enter a JSON decoder.

    Only explicitly tagged scientific ``result`` payloads retain the original
    full JSON semantics and have no compact-view byte limit.
    """
    VIEW_BYTES=65536
    _string=re.compile(rb'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"')
    _scalar=re.compile(rb'(?:-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null)')
    _metadata={'session','usage','context','native_call','compaction','turn.started','completed','failed','error','message','transport.diagnostic'}

    def __init__(self,source):
        self.source=Path(source);self.source_identity=None
        self.position=0;self.line_start=0;self.nonempty=False;self.header=_CanonicalType()

    def _original_line(self,length):
        descriptor=os.open(self.source,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
        with os.fdopen(descriptor,'rb') as stream:
            info=os.fstat(stream.fileno());identity=(info.st_dev,info.st_ino)
            if not stat.S_ISREG(info.st_mode) or self.source_identity is not None and identity!=self.source_identity:
                raise ValueError('Canonical original stream changed')
            self.source_identity=identity
            stream.seek(self.line_start);data=stream.read(length)
        if len(data)!=length:raise ValueError('Canonical original stream not published')
        return data

    @classmethod
    def _project(cls,line):
        meter={key:True for key in ('input_tokens','cached_input_tokens','output_tokens')}
        shape=dict(type=True,session_id=True,turn_id=True,usage=meter,call_id=True,status=True,text=True,
            diagnostic={key:True for key in ('phase','code','original_call_state','thread_bound','turn_bound')},
            context={key:True for key in ('status','total_tokens','model_context_window','reported_at','observed_at',
                'thread_id','turn_id','current_window')})
        position=0
        def whitespace():
            nonlocal position
            while position<len(line) and line[position] in b' \r\n\t':position+=1
        def skip(depth=0):
            nonlocal position
            if depth>16:raise ValueError('Canonical metadata nesting invalid')
            whitespace()
            if position>=len(line):raise ValueError('Canonical metadata incomplete')
            if line[position]==34:
                match=cls._string.match(line,position)
                if match is None:raise ValueError('Canonical string framing invalid')
                position=match.end();return
            if line[position] in (123,91):
                object_value=line[position]==123;closing=125 if object_value else 93
                position+=1;whitespace()
                if position<len(line) and line[position]==closing:position+=1;return
                while True:
                    if object_value:
                        whitespace();key=cls._string.match(line,position)
                        if key is None:raise ValueError('Canonical opaque key framing invalid')
                        position=key.end();whitespace()
                        if position>=len(line) or line[position]!=58:raise ValueError('Canonical opaque separator invalid')
                        position+=1
                    skip(depth+1);whitespace()
                    if position>=len(line):raise ValueError('Canonical opaque container incomplete')
                    delimiter=line[position];position+=1
                    if delimiter==closing:return
                    if delimiter!=44:raise ValueError('Canonical opaque separator invalid')
            match=cls._scalar.match(line,position)
            if match is None:raise ValueError('Canonical scalar framing invalid')
            position=match.end()
        def value(selected,depth=0):
            nonlocal position
            if depth>16:raise ValueError('Canonical metadata nesting invalid')
            whitespace()
            if selected is None:skip();return None
            if position>=len(line):raise ValueError('Canonical metadata incomplete')
            if isinstance(selected,dict) and line[position]==123:
                position+=1;whitespace();output={};seen=set()
                if position<len(line) and line[position]==125:position+=1;return output
                while True:
                    whitespace();match=cls._string.match(line,position)
                    if match is None:raise ValueError('Canonical metadata key invalid')
                    key=json.loads(match[0]);position=match.end();whitespace()
                    if key in seen:raise ValueError('Canonical metadata key duplicated')
                    seen.add(key)
                    if position>=len(line) or line[position]!=58:raise ValueError('Canonical metadata separator invalid')
                    position+=1;child=selected.get(key);found=value(child,depth+1)
                    if child is not None:output[key]=found
                    whitespace()
                    if position>=len(line):raise ValueError('Canonical metadata incomplete')
                    delimiter=line[position];position+=1
                    if delimiter==125:return output
                    if delimiter!=44:raise ValueError('Canonical metadata separator invalid')
            if selected is not True:skip();return None
            match=(cls._string if line[position]==34 else cls._scalar).match(line,position)
            if match is None:raise ValueError('Canonical metadata scalar invalid')
            position=match.end();return json.loads(match[0])
        projected=value(shape);whitespace()
        if position!=len(line):raise ValueError('Canonical metadata trailing bytes')
        return projected

    def feed(self,data,*,final=False):
        events=[]
        def finish():
            length=self.position-self.line_start;kind=self.header.kind
            if not self.nonempty:return
            if self.header.invalid:events.append(dict(type='opaque.activity'))
            elif kind=='tool':events.append(dict(type='tool'))
            elif kind=='result':
                try:
                    value=json.loads(self._original_line(length))
                    events.append(value if isinstance(value,dict) and value.get('type')=='result' else dict(type='opaque.activity'))
                except (ValueError,RecursionError):events.append(dict(type='opaque.activity'))
            elif kind in self._metadata and length<=self.VIEW_BYTES:
                try:events.append(self._project(self._original_line(length)))
                except (ValueError,RecursionError):events.append(dict(type='opaque.activity'))
            else:events.append(dict(type='opaque.activity'))
        for part in data.splitlines(keepends=True):
            complete=part.endswith(b'\n')
            if not self.nonempty and part.lstrip(b' \r\n\t'):self.nonempty=True
            self.header.feed(part);self.position+=len(part)
            if complete:
                finish();self.line_start=self.position;self.header=_CanonicalType();self.nonempty=False
        if final and self.position>self.line_start:
            finish();self.line_start=self.position;self.header=_CanonicalType();self.nonempty=False
        return events


class Codex(Backend):
    name = 'codex'
    standard = False
    schema_transport = None
    active_schema_transport = None
    supports_native_schema_flag = False
    terminal_source = 'turn.completed'
    supports_resume = True

    @staticmethod
    def default_launcher(): return ['codex']

    @classmethod
    def model_catalog_context(cls, *, codex_store=None, **declaration):
        from . import session_store
        context = super().model_catalog_context(**declaration)
        launcher = context['launcher']
        if (not isinstance(launcher, (list, tuple)) or len(launcher) != 1
                or not isinstance(launcher[0], str) or Path(launcher[0]).name != 'codex'):
            raise ValueError('自定义启动器未声明 Codex 模型目录。')
        if '/' in launcher[0] or launcher[0].startswith('~'):
            context['launcher'] = [str((Path(context['base']) / Path(launcher[0]).expanduser()).resolve())]
        context['home'] = codex_store['home'] if codex_store else str(session_store.codex_home(session_store.directory()))
        return context

    @classmethod
    def model_catalog(cls, context):
        """Read the selected research Codex cache; never start Codex or a model."""
        from .model_catalog import unavailable
        path = Path(context['home']) / 'models_cache.json'
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return unavailable('未找到 Codex 模型目录；可运行一次所选 Codex 后刷新。')
        except (OSError, ValueError) as error:
            return unavailable('Codex 模型目录不可读：' + str(error))
        rows = value.get('models', []) if isinstance(value, dict) else []
        if not isinstance(rows, list):
            return unavailable('Codex 模型目录格式无效。')
        models = []
        for item in rows[:4096]:
            if (not isinstance(item, dict) or not isinstance(item.get('slug'), str)
                    or item.get('visibility') not in (None, 'list')):
                continue
            levels, tiers = item.get('supported_reasoning_levels'), item.get('service_tiers')
            efforts = [level['effort'] for level in levels if isinstance(level, dict)
                and isinstance(level.get('effort'), str)] if isinstance(levels, list) else []
            tiers = [tier['id'] for tier in tiers if isinstance(tier, dict)
                and isinstance(tier.get('id'), str)] if isinstance(tiers, list) else []
            models.append(dict(id=item['slug'], label=str(item.get('display_name') or item['slug']),
                efforts=efforts, default_effort=item.get('default_reasoning_level'),
                tiers=['default', *[tier for tier in tiers if tier != 'default']]))
        return dict(models=models, source=str(path), fetched_at=value.get('fetched_at') if isinstance(value, dict) else None,
            error=None if models else 'Codex 模型目录为空。',
            warning='模型目录仅显示前 4096 项；可手动填写其余精确 ID。' if len(rows) > 4096 else None)

    @staticmethod
    def profile_defaults():
        return dict(model='gpt-6.1-sol', reasoning_effort='high', service_tier='default')

    @staticmethod
    def declaration_options(options, *, base):
        if not isinstance(options,dict) or set(options)-{'sandbox_workspace_write','features'}:
            raise ValueError('agent.native must contain supported native options'+(
                ': unknown '+', '.join(sorted(set(options)-{'sandbox_workspace_write','features'}))
                if isinstance(options,dict) else ''))
        options=copy.deepcopy(options)
        sandbox=options.get('sandbox_workspace_write')
        if sandbox is not None:
            if not isinstance(sandbox,dict) or set(sandbox)-{'writable_roots','network_access','exclude_tmpdir_env_var','exclude_slash_tmp'}:
                raise ValueError('agent.native.sandbox_workspace_write must contain supported fields')
            roots=sandbox.get('writable_roots')
            if roots is not None:
                if not isinstance(roots,list) or any(not isinstance(item,str) or not item.strip() for item in roots):
                    raise ValueError('agent.native.sandbox_workspace_write.writable_roots must be an array of paths')
                sandbox['writable_roots']=[str((Path(base)/Path(item).expanduser()).resolve()) for item in roots]
        return options

    @staticmethod
    def configuration_fields():
        return (
            dict(path='agent.native.sandbox_workspace_write.writable_roots',label='原生额外可写目录',kind='strings',
                description='可写工作目录模式使用。每项是允许额外写入的服务器目录，不会自动开放其他路径。'),
            dict(path='agent.native.sandbox_workspace_write.network_access',label='原生 sandbox 联网',kind='boolean',
                description='需与程序联网声明一致，否则检查失败。通常直接设置程序联网权限即可。'),
            dict(path='agent.native.sandbox_workspace_write.exclude_tmpdir_env_var',label='排除 TMPDIR',kind='boolean',
                description='从原生可写临时目录中排除 TMPDIR。留空由原生配置决定。'),
            dict(path='agent.native.sandbox_workspace_write.exclude_slash_tmp',label='排除 /tmp',kind='boolean',
                description='从原生可写临时目录中排除 /tmp。留空由原生配置决定。'),
            dict(path='agent.native.features.fast_mode',label='原生快速模式',kind='boolean',
                description='覆盖原生 fast_mode 功能开关。留空不覆盖原生配置。'),
        )

    READONLY_ENVIRONMENT_KEYS = (
        'PATH','HOME','CODEX_HOME','CODEX_SQLITE_HOME','LANG','LC_ALL',
        'OPENAI_BASE_URL','OPENAI_ORG_ID','OPENAI_PROJECT_ID','HTTP_PROXY','HTTPS_PROXY',
        'ALL_PROXY','NO_PROXY','http_proxy','https_proxy','all_proxy','no_proxy',
        'SSL_CERT_FILE','SSL_CERT_DIR','REQUESTS_CA_BUNDLE','NODE_EXTRA_CA_CERTS',
    )

    @classmethod
    def readonly_capability(cls,settings):
        permissions=cls(settings).permissions(settings, research=False)
        launcher=settings['native_launcher_argv']
        supported=(launcher==['codex'] or len(launcher)==1 and Path(launcher[0]).is_absolute())
        supported=(supported and permissions['enforcement'].get('workspace')=='native_sandbox'
            and permissions['enforcement'].get('network')=='native_sandbox'
            and permissions['effective']==dict(workspace='read-only',network=False,web='disabled',subagents=False))
        return dict(status='supported' if supported else 'unsupported',permissions=permissions,
            reason='' if supported else '当前启动器无法落实原生只读与禁网防护；仅支持默认 Codex 或单一绝对 Codex 路径，现有配置与缓存仍可读取。')

    def launch_readonly(self,profile,work,pending,schema,instruction):
        if self.readonly_capability(self.settings)['status']!='supported':
            raise ValueError('Native readonly invocation unsupported')
        args=self.launch(profile,work,pending,schema,instruction)
        args[-1:-1]=['--ephemeral','-c','features.shell_tool=false','-c','tools.view_image=false',
            '-c','shell_environment_policy.inherit="none"']
        from . import session_store
        store = self.settings.get('codex_store') or session_store.codex_store(session_store.directory())
        home = session_store.prepare_codex(store)
        if not (self.standard and self.settings.get('codex_store')):
            args[-1:-1] = session_store.credential_args(store)
        keys = self.READONLY_ENVIRONMENT_KEYS
        if sys.platform == 'linux' and store['credentials'] == 'keyring':
            # The Codex client needs the user's Secret Service bus. Shell tools stay disabled.
            keys += ('DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR')
        env = {key:os.environ[key] for key in keys if key in os.environ}
        session_store.apply_codex_environment(env, home)
        return args,env

    def acquire_response_file(self,pending,*,max_bytes):
        path=Path(pending)
        if not path.is_file():raise ValueError('Native response file is unavailable')
        with path.open('rb') as stream:value=stream.read(max_bytes+1)
        if len(value)>max_bytes:raise ValueError('Native response file exceeds the output limit')
        return value

    def public_options(self,options):
        return {key:item for key,item in options.items() if key in {'workspace','network','web','subagents','features'}}

    @staticmethod
    def default_home():
        return Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex')))

    @staticmethod
    def resume_policy_defaults():
        return dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',
            output_repair=True,output_only=True,execution_wake=True)

    def default_resume_policy(self):
        if not self.standard:return None
        from . import native_recovery
        invoked=shutil.which(self.launcher[0])
        if invoked is None:raise ValueError('The selected standard native launcher is unavailable')
        home=self.default_home()
        if not home.is_absolute():
            raise ValueError('Frozen native output repair requires an absolute inherited CODEX_HOME')
        return dict(launcher=[str(Path(invoked).absolute())], policy=dict(self.resume_policy_defaults(),
            native_home=str(home.resolve()),automatic_recovery=native_recovery.policy({})))

    def validate_resume_policy(self,value):
        if value.get('protocol')!='codex_exec_resume' or value.get('usage_scope')!='turn':
            raise ValueError('Resume requires explicit finite attempts and qualified turn-scoped launcher protocol')

    def project_policy(self,settings):
        from . import native_execution
        return native_execution.project_policy(settings)

    def default_experiment_mode(self): return 'local' if self.standard else 'external'

    def skill_loading_contract(self,launcher,*,retained=None):
        from . import skill_supply
        return skill_supply.codex_skill_loading_contract(launcher,retained)

    def __init__(self, settings, *, schema_transport=None):
        self.settings = settings
        self.launcher = settings['native_launcher_argv']
        self.options = settings.get('native_options')
        self.standard = len(self.launcher)==1 and Path(self.launcher[0]).name=='codex'
        self.app_server_transport = self.standard and self.options is not None
        self.supports_native_schema_flag = self.standard
        self.schema_transport = 'native_flag' if self.supports_native_schema_flag else 'scientific_task'
        self.active_schema_transport = self.schema_transport if schema_transport is None else schema_transport
        supported = ('native_flag','prompt') if self.standard else ('scientific_task',)
        if self.active_schema_transport not in supported:
            raise ValueError('Unsupported response schema transport for the native launcher')

    @property
    def instruction_transport(self):
        return 'developer' if self.standard or self.options is not None else 'prompt'

    @property
    def complete_authorship(self):
        return self.standard and not (self.options or {}).get('subagents',False)

    def subagent_capability(self):
        return dict(status='supported' if self.standard else 'unsupported',
            reason=None if self.standard else 'native_subagents_unsupported')

    def launch(self, profile, work, pending, schema, instruction):
        configs = []
        if self.standard and self.settings.get('codex_store'):
            from .session_store import credential_args
            configs.extend(credential_args(self.settings['codex_store']))
        for field,key in (('reasoning_effort','model_reasoning_effort'),('service_tier','service_tier')):
            if profile.get(field) is not None:
                configs.extend(['-c',key+'='+_toml(profile[field])])
        args = [*self.launcher,'exec','--json','--output-last-message',str(pending),
                '--model',profile['model'],*configs,'--sandbox',(self.options or {}).get('workspace','workspace-write'),'-C',str(work),'-']
        if self.standard or self.options is not None:
            extra = ['--skip-git-repo-check',
                     '-c','project_doc_max_bytes=0','-c','features.multi_agent='+str((self.options or {}).get('subagents',False)).lower(),
                     '-c','features.fast_mode='+str((self.options or {}).get('features',{}).get('fast_mode',False)).lower(),
                     '-c','approval_policy="never"','-c','developer_instructions='+_toml(instruction)]
            if self.active_schema_transport=='native_flag':extra.extend(['--output-schema',str(schema)])
            if self.options is not None:
                # The framework owns this declaration independently of user config.
                sandbox = dict(writable_roots=[], exclude_tmpdir_env_var=False, exclude_slash_tmp=False)
                sandbox.update(self.options.get('sandbox_workspace_write',{}))
                sandbox['network_access'] = self.options['network']
                # Native builds may supply this retired server independently
                # of user configuration and the Apps/plugin feature gates.
                retired_server=_toml(dict(command='/usr/bin/false' if sys.platform == 'darwin' else '/bin/false',
                                          enabled=False))
                extra.extend(['--ignore-user-config','-c','web_search='+json.dumps(self.options['web']),
                              '-c','sandbox_workspace_write='+_toml(sandbox),
                              '-c','features.apps=false','-c','features.plugins=false',
                              '-c','mcp_servers.scidiscovery='+retired_server])
            args[-1:-1] = extra
        return args

    def experiment_tool_path(self, args, path, *, launcher=None, review_probe=False, extract_probe=False):
        # Codex filters child-shell environment separately from app-server's
        # environment. Bind only PATH; the declared access policy is unchanged.
        if not self.standard and self.options is None:return args
        position=len(self.launcher)+1
        extra=['-c','shell_environment_policy.set.PATH='+_toml(path)]
        if launcher is not None:
            args=self._experiment_tool_registration(args, launcher=launcher,
                review_probe=review_probe,extract_probe=extract_probe,
                workspace_shell=False if review_probe or extract_probe else None)
        return [*args[:position],*extra,*args[position:]]

    def _experiment_tool_registration(self, args, *, launcher=None, output_repair=False, workspace_shell=None,
            review_probe=False, extract_probe=False):
        if self.standard:
            from . import experiment_tool, shared_input_views
            command=shared_input_views.experiment_python_command('scidiscovery.research_loop.experiment_tool')
            client_timeout=experiment_tool.client_timeout_seconds(self.settings)
            tool_timeout=client_timeout+experiment_tool.TOOL_TIMEOUT_MARGIN_SECONDS
            mode=['--output-repair'] if output_repair else ['--launcher',str(launcher)]
            if review_probe:mode.append('--review-probe-only')
            if extract_probe:mode.append('--extract-probe-only')
            tools=dict(exp=dict(approval_mode='approve'))
            if self._workspace_shell_supported() and workspace_shell is not False and not (review_probe or extract_probe):
                mode.append('--workspace-shell')
                tools['shell']=dict(approval_mode='approve')
            server=dict(command=command[0],args=[*command[1:],*mode,
                    '--client-timeout-seconds',str(client_timeout)],
                env=shared_input_views.experiment_python_environment(),
                tools=tools)
            # The common native permission encoder intentionally accepts no
            # numbers; these are transport durations, not native grants.
            definition=_toml(server)[:-1]+', startup_timeout_sec=10.0, tool_timeout_sec='+str(tool_timeout)+'}'
            position=len(self.launcher)+1
            configs=['-c','mcp_servers.scid_experiment='+definition]
            if self.app_server_transport:
                # Prepared Codex sessions own their tool routing. Expose the
                # blocking tools directly even in Code Mode.
                configs.extend(['-c',_CODEX_EXPERIMENT_DIRECT_ONLY])
            return [*args[:position],*configs,*args[position:]]
        return args

    def output_repair_experiment_tool(self, args, *, workspace_shell=None, review_probe=False, extract_probe=False):
        return self._experiment_tool_registration(args, output_repair=True, workspace_shell=workspace_shell,
            review_probe=review_probe, extract_probe=extract_probe)

    def experiment_tool(self):
        # Darwin's managed bridge runs exp through the task shell. A task
        # without a bridge (including repair) has no experiment MCP server.
        if not self.standard or sys.platform == 'darwin':
            return None
        capability=dict(server='scid_experiment',tool='exp')
        if self._workspace_shell_supported():capability['shell_tool']='shell'
        return capability

    def _workspace_shell_supported(self):
        # The direct shell requires the prepared native sandbox state supplied
        # by Codex. Other declarations retain their existing native tool path.
        return (self.app_server_transport and self.options.get('workspace')=='workspace-write'
            and self.options.get('network') is False)

    def resume(self, args, profile, work, pending, schema, session):
        configs = [item for index,item in enumerate(args) if index>len(self.launcher) and args[index-1]=='-c']
        global_args = ['-C',str(work),'--sandbox',(self.options or {}).get('workspace','workspace-write')]
        for config in configs:global_args.extend(['-c',config])
        for flag in ('--skip-git-repo-check','--ignore-user-config'):
            if flag in args:global_args.append(flag)
        position = len(self.launcher)+1+len(global_args)
        schema_args = ['--output-schema',str(schema)] if self.active_schema_transport=='native_flag' else []
        return ([*self.launcher,'exec',*global_args,'resume','--json','--model',profile['model'],
                 *schema_args,'--output-last-message',str(pending),session['thread_id'],'-'],position)

    @classmethod
    def validate_declaration(cls, settings):
        # Codex retains the generic owners' declaration checks.
        return None

    def validate_preparation(self, settings):
        # Controller has completed the existing generic declaration validators;
        # Codex adds no narrower preparation restrictions.
        return None

    def bind_attempt(self, home, work, session=None): pass

    def load_launch_facts(self, root, job, work, *, home, args, context, selected_code, source_facts, policy):
        from . import shared_input_views
        if sys.platform == 'darwin':
            from . import mac_codex, mac_command
            if not source_facts or (source_facts['root'], source_facts['job'], source_facts['work']) != (root, job, work):
                raise ValueError('Codex input declaration belongs to another task')
            if not self.standard:
                return mac_command.launch_facts(self, source_facts, args, code_mounts=selected_code, context=context)
            return mac_codex.launch_facts(self, source_facts, home=home, args=args,
                code_mounts=selected_code, context=context)
        return shared_input_views.load_wrap_facts(root,job,work,context=context,
            selected_code=selected_code,source_facts=source_facts,policy=policy)

    def wrap_launch(self, args, view_facts):
        from . import shared_input_views
        if view_facts.get('enforcement') == 'mac_codex_profile':
            from .experiments import UnsupportedExecution
            raise UnsupportedExecution('Native Codex profile requires verified metadata hooks')
        if view_facts.get('enforcement') == 'mac_codex_exec':
            return view_facts['command']
        if view_facts.get('enforcement') == 'mac_command':
            return [*view_facts['prefix'], *args]
        return shared_input_views.wrap_from_facts(view_facts,args)

    def combine_failures(self, failures, *, completed_before=None):
        from . import native_recovery
        return native_recovery.combine(failures,completed_before=completed_before)

    def budget_hook_args(self, args, definition, *, trusted=False):
        if not self.standard or self.options is None:
            raise ValueError('Budget hook requires standard Codex with declared native permissions')
        extra=[]
        for name, handlers in definition.items():
            if name not in {'PostToolUse', 'PostModelRequest', 'PostCompact'}:
                raise ValueError('Unsupported internal native hook')
            extra.extend(['-c', 'hooks.'+name+'='+_toml(handlers)])
        if trusted:extra.append('--dangerously-bypass-hook-trust')
        position=len(self.launcher)+1
        if args[len(self.launcher)]!='exec':raise ValueError('Budget hook requires this backend native exec invocation')
        return [*args[:position],*extra,*args[position:]]

    def hook_inventory_args(self, args, work):
        """Same hooks/cwd, excluding the task experiment tool from metadata."""
        if not self.standard or self.options is None:
            raise ValueError('Native hook inventory requires declared standard Codex')
        configs=[]
        for index,item in enumerate(args[:-1]):
            if item=='-c':
                assignment=args[index+1].split('=',1)[0].strip()
                if assignment=='mcp_servers.scid_experiment' or assignment.startswith('mcp_servers.scid_experiment.'):
                    continue
                configs.extend(['-c',args[index+1]])
        for flag,key in (('--sandbox','sandbox_mode'),('--model','model')):
            if flag in args:configs.extend(['-c',key+'='+_toml(args[args.index(flag)+1])])
        # app-server does not accept exec's --ignore-user-config flag. The
        # metadata-only namespace applies its equivalent exact file overlay.
        return [*self.launcher,'-C',str(work),*configs,'app-server','--stdio']

    def request(self, prompt, **context):
        if self.standard:
            if context.get('response_schema') is None:prompt += '\n'+JSON_RESPONSE_INSTRUCTION
            if self.active_schema_transport=='prompt' and context.get('formal_review') is True:
                prompt += '\n'+context['schema'].read_text(encoding='utf-8')
        return prompt.encode()

    def transport_args(self, args):
        if not self.app_server_transport:
            return list(args)
        from . import native_app_server
        # Validate supported argv before starting an outer native process.
        native_app_server.invocation(args)
        return [sys.executable, str(Path(native_app_server.__file__)), '--', *args]

    def begin_turn_input(self, root, job, work, attempt, *, task_ref, base):
        if not self.app_server_transport:
            return None
        from . import turn_input
        self._turn_input = turn_input.begin(root, job, work, attempt, task_ref=task_ref, base=base)
        return self._turn_input

    def meter(self, home, work, session=None, *, context_state=None):
        return SessionUsage(home,work,session=session,context_state=context_state)

    def observe(self,meter,event): return _observe_meter(meter,event)
    def _usage_scope(self, value):
        if (self.options or {}).get('subagents') is True:
            return dict(value, usage_scope='native_session_reported', subagent_usage_coverage='unknown',
                unreported_usage='Includes reported subagent requests. Unreported requests and reporting delay are unmeasured.')
        return value

    def snapshot_observation(self,meter): return self._usage_scope(meter.snapshot())
    def poll_observation(self,meter): return self._usage_scope(meter.poll())
    def observation_fault(self,meter): return meter.fault

    def event(self, value):
        kind = value.get('type')
        if kind == 'turn.input':
            return dict(turn_input=value)
        if kind == 'native.progress_limited':
            return dict(progress_limited=True)
        if kind == 'native.progress':
            progress = value.get('progress')
            if (not isinstance(progress, dict)
                    or set(progress) != {'phase', 'state', 'thread_id', 'turn_id', 'item_id'}
                    or not isinstance(progress.get('phase'), str) or progress['phase'] not in {'model', 'tool'}
                    or not isinstance(progress.get('state'), str) or progress['state'] not in {'started', 'progress', 'completed'}
                    or any(not isinstance(progress.get(key), str)
                        or re.fullmatch(r'[A-Za-z0-9_-]{1,256}', progress[key]) is None
                        for key in ('thread_id', 'turn_id', 'item_id'))):
                return dict(progress_limited=True)
            return dict(activity=True, progress=dict(progress))
        if kind=='transport.diagnostic':
            return Backend.project_transport_diagnostic(value) or {}
        item=value.get('item')
        if kind=='tool' or isinstance(item,dict) and item.get('type') in {'command_execution','mcp_tool_call','web_search','file_change'}:
            return dict(activity=True,tool_action=True)
        if kind=='opaque.activity':return dict(activity=True)
        if kind in {'thread.started','thread.observed'}:return dict(session=value.get('thread_id'),thread_event=dict(value))
        if kind=='turn.started':
            return dict(turn=value['turn_id'],activity=True) if isinstance(value.get('turn_id'),str) else dict(activity=True)
        if kind=='context.reported':return dict(context=value.get('context'))
        if kind=='context.compacted':return dict(compaction=True,activity=True)
        if kind=='turn.completed':return dict(completed=True,usage=_usage(value.get('usage')),
            native_terminal=value.get('native_terminal') is True)
        if kind in {'turn.failed','error','turn.incomplete','turn.interrupted'}:
            from . import native_recovery
            rejection=value.get('rpc_rejection')
            if kind=='error' and isinstance(rejection,dict):
                code=rejection.get('code');stage=rejection.get('stage')
                if (type(stage) is int and stage in (1,2,3) and type(rejection.get('not_accepted')) is bool
                        and (code is None or type(code) is int and -(2**31)<=code<2**31)):
                    failure=dict(category='permanent' if code in {-32700,-32600,-32601,-32602} else 'unknown',
                        event_type='error',codes=['native_rpc_rejected'],statuses=[],retry_after_seconds=None,
                        message_patterns=[],not_accepted=rejection['not_accepted'],rpc_code=code,submission_stage=stage)
                    cause=native_recovery.classify(value)
                    failure.update({key:cause[key] for key in ('message','message_truncated') if key in cause})
                    return dict(failed=True,failure=failure,terminal_failure=False)
            return dict(failed=True, failure=native_recovery.classify(value),terminal_failure=kind!='error')
        if isinstance(kind,str) and kind.startswith(('turn.','item.','thread.')):
            return dict(activity=True)
        return {}

    def identity(self, meter, session):
        return dict(backend=self.name,home=str(meter.home),path=str(meter.path) if meter.path else None,
                    session=meter.snapshot().get('session_binding'),
                    participant_scope=('codex_app_server_single_agent_v1' if self.app_server_transport else
                        'codex_exec_single_agent_v1') if self.complete_authorship else 'unsupported')

    def event_selector(self,*,source): return CodexEvents()

    def for_job(self, job):
        settings = self.settings
        if 'native_subagents' in job:
            value = job['native_subagents']
            if type(value) is not bool:
                raise ValueError('Frozen native subagent permission must be boolean')
            if value and self.subagent_capability()['status'] != 'supported':
                raise ValueError('Frozen native subagent permission is unsupported')
            settings = dict(settings, native_options=_native_options(dict(
                settings.get('native_options') or {}, subagents=value)))
        transport = 'prompt' if self.standard and not job.get('formal_review') else self.active_schema_transport
        return Codex(settings, schema_transport=transport) if settings is not self.settings or transport != self.active_schema_transport else self

    def apply_home(self, env, home, *, isolated):
        if self.standard and self.settings.get('codex_store'):
            if str(home) != self.settings['codex_store']['home']:
                raise ValueError('Codex scientific session home changed')
            from .session_store import apply_codex_environment
            apply_codex_environment(env, home)
        elif isolated:
            env['CODEX_HOME'] = str(home)

    def actual_home(self, env, work, home, *, isolated):
        if isolated or not self.standard: return home
        value=Path(env['CODEX_HOME']) if env.get('CODEX_HOME') else Path.home()/'.codex'
        return (value if value.is_absolute() else Path(work)/value).resolve()

    def initial_notice(self, namespace_launcher):
        return dict(status='unavailable', reason=('unsupported_backend' if not self.standard else
            'undeclared_native_permissions' if self.options is None else
            'unsupported_namespace' if namespace_launcher is not None else 'not_preflighted'))

    def stage_notice(self, work):
        from . import budget_notice
        return budget_notice.stage_helper(work)

    def prepare_launch(self, args, work, attempt, env, view_facts, context, *, diagnostic=None):
        if view_facts.get('enforcement') == 'mac_codex_profile':
            from . import mac_codex
            try:
                return mac_codex.launch(self, args, work, attempt, env, view_facts, context, diagnostic=diagnostic)
            except (OSError,ValueError,TypeError,KeyError,RecursionError,subprocess.TimeoutExpired) as error:
                mac_codex.report_preflight(diagnostic, error)
                raise
        queue = getattr(self, '_turn_input', None)
        if queue is not None:
            from . import turn_input
            view_facts = dict(view_facts, mounts=dict(view_facts['mounts'],
                mappings=dict(view_facts['mounts']['mappings'])))
            view_facts['mounts']['mappings'][str(queue['visible'])] = queue['inbox']
            env[turn_input.ENV] = str(queue['visible'])
        return _codex_notice_launch(self,args,work,attempt,env,view_facts,context,diagnostic=diagnostic)

    def configure_observation(self, meter, work, attempt, thread, channel, *, required):
        from . import budget_notice
        available=channel.get('status')=='available'
        path=(budget_notice.start_metadata(work,attempt,session=thread) if available else
            budget_notice.metadata_path(work,attempt))
        meter.configure(path,attempt,available=available)
        meter.capabilities={fact:self.observation_capability(fact) for fact in ('tokens','context','compactions','native_calls','terminal')}
        if not available and (self.app_server_transport or required):
            raise MetadataUnavailable('Native required metadata capability unavailable: '+str(channel.get('reason')))

    def finish_observation(self, meter, *, required):
        observation = meter.poll()
        return self._usage_scope(meter.finish_context() if required else observation)

    def terminal_usage(self, event, meter):
        current=event.get('usage')
        if current is not None or not event.get('completed'):
            return current
        if self.app_server_transport:
            # The app-server terminal does not carry billing. Read the settled
            # hook sum after finish_observation, including any late receipts.
            if not event.get('post_exit'): return None
            observation=meter.snapshot()
        elif event.get('native_terminal'):
            observation=meter.poll()
        else:
            return None
        delivery=observation.get('metadata_delivery') or {}
        if (observation.get('coverage')=='live' and observation.get('has_observation') is True
                and delivery.get('acknowledged') and not delivery.get('pending') and not delivery.get('fault')):
            return observation['tokens']
        return None

    def terminal_message(self,event):
        item=event.get('item')
        if (event.get('type')=='item.completed' and isinstance(item,dict)
                and item.get('type')=='agent_message' and item.get('text_truncated') is not True
                and item.get('native_final') is not False
                and isinstance(item.get('text'),str)):
            return item['text']
        return None

    def terminal_binding(self,event):
        item=event.get('item')
        if (event.get('type')!='item.completed' or not isinstance(item,dict)
                or item.get('type')!='agent_message' or item.get('native_final') is not True):return None
        binding=item.get('final_binding')
        if (not isinstance(binding,dict) or type(binding.get('size_bytes')) is not int or binding['size_bytes']<0
                or not isinstance(binding.get('sha256'),str) or re.fullmatch(r'[0-9a-f]{64}',binding['sha256']) is None):return None
        return {key:binding[key] for key in ('sha256','size_bytes')}

    @staticmethod
    def terminal_failure_evidence(failures):
        return [{key:failure[key] for key in ('category','event_type','retry_after_seconds','not_accepted') if key in failure}
            for failure in failures]

    @staticmethod
    def terminal_reconciliation_candidate(outcome):
        return (isinstance(outcome,dict) and outcome.get('stop_reason')=='native_failure_event'
            and type(outcome.get('returncode')) is int and outcome['returncode']==0
            and outcome.get('native_started') is True and outcome.get('cleanup')=='observed_group_cleaned'
            and outcome.get('terminal_observed') is True)

    @staticmethod
    def acquire_terminal_evidence(record,outcome,*,output_path=None):
        """One bounded acquisition of exact process metadata and final bindings.

        New owners retain their compact projection. Older calls may be read
        through the same header selector as live execution; opaque tool rows
        are never decoded. Stream size does not constrain the original; missing
        compact proof still leaves its retained interpretation unchanged.
        """
        from . import contracts as c
        record=Path(record)
        facts=outcome.get('terminal_evidence')
        if facts is None:
            facts=dict(version=1,source='native_owner_v1',failures=[],completed_before=None,
                terminal=None,thread=None,activity=False,final=None,ambiguous=False)
            decoder=CodexEvents();finished=False
            try:
                with c.regular(record/'native.jsonl').open('rb') as stream:
                    while True:
                        chunk=stream.read(65536)
                        events=decoder.feed(chunk,final=not chunk)
                        for raw in events:
                            event=Codex.event(None,raw)
                            if finished and any(key in event for key in ('session','activity','completed','failed')):
                                facts['ambiguous']=True
                            if event.get('failure') is not None:
                                facts['failures'].extend(Codex.terminal_failure_evidence([event['failure']]))
                            if len(facts['failures'])>256:return None
                            if event.get('failed') and event.get('terminal_failure'):facts['ambiguous']=True
                            facts['activity']=facts['activity'] or bool(event.get('activity'))
                            if 'session' in event:facts['thread']=event['session']
                            text=Codex.terminal_message(None,raw)
                            binding=Codex.terminal_binding(None,raw)
                            if binding is not None:facts['final']=binding
                            elif text is not None:
                                encoded=text.encode('utf-8')
                                facts['final']=dict(sha256=hashlib.sha256(encoded).hexdigest(),size_bytes=len(encoded))
                            if event.get('completed'):
                                facts['terminal']=event.get('usage');facts['completed_before']=len(facts['failures'])
                                finished=True
                        if not chunk:break
            except (OSError,ValueError,TypeError,KeyError,UnicodeError,RecursionError):return None
        if (not isinstance(facts,dict) or facts.get('version')!=1 or facts.get('source')!='native_owner_v1'
                or not isinstance(facts.get('final'),dict)):return None
        final=facts['final'];size=final.get('size_bytes');digest=final.get('sha256')
        if type(size) is not int or size<0 or not isinstance(digest,str):return None
        candidates=[record/name for name in ('science-output.json','result.pending.json')
            if (record/name).exists() or (record/name).is_symlink()]
        if output_path is not None:candidates.append(Path(output_path))
        bindings=[]
        try:
            for path in candidates:
                digest=hashlib.sha256();observed_size=0
                with c.regular(path).open('rb') as stream:
                    while True:
                        data=stream.read(65536)
                        if not data:break
                        digest.update(data);observed_size+=len(data)
                bindings.append(dict(sha256=digest.hexdigest(),size_bytes=observed_size))
        except (OSError,ValueError):return None
        return dict(facts=facts,outputs=bindings)

    @staticmethod
    def reconcile_terminal(outcome,*,meter,evidence,original_record):
        """Pure reconciliation of produced values; no path or metadata reads."""
        from . import native_recovery
        if not Codex.terminal_reconciliation_candidate(outcome) or not isinstance(evidence,dict):return outcome
        facts=evidence.get('facts');outputs=evidence.get('outputs')
        if not isinstance(facts,dict) or not isinstance(outputs,list):return outcome
        metering=outcome.get('metering') or {};failures=facts.get('failures');before=facts.get('completed_before')
        final=facts.get('final')
        if (facts.get('version')!=1 or facts.get('source')!='native_owner_v1'
                or facts.get('ambiguous') is not False or facts.get('terminal')!=meter or tokens(meter) is None
                or not isinstance(failures,list) or not failures or len(failures)>256
                or any(not isinstance(item,dict) for item in failures)
                or type(before) is not int or not 0<=before<=len(failures)
                or native_recovery.combine(failures,completed_before=before) is not None
                or facts.get('thread')!=outcome.get('thread_id')
                or facts.get('activity') is not outcome.get('native_activity_observed')
                or not isinstance(metering,dict) or metering.get('tokens')!=meter or metering.get('live_reason') is not None
                or not isinstance(final,dict) or not outputs or any(binding!=final for binding in outputs)):
            return outcome
        effective=dict(outcome,stop_reason=None,native_failure=None,
            raw_ref=dict(path=str(Path(original_record)/'science-output.json'),size_bytes=final['size_bytes']))
        effective['metering']=dict(metering,coverage='terminal',reason=None,source=Codex.terminal_source)
        return effective

    def retain_terminal(self, meter, observation, terminal):
        meter.terminal_tokens=dict(terminal)
        cursor=observation.get('context_windows',{}).get('cursor')
        if isinstance(cursor,dict): cursor['terminal_tokens']=dict(terminal)

    def recovery_capability(self, kind):
        supported=(kind=='technical_restart' or kind=='resume' and self.supports_resume
            or kind=='consultation_resume' and self.app_server_transport and self.supports_resume
            or kind in {'automatic_recovery','format_fallback'} and self.standard)
        return dict(status='supported' if supported else 'unsupported',reason=None if supported else 'native_recovery_unsupported')

    def acquire_participant_session(self, outcome, intent, workspace):
        # Preserve Codex's original live acquisition checks without reopening
        # the immutable outcome or the selected job policy in continuation.session.
        from .continuation import ResumeUnavailable
        from .native_usage import MetadataUnavailable
        identity = outcome.get('native_identity') or {}
        session = identity.get('session')
        thread = outcome.get('thread_id')
        if not isinstance(session, dict):
            raise ResumeUnavailable('worker_resume_metadata_unavailable')
        if thread is None or session.get('thread_id') != thread:
            raise ResumeUnavailable('worker_resume_thread_unavailable')
        if identity.get('home') is None:
            raise ResumeUnavailable('worker_resume_metadata_unavailable')
        if identity.get('path') != session.get('path'):
            raise ValueError('Native session original path changed')
        try:
            self.validate_resume_session(session, workspace, identity['home'])
            self.validate_session_event(outcome.get('native_thread_event'), thread)
        except MetadataUnavailable as error:
            raise ResumeUnavailable(str(error)) from error
        return dict(session, thread_event=outcome.get('native_thread_event'))

    @staticmethod
    def validate_participant_header(header_bytes, outcome, workspace):
        """Interpret unchanged legacy Codex header bytes without reopening a home."""
        thread = outcome['thread_id']
        event = json.loads(header_bytes)
        if (not isinstance(event, dict) or not isinstance(event.get('payload'), dict)
                or event.get('type') != 'session_meta' or event.get('payload', {}).get('id') != thread
                or event['payload'].get('cwd') != str(workspace)):
            raise ValueError('Native session identity or workspace changed')
        return ('codex_exec', thread)

    @staticmethod
    def validate_participant_proof(row, metadata, outcome, intent, workspace):
        """Original Codex hook proof semantics, including every negative gate."""
        session = (outcome.get('native_identity') or {}).get('session')
        event = outcome.get('native_thread_event')
        if (not isinstance(session, dict) or session.get('source') != 'native_metadata_hooks'
                or session.get('workspace') != str(workspace) or session.get('thread_id') != outcome.get('thread_id')
                or not isinstance(event, dict) or event.get('type') != 'thread.started'
                or event.get('thread_id') != session['thread_id']
                or metadata.get('session') != dict(session, thread_event=event)
                or row.get('session') != metadata['session']
                or (outcome.get('budget_notification') or {}).get('status') != 'available'):
            raise ValueError('Authorship compact native identity changed')
        return Codex.validate_participant_event(event, outcome, intent, workspace)

    @staticmethod
    def authorship_scope(binding):
        return binding.get('participant_scope') in {'codex_exec_single_agent_v1','codex_app_server_single_agent_v1'}

    @staticmethod
    def authorship_proof_kind(binding):
        if binding.get('participant_scope')=='codex_app_server_single_agent_v1': return 'native_app_server_hooks_v1'
        if binding.get('participant_scope')=='codex_exec_single_agent_v1': return 'native_metadata_hooks_v1'
        raise ValueError('Native authorship scope unsupported')

    @staticmethod
    def validate_participant_event(event, outcome, intent, workspace):
        if not isinstance(event,dict) or event.get('thread_id')!=outcome.get('thread_id') or event.get('type')!='thread.started':
            raise ValueError('Native participant thread event changed')
        binding=outcome.get('native_identity') or {}
        if binding.get('participant_scope')=='codex_app_server_single_agent_v1':
            expected=(intent.get('session') or {}).get('thread_id') if intent.get('context_mode')!='new_context' else None
            profile=intent.get('native_profile')
            effective=event.get('effective_profile')
            if (event.get('transport')!='codex_app_server' or event.get('rpc_request_id')!=2
                    or event.get('rpc_method')!=('thread/resume' if expected else 'thread/start')
                    or event.get('requested_thread_id')!=expected or event.get('workspace')!=str(workspace)
                    or not isinstance(profile,dict) or event.get('requested_profile')!=profile
                    or event.get('model')!=profile.get('model') or not isinstance(effective,dict)
                    or effective.get('model')!=profile.get('model')
                    or (profile.get('service_tier')=='default'
                        and event.get('service_tier_wire_classification') not in {'null','default'})
                    or any(profile.get(key) is not None and effective.get(key)!=profile[key]
                        for key in ('reasoning_effort','service_tier'))):
                raise ValueError('Native app-server participant launch proof changed')
        # This historical namespace identifies the same Codex thread across
        # transports; it is not a claim that this invocation used exec.
        return ('codex_exec',outcome['thread_id'])

    def prepare_execution(self, root, step, record, work, home, args, *, resume_position, job, intent, settings,
                          source_facts, selected_code, material_sources):
        from . import native_execution
        return native_execution.prepare_from_facts(root,step,record,work,home,args,
            resume_position=resume_position,job=job,intent=intent,settings=settings,
            source_facts=source_facts,selected_code=selected_code,material_sources=material_sources,
            projection=native_execution.codex_projection(self.standard,self.options))

    def validate_resume_session(self, session, workspace, home):
        from .native_usage import validate_session_binding
        if (session.get('home')!=str(home) or session.get('workspace')!=str(workspace)
                or Path(session['path']).resolve()!=Path(session['path'])
                or not Path(session['path']).is_relative_to(Path(session['home'])/'sessions')):
            raise ValueError('Original native session binding changed')
        return validate_session_binding(session,session['thread_id'],workspace,session['home'])

    def format_rejection(self,event):
        from . import native_recovery
        return native_recovery.format_rejection(event)

    def format_observation(self,event):
        kind=event.get('type')
        if kind in {'error','turn.failed'}:
            return 'rejection' if self.format_rejection(event) else 'activity'
        return 'startup' if kind in {'thread.started','thread.observed','turn.started'} else 'activity'

    def validate_session_event(self,event,thread,*,session=None):
        if not isinstance(event,dict) or event.get('type')!='thread.started' or event.get('thread_id')!=thread:
            raise ValueError('Original native thread start changed')

    @staticmethod
    def validate_configuration(options): return _native_options(options)
    def permissions(self, settings, *, research=True):
        return _codex_permissions(dict(settings, native_options=self.options), research=research)
    def launcher_contract(self,launcher,*,retained):
        from . import skill_supply
        return skill_supply.codex_native_launcher_contract(launcher,retained=retained)
    def project_skills(self,root,settings,job):
        from . import skill_supply
        return skill_supply.project(root,settings,job)
    def namespace_launcher(self,settings):
        from . import skill_supply
        return skill_supply.namespace_launcher(settings)
    def validate_profile(self,profile):
        if not isinstance(profile,dict) or not isinstance(profile.get('model'),str) or not profile['model']:
            raise ValueError('Native model declaration unavailable')
        return profile
    @staticmethod
    def response_guidance(schema):
        required=set(schema['required'])
        groups={'Required':[],'Optional':[]}
        for name,rule in schema['properties'].items():
            kind=rule['type']
            if 'enum' in rule:shape='|'.join(rule['enum'])
            elif kind=='array':shape=rule['items']['type'].replace('string','text')+'[]'
            else:shape='|'.join(kind if isinstance(kind,list) else [kind]).replace('string','text')
            groups['Required' if name in required else 'Optional'].append(name+':'+shape)
        return ''.join('\n'+label+': '+'; '.join(fields) for label,fields in groups.items() if fields)
    @staticmethod
    def compose_instructions(prompt,instruction,transport):
        return instruction+'\n'+prompt if transport=='prompt' else prompt
    def observation_capability(self,fact):
        supported=(fact in {'tokens','terminal'} or fact=='context' and self.app_server_transport
            or fact=='native_calls' and self.standard and self.options is not None
            or fact=='compactions' and self.standard and self.options is not None)
        return dict(status='supported' if supported else 'unsupported',
            reason=None if supported else 'native_observation_unsupported')

    def public_events(self, value):
        """Strict public shapes; callers must sanitize text before publication."""
        kind=value.get('type')
        if kind=='thread.started':return [dict(type='session.started')]
        if kind=='turn.completed':
            usage=_usage(value.get('usage'))
            return [dict(type='turn.completed'), *([dict(type='usage',usage=usage)] if usage else [])]
        item=value.get('item')
        if kind not in {'item.started','item.updated','item.completed'} or not isinstance(item,dict):return []
        # The SDK's reasoning item text is its public summary. Publish the
        # completed snapshot once, never infer text from private metadata.
        if item.get('type')=='reasoning' and kind=='item.completed' and isinstance(item.get('text'),str):
            return [dict(type='thinking',text=item['text'],
                **(dict(text_truncated=True) if item.get('text_truncated') is True else {}))]
        if item.get('type')=='agent_message' and isinstance(item.get('text'),str):
            return [dict(type='message',text=item['text'],
                **(dict(text_truncated=True) if item.get('text_truncated') is True else {}))]
        if item.get('type') in {'command_execution','mcp_tool_call','web_search','file_change'}:
            tool=item.get('tool') if item.get('type')=='mcp_tool_call' else item['type']
            if not isinstance(tool,str):return []
            return [dict(type='tool',tool=tool[:128],status=kind.removeprefix('item.'))]
        return []


class EventUsage(BasicObservation):
    """Backend-declared cumulative invocation usage; no invented session file."""
    path = None
    fault = None

    def __init__(self, *, session=None, context_state=None):
        self._basic_init()
        self.thread = None
        self.known = dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)
        self.observed = False
        from .native_usage import context_windows
        retained=context_windows(context_state)
        self.windows=dict(retained,coverage='unknown',reason='context_capability_unavailable')

    def bind_thread(self, session):
        if not isinstance(session,str) or not session or len(session)>256:
            self.fault='native_session_identity_invalid'
        elif self.thread is not None and self.thread!=session:
            self.fault='native_session_identity_changed'
        else:self.thread=session

    def observe(self, usage):
        if usage is None:
            self.fault='invalid_token_counter'
        elif any(usage[k]<self.known[k] for k in self.known):
            self.fault='token_counter_regressed'
        else:
            self.known=dict(usage);self.observed=True

    def snapshot(self):
        return dict(source='protocol_invocation_usage',thread_id=self.thread,tokens=dict(self.known),
                    coverage='live' if self.observed and not self.fault else 'unknown',
                    reason=self.fault or (None if self.observed else 'token_counter_unreported'),
                    has_observation=self.observed,baseline_tokens=None,**self.basic_snapshot(),context_windows=dict(self.windows),
                    unreported_usage='Running requests and reporting delay are unmeasured.',individual_request_usage='unavailable')

    def poll(self):return self.snapshot()


class Protocol(Backend):
    name = 'protocol'
    terminal_source = 'protocol.completed'
    standard = False
    supports_resume = False
    complete_authorship = False
    supports_native_schema_flag = False
    schema_transport = 'protocol_request'
    active_schema_transport = 'protocol_request'
    instruction_transport = 'prompt'

    @staticmethod
    def default_launcher(): raise ValueError('Protocol backend requires an explicit launcher')

    @staticmethod
    def profile_defaults(): return dict(model=None,reasoning_effort=None,service_tier=None)
    @staticmethod
    def declaration_options(options,*,base):
        # Retain the common hint-only permission contract and reject unsupported
        # native extensions through this provider's existing validator.
        if not isinstance(options,dict) or set(options)-{'sandbox_workspace_write','features'}:
            raise ValueError('agent.native must contain supported native options'+(
                ': unknown '+', '.join(sorted(set(options)-{'sandbox_workspace_write','features'}))
                if isinstance(options,dict) else ''))
        Protocol.validate_configuration(options)
        return copy.deepcopy(options)
    @staticmethod
    def configuration_fields(): return ()
    @classmethod
    def readonly_capability(cls,settings):
        return dict(status='unsupported',reason='当前启动器无法落实原生只读与禁网防护；现有配置与缓存仍可读取。',
            permissions=cls(settings).permissions(settings))
    def launch_readonly(self,profile,work,pending,schema,instruction):
        raise ValueError('Native readonly invocation unsupported')
    def acquire_response_file(self,pending,*,max_bytes): return None

    def public_options(self,options):
        return {key:item for key,item in options.items() if key in {'workspace','network','web','subagents','features'}}

    @staticmethod
    def default_home(): return None
    def default_resume_policy(self): return None
    def validate_resume_policy(self,value):
        raise ValueError('The selected backend does not support continuation policies')
    def project_policy(self,settings):
        from .experiments import UnsupportedExecution
        raise UnsupportedExecution('The selected backend has no supported project namespace projection')
    def default_experiment_mode(self): return 'external'
    @classmethod
    def validate_declaration(cls, settings):
        # Protocol retains the generic owners' declaration checks.
        return None
    def validate_preparation(self, settings):
        # Retain Protocol's existing generic validation semantics. Its narrower
        # resume/project/Skill contracts are already checked by their owners.
        return None
    def skill_loading_contract(self,launcher,*,retained=None):
        raise ValueError('Custom native backend has no Skill loading contract')

    def __init__(self, settings, *, schema_transport=None):
        self.settings=settings
        if schema_transport is not None and schema_transport!=self.schema_transport:
            raise ValueError('Protocol backend owns its response schema transport')
    def resume(self,*args,**kwargs): raise ValueError('Native session resume unsupported by this backend')
    def transport_args(self,args): return list(args)
    def event_selector(self,*,source): return CanonicalEvents(source)
    def for_job(self,job):
        if 'native_subagents' not in job:return self
        value=job['native_subagents']
        if type(value) is not bool:
            raise ValueError('Frozen native subagent permission must be boolean')
        if value:
            raise ValueError('Frozen native subagent permission is unsupported')
        settings=dict(self.settings,native_options=self.validate_configuration(dict(
            self.settings.get('native_options') or {},subagents=False)))
        return Protocol(settings,schema_transport=self.active_schema_transport)
    def apply_home(self,env,home,*,isolated): pass
    def actual_home(self,env,work,home,*,isolated): return home
    def initial_notice(self,namespace_launcher): return dict(status='unavailable',reason='unsupported_backend')
    def stage_notice(self,work): raise ValueError('Native budget notice delivery unsupported')
    def prepare_launch(self,args,work,attempt,env,view_facts,context,*,diagnostic=None):
        return self.wrap_launch(args,view_facts),self.initial_notice(None)
    def configure_observation(self,meter,work,attempt,thread,channel,*,required):
        meter.capabilities={fact:self.observation_capability(fact) for fact in ('tokens','context','compactions','native_calls','terminal')}
        if required:
            raise MetadataUnavailable('Frozen context window limit requires unsupported native compaction capability')
    def finish_observation(self,meter,*,required): return meter.poll()
    def terminal_usage(self,event,meter): return event.get('usage')
    def terminal_message(self,event): return None
    def terminal_binding(self,event): return None
    @staticmethod
    def terminal_failure_evidence(failures):
        return [{key:failure[key] for key in ('category','event_type','retry_after_seconds','not_accepted') if key in failure}
            for failure in failures]
    @staticmethod
    def terminal_reconciliation_candidate(outcome): return False
    @staticmethod
    def acquire_terminal_evidence(record,outcome,*,output_path=None): return None
    @staticmethod
    def reconcile_terminal(outcome,*,meter,evidence,original_record): return outcome
    def retain_terminal(self,meter,observation,terminal): pass
    def recovery_capability(self,kind):
        supported=kind=='technical_restart'
        return dict(status='supported' if supported else 'unsupported',reason=None if supported else 'native_recovery_unsupported')
    @staticmethod
    def authorship_scope(binding): return False
    @staticmethod
    def authorship_proof_kind(binding): raise ValueError('Native authorship unsupported')
    @staticmethod
    def validate_participant_event(event,outcome,intent,workspace): raise ValueError('Native authorship unsupported')
    def prepare_execution(self,root,step,record,work,home,args,*,resume_position,job,intent,settings,
                          source_facts,selected_code,material_sources):
        from . import native_execution
        return native_execution.prepare_from_facts(root,step,record,work,home,args,
            resume_position=resume_position,job=job,intent=intent,settings=settings,
            source_facts=source_facts,selected_code=selected_code,material_sources=material_sources,
            projection=native_execution.codex_projection(False,self.settings.get('native_options')))
    def validate_resume_session(self,session,workspace,home): raise ValueError('Native resume unsupported')
    def format_rejection(self,event): return False
    def format_observation(self,event): return 'activity'
    def validate_session_event(self,event,thread,*,session=None): raise ValueError('Native session event unsupported')
    @staticmethod
    def validate_configuration(options):
        options=_native_options(options)
        if options.get('sandbox_workspace_write') or options.get('features'):
            raise ValueError('Protocol backend does not implement Codex native options')
        return options
    def permissions(self,settings):
        options=settings.get('native_options') or {}
        fields=('workspace','network','web','subagents')
        return dict(requested={key:options[key] for key in fields if key in options},
            effective=dict.fromkeys(fields,'unknown'),enforcement=dict.fromkeys(fields,'hint_only'),
            limitations=['The launcher owns access controls; declarations do not establish isolation.'])
    def launcher_contract(self,launcher,*,retained):
        if retained is not ... and retained is not None:
            raise ValueError('Frozen native namespace launcher identity changed; create a new instance')
        return None
    def project_skills(self,root,settings,job):
        from . import skill_supply
        return skill_supply.project(root,settings,job)
    def namespace_launcher(self,settings):
        from . import skill_supply
        return skill_supply.namespace_launcher(settings)
    def validate_profile(self,profile):
        if not isinstance(profile,dict): raise ValueError('Native profile unavailable')
        return profile
    @staticmethod
    def response_guidance(schema): return ''
    @staticmethod
    def compose_instructions(prompt,instruction,transport):
        return instruction+'\n'+prompt if transport=='prompt' else prompt
    def observation_capability(self,fact):
        supported=fact in {'tokens','context','native_calls','terminal'}
        return dict(status='supported' if supported else 'unsupported',
            reason=None if supported else 'native_observation_unsupported')
    def bind_attempt(self, home, work, session=None): pass
    def load_launch_facts(self, root, job, work, *, home, args, context, selected_code, source_facts, policy):
        from . import shared_input_views
        if sys.platform == 'darwin':
            from . import mac_command
            if not source_facts or (source_facts['root'], source_facts['job'], source_facts['work']) != (root, job, work):
                raise ValueError('Protocol input declaration belongs to another task')
            return mac_command.command_facts(self.settings['native_launcher_argv'],
                self.validate_configuration(self.settings.get('native_options')), source_facts, args,
                output=None, code_mounts=selected_code, context=context)
        return shared_input_views.load_wrap_facts(root,job,work,context=context,
            selected_code=selected_code,source_facts=source_facts,policy=policy)
    def wrap_launch(self, args, view_facts):
        from . import shared_input_views
        if view_facts.get('enforcement') == 'mac_command':
            return [*view_facts['prefix'], *args]
        return shared_input_views.wrap_from_facts(view_facts,args)
    def combine_failures(self, failures, *, completed_before=None):
        from . import native_recovery
        return native_recovery.combine(failures,completed_before=completed_before)
    def launch(self, *args):return list(self.settings['native_launcher_argv'])
    def request(self, prompt, *, profile, work, schema, formal_review=False, response_schema=None):
        permissions = permission_summary(self.settings)
        if response_schema is None:
            if not formal_review:raise ValueError('Ordinary protocol request requires the current response schema')
            response_schema=json.loads(schema.read_text())
        return (json.dumps(dict(protocol='scidiscovery-agent-v1',prompt=prompt,workspace=str(work),
            profile={k:v for k,v in profile.items() if v is not None},response_schema=response_schema,
            permissions=dict(declaration=self.settings.get('native_options') or {},enforcement='hint_only',
                requested=permissions['requested'],effective=permissions['effective'],
                limitation='The protocol launcher owns actual access controls; this declaration is not isolation.')),
            ensure_ascii=False,separators=(',',':'))+'\n').encode()
    def meter(self, home, work, session=None, *, context_state=None):
        if session is not None:raise ValueError('Protocol backend does not support resume')
        return EventUsage(context_state=context_state)
    def observe(self,meter,event): return _observe_meter(meter,event)
    def snapshot_observation(self,meter): return meter.snapshot()
    def poll_observation(self,meter): return meter.poll()
    def observation_fault(self,meter): return meter.fault
    def event(self, value):
        kind=value.get('type')
        if kind=='transport.diagnostic':
            return Backend.project_transport_diagnostic(value) or {}
        if kind=='opaque.activity':return dict(activity=True)
        if kind=='tool':return dict(activity=True,tool_action=True)
        if kind=='session':return dict(session=value.get('session_id'))
        if kind=='usage':return dict(live_usage=_usage(value.get('usage')))
        if kind=='context':return dict(context=value.get('context'))
        if kind=='native_call':return dict(native_call={key:value.get(key) for key in ('call_id','status')})
        if kind=='turn.started':return dict(turn=value.get('turn_id'))
        if kind=='compaction':return dict(compaction=True)
        if kind=='result':return dict(result=value.get('result'))
        if kind=='completed':return dict(completed=True,usage=_usage(value.get('usage')))
        if kind in {'failed','error'}:return dict(failed=True,terminal_failure=True)
        if kind in {'message','tool'}:return dict(activity=True)
        return {}
    def identity(self, meter, session):
        return dict(backend=self.name,session_id=session,participant_scope='unsupported',
                    limitation='The protocol does not attest complete native authorship.')
    def public_events(self, value):
        kind=value.get('type')
        if kind=='session':return [dict(type='session.started')]
        if kind=='completed':return [dict(type='turn.completed')]
        if kind=='usage':
            usage=_usage(value.get('usage'))
            return [dict(type='usage',usage=usage)] if usage else []
        if kind in {'message','thinking'} and isinstance(value.get('text'),str):
            return [dict(type=kind,text=value['text'],
                **(dict(text_truncated=True) if value.get('text_truncated') is True else {}))]
        if kind=='tool' and isinstance(value.get('tool'),str) and value.get('status') in {'started','updated','completed','failed'}:
            return [dict(type='tool',tool=value['tool'][:128],status=value['status'])]
        return []


_PROVIDERS={'codex':Codex,'protocol':Protocol,'pi':'.pi_backend:Pi'}


def names():
    return tuple(_PROVIDERS)


def provider(name=DEFAULT_BACKEND):
    selected_provider=_PROVIDERS.get(name) if isinstance(name,str) else None
    if selected_provider is None:raise ValueError('Unsupported native backend')
    if isinstance(selected_provider,str):
        from importlib import import_module
        module,attribute=selected_provider.split(':',1)
        selected_provider=getattr(import_module(module,__package__),attribute)
        _PROVIDERS[name]=selected_provider
    return selected_provider


def renderer(name):
    try:return provider(name)
    except ValueError as error:raise ValueError('Native response rendering unsupported') from error


def outcome_provider(outcome):
    if not isinstance(outcome,dict):raise ValueError('Native outcome provider unsupported')
    try:return provider(outcome.get('native_backend'))
    except ValueError as error:raise ValueError('Native outcome provider unsupported') from error


def participant_provider(binding):
    """Resolve retained proof formats explicitly, including sealed legacy facts."""
    if not isinstance(binding,dict):raise ValueError('Native participant identity unsupported')
    matches=[candidate for name in names() if (candidate:=provider(name)).authorship_scope(binding)]
    if len(matches)!=1: raise ValueError('Native participant identity unsupported')
    return matches[0]


def _verify_budget_helper(work):
    from . import budget_notice
    helper=Path(work)/'work'/budget_notice.HELPER
    helper_info=helper.lstat()
    with Path(budget_notice.__file__).open('rb') as stream:
        source=stream.read(131073)
    if (len(source)>131072 or not stat.S_ISREG(helper_info.st_mode) or stat.S_IMODE(helper_info.st_mode)&0o222
            or helper_info.st_size!=len(source)):
        raise ValueError('Published budget helper is unavailable')
    with helper.open('rb') as stream:
        if stream.read(len(source)+1)!=source:
            raise ValueError('Published budget helper was replaced')
    return helper


def _codex_notice_launch(backend, args, work, attempt, env, view_facts, context, *, diagnostic=None):
    """Qualify internal hooks with native controls, omitting scientific inputs."""
    from . import budget_notice, shared_input_views
    channel=dict(status='unavailable',reason='hook_preflight_unavailable')
    def report(error):
        if diagnostic is not None:
            message=(type(error).__name__+': '+str(error)).encode('utf-8',errors='replace')[:1024]
            diagnostic(b'Budget notice preflight: '+message+b'\n')
    try:
        # The verified helper also owns request metering and session identity.
        # A missing hint only suppresses advisory output from PostToolUse.
        try:
            helper = _verify_budget_helper(work)
        except (OSError,ValueError) as error:
            channel['reason']='helper_unavailable'
            report(error)
            return shared_input_views.wrap_from_facts(view_facts,args),channel
        view_facts['mounts']['mappings'][str(helper)]=helper
        declared=budget_notice.definition(work,attempt)
        candidate=backend.budget_hook_args(args,declared)
        metadata_facts=dict(view_facts,mounts=dict(view_facts['mounts'],
            mappings=dict(view_facts['mounts']['mappings'])))
        owned_config='--ignore-user-config' in args
        if owned_config:
            native_home=Path(env.get('CODEX_HOME',str(Path.home()/'.codex')))
            if not native_home.is_absolute():native_home=Path(work)/native_home
            native_config=native_home/'config.toml'
            # A missing config already has the same semantics. Do not create
            # a mountpoint in the inherited native home for an absent file.
            try:config_info=native_config.lstat()
            except FileNotFoundError:config_info=None
            if config_info is not None and not stat.S_ISREG(config_info.st_mode):
                report(ValueError('Metadata projection requires a directly ordinary native config file'))
                return shared_input_views.wrap_from_facts(view_facts,args),channel
            if config_info is not None:
                metadata_facts['mounts']['mappings'][str(native_config)]=Path(work)/'work'/budget_notice.EMPTY_CONFIG
        def probe(invocation):
            metadata=shared_input_views.wrap_from_facts(metadata_facts,
                backend.hook_inventory_args(invocation,work),include_inputs=False)
            with shared_input_views.popen_arguments(metadata) as (argv,pass_fds):
                return budget_notice.list_hooks(argv,work,env,pass_fds=pass_fds,
                    timeout=min(15,context.remaining_seconds()))
        inventories=[probe(invocation) for invocation in ((candidate,) if owned_config else (args,candidate))]
        try:
            managed_baseline=owned_config and any(hook['enabled'] and hook['isManaged'] and hook['trustStatus']=='managed'
                for hook in budget_notice.inventory(inventories[-1],work).values())
        except ValueError as error:
            channel['reason']='hook_trust_unqualified'
            report(error)
            return shared_input_views.wrap_from_facts(view_facts,args),channel
        before=None if owned_config else inventories[0]
        if managed_baseline:
            # System-managed hooks survive the empty user-config overlay.
            # Acquisition failures remain distinct from rejected trust facts.
            before=probe(args)
            inventories.insert(0,before)
        try:
            budget_notice.validate_hook_trust(before,inventories[-1],declared,work,owned_config=owned_config)
        except ValueError as error:
            channel['reason']='hook_trust_unqualified'
            report(error)
            return shared_input_views.wrap_from_facts(view_facts,args),channel
        if any(item['data'][0]['warnings'] for item in inventories):
            report(ValueError('Native hook warnings present; exact required definitions and trust qualified'))
        context.remaining_seconds()
        final_facts = view_facts
        final_args = backend.budget_hook_args(args,declared,trusted=True)
        if getattr(backend,'app_server_transport',False):
            # app-server has no ignore-user-config flag. Reuse the exact
            # qualified empty-file overlay in the actual scientific namespace.
            final_facts = metadata_facts
            final_args = backend.transport_args(final_args)
        return shared_input_views.wrap_from_facts(final_facts,final_args),dict(
            status='available',mechanism='codex_post_tool_use')
    except (OSError,ValueError,TypeError,KeyError,RecursionError,subprocess.TimeoutExpired) as error:
        if getattr(error, 'session_cleanup_pid', None) is not None:
            # Optional advisory failure may degrade, an unconfirmed reader may not.
            failure = MetadataPreflightError(error, 'hooks/list')
            report(failure)
            raise failure from error
        report(error)
        return shared_input_views.wrap_from_facts(view_facts,args),channel
