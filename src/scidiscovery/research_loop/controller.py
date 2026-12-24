"""Bounded local control over immutable scientific role handoffs."""
from __future__ import annotations

from dataclasses import dataclass, replace
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import math
import os
import stat
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
import uuid

from . import host_clock
from . import budget, contracts, history, native, runtime, search, correction, semantic, execution, continuation, guidance, checkpoint, role_share, shortlist, engineering, worker_delivery
from .output_repair import OutputRepairRequired
from .routing import Route
from . import accepted_budget, managed_wait, configuration_updates, handoff_state, budget_limits, supervision, delivery_review

_DEFAULT_ROLE_GUIDANCE = object()
_DEFAULT_SUPERVISION_POLICY = object()
_DEFAULT_SEARCH_POLICY = object()
# Measured sub-minute cold W follow-ups exhausted the research wall before a
# usable return. Reuse that launch floor after accepted science; initial work
# and collection/recovery of an accepted original keep their own allowances.
MIN_FRESH_WORKER_SECONDS = 60.


def prepare(root: Path, objective: Path, public_root: Path, launcher: list[str], *,
            max_tokens: int | None, max_seconds: float | None, max_steps: int,
            wall_deadline: dict | None = None,
            model: str, reasoning_effort: str, service_tier: str = "default",
            max_output_item_bytes: int | None = None,
            max_output_total_bytes: int | None = None,
            storage_policy: dict | None = None,
            user_updates: list[Path] | None = None,
            history_observer: dict | None = None,
            search_policy: dict | None = _DEFAULT_SEARCH_POLICY,
            search_policy_origin: str | None = None,
            supervision_policy: dict | None = _DEFAULT_SUPERVISION_POLICY,
            correction_policy: dict | None = None,
            node_budget_policy: dict | None = None,
            node_budget_policy_origin: str | None = None,
            delivery_policy: dict | None = None,
            delivery_review_policy: dict | None = None,
            resume_policy: dict | None = None,
            lineage_projection_version: int | None = None,
            role_guidance: dict | None = _DEFAULT_ROLE_GUIDANCE,
            research_strategy_version: int | None = None,
            selection_protocol: int | None = 1,
            node_budget_mode: str = 'soft', candidate_audit_policy: dict | None = None,
            handoff_authority_version: int | None = None, decision_contract_version: int | None = None,
            portfolio_policy: dict | None = None, exploration_order_version: int | None = None,
            worker_fragment_policy: dict | None = None, role_budget_policy: dict | None = None,
            selection_policy: dict | None = None, role_profiles: dict | None = None,
            worker_profiles: dict | None = None, skills: dict | None = None,
            project: dict | None = None,
            experiment_mode: str | None = None, execution_config: dict | None = None,
            allow_early_receipt: bool = False,
            source_restrictions: list[dict] | None = None, formal_review_policy: dict | None = None,
            execution_authority_policy: dict | None = None,
            execution_resource_policy: dict | None = None,
            candidate_extra_slots: int = 2,
            native_backend: str = 'codex', native_options: dict | None = None,
            ui: dict | None = None, validate_only: bool = False,
            objective_text: str | None = None, _existing_settings: dict | None = None,
            _identity_root: Path | None = None,
            _public_identity_root: Path | None = None,
            _user_update_texts: list[str] | None = None,
            _source_facts_factory=None, _on_created=None, _fork_search_seed=None) -> dict:
    """Freeze an explicit goal, global ceilings and finite node budgets."""
    if search_policy is _DEFAULT_SEARCH_POLICY:
        search_policy = search.DEFAULT_POLICY
        search_policy_origin = 'default'
    for origin, value in ((search_policy_origin, search_policy),
            (node_budget_policy_origin, node_budget_policy)):
        if origin not in (None, 'default') or origin is not None and value is None:
            raise ValueError('Unknown frozen budget policy origin')
    if search_policy_origin == 'default' and search_policy != search.DEFAULT_POLICY:
        raise ValueError('Default search policy origin requires the original defaults')
    from .protocol import require_preparation_behavior, require_settings_format
    if _existing_settings is not None:
        require_settings_format(_existing_settings)
        if research_strategy_version is None:
            research_strategy_version = _existing_settings.get('research_strategy_version', 3)
    require_preparation_behavior(3 if research_strategy_version is None else research_strategy_version,
        supervision_policy=None if supervision_policy is _DEFAULT_SUPERVISION_POLICY else supervision_policy,
        worker_fragment_policy=worker_fragment_policy)
    from . import backends as agent_backends
    agent_backends.provider(native_backend).validate_declaration(dict(
        native_backend=native_backend,
        model=model, reasoning_effort=reasoning_effort, service_tier=service_tier,
        native_options=native_options, native_launcher_argv=launcher,
        role_profiles=role_profiles, worker_profiles=worker_profiles, skills=skills,
        project=project, experiment_mode=experiment_mode, execution_config=execution_config,
        execution_resource_policy=execution_resource_policy, resume_policy=resume_policy,
        worker_fragment_policy=worker_fragment_policy, formal_review_policy=formal_review_policy,
        execution_authority_policy=execution_authority_policy, candidate_audit_policy=candidate_audit_policy,
        delivery_policy=delivery_policy, selection_policy=selection_policy, history_observer=history_observer))
    from . import candidate_nominations
    from . import storage_policy as storage
    if supervision_policy is _DEFAULT_SUPERVISION_POLICY:
        supervision_policy=supervision.DEFAULT_WORKER_FIRST_REFLECTION_POLICY
    storage_limits = storage.configuration(storage_policy)
    nomination_limits=candidate_nominations.configuration(candidate_extra_slots)
    portfolio_limits = search.portfolio_policy(portfolio_policy) if portfolio_policy is not None else None
    if exploration_order_version is not None:
        raise ValueError('Author priority-table strategy is retired; current science declares intent directly')
    if portfolio_limits is not None:
        if search_policy is None:
            raise ValueError('Portfolio review requires H commitment search and unified lineage projection')
        decision_contract_version = 1
    if decision_contract_version is not None and (type(decision_contract_version) is not int or decision_contract_version != 1):
        raise ValueError('Unsupported scientific decision contract')
    if handoff_authority_version is not None and (type(handoff_authority_version) is not int or handoff_authority_version != 1):
        raise ValueError('Unsupported scientific handoff authority version')
    if lineage_projection_version is not None and (type(lineage_projection_version) is not int or lineage_projection_version != 1):
        raise ValueError('Unsupported lineage projection version')
    if selection_protocol is not None and (type(selection_protocol) is not int or selection_protocol != 1):
        raise ValueError('Unsupported public selection protocol')
    if node_budget_mode != 'soft':
        raise ValueError('All H/W/A/E node token targets must use soft mode; hard mode is unsupported')
    root, objective, public_root = map(Path, (root, objective, public_root))
    identity_root = root.resolve() if _identity_root is None else Path(_identity_root).absolute()
    if identity_root.resolve() != identity_root or identity_root.is_symlink():
        raise ValueError('Preparation identity requires an exact canonical final root')
    if _identity_root is not None and identity_root != root.resolve() and (identity_root.exists() or identity_root.is_symlink()):
        raise ValueError('Preparation identity requires a fresh final root')
    public_identity = public_root.resolve() if _public_identity_root is None else Path(_public_identity_root).absolute()
    if public_identity.resolve() != public_identity or public_identity.is_symlink():
        raise ValueError('Preparation public identity requires an exact canonical root')
    for name, value in (("max_tokens", max_tokens), ("max_steps", max_steps)):
        if name == 'max_tokens' and value is None:
            continue
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if max_seconds is not None and (type(max_seconds) not in (int, float) or not 0 < max_seconds < float("inf")):
        raise ValueError("max_seconds must be positive and finite")
    if (max_tokens is None or max_seconds is None) and node_budget_policy is None:
        raise ValueError('Unlimited global budgets require explicit finite all-role budget.node_targets')
    wall_deadline = budget.wall_deadline_policy(wall_deadline)
    if _existing_settings is not None and wall_deadline != _existing_settings.get('wall_deadline'):
        raise ValueError('wall_deadline is immutable for an existing research instance')
    if wall_deadline is not None and max_seconds is None:
        raise ValueError('wall_deadline requires a finite max_seconds budget')
    storage_context = storage.Deadline(65 if max_seconds is None else max_seconds)
    from . import project_layout
    if (_existing_settings is not None and _existing_settings.get('project') is None
            and project is not None):
        raise ValueError('Project declaration is immutable for an existing instance')
    backend_home=(resume_policy or {}).get('native_home')
    if backend_home is None:backend_home=agent_backends.provider(native_backend).default_home()
    native_homes=[] if backend_home is None else [Path(backend_home).absolute()]
    for table in (role_profiles, worker_profiles):
        if isinstance(table, dict):
            for entry in table.values():
                if isinstance(entry, dict) and isinstance(entry.get('backend'), str):
                    try:
                        extra_home = agent_backends.provider(entry['backend']).default_home()
                    except ValueError:
                        extra_home = None
                    if extra_home is not None:
                        extra_path = Path(extra_home).absolute()
                        if extra_path not in native_homes:
                            native_homes.append(extra_path)
    frozen_project = project_layout.prepare(project,
        protected=[root.absolute(), identity_root, public_root.absolute(), public_identity,
                   *native_homes, *[Path(path) for path in
                   ('/usr', '/bin', '/sbin', '/lib', '/lib64', '/etc', '/dev', '/proc', '/sys', '/run',
                    '/task-native', '/task-tmp')]],
        existing=(_existing_settings or {}).get('project'), context=storage_context)
    if frozen_project is not None:
        # Scientific originals can be readonly base context, but cannot be
        # shadowed by a declared writable/code mount at their original path.
        originals = [objective, *[Path(path) for path in (user_updates or [])],
                     *[Path(row['source']) for row in (source_restrictions or [])
                       if isinstance(row, dict) and isinstance(row.get('source'), str)]]
        for relative in frozen_project['editable'] + frozen_project['scratch'] + frozen_project['outputs']:
            target = Path(frozen_project['base_root']) / relative
            if any(project_layout._overlap(target, path.absolute()) for path in originals):
                raise ValueError('Project declared directory overlaps an exact scientific original: ' + relative)
    for name,value in (("max_output_item_bytes",max_output_item_bytes),("max_output_total_bytes",max_output_total_bytes)):
        # Legacy declaration fields remain frozen verbatim but do not limit files.
        if value is not None and (type(value) is not int or value<=0):
            raise ValueError(f"{name} must be a positive integer or null")
    backend_settings = agent_backends.configuration(native_backend, launcher,
        {} if native_options is None else native_options, existing=_existing_settings)
    if frozen_project is not None:
        agent_backends.selected(backend_settings).project_policy(backend_settings)
    launcher = backend_settings['native_launcher_argv']
    if not isinstance(model, str) or not model.strip():
        raise ValueError('An explicit model is required')
    if any(value is not None and (not isinstance(value, str) or not value.strip())
           for value in (reasoning_effort, service_tier)):
        raise ValueError('Reasoning effort and service tier must be nonempty strings or null')
    from . import profiles, skill_supply
    if _existing_settings is None:
        # Resolve only declarations here. Provider-normalized global defaults
        # cannot masquerade as an explicit user denial of the new W default.
        from copy import deepcopy
        if role_profiles is not None and not isinstance(role_profiles,dict):
            raise ValueError('Role profiles must name only H, W, A or E')
        declared_roles=deepcopy(role_profiles or {})
        worker=declared_roles.get('W',{})
        if not isinstance(worker,dict):raise ValueError('W role profile must be a table')
        if worker_profiles is not None and not isinstance(worker_profiles,dict):
            raise ValueError('Named Worker profiles must be a table')
        name=worker.get('worker')
        if name is not None and not isinstance(name,str):
            raise ValueError('Role profile references an unknown named Worker')
        inherited=(worker_profiles or {}).get(name,{}) if name is not None else {}
        if 'subagents' in worker and type(worker['subagents']) is not bool:
            raise ValueError('Native subagents profile declaration must be boolean')
        if isinstance(inherited, dict) and 'subagents' in inherited and type(inherited['subagents']) is not bool:
            raise ValueError('Native subagents profile declaration must be boolean')
        for src in (inherited, worker):
            if isinstance(src, dict) and isinstance(src.get('permissions'), dict) and 'subagents' in src['permissions']:
                raise ValueError('Role profile permissions.subagents is unsupported; declare subagents directly on the profile')
        declared_w_sub = (worker['subagents'] if 'subagents' in worker
                          else (inherited['subagents'] if isinstance(inherited, dict) and 'subagents' in inherited else None))
        w_has_override = any(
            key in worker or (isinstance(inherited, dict) and key in inherited)
            for key in profiles.BACKEND_FIELDS)
        w_perms = {
            **({k: v for k, v in (native_options or {}).items() if k in profiles.PERMISSION_FIELDS}),
            **(inherited.get('permissions') or {} if isinstance(inherited, dict) else {}),
            **(worker.get('permissions') or {}),
        }
        if declared_w_sub is not None:
            w_perms['subagents'] = declared_w_sub
        if w_has_override:
            w_backend_name = worker.get('backend') or (inherited.get('backend') if isinstance(inherited, dict) else None) or native_backend
            same_w_backend = w_backend_name == native_backend
            w_launcher = worker.get('launcher') or (inherited.get('launcher') if isinstance(inherited, dict) else None)
            if w_launcher is None:
                w_launcher = launcher if same_w_backend else agent_backends.provider(w_backend_name).default_launcher()
            base_extra = ({k: v for k, v in (native_options or {}).items() if k not in profiles.PERMISSION_FIELDS}
                          if same_w_backend else {})
            w_native = {
                **base_extra,
                **(inherited.get('native') or {} if isinstance(inherited, dict) else {}),
                **(worker.get('native') or {}),
            }
            w_cfg = agent_backends.configuration(w_backend_name, w_launcher, {**w_native, **w_perms})
            capable = agent_backends.selected(w_cfg).subagent_capability().get('status') == 'supported'
        else:
            capable=agent_backends.selected(backend_settings).subagent_capability().get('status')=='supported'
        if capable or declared_w_sub is not None:
            effective_w_sub = (declared_w_sub if declared_w_sub is not None
                               else (w_perms['subagents'] if 'subagents' in w_perms else True))
            if effective_w_sub is True and not capable:
                raise ValueError('The selected Backend does not support W subagents')
            if declared_w_sub is None:
                worker['subagents'] = effective_w_sub
                declared_roles['W'] = worker
                role_profiles = declared_roles
        elif w_perms.get('subagents') is True:
            raise ValueError('The selected Backend does not support subagents')
    prelim_skill_sets = (skill_supply.configuration(skills)['sets'] if skills is not None else {})
    frozen_profiles = profiles.normalize(role_profiles if role_profiles is not None else {}, dict(model=model, reasoning_effort=reasoning_effort,
        service_tier=service_tier, native_backend=native_backend), worker_profiles, prelim_skill_sets) if role_profiles is not None or worker_profiles is not None else None
    role_backends = agent_backends.role_configurations(backend_settings, frozen_profiles, existing=_existing_settings)
    if frozen_project is not None:
        for role_cfg in role_backends.values():
            agent_backends.selected(role_cfg).project_policy(role_cfg)
    frozen_skills = skill_supply.prepare(skills, backend=native_backend,
        launcher=launcher, existing=_existing_settings,
        role_profiles=role_profiles, worker_profiles=worker_profiles,
        role_backends=role_backends)
    if frozen_profiles is not None:
        for role_name, row in frozen_profiles.items():
            if row.get('subagents') is True:
                role_cfg = role_backends.get(role_name, backend_settings)
                if agent_backends.selected(role_cfg).subagent_capability().get('status') != 'supported':
                    raise ValueError('The selected Backend does not support declared role subagents')
    if (not isinstance(launcher, list) or not launcher
            or not all(isinstance(item, str) and item.strip() for item in launcher)):
        raise ValueError("An explicit native launcher argument list is required")
    if execution_config is not None and experiment_mode=='external':
        raise ValueError('Execution config conflicts with external launcher-owned execution')
    if execution_config is not None and experiment_mode is None:
        experiment_mode='local'
    if experiment_mode is None:
        experiment_mode = agent_backends.selected(backend_settings).default_experiment_mode()
    if experiment_mode not in {'local', 'external'}:
        raise ValueError('Experiment mode must be local or external')
    if type(allow_early_receipt) is not bool:
        raise ValueError('executor.allow_early_receipt must be boolean')
    if allow_early_receipt and experiment_mode != 'local':
        raise ValueError('Early experiment receipts require registered local execution')
    frozen_execution=None
    if experiment_mode=='local':
        from . import experiments
        import sys
        if (_existing_settings is not None and _existing_settings.get('experiment_mode') == 'local'
                and execution_config is not None and execution_config == _existing_settings.get('execution_config')):
            frozen_execution = dict(execution_config)
        else:
            selected_execution = execution_config
            if selected_execution is None:
                configuration = dict(run_argv=[sys.executable])
                if _existing_settings is not None:
                    configuration['max_seconds'] = budget_limits.minimum(65, max_seconds)
                selected_execution = dict(executor='local_execution:command', configuration=configuration)
            preparation = (dict(initial_research_seconds=max_seconds)
                if _existing_settings is None else {})
            frozen_execution = experiments.operator_configuration(selected_execution, **preparation)
    if (root.exists() or root.is_symlink()) and not (validate_only and _existing_settings is not None):
        raise ValueError("Preparation requires a fresh directory")
    if not public_root.is_dir() or (objective_text is None and not objective.is_file()):
        raise ValueError("Explicit objective file and public directory are required")
    if objective_text is not None:
        if not isinstance(objective_text, str):
            raise ValueError("The objective must contain original user text")
        # An unchanged frozen file objective may exceed the new inline input cap.
        if (len(objective_text.encode('utf-8')) > 256_000
                and (_existing_settings is None or objective_text != _existing_settings.get('objective'))):
            raise ValueError("The objective text exceeds the 256000-byte limit")
        objective = root.resolve() / "project/global/objective.md"
    text = objective.read_text(encoding="utf-8") if objective_text is None else objective_text
    if not text.strip():
        raise ValueError("The objective must contain original user text")
    updates = [contracts.regular(Path(path)).read_text(encoding='utf-8')
               for path in (user_updates or [])]
    if _user_update_texts is not None:
        if user_updates or not isinstance(_user_update_texts, list) or any(not isinstance(text, str) for text in _user_update_texts):
            raise ValueError('Generated updates require explicit original texts without external update paths')
        updates = list(_user_update_texts)
    if any(not update.strip() for update in updates):
        raise ValueError('Global user updates must contain original user text')
    from . import qualification
    original_globals = [objective, *[Path(path) for path in (user_updates or [])]]
    if _user_update_texts is not None:
        original_globals = [objective, *[root.resolve() / 'project/global/updates' / f'{index:03d}.md'
            for index in range(1, len(updates) + 1)]]
    source_facts = (qualification.source_configuration(public_root, source_restrictions, original_globals)
                    if _existing_settings is None else None)
    from . import formal_review
    review_policy=formal_review.configuration(formal_review_policy)
    from . import execution_authority
    authority_policy=execution_authority.configuration(execution_authority_policy)
    if authority_policy is not None and review_policy is None:
        raise ValueError('Execution authority requires the explicit formal review contract')
    resource_policy = budget.execution_resource_policy(execution_resource_policy)
    if resource_policy is not None and (authority_policy is None or frozen_execution is None):
        raise ValueError('Execution resources require explicit authority and registered host execution')
    observer = history.observer_config(history_observer) if history_observer is not None else None
    from . import delivery_review
    review_limits = (delivery_review.policy(delivery_review_policy)
        if delivery_review_policy is not None or _existing_settings is None else None)
    if _existing_settings is None:
        review_limits.setdefault('worker_delivery_owner', True)
        if review_limits.get('rework_enabled') is True and review_limits.get('worker_delivery_owner') is True:
            review_limits.setdefault('worker_review_consultation', False)
    previous_review_limits = (_existing_settings or {}).get('delivery_review_policy') or {}
    if (_existing_settings is not None
            and (review_limits or {}).get('rework_enabled', False)
                != previous_review_limits.get('rework_enabled', False)):
        raise ValueError('delivery review rework_enabled is immutable for an existing instance')
    if role_guidance is _DEFAULT_ROLE_GUIDANCE:
        if _existing_settings is not None:
            role_guidance = _existing_settings.get('role_guidance')
        else:
            role_guidance = guidance.ADVISORY_WORKER_FIRST
    literal_guidance = role_guidance
    owner_selected = (review_limits or {}).get('worker_delivery_owner') is True
    previous_owner = previous_review_limits.get('worker_delivery_owner') is True
    review_consult_selected = (review_limits or {}).get('worker_review_consultation') is not False
    previous_review_consult = previous_review_limits.get('worker_review_consultation') is not False
    if (isinstance(literal_guidance, dict)
            and (_existing_settings is None or owner_selected != previous_owner
                or review_consult_selected != previous_review_consult)
            and guidance.is_builtin_worker_instruction(literal_guidance.get('W'))):
        w_job = dict(role='W', worker_delivery_owner=owner_selected)
        if not review_consult_selected:
            w_job['worker_review_consultation'] = False
        literal_guidance = dict(literal_guidance, W=guidance.role_instruction(w_job))
    advice = guidance.policy(literal_guidance) if literal_guidance is not None else None
    search_limits = search.policy(search_policy) if search_policy is not None else None
    correction_limits = correction.policy(correction_policy) if correction_policy is not None else None
    if correction_limits is not None and search_limits is None:
        raise ValueError('Correction requires the frozen search policy')
    node_limits = budget.node_policy(node_budget_policy) if node_budget_policy is not None else None
    resume_limits = continuation.policy(resume_policy, launcher, backend=native_backend) if resume_policy is not None else None
    if resume_limits is not None and role_backends:
        for role_name, role_cfg in role_backends.items():
            role_backend = role_cfg['native_backend']
            role_adapter = agent_backends.selected(role_cfg)
            if role_backend == native_backend and role_cfg['native_launcher_argv'] == launcher:
                role_cfg['resume_policy'] = resume_limits
            elif not role_adapter.supports_resume or (role_backend == 'codex' and not role_adapter.standard):
                role_cfg['resume_policy'] = None
            else:
                shared_keys = ('max_attempts', 'output_repair', 'output_only', 'execution_wake', 'automatic_recovery')
                protocol_defaults = {k: v for k, v in (agent_backends.provider(role_backend).resume_policy_defaults() or {}).items()
                                     if k in ('protocol', 'usage_scope')}
                role_resume_raw = {**protocol_defaults,
                                   **{k: resume_policy[k] for k in shared_keys if k in resume_policy}}
                if role_backend == native_backend and 'native_home' in resume_policy:
                    role_resume_raw['native_home'] = resume_policy['native_home']
                elif role_backend == 'codex' and role_resume_raw.get('output_only'):
                    codex_home = agent_backends.provider('codex').default_home()
                    if codex_home is not None and Path(codex_home).is_absolute():
                        role_resume_raw['native_home'] = str(Path(codex_home).resolve())
                role_cfg['resume_policy'] = continuation.policy(
                    role_resume_raw, role_cfg['native_launcher_argv'], backend=role_backend)
    fragment_limits = checkpoint.policy(worker_fragment_policy) if worker_fragment_policy is not None else None
    if fragment_limits is not None:
        fragment_limits.setdefault('context_handoff_version',2)
        w_backend_settings = role_backends.get('W', backend_settings)
        if ('max_context_windows' in fragment_limits
                and agent_backends.selected(w_backend_settings).observation_capability('compactions').get('status')!='supported'):
            raise ValueError('W context-window observation requires supported native compaction observation')
        w_resume_limits = w_backend_settings['resume_policy'] if 'resume_policy' in w_backend_settings else resume_limits
        if w_resume_limits is None or node_limits is None:
            raise ValueError('W fragments require frozen turn-scoped launcher and original node budgets')
        if 'stage_intent' not in contracts.result_schema('W', contracts.HANDOFF_PROTOCOL)['properties']:
            raise ValueError('W fragments require the complete stage-intent schema; protocol13 is not enabled')
    if resume_limits is not None and node_limits is None:
        raise ValueError('Continuation requires explicit original node budgets')
    share_limits = role_share.policy(role_budget_policy) if role_budget_policy is not None else None
    if share_limits is not None and node_limits is None:
        raise ValueError('Role budget shares require explicit original node budgets')
    delivery_limits = None
    if delivery_policy is not None:
        from . import delivery
        delivery_limits = delivery.policy(delivery_policy, root=identity_root)
        if node_limits is None:
            raise ValueError('Delivery requires explicitly frozen all-role node budgets')
    if candidate_audit_policy is not None:
        if candidate_audit_policy != {'version': 1} or type(candidate_audit_policy.get('version')) is not int:
            raise ValueError('Unsupported candidate audit policy')
        if delivery_limits is None or delivery_limits['adapter'] is None:
            raise ValueError('Candidate audit requires an explicit isolated delivery adapter')
        if 'audit' not in delivery_limits['adapter'].get('capabilities', ['audit']):
            raise ValueError('Candidate audit was required but the adapter declares no audit capability')
    production = delivery_limits is not None and delivery_limits['adapter'] is not None and (observer is not None or experiment_mode == 'local')
    selection_limits = shortlist.policy(selection_policy) if selection_policy is not None else None
    if selection_limits is not None and not production:
        raise ValueError('Control selection requires public observations and an isolated delivery adapter')
    settings = dict(goal_id="scid-hwa-" + uuid.uuid4().hex[:12], objective=text,
        public_root=str(public_identity), native_launcher_argv=list(launcher),
        max_tokens=max_tokens, max_seconds=max_seconds, max_steps=max_steps, time_budget_basis="active",
        model=model, reasoning_effort=reasoning_effort, service_tier=service_tier,
        max_output_item_bytes=max_output_item_bytes,
        max_output_total_bytes=max_output_total_bytes,
        storage_policy=storage_limits)
    if wall_deadline is not None:
        settings['wall_deadline'] = wall_deadline
    if _existing_settings is None:
        if wall_deadline is None:
            settings['active_waiting_policy'] = 'excluded'
    else:
        # Operational edits retain the original accounting interpretation,
        # including absent legacy markers. They cannot refund consumed time.
        settings.pop('time_budget_basis')
        for key in ('time_budget_basis', 'active_waiting_policy'):
            if key in _existing_settings:
                settings[key] = _existing_settings[key]
    budget.waiting_is_free(settings)
    settings.update(backend_settings)
    if role_backends:
        settings['role_backends'] = role_backends
    if frozen_project is not None:
        settings['project'] = frozen_project
    if ui is not None:
        settings['ui'] = dict(ui)
    from .protocol import CURRENT
    if frozen_profiles is not None:
        settings['role_profiles'] = frozen_profiles
        if _existing_settings is None or 'role_profile_declarations' in _existing_settings:
            # Preserve inheritance in editable declarations: a role permission
            # default is not an explicit per-role model selection.
            from copy import deepcopy
            settings['role_profile_declarations']=deepcopy(role_profiles or {})
    if worker_profiles is not None:
        settings['worker_profiles'] = worker_profiles
        settings['role_profile_declarations'] = role_profiles or {}
    if frozen_skills is not None:
        settings['skills'] = frozen_skills
    settings['handoff_protocol']=CURRENT
    settings['selection_protocol']=1
    settings['node_budget_mode'] = node_budget_mode
    settings['final_a_completion_policy'] = dict(version=1)
    settings['experiment_mode'] = experiment_mode
    # Omission keeps historical settings identities unchanged and means denied.
    if allow_early_receipt:
        settings['allow_early_receipt'] = True
    if frozen_execution is not None:
        settings['execution_config']=frozen_execution
    if resource_policy is not None:
        settings['execution_resource_policy']=resource_policy
    if decision_contract_version is not None:
        settings['decision_contract_version'] = decision_contract_version
    if portfolio_limits is not None:
        settings['portfolio_policy'] = portfolio_limits
    if fragment_limits is not None:
        settings['worker_fragment_policy'] = fragment_limits
    if candidate_audit_policy is not None:
        settings['candidate_audit_policy'] = dict(candidate_audit_policy)
    if selection_protocol is not None:
        settings['selection_protocol'] = selection_protocol
    if advice is not None:
        settings['role_guidance'] = advice
    if delivery_limits is not None:
        settings['delivery_policy'] = delivery_limits
        reserve = budget.delivery_reserve(settings)
        if ((max_tokens is not None and reserve['tokens'] > max_tokens)
                or (max_seconds is not None and reserve['seconds'] > max_seconds)
                or reserve['steps'] > max_steps):
            raise ValueError('Delivery reservation exceeds original total authorization')
    if review_limits is not None:
        settings['delivery_review_policy'] = review_limits
    if resume_limits is not None:
        settings['resume_policy'] = resume_limits
    from . import session_store
    session_store.freeze(settings, previous=_existing_settings, fork=_identity_root is not None,
                         root=identity_root, public=public_identity)
    if node_limits is not None:
        settings['node_budget_policy'] = node_limits
        if node_budget_policy_origin is not None:
            settings['node_budget_policy_origin'] = node_budget_policy_origin
    if share_limits is not None:
        settings['role_budget_policy'] = share_limits
    if selection_limits is not None:
        settings['selection_policy'] = selection_limits
    if observer is not None:
        settings['history_observer'] = observer
    if search_limits is not None:
        settings['search_policy'] = search_limits
        if search_policy_origin is not None:
            settings['search_policy_origin'] = search_policy_origin
        settings['candidate_nomination_policy'] = nomination_limits
    if _existing_settings is not None:
        for key in ('supervision_policy', 'supervision_budget_basis'):
            if key in _existing_settings:
                from copy import deepcopy
                settings[key] = deepcopy(_existing_settings[key])
    elif search_limits is not None and supervision_policy is not None:
        settings['supervision_policy'] = supervision.policy(supervision_policy)
        if max_tokens is None and max_seconds is None:
            raise ValueError('Adaptive reflection requires W-first strategy and a finite original shared budget')
        settings['supervision_budget_basis'] = dict(max_tokens=max_tokens, max_seconds=max_seconds)
    if correction_limits is not None:
        settings['correction_policy'] = correction_limits
    if review_policy is not None:
        settings['formal_review_policy'] = dict(review_policy)
    if authority_policy is not None:
        settings['execution_authority_policy'] = dict(authority_policy)
    # The operation owner passes the complete normalized declarations before
    # publishing originals/control state, including for direct prepare callers.
    from .protocol import require_current_behavior
    require_current_behavior(settings)
    agent_backends.selected(backend_settings).validate_preparation(settings)
    for role_name, role_cfg in role_backends.items():
        role_row = (frozen_profiles or {}).get(role_name, {})
        role_scoped = {**settings, **role_cfg,
            'model': role_row.get('model', model),
            'reasoning_effort': role_row.get('reasoning_effort'),
            'service_tier': role_row.get('service_tier'),
            'role_profiles': {role_name: role_row},
            'worker_profiles': None}
        agent_backends.selected(role_cfg).validate_preparation(role_scoped)
    if validate_only:
        if _existing_settings is not None:
            skill_supply.validate(root, settings)
        return settings
    from .instance_owner import creation
    with creation(root):
        root.mkdir(parents=True)
        if _on_created is not None:
            _on_created(root)
        # Include newly created parents and this root before writing originals.
        with creation(root):
            globals_ = root / 'project/global'
            (globals_ / 'updates').mkdir(parents=True)
            sources = [(globals_ / 'objective.md', text), *[
                (globals_ / 'updates' / f'{index:03d}.md', update)
                for index, update in enumerate(updates, 1)]]
            settings['global_materials'] = []
            for index, (source, contents) in enumerate(sources):
                generated = objective_text is not None if index == 0 else _user_update_texts is not None
                if generated:
                    contracts.atomic_files.publish_bytes(source, contents.encode('utf-8'))
                    source.chmod(0o400)
                else:
                    source = Path(original_globals[index]).absolute()
                    contracts.record_path(source)
                    if source.read_text(encoding='utf-8') != contents:
                        raise ValueError('Original global text changed before preparation')
                logical = 'objective.md' if index == 0 else f'updates/{index:03d}.md'
                settings['global_materials'].append(dict(
                    source=source.relative_to(root).as_posix() if source.is_relative_to(root) else str(source),
                    size_bytes=source.stat().st_size, path='inputs/global/' + logical))
            if _source_facts_factory is not None:
                if source_restrictions:
                    raise ValueError('Staged source facts cannot replace external source declarations')
                source_facts = _source_facts_factory(root, settings['global_materials'])
                if not isinstance(source_facts, list):
                    raise ValueError('Staged source preparation must return exact configured declarations')
            settings['source_provenance'] = qualification.freeze_sources(root, source_facts, original_globals, settings['global_materials'],
                policy=storage_limits,context=storage_context,
                source_kind='managed_frozen' if _source_facts_factory is not None else 'mutable')
            if identity_root != root.resolve() and (objective_text is not None or _user_update_texts is not None or _source_facts_factory is not None):
                # This original is created by prepare itself. Freeze its final logical
                # location before sealing; supplied external originals keep their identity.
                provenance_path = root / settings['source_provenance']['path']
                provenance = contracts.read(provenance_path)
                for index, mapping in enumerate(provenance['globals']):
                    if index == 0 and objective_text is None or index > 0 and _user_update_texts is None:
                        continue
                    relative = 'project/global/objective.md' if index == 0 else f'project/global/updates/{index:03d}.md'
                    generated = mapping['origin']
                    if generated['path'] != str((root / relative).resolve()):
                        raise ValueError('Generated global lost its exact preparation original')
                    generated['path'] = str(identity_root / relative)
                if _source_facts_factory is not None:
                    for declaration in provenance['declarations']:
                        source_path = Path(declaration['origin']['path'])
                        if source_path.is_relative_to(root.resolve()):
                            declaration['origin']['path'] = str(identity_root / source_path.relative_to(root.resolve()))
                contracts.write(provenance_path, provenance)
                settings['source_provenance'] = qualification._ref(root, provenance_path)
            if review_policy is not None:
                settings['formal_review_policy']=formal_review.freeze_contract(root)
            if authority_policy is not None:
                settings['execution_authority_policy']=execution_authority.freeze_configuration(root)
            skill_supply.validate(root, settings)
            contracts.write(root / "settings.json", settings)
            contracts.write(root / "settings-identity.json",
                            dict(path="settings.json"))
            from . import accepted_budget, accepted_prefix
            from . import accepted_search
            search_seed=accepted_search.empty() if _fork_search_seed is None else _fork_search_seed
            if _fork_search_seed is None:
                if settings.get('supervision_policy') is not None:
                    search_seed['supervision']=supervision.empty(settings['supervision_policy'])
                prefix_seed,search_rows=None,None
            else:
                prefix_seed,search_rows,search_seed=accepted_prefix.fork_seed(
                    root,settings,search_seed=search_seed,identity_root=identity_root)
            search_ref=accepted_prefix.initialize(root,search_seed=search_seed,identity_root=identity_root)
            # fork_seed has accepted the manifest's exact scientific cut. Pass
            # that birth fact before any first-task quota check; discovering a
            # manifest during later job admission must not change accounting.
            accepted_budget.initialize(root,settings,identity_root=identity_root,search_seed=search_seed,
                search_ref=search_ref,prefix_seed=prefix_seed,search_rows=search_rows,
                is_fork=prefix_seed is not None)
            with storage.mutation(root,0,policy=storage_limits,
                                  context=storage.Deadline(65 if max_seconds is None else max_seconds)):
                pass
    return settings


@contextmanager
def _writer(root):
    from .instance_owner import lease
    with lease(root), _local_writer(root):
        yield


@contextmanager
def _writer_from_base(root, *, base):
    from .instance_owner import lease
    with lease(root), _local_writer_from_base(root, base=base):
        yield


_controller_writers = ContextVar('controller_writers', default=frozenset())


def require_writer(root):
    if (os.getpid(), str(Path(root).resolve())) not in _controller_writers.get():
        raise RuntimeError('Original controller writer is required for audit recovery')


@contextmanager
def _local_writer(root, *, descriptor=None):
    """Independent controller entry produces its original settings once."""
    with _local_writer_from_base(root, base=contracts.settings(root), descriptor=descriptor):
        yield


@contextmanager
def _local_writer_from_base(root, *, base, descriptor=None):
    from .protocol import require_current_base
    require_current_base(root, base=base)
    owned = descriptor is None
    if owned:
        descriptor = os.open(root / "host-run.lock",
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    else:
        opened=os.fstat(descriptor);current=os.stat(root/'host-run.lock',follow_symlinks=False)
        if (opened.st_dev,opened.st_ino)!=(current.st_dev,current.st_ino):
            raise ValueError('Detached controller lost the original writer lock')
    try:
        opened=os.fstat(descriptor);current=os.stat(root/'host-run.lock',follow_symlinks=False)
        if (not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(current.st_mode)
                or opened.st_nlink!=1 or current.st_nlink!=1
                or (opened.st_dev,opened.st_ino)!=(current.st_dev,current.st_ino)):
            raise ValueError('Original controller writer lock changed')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("This research loop already has a running controller") from error
        token = _controller_writers.set(_controller_writers.get() | {(os.getpid(), str(Path(root).resolve()))})
        try:
            with handoff_state.scope(root):
                yield
        finally:
            _controller_writers.reset(token)
    finally:
        if owned:os.close(descriptor)


@contextmanager
def _inactive_on_error(root, reason='controller_failed'):
    """Reconcile failed control while its caller still owns the writer."""
    try:
        yield
    except BaseException as error:
        try:
            budget.inactive(root, reason)
        except BaseException as stop_error:
            try:
                note = getattr(error, 'add_note', None)
                if callable(note):
                    note(f'Budget reconciliation failed ({type(stop_error).__name__}): {stop_error}')
            except BaseException:
                pass  # Optional diagnostics cannot replace the original failure.
        raise


def run(root: Path) -> dict:
    """Reconstruct routing from sealed nodes; never replay an uncertain launch."""
    from .protocol import require_current
    require_current(root)
    root = Path(root).resolve()
    with _writer(root), _inactive_on_error(root):
        result = _run(root)
        from . import control_operations
        control_operations.apply_pending_budget(root)
        return result


def _record(root, step):
    return root / "native-evidence" / f"{step:03d}"


class _AutomaticRecoveryUnavailable(continuation.ResumeUnavailable):
    def __init__(self, reason, *, paused=False, inventory=None):
        self.status = 'paused' if paused else 'automatic_recovery_stopped'
        self.inventory = inventory
        super().__init__(reason)


def _recovery_status(error):
    """Only an attempted output repair reports output_repair_unavailable.

    Any other refused recovery keeps its own status, else the generic
    recovery_unavailable status; its exact reason travels in result.reason.
    """
    return getattr(error, 'status', None) or 'recovery_unavailable'


def _recovery_state(root, step, decision):
    """Bind mutable scheduling facts to this exact accepted source attempt."""
    record = Path(decision['source_record'])
    if record != execution.record(root, step) or record.resolve() != record:
        raise ValueError('Automatic recovery source attempt changed')
    path = record / 'automatic-recovery.json'
    counters = decision['counters']
    binding = dict(version=1, task_ref=contracts.record_ref(root / 'jobs' / f'{step:03d}.json'),
        source_intent_ref=contracts.record_ref(record / 'native-intent.json'),
        source_attempt=decision['source_attempt'], action=decision['action'], reason=decision['reason'])
    saved = contracts.read(contracts.regular(path)) if path.exists() else None
    if saved is not None:
        if any(saved.get(key) != value for key, value in binding.items() if key not in {'action', 'reason'}):
            raise ValueError('Automatic recovery schedule lost its original task')
        for key in ('local_wait_seconds', 'service_wait_seconds'):
            if type(saved.get(key)) not in (int, float) or not math.isfinite(saved[key]) or saved[key] < 0:
                raise ValueError('Automatic recovery waiting consumption changed')
        if (saved.get('retry_count') != counters['retries'] or saved.get('continue_count') != counters['continues']
                or not math.isclose(saved['service_wait_seconds'], counters['wait_seconds'] + saved['local_wait_seconds'], abs_tol=1e-8)):
            raise ValueError('Automatic recovery schedule changed its consumed counters')
    if saved is None:
        delay = max(0., float(decision.get('delay_seconds') or 0.))
        now = time.time()
        saved = dict(binding, status='waiting', scheduled_at=_recovery_utc(now),
            next_attempt_at=_recovery_utc(now + delay), delay_seconds=delay,
            local_wait_seconds=0., service_wait_seconds=float(counters['wait_seconds']),
            retry_count=counters['retries'], continue_count=counters['continues'])
    else:
        saved.update(binding)
    return path, saved


def _recovery_utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _recovery_remaining(saved, policy):
    """UTC grants re-arbitration only; clock anomalies get one finite delay."""
    cap = float(policy['max_backoff_seconds'])
    try:
        stamp = datetime.fromisoformat(saved['next_attempt_at'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError('UTC recovery deadline required')
        remaining = stamp.timestamp() - time.time()
        if not math.isfinite(remaining) or remaining > cap:
            raise ValueError('Recovery deadline is outside its bounded window')
        return max(0., remaining)
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        remaining = min(float(policy['initial_backoff_seconds']), cap)
        saved.update(next_attempt_at=_recovery_utc(time.time() + remaining),
            limitation='Saved UTC deadline was not comparable; a bounded interval precedes fresh arbitration')
        return remaining


def _wait_automatic_recovery(root, step, decision, *, inventory):
    require_writer(root)
    job = (inventory.job if inventory is not None else
        contracts.read(contracts.regular(root / 'jobs' / f'{step:03d}.json')))
    contracts.require_task_view_version(job)
    path, saved = _recovery_state(root, step, decision)
    policy = configuration_updates.for_step(root, step)['resume_policy']['automatic_recovery']
    # A positively verified format rejection needs no capacity backoff. Keep
    # any consumed wait from an older stopped schedule without inventing more.
    remaining = 0. if decision.get('format_fallback') is True and decision.get('delay_seconds') == 0 else _recovery_remaining(saved, policy)
    if saved['service_wait_seconds'] + remaining > policy['max_wait_seconds']:
        saved.update(status='stopped', next_attempt_at=None, limitation='automatic_recovery_wait_limit')
        contracts.write(path, saved)
        raise _AutomaticRecoveryUnavailable('automatic_recovery_wait_limit', inventory=inventory)
    saved['status'] = 'waiting'
    contracts.write(path, saved)
    budget.transition(root, 'waiting', 'automatic_service_backoff')
    until = time.monotonic() + remaining
    try:
        # The writer excludes concurrent budget amendments during this wait.
        # Observe the full ledger once, at the same clock sample used to anchor
        # its local deadline. Fresh acceptance still belongs to automatic_start.
        stamp = budget.clock_stamp()
        limits = budget.snapshot(root, sample_stamp=stamp)
        final_transport=False
        final_deadline=None
        source_intent=contracts.read(contracts.regular(path.parent/'native-intent.json'))
        if (source_intent.get('budget_slice') or {}).get('final_return') is not None and decision.get('work_repair') is None:
            current=continuation.automatic_decision(root,step,inventory=inventory)
            if current == decision and current['action'] in {'retry','continue'}:
                job=contracts.read(contracts.regular(root/'jobs'/f'{step:03d}.json'))
                settings=inventory.policy if inventory is not None else configuration_updates.for_step(root,step)
                outcome=inventory.native_outcome if inventory is not None else contracts.native_outcome(path.parent)
                accepted=budget.final_a_return(root,job,source_intent)
                final_transport=(accepted is not None and
                    continuation.known_recovery_stop(path.parent,policy=settings,intent=source_intent,outcome=outcome))
                final_deadline=budget.final_wall_deadline(root,accepted,settings)
        wall=None
        if limits.get('wall_deadline_bounded') and not final_transport:
            policy_facts=inventory.policy if inventory is not None else configuration_updates.for_step(root,step)
            wall=policy_facts['wall_deadline']
        active = limits['time_budget_basis'] == 'active'
        remaining_seconds = limits['seconds_remaining']
        shared_until = (None if remaining_seconds is None else
            stamp['at_boottime' if active else 'at_unix'] + remaining_seconds)
        while True:
            if (root / 'pause.request').exists():
                saved.update(status='paused', limitation='User pause prevents automatic continuation')
                contracts.write(path, saved)
                budget.transition(root, 'paused', 'automatic_recovery_paused')
                raise _AutomaticRecoveryUnavailable('automatic_recovery_paused', paused=True, inventory=inventory)
            # BOOTTIME includes same-boot suspend; service wait below deliberately
            # uses MONOTONIC and only counts this controller's actual waiting.
            shared_now = host_clock.boottime() if active else time.time()
            # New active policies hold their shared balance during waiting.
            # Existing charged waits and elapsed budgets keep their deadline.
            shared_left = (float('inf') if shared_until is None else
                max(0., remaining_seconds if not limits['waiting_consumes_budget'] else shared_until - shared_now))
            if wall is not None:
                wall_left = wall['at_boottime'] - host_clock.boottime() if wall['boot_id']==stamp['boot_id'] else 0.
                shared_left = min(shared_left, max(0.,wall_left))
            if final_transport:
                shared_left = float('inf')
            if final_deadline is not None:
                final_left=(final_deadline['at_boottime']-host_clock.boottime()
                    if final_deadline['boot_id']==stamp['boot_id'] else 0.)
                if final_left<=0:
                    saved.update(status='stopped',next_attempt_at=None,limitation='worker_resume_node_exhausted')
                    contracts.write(path,saved)
                    raise budget.NodeBudgetUnavailable('worker_resume_node_exhausted')
                shared_left=min(shared_left,final_left)
            if shared_left <= 0:
                saved.update(status='stopped', next_attempt_at=None, limitation='wall_limit')
                contracts.write(path, saved)
                raise budget.NodeBudgetUnavailable('wall_limit')
            left = max(0., until - time.monotonic())
            if left <= 0:
                break
            allowance = policy['max_wait_seconds'] - saved['service_wait_seconds']
            if allowance <= 0:
                saved.update(status='stopped', next_attempt_at=None, limitation='automatic_recovery_wait_limit')
                contracts.write(path, saved)
                raise _AutomaticRecoveryUnavailable('automatic_recovery_wait_limit', inventory=inventory)
            before = time.monotonic()
            try:
                time.sleep(min(1., left, allowance, shared_left))
            finally:
                # Only this live controller's monotonic wait is added. Offline
                # gaps and unknown crash tails are never inferred from UTC.
                elapsed = max(0., time.monotonic() - before)
                saved['local_wait_seconds'] += elapsed
                saved['service_wait_seconds'] += elapsed
                contracts.write(path, saved)
        saved['status'] = 'ready'
        contracts.write(path, saved)
        current = continuation.automatic_decision(root, step,inventory=inventory)
        if current['action'] not in {'retry', 'continue'}:
            paused = (root / 'pause.request').exists()
            saved.update(status='paused' if paused else 'stopped', next_attempt_at=None, limitation=current['reason'])
            contracts.write(path, saved)
            if paused:
                budget.transition(root, 'paused', 'automatic_recovery_paused')
            raise _AutomaticRecoveryUnavailable(current['reason'], paused=paused, inventory=inventory)
        try:
            continuation.automatic_start(root, step, current,inventory=inventory,
                recovery_wait=dict(waited_seconds=saved['local_wait_seconds'], record_ref=contracts.record_ref(path)))
        except continuation.ResumeUnavailable as error:
            paused = (root / 'pause.request').exists()
            saved.update(status='paused' if paused else 'stopped', next_attempt_at=None, limitation=str(error))
            contracts.write(path, saved)
            if paused:
                budget.transition(root, 'paused', 'automatic_recovery_paused')
            raise _AutomaticRecoveryUnavailable(str(error), paused=paused, inventory=inventory) from error
        except budget.NodeBudgetUnavailable as error:
            saved.update(status='stopped', next_attempt_at=None, limitation=error.reason)
            contracts.write(path, saved)
            raise
        saved['status'] = 'started'
        contracts.write(path, saved)
    finally:
        if saved['status'] != 'paused':
            budget.transition(root, 'advance', 'automatic_recovery_arbitration')


def _native_call(root, step, *, launch=False, operation=None):
    """One controller consumer owns all automatic recovery scheduling."""
    call = operation if operation is not None else native.execute_native if launch else native.wait_native
    while True:
        inventory=None
        try:
            return call(root, step)
        except continuation.AutomaticRecoveryRequired as error:
            inventory=error.inventory
            try:
                _wait_automatic_recovery(root, step, error.decision,inventory=error.inventory)
            except budget.NodeBudgetUnavailable as stopped:
                if error.decision.get('work_repair') is not None:
                    return continuation.finish_automatic_work(root, step, error.decision, stopped.reason,inventory=error.inventory)
                raise
            # automatic_start has already spawned this accepted attempt. Its
            # receipts can still be unpublished; collection must not spawn it
            # again in that window. Ordinary reentry keeps the default flag.
            call = partial(native.wait_native, _reentry_started=True)
        except (OutputRepairRequired, budget.NodeBudgetUnavailable):
            raise
        except Exception as error:
            # Native collection can fail before seal_or_repair raises its typed
            # recovery request. The same arbiter still owns eligibility and
            # finite scheduling; an exception must not bypass that decision.
            if isinstance(error, contracts.IncompleteNativeTurnError) and error.inventory is not None:
                inventory = error.inventory
            integrity_error = isinstance(error, ValueError) and not isinstance(error, contracts.IncompleteNativeTurnError)
            stopped = None
            decision = None
            try:
                decision = continuation.automatic_decision(root, step,inventory=inventory)
                if decision.get('action') == 'stop' and decision.get('source_record'):
                    path, saved = _recovery_state(root, step, decision)
                    paused = (root / 'pause.request').exists()
                    saved.update(status='paused' if paused else 'stopped', next_attempt_at=None, limitation=decision['reason'])
                    contracts.write(path, saved)
                    stopped = _AutomaticRecoveryUnavailable(decision['reason'], paused=paused, inventory=inventory)
            except (OSError, ValueError, KeyError, TypeError):
                pass
            # Integrity and exact-original failures retain their original typed
            # exception even when a separate recovery decision also says stop.
            if stopped is not None and not integrity_error:
                raise stopped
            if (not integrity_error and decision is not None
                    and decision.get('action') in {'retry', 'continue'}):
                _wait_automatic_recovery(root, step, decision, inventory=inventory)
                call = partial(native.wait_native, _reentry_started=True)
                continue
            raise


def _parents(*steps):
    return list(dict.fromkeys(step for step in steps if step is not None))


def _launch_limit(root, settings, *, role=None, evidence_return=None, has_prior_work=False, rework_job=None):
    limits = budget.snapshot(root, settings)
    if budget_limits.reached(limits['seconds_remaining']):
        return "wall_limit"
    if role=='W' and rework_job is not None:
        # Before W exists, the retained A and exact return binding identify
        # which rework window applies. A prepared W carries its own threshold.
        action=(('continue_w' if (evidence_return or {}).get('kind')=='delivery_correction'
            else 'resume_research') if delivery_review.scope(rework_job)=='delivery_review' else None)
        refusal=delivery_review.rework_reason(rework_job,seconds_remaining=limits['seconds_remaining'],action=action)
        if refusal is not None:
            return refusal
    observed = native.usage(root)
    if budget_limits.reached(budget_limits.remaining(limits['max_tokens'],
            observed.get('accounted_tokens',observed['observed_tokens']))):
        return "token_limit"
    correction = (evidence_return or {}).get('kind')=='delivery_correction'
    if (limits.get('wall_deadline_bounded') is True
            and role=='W' and (correction or has_prior_work)
            and limits['seconds_remaining'] is not None
            and limits['seconds_remaining']<MIN_FRESH_WORKER_SECONDS):
        return 'delivery_correction_window_unavailable' if correction else 'worker_followup_window_unavailable'
    return None


def _finish(root, settings, status, completed, last, *, reason=None, next_role=None, correction_trigger=None):
    budget.inactive(root, status)
    result = dict(status=status, goal_id=settings["goal_id"], completed_steps=completed,
        last_step=completed or None, usage=native.usage(root),
        goal_completion="not_asserted", unmet_goal=settings["objective"])
    head = accepted_budget.read(root)
    events, _ = budget._events_from_state(head)
    state = budget.closeout_state(root, events=events)
    actions = state['actions']
    confirmed = [row['outcome']['result'] for row in actions if row['outcome'] is not None
        and row['intent']['action_kind'] == 'confirm' and row['outcome']['result']['status'] == 'confirmed']
    if actions:
        last_action = actions[-1]
        pending = last_action['outcome'] is None or last_action['outcome']['result']['status'] == 'unknown' or (
            last_action['intent']['action_kind'] == 'submit' and last_action['outcome']['result']['status'] == 'confirmed')
        result['current_actual'] = 'unknown' if state['unresolved_operations'] or pending else confirmed[-1] if confirmed else None
    if last is not None:
        result.update(role=last["role"], scientific_route=last.get("next_action", ""),
            route_reason=last.get("route_reason", ""), summary=contracts.result_summary(last),
            limitations=last["limitations"],
            scientific_output_path=str(execution.raw(root, completed)))
        if head.row(f'job/{completed:03d}') is not None:
            control = contracts.read(_record(root, completed) / 'result-identity.json').get('control_outcome')
            if control is not None:
                result['control_outcome'] = control
            completion = contracts.read(execution.record(root, completed) / 'native-outcome.json').get('final_a_completion')
            if completion is not None:
                result['final_overrun'] = completion['final_overrun']
    if reason is not None:
        result["reason"] = reason
    if next_role is not None:
        result["next_role"] = next_role
    if correction_trigger is not None:
        result['correction_trigger'] = correction_trigger
    return result


def _technical_pause_result(root, settings, completed, last, *, job, record, outcome):
    """Project an original transport stop without granting replay permission."""
    from .native_usage import actionable_stop
    diagnostic=actionable_stop(outcome)
    stopped,source_facts=continuation.technical_stop_facts(root,job,record,outcome)
    if diagnostic is not None and stopped is not None:
        stopped=dict(stopped,technical_diagnostic=diagnostic)
    elif diagnostic is not None:
        stopped=dict(reason=diagnostic['code'],stage=diagnostic['phase'],
            repair_scope='original_native_call',supported_actions=[],
            technical_diagnostic=diagnostic,
            prerequisite=('Reconcile the exact original native call before any new turn; preserve consumed budgets.'
                if diagnostic['original_call_state']=='unknown' else
                'Inspect the exact retained native outcome before selecting an existing supported recovery action.'))
    if stopped is None:return None
    if ((diagnostic is None or diagnostic['original_call_state']=='terminal')
            and stopped.get('phase')=='native_failure'
            and _unavailable_consultation_route(root,settings,completed,last,
                job=job,record=record,outcome=outcome,source_facts=source_facts,reason=stopped['reason'])):
        return _run(root)
    result=_finish(root,settings,'technical_pause',completed,last,
        reason=stopped['reason'],next_role=job['role'])
    result.update(technical_stop=stopped,stage=stopped['stage'],
        pending_step=job['step'],pending_role=job['role'],repair_scope=stopped['repair_scope'],
        supported_actions=stopped['supported_actions'])
    if diagnostic is not None:result['technical_diagnostic']=diagnostic
    return result


def _automatic_pause_result(root, settings, completed, last, *, job, error):
    inventory = getattr(error, 'inventory', None)
    if inventory is not None and inventory.native_outcome is not None:
        record, outcome = inventory.record, inventory.native_outcome
    else:
        record = execution.record(root, job['step'])
        outcome = contracts.native_outcome(record) if (record / 'native-outcome.json').exists() else None
    if outcome is not None:
        pause = _technical_pause_result(root, settings, completed, last, job=job, record=record, outcome=outcome)
        if pause is not None:
            return pause
    return _finish(root, settings, _recovery_status(error), completed, last,
        reason=str(error), next_role=job['role'])


def _unavailable_consultation_route(root, settings, completed, last, *, job, record, outcome, source_facts, reason):
    """A finite optional-advice failure returns only existing W science."""
    from . import native_recovery
    if native_recovery.provider_quota_exhausted(outcome.get('native_failure')):return False
    exhausted={'automatic_recovery_attempt_limit','automatic_recovery_retry_limit',
        'automatic_recovery_continue_limit','automatic_recovery_wait_limit'}
    target=job.get('evidence_return') or {}
    if (reason not in exhausted or job.get('purpose')!='worker_consultation'
            or job.get('role') not in {'H','A','E'}
            or target!={'role':'W','step':completed} or not isinstance(last,dict)
            or last.get('role')!='W'
            or last.get('stage_intent')!={'H':'revise_h','A':'review','E':'extract'}[job['role']]
            or not any(ref['path']==f'inputs/parents/{completed:03d}/conclusion.json' for ref in job['direct_refs'])):
        return False
    from . import accepted_budget
    head=source_facts['head']
    retained=accepted_budget.unavailable_consultation(root,head=head)
    if retained is not None:
        if (retained['job_ref']!=contracts.record_ref(root/'jobs'/f'{job["step"]:03d}.json')
                or retained['native_intent_ref']!=contracts.record_ref(record/'native-intent.json')
                or retained['reason']!=reason):
            return False
        contracts.write(root/'host-history/controller-route.json',retained['route'])
        return True
    schedule=source_facts['schedule']
    if (not source_facts['source_verified'] or schedule.get('status') not in {'stopped','paused'}
            or (schedule.get('limitation') or schedule.get('reason'))!=reason
            or schedule.get('source_attempt')!=source_facts['attempt']
            or schedule.get('source_intent_ref')!=contracts.record_ref(record/'native-intent.json')
            or schedule.get('task_ref')!=contracts.record_ref(root/'jobs'/f'{job["step"]:03d}.json')):
        return False
    if head['closeout'] is not None or head['final_return'] is not None:
        return False
    original=source_facts['intent']
    if not continuation._native_failure_scope(job,original,outcome):return False
    stopped_writer=source_facts['stopped_writer']
    if stopped_writer is None:return False
    current_h=head['search']['last_h']
    parents=_parents(current_h,completed)
    instruction=guidance.unavailable_advice(completed,role=job['role'],advice_step=job['step'])
    route=dict(version=1,goal_id=settings['goal_id'],
        source=dict(step=completed,seal_ref=contracts.record_ref(execution.origin(root,completed)/'result-identity.json')),
        completed=completed,current_h=current_h,current_w=completed,
        resume_seq=(head['resume'] or {}).get('seq'),next_step=job['step']+1,
        unavailable_ref=dict(path=str(record/'consultation-unavailable.json')),
        route=dict(role='W',parents=parents,instruction=instruction,evidence_return=None,
            correction_request=None,author_correction=None),supervision_request=None)
    failed_keys=('native_started','terminal_observed','cleanup','stop_reason')
    if native_recovery.completed_report_missing(outcome):failed_keys+=('returncode','output_status')
    receipt=dict(version=1,step=job['step'],job_ref=contracts.record_ref(root/'jobs'/f'{job["step"]:03d}.json'),
        native_intent_ref=contracts.record_ref(record/'native-intent.json'),
        outcome_ref=contracts.file_ref(record/'native-outcome.json'),
        requester_step=completed,requester_seal_ref=route['source']['seal_ref'],reason=reason,
        counters=dict(retries=schedule['retry_count'],continues=schedule['continue_count'],
            wait_seconds=schedule['service_wait_seconds']),stopped_writer=stopped_writer,
        failed_outcome={key:outcome.get(key) for key in failed_keys},route=route)
    accepted_budget.close_unavailable_consultation(root,base=head.base,job=job,record=record,
        intent=original,outcome=outcome,stopped_writer=stopped_writer,receipt=receipt)
    contracts.write(root/'host-history/controller-route.json',route)
    return True


def _check_job(root, settings, step, role, parents, instruction, evidence_return, correction_request=None,
        author_correction=None, supervision_request=None, *, head, raw):
    """A retained node must be the exact job selected by its sealed predecessor."""
    if raw.get('fork_source'):
        from . import fork_runtime
        job = fork_runtime.build_selected_job(root, step)
        if (job['role'], job['instruction'], job.get('evidence_return'), job.get('correction_request'), job.get('author_correction'), job.get('supervision_request')) != (
                role, instruction, evidence_return, correction_request, author_correction, supervision_request):
            raise ValueError('Fork task differs from its exact bootstrap route')
        return job
    job = handoff_state.material_inputs(root, raw, sources={}, base=head.base, source=None)
    expected_refs = [dict(path=f"inputs/parents/{parent:03d}/conclusion.json",size_bytes=execution.raw(root,parent).stat().st_size)
        for parent in parents]
    if (evidence_return or {}).get('kind')=='formal_review':
        from . import formal_review
        formal_review.validate_job(root,job)
        expected_refs=[]
    if (job.get("step") != step or job.get("role") != role
            or job.get("goal_text") != settings["objective"]
            or job.get("public_root") != settings["public_root"]
            or job.get("direct_originals",job.get("direct_refs")) != expected_refs
            or job.get("instruction", "") != instruction
            or job.get("evidence_return") != evidence_return
            or (job.get('purpose')=='worker_consultation') != ((evidence_return or {}).get('role')=='W')
            or job.get('correction_request') != correction_request
            or job.get('author_correction') != author_correction
            or job.get('supervision_request') != supervision_request):
        raise ValueError("Retained job differs from the sealed scientific route")
    return job


def _route(root, step, role, result, job, current_h, current_w, *, audit_unavailable=False):
    instruction = result.get('route_reason', '')
    if guidance.advisory_assessment(job) and result.get('next_action') != 'continue_w':
        raise ValueError('Ordinary advisory A cannot dispatch scientific work or finalize')
    if job.get('purpose') == 'worker_consultation':
        target = job.get('evidence_return')
        if (role not in {'H','A','E'} or not isinstance(target,dict) or set(target)!={'role','step'}
                or target.get('role')!='W' or type(target.get('step')) is not int
                or not 0<target['step']<step
                or not any(ref['path']==f'inputs/parents/{target["step"]:03d}/conclusion.json' for ref in job['direct_refs'])):
            raise ValueError('Consultation has no exact W requester')
        requester = handoff_state.read_sealed(root,target['step'])
        if requester['role']!='W' or requester.get('stage_intent')!={'H':'revise_h','A':'review','E':'extract'}[role]:
            raise ValueError('Consultation requester differs from its authored route')
        return Route(role='W',parents=_parents(step if role=='H' else current_h,target['step'],step),
            instruction=(guidance.extraction_return(step,target['step']) if role=='E'
                else guidance.consultation_return(target['step'],step)),
            current_h=step if role=='H' else current_h,current_w=target['step'])
    bound = delivery_review.binding(job)
    if bound is not None:
        parents = _parents(current_h,current_w,step)
        if bound['kind']=='delivery_review':
            if result['next_action'] in {'continue_w','resume_research'}:
                refusal=delivery_review.rework_reason(job,action=result['next_action'])
                if refusal is not None:
                    raise ValueError('Delivery review rework is closed: '+refusal)
                parents=_parents(*parents,bound['step'],
                    *[int(Path(ref['path']).parts[2]) for ref in job.get('direct_refs',[])])
                from . import configuration_updates
                has_settings = (Path(root) / 'settings.json').exists()
                next_review = (configuration_updates.for_new_job(root, step + 1).get('delivery_review_policy') or {}
                    if has_settings else {})
                next_owner = (next_review.get('worker_delivery_owner') is True
                    if has_settings else job.get('worker_delivery_owner') is True)
                next_consult = (next_review.get('worker_review_consultation') is not False
                    if has_settings else job.get('worker_review_consultation') is not False)
                if result['next_action']=='resume_research':
                    return Route(role='W',parents=parents,
                        instruction=guidance.resume_research(step,result['decision_request'],instruction,
                            include_request=False,
                            worker_delivery_owner=next_owner,
                            worker_review_consultation=next_consult),
                        current_h=current_h,current_w=current_w)
                if bound['corrections_used']!=0:
                    raise ValueError('Delivery correction allowance is consumed')
                return Route(role='W',parents=parents,
                    instruction=guidance.delivery_correction(step,result['decision_request'],instruction,
                        include_request=False,
                        worker_delivery_owner=next_owner),
                    evidence_return=delivery_review.make('delivery_correction',step,1),
                    current_h=current_h,current_w=current_w)
            return Route(role=None,current_h=current_h,current_w=current_w)
        current_w=step
        context_handoff=False
        if result['stage_intent']=='continue':
            record=execution.record(root,step)
            ended=checkpoint.stage_end(root,job,record) if (record/'stage-end.json').exists() else None
            context_handoff=ended is not None and ended['reason'] in {
                'worker_context_review_due','worker_context_observation_unknown'}
        if result['stage_intent']=='handoff' or context_handoff:
            instruction=job.get('instruction','')+(' Latest W handoff: '+instruction if instruction else '')
            return Route(role='W',parents=_parents(current_h,step),instruction=instruction,
                evidence_return=delivery_review.make('delivery_correction',step,1),
                current_h=current_h,current_w=current_w)
        return Route(role='A',parents=_parents(current_h,step),
            instruction=guidance.delivery_reassessment(instruction),
            evidence_return=delivery_review.make('delivery_review',step,1),current_h=current_h,current_w=current_w)
    if role=='A' and _worker_led_final_required(job) and result.get('next_action') in {'finish','deliver'}:
        subjects=[int(Path(ref['path']).parts[2]) for ref in job.get('direct_refs',[])]
        return Route(role='A',parents=_parents(current_h,current_w,step,*subjects),
            instruction=guidance.pre_delivery_assessment(instruction,ordinary_request=True),
            evidence_return=delivery_review.make('delivery_review',step,0),current_h=current_h,current_w=current_w)
    if role=='W' and result.get('stage_intent')=='decision':
        return Route(role='A',parents=_parents(current_h,step),
            instruction=guidance.pre_delivery_assessment(instruction),
            evidence_return=delivery_review.make('delivery_review',step,0),current_h=current_h,current_w=step)
    if role=='A' and (job.get('formal_review') or result.get('next_action')=='formal_review'):
        from . import formal_review
        parents=_parents(current_h,current_w,step)
        next_role,parents,instruction,evidence_return=(formal_review.return_route(root,job,parents)
            if job.get('formal_review') else formal_review.request_route(root,job,result,parents))
        return Route(role=next_role,parents=parents,instruction=instruction,evidence_return=evidence_return,
            current_h=current_h,current_w=current_w)
    if role=='H':
        current_h=step
        action=result['next_action']
        if action=='experiment':
            return Route(role='W',parents=[step],instruction=instruction,current_h=current_h,current_w=current_w)
        if action=='analyze':
            return Route(role='A',parents=_parents(current_h,current_w),instruction=instruction,
                current_h=current_h,current_w=current_w)
        if action=='extract':
            return Route(role='E',parents=_parents(current_h,current_w),instruction=instruction,
                evidence_return=dict(role='H',step=step),current_h=current_h,current_w=current_w)
        if action=='wait':
            return Route(role=None,current_h=current_h,current_w=current_w)
        raise ValueError('Invalid sealed H route')
    if role=='W':
        current_w=step
        record=execution.record(root,step)
        ended=checkpoint.stage_end(root,job,record) if (record/'stage-end.json').exists() else None
        outcome=contracts.read(_record(root,step)/'result-identity.json')['control_outcome']
        intent=result['stage_intent']
        context_handoff=ended is not None and ended['reason'] in {
            'worker_context_review_due','worker_context_observation_unknown'}
        if intent=='handoff' or intent=='continue' and context_handoff:
            return Route(role='W',parents=_parents(current_h,step),instruction=guidance.worker_handoff(step,instruction),
                current_h=current_h,current_w=current_w)
        if intent in {'revise_h','review','extract'}:
            if intent == 'review' and job.get('worker_review_consultation') is False:
                raise ValueError('Worker review consultation is disabled for this task')
            consultation=result.get('consultation_question')
            if not isinstance(consultation,str) or not consultation.strip():
                raise ValueError('W consultation requires its explicit decision-changing information question')
            return Route(role={'revise_h':'H','review':'A','extract':'E'}[intent],parents=_parents(current_h,step),
                instruction=guidance.worker_consultation(step,instruction,
                    question=None,intent=intent,same_session=True),
                evidence_return=dict(role='W',step=step),current_h=current_h,current_w=current_w)
        if intent=='continue':
            return Route(role='A',parents=_parents(current_h,step),
                instruction=guidance.worker_assessment(step,instruction,ending=ended,control_outcome=outcome),
                current_h=current_h,current_w=current_w)
        raise ValueError('Invalid sealed W route')
    if role=='A':
        action=result['next_action']
        parents=_parents(current_h,current_w,step)
        if action=='continue_w':
            return Route(role='W',parents=parents,
                instruction=guidance.advisory_return(step) if guidance.advisory_assessment(job) else instruction,
                current_h=current_h,current_w=current_w)
        if action=='revise_h':
            return Route(role='H',parents=parents,instruction=instruction,current_h=current_h,current_w=current_w)
        if action=='audit':
            repair=None if audit_unavailable else engineering.request(root,step)
            if repair is not None:
                engineering.admit(root,repair,step+1)
                return Route(role='W',parents=sorted(set([*parents,repair['source']['step']])),
                    instruction=engineering.public(repair)['scope'],current_h=current_h,current_w=current_w)
            return Route(role='A',parents=parents,instruction=instruction,current_h=current_h,current_w=current_w)
        if action=='extract':
            return Route(role='E',parents=parents,instruction=instruction,evidence_return=dict(role='A',step=step),
                current_h=current_h,current_w=current_w)
        if action in {'finish','deliver','wait'}:
            return Route(role=None,current_h=current_h,current_w=current_w)
        raise ValueError('Invalid sealed A route')
    if role=='E':
        target=job['evidence_return']
        if (not isinstance(target,dict) or target.get('role') not in {'H','A'}
                or type(target.get('step')) is not int or not 0<target['step']<step):
            raise ValueError('Extraction has no exact scientific requester')
        requester=handoff_state.read_sealed(root,target['step'])
        if requester['role']!=target['role'] or requester['next_action']!='extract':
            raise ValueError('Extraction requester identity differs')
        return Route(role=target['role'],parents=_parents(current_h,current_w,target['step'],step),
            instruction=guidance.extraction_return(step,target['step']),current_h=current_h,current_w=current_w)
    raise ValueError('Unknown scientific role')

def _terminal_success(root, record):
    """Known terminal turn, including diagnosed missing output, never unknown work."""
    try:
        outcome = contracts.native_outcome(record)
        final = None
        job = None
        if outcome.get('final_a_completion') is not None:
            step = int(record.parents[1].name) if record.parent.name == 'continuations' else int(record.name)
            job = contracts.read(root / 'jobs' / f'{step:03d}.json')
            intent = contracts.read(record / 'native-intent.json')
            final = budget.validate_final_a_receipt(root, job, intent, outcome)
        unknown_usage = budget.final_a_usage_unknown(final, outcome['usage'])
        if unknown_usage and job is None:
            step = int(record.parents[1].name) if record.parent.name == 'continuations' else int(record.name)
            job = contracts.read(root / 'jobs' / f'{step:03d}.json')
        if (type(outcome.get('returncode')) is not int or outcome['returncode'] != 0
                or outcome.get('stop_reason')
                or unknown_usage and not budget.native_completion_known(
                    outcome, configuration_updates.for_job(root, job) if job is not None else contracts.settings(root), job=job)):
            return False
        raw, pending = record / 'science-output.json', record / 'result.pending.json'
        if outcome.get('output_status') == 'missing':
            return (outcome.get('raw_ref') is None and outcome.get('cleanup') == 'observed_group_cleaned'
                    and not raw.exists() and not raw.is_symlink() and not pending.exists() and not pending.is_symlink())
        candidate = raw if raw.exists() else pending
        return outcome.get('raw_ref') == dict(path=str(raw),
            size_bytes=contracts.regular(candidate).stat().st_size)
    except (KeyError, ValueError, OSError, TypeError):
        return False


def _seal_reason(error):
    return str(error) if isinstance(error, ValueError) else type(error).__name__


def _step_numbers(root, first_step):
    """Re-read amended ceilings only at the boundary before a new task."""
    from . import control_operations
    step = first_step
    while True:
        head = accepted_budget.read(root)
        if (head.row(f'job/{step:03d}') is None
                and not (root / 'pause.request').exists() and not budget.execution_blocked(root)):
            control_operations.apply_pending_budget(root)
            configuration_updates.bind_new_job(root, step)
        from . import fork_runtime
        if not fork_runtime.is_fork(root) and step > budget.historical_step_limit(root):
            return
        yield step
        step += 1


def _wait_continuation_target(root):
    """Capture the last exact wait while the caller owns the controller writer."""
    head = accepted_budget.read(root)
    steps = head.job_steps()
    if not steps:
        return None
    job = contracts.read_accepted_job(root, max(steps), head=head)
    step = job['step']
    record = _record(root, step)
    identity = record / 'result-identity.json'
    if not identity.exists() or job['role'] != 'A' or job.get('purpose') or job.get('formal_review'):
        return None
    result = contracts.read(contracts.regular(record / 'result.json'))
    if result.get('next_action') != 'wait':
        return None
    return dict(source_step=step, seal_ref=contracts.record_ref(contracts.regular(identity)))


def _continue_wait(root, step, job, result, next_role, target):
    """Retain a single explicit boundary; ordinary reconstruction never adds one."""
    if (next_role is not None or job['role'] != 'A' or result.get('next_action') != 'wait'
            or job.get('purpose') or job.get('formal_review') or delivery_review.scope(job) is not None):
        return False
    path = root / 'host-control' / 'wait-continuations' / f'{step:03d}.json'
    expected = dict(source_step=step,
        seal_ref=contracts.record_ref(contracts.regular(_record(root, step) / 'result-identity.json')))
    if path.exists():
        if contracts.read(contracts.regular(path)) != expected:
            raise ValueError('Wait continuation differs from its exact sealed source')
        return True
    head = accepted_budget.read(root)
    if target != expected or head.row(f'job/{step + 1:03d}') is not None:
        return False
    contracts.write(path, expected)
    return True


def _route_payload(route):
    """Encode the existing durable route schema without adding routing authority."""
    return dict(role=route.role,parents=list(route.parents),instruction=route.instruction,
        evidence_return=route.evidence_return,correction_request=route.correction_request,
        author_correction=route.author_correction)


def _route_from_payload(payload, *, current_h, current_w):
    return Route(role=payload['role'],parents=payload['parents'],instruction=payload['instruction'],
        evidence_return=payload['evidence_return'],current_h=current_h,current_w=current_w,
        correction_request=payload['correction_request'],author_correction=payload['author_correction'])


def _save_route(root, completed, route, *, resumed, supervision_request=None):
    """Publish accepted routing facts once; cold loading never renews the gates."""
    contracts.write(Path(root) / 'host-history/controller-route.json', dict(
        version=1, goal_id=contracts.settings(root)['goal_id'],
        source=dict(step=completed, seal_ref=dict(path=str(Path(root)/'native-evidence'/f'{completed:03d}'/'result-identity.json'))),
        completed=completed, current_h=route.current_h, current_w=route.current_w,
        resume_seq=(resumed or {}).get('seq'),route=_route_payload(route),
        supervision_request=supervision_request))


def _saved_route(root, *, first_step, resumed, head):
    path=Path(root) / 'host-history/controller-route.json'
    if not path.exists():return None
    value=contracts.read(contracts.regular(path))
    if value.get('resume_seq')!=(resumed or {}).get('seq'):
        return None
    completed=value.get('completed')
    if (value.get('version')!=1 or type(completed) is not int or completed<1
            or value.get('goal_id')!=contracts.settings(root)['goal_id']
            or value.get('source')!=dict(step=completed,seal_ref=dict(path=str(
                Path(root)/'native-evidence'/f'{completed:03d}'/'result-identity.json')))):
        raise ValueError('Saved controller route lost its exact instance or source seal')
    if completed<first_step:return None
    if 'next_step' in value:
        following=value['next_step']
        if type(following) is not int or following<=completed+1:
            raise ValueError('Unavailable consultation route changed its successor')
        closed=head.row(f'job/{following-1:03d}')
        if (closed is None or closed.get('status')!='unavailable'
                or closed.get('unavailable_ref')!=value.get('unavailable_ref')):
            raise ValueError('Unavailable consultation route has no accepted control owner')
        receipt=head.control_file(closed['native_record']+'/consultation-unavailable.json')
        if receipt is None or receipt.get('route')!=value:
            raise ValueError('Unavailable consultation route differs from its accepted receipt')
    # Only the latest accepted seal is read. Its predecessor's originals and
    # scientific gates remain closed, including when source files are absent.
    handoff_state.read_sealed(root,value['completed'])
    return value


def _supervision_facts(root, settings):
    """The routing owner samples one accepted cut and its frozen budget basis."""
    selected = settings.get('supervision_policy')
    if selected is None or settings.get('search_policy') is None:
        return None
    from . import accepted_budget
    head = accepted_budget.read(root)
    observed = accepted_budget.usage(root, head=head)
    limits = budget._snapshot(root, head.base, accepted_budget.AcceptedEvents(head))
    basis = settings['supervision_budget_basis']
    fraction = budget.supervision_fraction(initial_tokens=basis['max_tokens'],
        initial_seconds=basis['max_seconds'],
        observed_tokens=observed.get('accounted_tokens', observed['observed_tokens']),
        active_seconds=limits['consumed_seconds'])
    return dict(summary=head['search'], budget_fraction=fraction, policy=selected,
        budget_facts=budget.supervision_budget_facts(basis,observed,limits))


def _supervision_route(step, result, route, *, facts, source_job):
    """Replace only a prospective route, preserving its exact scientific inputs."""
    if (facts is None or route.role is None or delivery_review.scope(source_job) is not None
            or (route.evidence_return or {}).get('kind') in delivery_review.KINDS):
        return route, None
    summary, fraction, selected = facts['summary'], facts['budget_fraction'], facts['policy']
    status = supervision.due(summary, budget_fraction=fraction, policy=selected,budget_facts=facts.get('budget_facts'))
    if (not status['due'] or summary.get('last_w') is None
            or source_job.get('formal_review') or result.get('next_action')=='formal_review'
            or source_job.get('purpose') in {'closeout','formal_review','engineering_repair'}
            or source_job.get('final_only') or source_job.get('final_report')
            or source_job.get('engineering_repair') or route.correction_request is not None or route.author_correction is not None):
        return route, None
    if source_job.get('purpose')=='worker_consultation':
        return route,None
    if (route.evidence_return or {}).get('role')=='W':
        if route.role!='A' or not status['automatic_allowed']:
            return route,None
        request=supervision.request(summary,budget_fraction=fraction,policy=selected,
            automatic=True,budget_facts=facts.get('budget_facts'))
        return route,request
    ordinary_a = route.role == 'A' and route.evidence_return is None
    if not ordinary_a and (route.role!='W' or not status['automatic_allowed']):
        return route, None
    request = supervision.request(summary, budget_fraction=fraction, policy=selected,
        automatic=not ordinary_a,budget_facts=facts.get('budget_facts'))
    if ordinary_a:
        return route, request
    direct_parents=[int(Path(ref['path']).parts[2]) for ref in source_job.get('direct_refs',[])]
    instruction=guidance.direction_reflection()
    return replace(route,role='A',
        parents=_parents(route.current_h,route.current_w,*direct_parents,*route.parents,step),
        instruction=instruction,evidence_return=None,correction_request=None,author_correction=None), request


def _worker_led_final_required(job):
    """The frozen ordinary A can request finalization, never authorize delivery."""
    return (job.get('role') == 'A'
        and delivery_review.scope(job) != 'delivery_review'
        and not job.get('formal_review') and not job.get('final_only') and not job.get('final_report')
        and job.get('purpose') not in {'closeout', 'formal_review', 'worker_consultation'})


def _terminal_route(root, settings, step, result, role, *, source_job=None):
    if source_job is not None:
        settings = contracts.settings(root, source_job)
    if result.get('next_action') in {'finish', 'deliver'} and role != 'A':
        raise ValueError('Only an independent A scientific assessment can finish or deliver research')
    if role == 'H' and result.get('next_action') == 'wait':
        return _start_budget_closeout(root, step, step + 1, 'H', 'scientific_wait')
    if (result.get('next_action') in {'finish', 'deliver'}
            and _worker_led_final_required(source_job if source_job is not None else dict(settings, role=role))):
        return _start_budget_closeout(root, step, step + 1, 'A', 'scientific_' + result['next_action'])
    if delivery_review.scope(source_job or {}) == 'delivery_review' and result.get('next_action')=='finish':
        return _finish(root,settings,'finish',step,result,reason='scientific_delivery_declined')
    if settings.get('delivery_policy') is not None and result.get('next_action') == 'deliver':
        return _start_closeout(root, step, step + 1, 'scientific_deliver', authorization=(source_job,settings))
    action = 'finish' if result.get('next_action') == 'deliver' else result['next_action']
    return _finish(root, settings, action, step, result,
        reason='Scientific role suggestion; overall goal success is not asserted')


@dataclass(frozen=True)
class _RunCursor:
    route: Route
    completed: int
    first_step: int
    last: dict | None
    supervision_request: dict | None
    source_job: dict | None = None


def _recover_cursor(root, *, fork, resumed, head, events):
    """Load retained routing facts once; new admission belongs to advancement."""
    from . import accepted_budget, originals
    route=Route(role='W')
    completed,first_step,last=0,1,None
    supervision_request=None
    if fork is not None:
        def source_number(ref):
            return int(Path(ref['path']).stem) if ref is not None else None
        route=_route_from_payload(fork['route'],current_h=source_number(fork['current_h']),
            current_w=source_number(fork['current_w']))
        supervision_request=fork['route'].get('supervision_request')
        completed=max((source_number(ref) for ref in fork['completed_source_refs']),default=0)
        first_step=fork['next_step']
    resumed_source=None
    if resumed is not None:
        payload=budget.resume_cursor(root,resumed,events=events)
        source_steps=[ref['step'] for ref in payload['source_refs']]
        current_h,current_w=route.current_h,route.current_w
        source_jobs={}
        for number in source_steps:
            owner=originals.node_from_head(root,number,head=head)
            source_jobs[number]=(owner,originals.source_job(owner))
            source_role=source_jobs[number][1]['role']
            if source_role=='H':current_h=number
            if source_role=='W':current_w=number
        route=_route_from_payload(payload,current_h=current_h,current_w=current_w)
        supervision_request=payload.get('supervision_request')
        completed=max(source_steps,default=0)
        if completed:
            owner,resumed_source=source_jobs[completed]
            last=handoff_state.read_sealed(root,completed,owner=owner)
        first_step=resumed['first_step']
    unavailable=accepted_budget.unavailable_consultation(root,head=head)
    saved=(unavailable['route'] if unavailable is not None else
        _saved_route(root,first_step=first_step,resumed=resumed,head=head))
    if unavailable is not None:
        # Accepted closure survives a crash before its disposable route cache.
        contracts.write(root/'host-history/controller-route.json',saved)
    if saved is None:
        slot=head['current_job']
        if slot is not None and slot['step']>=first_step:
            job=contracts.read_accepted_job(root, slot['step'], head=head)
            route=Route(role=job['role'],
                parents=[int(Path(ref['path']).parts[2]) for ref in job['direct_refs']],
                instruction=job.get('instruction',''),evidence_return=job.get('evidence_return'),
                correction_request=job.get('correction_request'),author_correction=job.get('author_correction'),
                current_h=head['search']['last_h'],current_w=head['search']['last_w'])
            supervision_request=job.get('supervision_request')
            completed=head['prefix']['tip']['step'] if head['prefix']['tip'] is not None else 0
            if completed:
                owner=originals.node_from_head(root,completed,head=head)
                last=handoff_state.read_sealed(root,completed,owner=owner)
            else:last=None
            first_step=slot['step']
        if fork is not None and completed and resumed_source is None:
            owner=originals.node_from_head(root,completed,head=head)
            resumed_source=originals.source_job(owner)
            if last is None:last=handoff_state.read_sealed(root,completed,owner=owner)
        return _RunCursor(route,completed,first_step,last,supervision_request,resumed_source)
    completed=saved['completed']
    route=_route_from_payload(saved['route'],current_h=saved['current_h'],current_w=saved['current_w'])
    if resumed_source is not None and resumed_source['step']==completed:
        job=resumed_source
    else:
        owner=originals.node_from_head(root,completed,head=head)
        last=handoff_state.read_sealed(root,completed,owner=owner)
        job=originals.source_job(owner)
    return _RunCursor(route,completed,saved.get('next_step',completed+1),last,
        saved.get('supervision_request'),job)


@dataclass(frozen=True)
class _StepAdvance:
    route: Route
    supervision_request: dict | None
    outcome: dict | None = None


def _audit_followup_instruction(receipt):
    """Return accepted audit limitations to an author without a new audit."""
    error=(receipt or {}).get('public_error') or {}
    cause=error.get('diagnostic') or (receipt or {}).get('diagnostic')
    if not cause:
        cause=('The exact original audit has no accepted outcome with verified terminal and cleanup facts. '
            'Its completion and qualification remain unconfirmed.')
    return ('Assess the retained candidate and this original audit limitation: '+cause+' '
        'Use its exact original identity for any supported reconciliation; never rerun or resubmit that audit automatically. '
        'Keep consumed budgets, missing evidence and qualification unchanged. Decide from the retained evidence whether to reject, reselect, request advice or wait within this task\'s existing choices.')


def _advance_step(root, settings, step, result, job, route, *, continue_wait, audit_error=None):
    """Apply prospective admission gates to one accepted seal, in owner order."""
    scoped=delivery_review.scope(job) is not None
    original=(_route(root,step,route.role,result,job,route.current_h,route.current_w,audit_unavailable=True)
        if audit_error is not None else _route(root,step,route.role,result,job,route.current_h,route.current_w))
    if audit_error is not None:
        original=replace(original,instruction=original.instruction+' '+audit_error)
    scoped=scoped or (original.evidence_return or {}).get('kind') in delivery_review.KINDS
    correction.publish(root,step)
    following=correction.effective_route(root,step,result,job,original)
    following=semantic.effective_route(root,step,result,job,following)
    if scoped and following!=original:
        raise semantic.ScientificAdmissionRefused('delivery_review_scope_unavailable',next_role=original.role)
    wait_continued=_continue_wait(root,step,job,result,following.role,continue_wait)
    if wait_continued:
        following=replace(following,role='A',parents=_parents(following.current_h,following.current_w,step),
            instruction=guidance.continue_wait())
    following,request=_supervision_route(step,result,following,
        facts=_supervision_facts(root,settings),source_job=job)
    following,refusal=role_share.effective_route(root,step,result,job,following,allow_repeat=wait_continued)
    preserve_refusal=(scoped or job.get('purpose')=='worker_consultation'
        or route.role=='W' and result.get('stage_intent') in {'handoff','revise_h','review','extract'}
        or route.role=='W' and following.role=='W')
    if refusal is not None and preserve_refusal:
        # Preserve this exact successor; no corrective route may bypass its cap.
        return _StepAdvance(following,None,_finish(root,settings,'role_admission_refused',step,result,
            reason=refusal,next_role=following.role))
    if refusal is not None:
        following=role_share.reconsider(root,step,job,following,refusal)
    merged_consultation=(following.role=='A'
        and isinstance(following.evidence_return,dict) and following.evidence_return.get('role')=='W')
    if (following.role!='A' or following.evidence_return is not None and not merged_consultation
            or following.correction_request is not None or following.author_correction is not None):
        request=None
    return _StepAdvance(following,request)


def _run(root, *, continue_wait=None):
    from .protocol import require_current
    require_current(root)
    from . import accepted_prefix
    accepted_prefix.reconcile(root)
    from . import candidate_audit
    candidate_audit.settle_preflights(root)
    from . import fork_runtime
    fork = fork_runtime.bootstrap(root)
    if fork is not None:
        fork_runtime.ensure_phase(root, fork)
    settings = configuration_updates.current(root)
    started_path = root / "host-started.json"
    if not started_path.exists():
        contracts.write(started_path, budget.clock_stamp())
    state = budget.closeout_state(root)
    if state['begin'] is not None:
        if _resume_final(root,state['begin']):
            return _run(root)
        result = _run_closeout(root)
        if _resume_final(root,state['begin']):
            return _run(root)
        return result
    final = budget.final_a_barrier(root)
    if final is not None:
        return _collect_final_a(root, final)
    from . import accepted_budget
    head=accepted_budget.read(root)
    events,_=budget._events_from_state(head)
    resumed=budget.normal_resume(root,events=events)
    cursor=_recover_cursor(root,fork=fork,resumed=resumed,head=head,events=events)
    route=cursor.route
    rework_source=cursor.source_job
    completed,first_step,last=cursor.completed,cursor.first_step,cursor.last
    role,parents,instruction=route.role,route.parents,route.instruction
    evidence_return,correction_request=route.evidence_return,route.correction_request
    author_correction=route.author_correction
    current_h,current_w=route.current_h,route.current_w
    supervision_request=cursor.supervision_request
    if cursor.source_job is not None:
        job=cursor.source_job
        if role is None:
            if _continue_wait(root,completed,job,last,None,continue_wait):
                role='A';parents=_parents(current_h,current_w,completed)
                instruction=guidance.continue_wait()
                # This explicit continuation is a new admission boundary. The
                # saved terminal route stays closed; only its proposed new A
                # spends today's role allowance, with the repeat waiver.
                route,share_stop=role_share.effective_route(root,completed,last,job,
                    Route(role=role,parents=parents,instruction=instruction,evidence_return=evidence_return,
                        current_h=current_h,current_w=current_w,
                        correction_request=correction_request,author_correction=author_correction),
                    allow_repeat=True)
                if share_stop is not None:
                    route=role_share.reconsider(root,completed,job,route,share_stop)
                role, parents = route.role, route.parents
                instruction, evidence_return = route.instruction, route.evidence_return
                current_h, current_w = route.current_h, route.current_w
                correction_request, author_correction = route.correction_request, route.author_correction
                _,supervision_request=_supervision_route(completed,last,route,
                    facts=_supervision_facts(root,settings),source_job=job)
                _save_route(root,completed,route,resumed=resumed,supervision_request=supervision_request)
            else:
                return _terminal_route(root,settings,completed,last,job['role'],source_job=job)
    def start_final(cutoff, step, blocked_role, reason):
        route = Route(role=role,parents=parents,instruction=instruction,
            evidence_return=evidence_return,current_h=current_h,current_w=current_w,
            correction_request=correction_request,author_correction=author_correction)
        cursor = sources = None
        if route.role is not None:
            sources = history.source_sequence(root,cutoff+1)
            cursor = _route_payload(route)
            if supervision_request is not None:
                cursor['supervision_request'] = supervision_request
            cursor['source_refs'] = [dict(step=job['step'],seal_ref=seal_sha) for job,_,_,seal_sha in sources]
        return _start_budget_closeout(root,cutoff,step,blocked_role,reason,resume_cursor=cursor,sources=sources)
    for step in _step_numbers(root, first_step):
        # Reserve pending edits once at a new-node boundary, before admission.
        head = accepted_budget.read(root)
        prepared_job = (contracts.read_accepted_job(root, step, head=head)
            if head.row(f'job/{step:03d}') is not None else None)
        settings = (configuration_updates.policy_for_job(root, prepared_job, base=head.base, head=head)
            if prepared_job is not None else
            configuration_updates.policy_for_new_job(root, step, base=head.base, head=head))
        record = _record(root, step)
        work = contracts.workspace(root, step)
        identity = record / "result-identity.json"
        if identity.exists() and head.row(f'job/{step+1:03d}') is not None:
            # The frozen successor records the routing decision already made
            # for this seal, including correction/refusal outcomes. Recover that
            # saved fact without replaying the author's historical gates.
            job=prepared_job
            if job is None:
                raise ValueError('Sealed scientific node has no accepted task')
            successor=contracts.read_accepted_job(root, step+1, head=head)
            if job['role']=='H':current_h=step
            if job['role']=='W':current_w=step
            completed=step;last=handoff_state.read_sealed(root,step)
            rework_source=job
            role=successor['role']
            parents=[int(Path(ref['path']).parts[2]) for ref in successor['direct_refs']]
            instruction=successor.get('instruction','')
            evidence_return=successor.get('evidence_return')
            correction_request=successor.get('correction_request')
            author_correction=successor.get('author_correction')
            supervision_request=successor.get('supervision_request')
            _save_route(root,completed,
                Route(role=role,parents=parents,instruction=instruction,evidence_return=evidence_return,
                    current_h=current_h,current_w=current_w,correction_request=correction_request,
                    author_correction=author_correction),resumed=resumed,supervision_request=supervision_request)
            continue
        if not identity.exists():
            retained = any(path.exists() for path in (record / "native-intent.json",
                record / "native-outcome.json", record / "science-output.json", record / "result.json"))
            if retained:
                budget.transition(root, 'advance', 'recover_original')
                if head.row(f'job/{step:03d}') is None:
                    return _finish(root, settings, "native_outcome_unsealed", completed, last,
                        reason="The original scientific job is missing; retained work is preserved without replay", next_role=role)
                retained_job = prepared_job
                if (runtime.node_state(root, step) in {"running","waiting","terminal","interrupted","unstarted"} or checkpoint.enabled(root, retained_job)
                        or worker_delivery.applicable(retained_job)):
                    try:
                        _native_call(root, step)
                    except managed_wait.ExecutionWaiting as error:
                        return _finish(root,settings,'waiting_execution',completed,last,reason=error.reason,next_role=role)
                    except _AutomaticRecoveryUnavailable as error:
                        return _automatic_pause_result(root,settings,completed,last,job=retained_job,error=error)
                    except continuation.ResumeUnavailable as error:
                        return _finish(root, settings, _recovery_status(error), completed, last, reason=str(error), next_role=role)
                    except OutputRepairRequired as error:
                        return _finish(root, settings, 'output_repair_required', completed, last, reason=error.code, next_role=role)
                    except budget.NodeBudgetUnavailable as error:
                        if _budget_denied(error.reason):
                            return start_final(completed, step, role, error.reason)
                        return _finish(root, settings, error.reason, completed, last, next_role=role)
                    except Exception as error:
                        if isinstance(error, contracts.IncompleteNativeTurnError) and error.record is not None and error.outcome is not None:
                            current, outcome, completed_turn = error.record, error.outcome, False
                        else:
                            current = execution.record(root, step)
                            completed_turn = _terminal_success(root, current)
                            outcome = None if completed_turn or not (current / 'native-outcome.json').exists() else contracts.native_outcome(current)
                        if not completed_turn:
                            if outcome is not None:
                                pause = _technical_pause_result(root, settings, completed, last,
                                    job=retained_job, record=current, outcome=outcome)
                                if pause is not None:
                                    return pause
                            return _finish(root, settings, "native_outcome_unsealed", completed, last,
                                reason="Original execution lost its verified completion; preserved without replay",
                                next_role=role)
                        return _finish(root, settings, "seal_pending", completed, last,
                            reason=f"Native turn completed; host sealing requires repair: {_seal_reason(error)}",
                            next_role=role)
                current = execution.record(root, step)
                if not _terminal_success(root, current):
                    if (current/'native-outcome.json').exists():
                        pause=_technical_pause_result(root,settings,completed,last,job=retained_job,
                            record=current,outcome=contracts.native_outcome(current))
                        if pause is not None:return pause
                    return _finish(root, settings, "native_outcome_unsealed", completed, last,
                        reason="Retain the original native work; its terminal scientific output is unverified",
                        next_role=role)
                try:
                    retained_job = _check_job(root, settings, step, role, parents, instruction, evidence_return, correction_request,
                        author_correction, supervision_request, head=head, raw=retained_job)
                    if not (execution.origin(root,step)/'result-identity.json').exists():
                        continuation.seal_or_repair(root,step,inventory=contracts.accept_current_inventory(root,step))
                except managed_wait.ExecutionWaiting as error:
                    return _finish(root,settings,'waiting_execution',completed,last,reason=error.reason,next_role=role)
                except continuation.ResumeUnavailable as error:
                    return _finish(root, settings, _recovery_status(error), completed, last, reason=str(error), next_role=role)
                except OutputRepairRequired as error:
                    return _finish(root, settings, 'output_repair_required', completed, last, reason=error.code, next_role=role)
                except budget.NodeBudgetUnavailable as error:
                    if _budget_denied(error.reason):
                        return start_final(completed, step, role, error.reason)
                    return _finish(root, settings, error.reason, completed, last, next_role=role)
                except Exception as error:
                    return _finish(root, settings, "seal_pending", completed, last,
                        reason=f"Native turn completed; host sealing requires repair: {_seal_reason(error)}",
                        next_role=role)
        if not identity.exists():
            # Accepted originals above a later reduced ceiling were collected
            # above; no new native turn may consume that historical allowance.
            if not budget.task_step_available(root, step):
                return start_final(completed, step, role, 'bounded_steps_exhausted')
            stopped = correction.gate(root, completed)
            if stopped is not None:
                return _finish(root, settings, 'correction_paused', completed, last,
                    reason=stopped['reason'], next_role=role, correction_trigger=stopped)
            if (root / "pause.request").exists():
                return _finish(root, settings, "paused", completed, last,
                    reason="User pause.request prevents further native launches", next_role=role)
            if (author_correction is not None and author_correction['reason']!='formal_review_unavailable'
                    and role in {'H', 'A'} and semantic.accepted(root, author_correction, step) >= semantic.MAX_AUTHOR_CORRECTIONS):
                return _finish(root, settings, 'semantic_correction_required', completed, last,
                    reason='semantic_correction_limit', next_role=role)
            if role=='W' and parents:
                pending_repair=engineering.request(root,max(parents))
                if pending_repair is not None and not _repair_funds(root):
                    return start_final(completed, step, role, 'engineering_repair_budget_unavailable')
            reserve_stop = budget.exploration_admission(root, dict(step=step, role=role))
            if reserve_stop:
                return start_final(completed, step, role, reserve_stop)
            budget.transition(root, 'advance', 'controller_launch_boundary')
            limit = _launch_limit(root, settings,role=role,evidence_return=evidence_return,has_prior_work=completed>0,
                rework_job=rework_source if delivery_review.scope(rework_source or {})=='delivery_review' else None)
            if limit:
                return start_final(completed, step, role, limit)
            node_limit = budget.node_admission(root, dict(step=step, role=role))
            if node_limit:
                if _budget_denied(node_limit):
                    return start_final(completed, step, role, node_limit)
                return _finish(root, settings, node_limit, completed, last, next_role=role)
            checked_job = None
            if head.row(f'job/{step:03d}') is not None:
                try:
                    checked_job = _check_job(root, settings, step, role, parents, instruction, evidence_return,
                               correction_request, author_correction, supervision_request, head=head, raw=prepared_job)
                except ValueError:
                    return _finish(root, settings, 'retained_job_conflict', completed, last,
                        reason='A prepared task differs from the exact retained scientific route', next_role=role)
            try:
                if fork is not None and step == fork['next_step']:
                    job = (checked_job if checked_job is not None and checked_job.get('fork_source')
                        else fork_runtime.build_selected_job(root, step))
                else:
                    job = contracts.build_job(root, step, role, list(parents), instruction=instruction,
                        evidence_return=evidence_return, correction_request=correction_request,
                        supervision_request=supervision_request,
                        **(dict(author_correction=author_correction) if author_correction is not None else {}))
            except engineering.RepairUnavailable as error:
                return _finish(root,settings,str(error),completed,last,next_role=role)
            search_limit = search.launch_reason(root, job)
            if search_limit:
                return _finish(root, settings, 'search_pending', completed, last,
                    reason=search_limit, next_role=role)
            # Job creation is reversible; check again at the actual launch boundary.
            if (root / "pause.request").exists():
                return _finish(root, settings, "paused", completed, last, next_role=role)
            limit = _launch_limit(root, settings,role=role,evidence_return=evidence_return,has_prior_work=completed>0,
                rework_job=job)
            if limit:
                return start_final(completed, step, role, limit)
            try:
                _native_call(root, step, launch=True)
            except managed_wait.ExecutionWaiting as error:
                return _finish(root,settings,'waiting_execution',completed,last,reason=error.reason,next_role=role)
            except budget.NodeBudgetUnavailable as error:
                if _budget_denied(error.reason):
                    return start_final(completed, step, role, error.reason)
                return _finish(root, settings, error.reason, completed, last, next_role=role)
            except _AutomaticRecoveryUnavailable as error:
                return _automatic_pause_result(root,settings,completed,last,job=job,error=error)
            except continuation.ResumeUnavailable as error:
                return _finish(root, settings, _recovery_status(error), completed, last, reason=str(error), next_role=role)
            except OutputRepairRequired as error:
                return _finish(root, settings, 'output_repair_required', completed, last, reason=error.code, next_role=role)
            except Exception as error:
                if isinstance(error, contracts.IncompleteNativeTurnError) and error.record is not None and error.outcome is not None:
                    current, stopped = error.record, error.outcome
                else:
                    current = execution.record(root, step)
                    if _terminal_success(root, current):
                        return _finish(root, settings, "seal_pending", completed, last,
                            reason=f"Native turn completed; host sealing requires repair: {_seal_reason(error)}",
                            next_role=role)
                    stopped = contracts.read(current / 'native-outcome.json') if (current / 'native-outcome.json').exists() else None
                if stopped is not None:
                    pause = _technical_pause_result(root, settings, completed, last,
                        job=job, record=current, outcome=stopped)
                    if pause is not None:
                        return pause
                    delivery = settings.get('delivery_policy')
                    reason = stopped.get('stop_reason', '')
                    token_report = reason in {'closeout_protected_token_limit', 'token_limit'}
                    known_budget_stop = (stopped.get('cleanup') == 'observed_group_cleaned'
                        and reason in {'closeout_protected_time_limit', 'wall_limit', 'token_limit', 'closeout_protected_token_limit'})
                    if budget.final_a_barrier(root) is None:
                        if token_report or known_budget_stop:
                            return start_final(completed, step, role, reason)
                        if delivery is not None and delivery['adapter'] is not None and (str(reason).startswith('closeout_protected_') or known_budget_stop):
                            if known_budget_stop:
                                budget.stopped_report_original(root, step)
                            return _start_closeout(root, completed, step + 1, reason)
                return _finish(root, settings, "native_stopped", completed, last,
                    reason=f"Native work did not seal ({type(error).__name__}); original intent is retained",
                    next_role=role)
            if not identity.exists():
                current = execution.record(root, step)
                if (current / 'native-outcome.json').exists():
                    outcome = contracts.native_outcome(current)
                    pause = _technical_pause_result(root, settings, completed, last, job=job, record=current, outcome=outcome)
                    if pause is not None:
                        return pause
                return _finish(root, settings, "native_outcome_unsealed", completed, last,
                    reason="Native work returned without a complete seal", next_role=role)
        try:
            # seal_result already closed terminal, task and current-input
            # verification. Loading the saved seal never renews those checks.
            job = contracts.read_job(root / 'jobs' / f'{step:03d}.json')
            result = handoff_state.read_sealed(root, step)
            if result["role"] != role:
                raise ValueError("Sealed result role differs from its job")
            final = _final_a_result(root, job, result)
            if final is not None:
                return final
            audit_error=None
            if role == 'A' and job.get('purpose')!='worker_consultation' and result.get('next_action') == 'audit':
                from . import candidate_audit
                audit_status = candidate_audit.execute(root, job, result)
                outcome=candidate_audit._outcome(root,step)
                receipt=(outcome or {}).get('result')
                if audit_status in {'candidate_audit_unknown','candidate_audit_usage_unknown',
                        'candidate_audit_originals_unavailable'}:
                    audit_error=_audit_followup_instruction(receipt)
                elif audit_status is not None:
                    return _finish(root,settings,audit_status,step,result,next_role='A')
                if audit_error is None and receipt['note'] == 'candidate_audit_reserve_unavailable':
                    return start_final(step, step+1, 'A', receipt['note'])
                repair=None if audit_error is not None else engineering.request(root,step)
                if repair is not None or audit_error is None and receipt['status'] in {'engineering_error','unclassified'}:
                    if repair is None:
                        return _finish(root,settings,'candidate_audit_'+receipt['status'],step,result,reason=receipt['note'])
                    try:engineering.admit(root,repair,step+1)
                    except engineering.RepairUnavailable as error:
                        return _finish(root,settings,str(error),step,result)
            advance=_advance_step(root,settings,step,result,job,
                Route(role=role,parents=parents,instruction=instruction,evidence_return=evidence_return,
                    current_h=current_h,current_w=current_w,correction_request=correction_request,
                    author_correction=author_correction),continue_wait=continue_wait,audit_error=audit_error)
        except semantic.ScientificAdmissionRefused as error:
            return _finish(root,settings,'role_admission_refused',step,result,
                reason=error.reason,next_role=error.next_role)
        except (KeyError, ValueError, OSError, TypeError) as error:
            return _finish(root, settings, "sealed_node_invalid", completed, last,
                reason=f"Retained node is not eligible for routing ({type(error).__name__})", next_role=role)
        if advance.outcome is not None:
            return advance.outcome
        completed,last=step,result
        rework_source=job
        next_route,next_supervision=advance.route,advance.supervision_request
        _save_route(root,completed,next_route,resumed=resumed,supervision_request=next_supervision)
        if next_route.role is None:
            return _terminal_route(root,settings,completed,last,role,source_job=job)
        role = next_route.role
        parents = next_route.parents
        instruction = next_route.instruction
        evidence_return = next_route.evidence_return
        correction_request = next_route.correction_request
        author_correction = next_route.author_correction
        current_h, current_w = next_route.current_h, next_route.current_w
        supervision_request = next_supervision
    return start_final(completed, completed + 1, role, 'bounded_steps_exhausted')


def _closeout_accepted_slots(root, step):
    """Read the two saved candidate slots at one exact accepted cut."""
    if not step:
        return dict(actual_submission=None, a_recommended=None, latest_a_step=None)
    from . import candidate_refs, originals
    source = originals.node(root, step)
    seal = contracts.read(contracts.regular(originals.source_record(source, 'result-identity.json')))
    reference = seal['breadth_snapshot']
    owner = originals.source_for_ref(source, reference)
    summary = contracts.read(contracts.regular(originals.resolve_ref(owner, reference)))
    def candidate(identity):
        return candidate_refs.origin_candidate(owner.origin_identity, identity) if owner.inherited else identity
    actual = summary['actual_submission']
    if actual is not None:
        actual = dict(candidate_id=candidate(actual['candidate_id']), observed_at=actual['observed_at'],
            retention=(actual.get('artifact') or {}).get('retention', 'unknown'))
    recommendation = summary['a_recommended']
    if recommendation is not None:
        recommendation = dict(recommendation, candidate_id=candidate(recommendation['candidate_id']))
    return dict(actual_submission=actual, a_recommended=recommendation, latest_a_step=summary['latest_a_step'])


def _closeout_result(root, status, *, reason=None, step=None, read_only=False, diagnostic=None):
    head = accepted_budget.read(root)
    events, _ = budget._events_from_state(head)
    state = budget.closeout_state(root, events=events)
    query_limits = budget.status_snapshot(root) if read_only else None
    begin = state['begin']
    all_actions = state['actions']
    if begin is not None and begin['mode'] == 'final':
        state = dict(state,actions=[row for row in all_actions if row['intent']['seq'] > begin['seq']])
    closed, pending = [], []
    last_science = None
    if begin is not None:
        # The phase owns this known closeout range. Earlier nodes already
        # belong to its cutoff; status never discovers the research history.
        for number in range(begin['first_step'], head['max_local_step'] + 1):
            if head.row(f'job/{number:03d}') is None:continue
            job = contracts.read_accepted_job(root, number, head=head)
            if job.get('purpose') != 'closeout' and not job.get('final_only'):continue
            if (_record(root, number) / 'result-identity.json').exists():
                last_science = handoff_state.read_sealed(root, number)
                closed.append(number)
            elif job.get('purpose') == 'closeout':
                pending.append(number)
    cutoff = begin['source_cutoff'] if begin else 0
    previous = _closeout_accepted_slots(root, cutoff)
    latest_recommendation = previous['a_recommended']
    for number in closed:
        accepted = _closeout_accepted_slots(root, number)
        # A FINAL resume may exclude earlier FINAL nodes after this cutoff.
        # Consume only a slot actually updated by this selected closed node.
        if accepted['latest_a_step'] == number:
            latest_recommendation = accepted['a_recommended']
    authorization_step = (begin or {}).get('authorization_step')
    settings = (configuration_updates.current(root) if authorization_step is None
        else configuration_updates.for_step(root, authorization_step))
    screened = shortlist.summary(root) if settings.get('selection_policy') else None
    last = max(closed, default=cutoff) or None
    confirmed = [row['outcome']['result'] for row in all_actions if row['outcome'] is not None
                 and row['intent']['action_kind'] == 'confirm' and row['outcome']['result']['status'] == 'confirmed']
    last_action=state['actions'][-1] if state['actions'] else None
    last_outcome=last_action['outcome']['result'] if last_action and last_action['outcome'] is not None else None
    pending_confirmation=bool(last_action and (last_outcome is None or last_outcome['status']=='unknown'
        or last_action['intent']['action_kind']=='submit' and last_outcome['status']=='confirmed'))
    if not read_only:
        budget.inactive(root, status)
    if last_science is None and last is not None:
        last_science = handoff_state.read_sealed(root, last)
    if status == 'closeout_status':
        final = budget.final_a_barrier(root)
        if final is not None and last == final['step'] and (_record(root, last) / 'result-identity.json').exists():
            if state['unresolved_operations']:
                status = 'delivery_unknown'
            elif last_outcome is not None:
                status = ('delivery_confirmed' if last_action['intent']['action_kind'] == 'confirm' and last_outcome['status'] == 'confirmed' else
                          'delivery_confirmation_pending' if last_outcome['status'] == 'confirmed' else 'delivery_' + last_outcome['status'])
            else:
                status = 'closeout_unresolved' if last_science.get('next_action') == 'deliver' else 'final_a_completed'
    if status == 'closeout_status':
        from . import candidate_audit, delivery
        if begin['mode'] == 'export_only':
            status = 'exported_unsubmitted'
        elif state['unresolved_operations']:
            status = 'delivery_unknown'
        elif candidate_audit.blocked(root):
            status = 'candidate_audit_unknown'
        elif pending:
            step = pending[-1]
            status = ('closeout_running' if runtime.node_state(root, step) == 'running' else
                'closeout_native_unsealed' if (_record(root, step) / 'native-intent.json').exists() else 'closeout_pending')
        elif state['actions'] and state['actions'][-1]['intent']['decision']['step'] == last:
            row = state['actions'][-1]
            outcome = row['outcome']['result'] if row['outcome'] else None
            status = ('delivery_unknown' if outcome is None else
                'delivery_reselect' if outcome['status'] == 'rejected' and outcome.get('failure_phase') == 'audit' else
                'delivery_confirmation_pending' if outcome['status'] == 'confirmed' and row['intent']['action_kind'] == 'submit' else
                'delivery_' + outcome['status'])
        elif last in closed and last_science['role']=='W':
            status='engineering_repair_review_pending'
        elif last_science is not None and (last in closed or last == begin.get('authorization_step')):
            status = {'wait':'closeout_waiting', 'finish':'exported_unsubmitted', 'audit':'candidate_audit_pending',
                'deliver':'closeout_preparation_pending'}.get(last_science['next_action'], 'closeout_correction_pending')
            if last == begin.get('authorization_step') and settings.get('selection_policy') is not None:
                status = 'selection_comparison_pending'
        else:
            status = 'closeout_pending'
        if last_science is not None and last_science['role']=='A' and not pending and not state['unresolved_operations'] and not candidate_audit.blocked(root):
            from . import engineering
            repair=engineering.request(root,last)
            if repair is not None:
                try:
                    engineering.admit(root,repair,last+1)
                    status='engineering_repair_pending' if _repair_funds(root, limits=query_limits) else 'engineering_repair_budget_unavailable'
                except engineering.RepairUnavailable as error:status=str(error)
            elif last_science.get('next_action')=='audit':
                receipt=candidate_audit._outcome(root,last)
                if receipt is not None:
                    kind=receipt['result']['status']
                    status=('candidate_audit_originals_unavailable' if receipt['result']['note']=='candidate_audit_unchanged_originals_unavailable'
                        else 'candidate_audit_'+kind if kind in {'engineering_error','unclassified'} else 'candidate_audit_review_pending')
        if status in {'closeout_correction_pending', 'closeout_preparation_pending'}:
            errors = semantic.closeout_errors(root, (last or 0) + 1)
            if errors > semantic.MAX_AUTHOR_CORRECTIONS:
                status, reason = 'closeout_unresolved', 'semantic_correction_limit'
            elif status == 'closeout_preparation_pending':
                preparation = delivery.preparation_status(root)
                if preparation is not None and preparation['candidate_id'] == last_science.get('candidate_recommendation'):
                    status, reason = 'closeout_preparation_unavailable', preparation['last_failure']
        if status in {'closeout_pending', 'closeout_correction_pending', 'candidate_audit_pending', 'delivery_reselect', 'selection_comparison_pending','engineering_repair_review_pending','candidate_audit_review_pending'} and not _closeout_funds(
                root, preparation_seconds=begin['preparation_seconds'], step=step, limits=query_limits):
            status = 'closeout_budget_unavailable'
    scientific_output_ref = str(execution.raw(root,last)) if last is not None else None
    limitations = last_science['limitations'] if last_science is not None else []
    shown_limitations, _ = contracts._whole_limitations(limitations)
    shown_limitations = shown_limitations[:4]
    result = dict(status=status, goal_completion='not_asserted', objective_ref=str(root / 'project/global/objective.md'),
        scientific_output_ref=scientific_output_ref, scientific_limitations=shown_limitations,
        limitations_omitted_count=len(limitations)-len(shown_limitations),
        limitations_ref=dict(path=scientific_output_ref,field='limitations') if scientific_output_ref is not None else None,
        source_cutoff=cutoff, last_step=last, completed_scientific_nodes=cutoff + len(closed),
        used_steps=budget.used_steps(root), usage=native.usage(root),
        budget=query_limits if read_only else budget.snapshot(root),
        previous_submission_observation=previous['actual_submission'], existing_A_recommendation=latest_recommendation,
        last_confirmed=confirmed[-1] if confirmed else None,
        current_actual='unknown' if state['unresolved_operations'] or pending_confirmation else (confirmed[-1] if confirmed else None))
    if last is not None and head.row(f'job/{last:03d}') is not None:
        # Inherited science supplies evidence, not a child completion/overrun.
        completion = contracts.read(execution.record(root, last) / 'native-outcome.json').get('final_a_completion')
        if completion is not None:
            result['final_overrun'] = completion['final_overrun']
    if begin is not None and begin['mode'] == 'final':
        result['submission_result'] = (last_outcome if last_outcome is not None else
            dict(status='unknown', note='Original submission requires same-operation reconciliation') if state['actions'] else
            dict(status='unsubmitted', note=reason or 'final_submission_not_accepted'))
    if screened is not None:
        result['control_selection'] = screened
    if reason is not None:
        result['reason'] = reason
    if diagnostic is not None:
        result['diagnostic'] = diagnostic
    if step is not None:
        result['attempt_step'] = step
    return result


def _closeout_native_reason_from_outcome(outcome, fallback):
    """Explain a retained native failure without exposing private diagnostics."""
    if isinstance(outcome, dict) and type(outcome.get('returncode')) is int and outcome['returncode'] != 0:
        return 'Original closeout native failed; explicit worker-resume required for the same original task'
    return fallback


def _closeout_native_reason(root, step, fallback):
    """Explain a retained native failure without exposing private diagnostics."""
    record = execution.record(root, step)
    outcome = contracts.read(record / 'native-outcome.json') if (record / 'native-outcome.json').exists() else {}
    return _closeout_native_reason_from_outcome(outcome, fallback)


def _closeout_native_call(root, step, *, begin, repair, launch=False):
    fallback = 'Original closeout native outcome remains unsealed; reconcile the same original without replay'
    try:
        _native_call(root, step, **({'launch': True} if launch else {}))
        return None
    except budget.NodeBudgetUnavailable as error:
        if _budget_denied(error.reason):
            return _start_budget_closeout(root, begin['source_cutoff'], step, 'W' if repair else 'A', error.reason)
        return _closeout_result(root, 'closeout_budget_unavailable', reason=error.reason, step=step)
    except continuation.ResumeUnavailable as error:
        status = ('output_repair_unavailable' if getattr(error, 'status', None) == 'output_repair_unavailable'
            else 'closeout_native_unsealed')
        if str(error) == 'automatic_recovery_final_boundary':
            inventory = getattr(error, 'inventory', None)
            reason = (_closeout_native_reason_from_outcome(inventory.native_outcome, str(error))
                if inventory is not None and inventory.native_outcome is not None
                else _closeout_native_reason(root, step, str(error)))
        else:
            reason = str(error)
        return _closeout_result(root, status, step=step, reason=reason)
    except OutputRepairRequired as error:
        return _closeout_result(root, 'output_repair_required', step=step, reason=error.code)
    except ValueError as error:
        if not isinstance(error, contracts.IncompleteNativeTurnError):
            raise
        reason = (_closeout_native_reason_from_outcome(error.outcome, fallback)
            if error.outcome is not None else _closeout_native_reason(root, step, fallback))
        return _closeout_result(root, 'closeout_native_unsealed', step=step, reason=reason)
    except Exception:
        return _closeout_result(root, 'closeout_native_unsealed', step=step,
            reason=_closeout_native_reason(root, step, fallback))


def _closeout_funds(root, *, preparation_seconds=0., step=None, author_required=True, limits=None):
    head = accepted_budget.read(root)
    settings = configuration_updates.current_policy(root, base=head.base, head=head)
    policy = settings.get('delivery_policy')
    if policy is None:
        return False
    meter = native.usage(root)
    limits = budget.snapshot(root) if limits is None else limits
    floor = budget.closeout_floor(settings, preparation_seconds=preparation_seconds)
    additional = int(author_required and not (step is not None and head.row(f'job/{step:03d}') is not None))
    author = policy['closeout_a'] if author_required else dict(max_observed_tokens=0,max_seconds=0)
    return (not budget_limits.reached(budget_limits.remaining(limits['max_tokens'],
            meter.get('accounted_tokens',meter['observed_tokens'])))
        and (limits['seconds_remaining'] is None
            or limits['seconds_remaining'] >= author['max_seconds'] + floor['seconds'])
        and budget.effective_max_steps(root) - budget.used_steps(root) >= additional + floor['steps'])


def _final_a_result(root, job, result):
    """Collect one final author's science; only its reserved delivery may follow."""
    record = execution.record(root,job['step'])
    intent = contracts.read(contracts.regular(record / 'native-intent.json'))
    accepted = budget.final_a_return(root, job, intent)
    if accepted is None:
        return None
    settings = contracts.settings(root, job)
    begin = budget.closeout_state(root)['begin']
    policy = settings.get('delivery_policy')
    if result.get('next_action') == 'finish':
        if begin is not None:
            return _closeout_result(root,'final_a_completed',reason='scientific_delivery_declined',step=job['step'])
        return _finish(root,settings,'final_a_completed',job['step'],result,reason='scientific_delivery_declined')
    if result.get('next_action') != 'deliver' or policy is None or policy['adapter'] is None:
        from . import originals
        frozen=contracts.read(originals.resolve_root_ref(root,job['history']['breadth_snapshot']))
        has_worker = frozen['last_w'] is not None or bool((job.get('stopped_candidates') or {}).get('items'))
        reason = ('accepted_worker_evidence_unavailable' if not has_worker else
                  'delivery_unavailable' if policy is None or policy['adapter'] is None else 'candidate_originals_unavailable')
        if begin is not None:
            return _closeout_result(root, 'final_a_completed', reason=reason, step=job['step'])
        return _finish(root, settings, 'final_a_completed', job['step'], result, reason=reason)
    if begin is None:
        return _start_closeout(root, job['step'], job['step'] + 1, 'final_a_delivery', authorization=(job,settings))
    from . import delivery
    try:
        delivery.prepare_binding(root, job, result)
    except (delivery.PreparationUnavailable, delivery.DeliveryUnresolved) as error:
        return _closeout_result(root, 'closeout_unresolved', reason=error.code, step=job['step'],
            diagnostic=getattr(error,'diagnostic',None))
    return _run_delivery_actions(root, job, result)


def _resume_final(root, begin):
    if begin['mode'] != 'final' or begin.get('resume_cursor') is None:
        return False
    events,_ = budget._events(root)
    raised = budget._threshold_raised(events,begin['seq'])
    cursor = begin['resume_cursor']
    if not raised:
        return False
    source_step = source_job = source_result = None
    if cursor['source_refs']:
        reference = cursor['source_refs'][-1]
        source_step = reference['step']
        source_job, source_result, _, seal_ref = history._source(root, source_step)
        if seal_ref != reference['seal_ref']:
            raise ValueError('Final resume source seal identity changed')
    rework_job = (source_job if cursor['role'] == 'W' and source_job is not None
        and delivery_review.scope(source_job) == 'delivery_review' else None)
    if _launch_limit(root,contracts.settings(root),role=cursor['role'],
            evidence_return=cursor.get('evidence_return'),has_prior_work=begin['source_cutoff']>0,
            rework_job=rework_job) is not None:
        return False
    if (root/'pause.request').exists() or correction.gate(root,begin['source_cutoff']) is not None:
        return False
    record = _record(root,begin['first_step'])
    if (record/'native-intent.json').exists() and not (record/'result-identity.json').exists():
        return False  # Finish/collect this exact original A first.
    from . import accepted_budget
    first = max(begin['first_step'],accepted_budget.read(root)['max_local_step'])+1
    if source_job is not None and cursor['author_correction'] is None:
        if role_share.reason(root, source_step, source_job, source_result, cursor['role'],
                cursor['correction_request'], allow_repeat=source_result.get('next_action') == 'wait',
                evidence_return=cursor.get('evidence_return')) is not None:
            return False
    if not budget.task_step_available(root, first) or budget.node_admission(root,
            dict(step=first,role=cursor['role']),normal_resume_check=True) is not None:
        return False
    budget.resume_final(root,begin,first)
    return True


def _budget_denied(reason):
    return (reason in {'step_limit', 'closeout_budget_unavailable', 'bounded_steps_exhausted',
                      'engineering_repair_budget_unavailable', 'worker_resume_budget_unavailable',
                      'delivery_review_rework_window', 'delivery_review_rework_limit',
                      'token_limit', 'wall_limit', 'usage_unknown'}
            or reason.startswith(('node_budget_unavailable_', 'closeout_reserve_', 'closeout_protected_')))


def _start_budget_closeout(root, cutoff, step, blocked_role, reason, *, resume_cursor=None, sources=None):
    """One durable FINAL phase, followed only by its exact A and host delivery."""
    from .protocol import require_settings_format
    require_settings_format(configuration_updates.current(root))
    begin = budget.closeout_state(root)['begin']
    if begin is not None and begin['mode'] == 'final':
        return _run_final(root, begin)
    if budget.final_a_barrier(root) is not None:
        return _collect_final_a(root, budget.final_a_barrier(root))
    stopped = None
    head = accepted_budget.read(root)
    if head.row(f'job/{step:03d}') is not None:
        # Preserve every prepared or cleaned stopped original, including an A.
        # A FINAL assignment is explicit and never relabels its original job.
        try:
            stopped = budget.stopped_report_original(root, step, continuation_reason=reason)
        except (ValueError, OSError, continuation.ResumeUnavailable):
            return _closeout_result(root, 'exported_unsubmitted', reason='original_execution_unresolved', step=step)
        step += 1
    begin = budget.begin_closeout(root, cutoff, step, reason, final_only=True, stopped_original=stopped,resume_cursor=resume_cursor)
    return _run_final(root, begin, sources=sources)


def _start_final_report(root, cutoff, step, blocked_role, reason, *, stopped_step=None):
    return _start_budget_closeout(root, cutoff, stopped_step if stopped_step is not None else step, blocked_role, reason)


def _run_final(root, begin, *, sources=None):
    """FINAL cannot dispatch W/E, scientific audit, correction or another A."""
    from . import delivery
    settings = configuration_updates.current(root)
    final = budget.final_a_barrier(root)
    if final is not None:
        return _collect_final_a(root, final)
    if (root / 'pause.request').exists() or correction.gate(root, begin['source_cutoff']) is not None:
        return _closeout_result(root, 'exported_unsubmitted', reason='original_pause_requires_release')
    step = begin['first_step']
    from . import fork_runtime
    fork = fork_runtime.bootstrap(root)
    if fork is not None and step == fork['next_step'] and fork['intent_kind']=='final':
        fork_runtime.build_selected_job(root, step)
    head = accepted_budget.read(root)
    if head.row(f'job/{step:03d}') is not None:
        job = contracts.read_accepted_job(root, step, head=head)
        if not job.get('final_only'):
            return _closeout_result(root, 'retained_job_conflict', reason='final_assignment_changed', step=step)
    else:
        from . import control_operations
        control_operations.apply_pending_budget(root)
        revision = configuration_updates.bind_new_job(root, step)
        prospective_job = dict(step=step, configuration_revision=revision)
        settings = configuration_updates.for_new_job(root, step)
        cursor = begin.get('resume_cursor')
        last_roles = {}
        after_cutoff = set()
        nodes = []
        if sources is None and cursor is None:
            # First construction without an accepted list owns this traversal.
            # A crash before publishing its job may repeat this attempt.
            sources = history.source_sequence(root, begin['source_cutoff'] + 1)
            # A retained stopped original may lie before first_step without
            # a seal. Only accepted closeout members extend the frozen cut.
            for number in range(begin['source_cutoff'] + 1, step):
                if (_record(root, number) / 'result-identity.json').exists():
                    sources.append(history._source(root, number))
        if sources is not None:
            members = ((job['step'],job['role'],seal_ref) for job,_,_,seal_ref in sources)
        else:
            from . import accepted_search
            head = accepted_budget.read(root)
            def known_members():
                for reference in cursor['source_refs']:
                    number = reference['step']
                    metadata = accepted_budget.search_row(root, accepted_search.key('node',number), head=head)
                    if metadata is None:
                        raise ValueError('Final source has no accepted role metadata')
                    yield number, metadata['role'], reference['seal_ref']
            members = known_members()
        for number, source_role, seal_ref in members:
            last_roles[source_role] = number
            if number > begin['source_cutoff']:
                after_cutoff.add(number)
            nodes.append(dict(step=number, seal_ref=seal_ref))
        stopped_candidates = None
        stopped_original = begin.get('stopped_original')
        policy = settings.get('delivery_policy')
        handoff_unavailable = False
        if stopped_original is not None and policy is not None and policy['adapter'] is not None:
            from . import stopped_candidates as stopped_sources
            try:
                seconds = min(delivery.SOURCE_SECONDS, policy['cleanup_seconds'])
                deadline = delivery._Deadline(host_clock.boottime() + seconds)
                stopped_candidates = stopped_sources.freeze_for_final(root, step, stopped_original, context=deadline)
            except (ValueError, OSError):
                handoff_unavailable = True
        has_worker = 'W' in last_roles
        has_stopped_candidates = bool((stopped_candidates or {}).get('items'))
        # Keep all accepted closeout science in the exact final history.
        parents = sorted(set(last_roles.values()) | after_cutoff)
        instruction = guidance.final_report()
        if handoff_unavailable:
            instruction += ' The stopped experiment originals could not be verified for this handoff.'
        sources = None
        if not has_worker and not has_stopped_candidates:
            instruction += ' No accepted W evidence exists: give the explicit missing-input conclusion and unsubmitted reason without inventing scientific results.'
        # Execution safety was checked above. Billing uncertainty cannot remove
        # accepted W originals or the final author's submission choice.
        if (has_worker or has_stopped_candidates) and policy is not None and policy['adapter'] is not None:
            try:
                sources = delivery.catalogue_sources(root, nodes, job=prospective_job)
                if has_stopped_candidates:
                    public = stopped_sources.public_view(stopped_candidates,max_candidates=None)['candidates']
                    sources['items'].extend(dict(candidate_id=row['candidate_id'],status='available',
                        source_step=stopped_candidates['source_step'],
                        **{key:value for key,value in view.items() if key not in {'candidate','status'}})
                        for row,view in zip(stopped_candidates['candidates'],public))
            except delivery.DeliveryUnresolved as error:
                instruction += ' Candidate originals are unavailable: ' + error.code + '.'
                if getattr(error,'diagnostic',None) is not None:
                    instruction += ' '+error.diagnostic
        try:
            if sources is not None:
                if settings.get('selection_policy') is not None:
                    stopped = shortlist.screen(root, begin, before_step=step, stopped_candidates=stopped_candidates)
                    if stopped is not None:
                        return _closeout_result(root, 'exported_unsubmitted', reason=stopped, step=step)
                job = contracts.build_job(root, step, 'A', parents, instruction=instruction, purpose='closeout',
                    source_cutoff=begin['source_cutoff'], delivery_sources=sources, stopped_candidates=stopped_candidates)
            else:
                job = contracts.build_job(root, step, 'A', parents, instruction=instruction,
                    final_report=dict(source_cutoff=begin['source_cutoff'], stopped_original=begin.get('stopped_original')))
        except (ValueError, OSError) as error:
            return _closeout_result(root, 'exported_unsubmitted', reason=str(error), step=step)
    budget.transition(root, 'advance', 'final_author')
    try:
        record = _record(root, step)
        if (record / 'native-intent.json').exists():
            _native_call(root, step)
        else:
            _native_call(root, step, launch=True)
    except (budget.NodeBudgetUnavailable, continuation.ResumeUnavailable, OutputRepairRequired, RuntimeError, ValueError) as error:
        return _closeout_result(root, 'closeout_native_unsealed', reason=str(error), step=step)
    result=_final_a_result(root,job,handoff_state.read_sealed(root, step))
    if result is None:
        return _closeout_result(root,'closeout_native_unsealed',reason='final_return_not_authorized',step=step)
    return result


def _collect_final_a(root, accepted):
    """Restore only the accepted original, bypassing earlier routing decisions."""
    step = accepted['step']
    record = _record(root, step)
    head = accepted_budget.read(root)
    job = contracts.read_accepted_job(root, step, head=head)
    if not (record / 'result-identity.json').exists():
        try:
            if (record / 'native-intent.json').exists():
                # The ordinary collector owns exact reentry qualification as
                # well as terminal checks; an outer state gate loses accepted
                # interrupted and not-yet-started continuation originals.
                _native_call(root, step)
            else:
                _native_call(root, step, launch=True)
        except (budget.NodeBudgetUnavailable, continuation.ResumeUnavailable, OutputRepairRequired, RuntimeError, ValueError) as error:
            if budget.closeout_state(root)['begin'] is not None:
                return _closeout_result(root, 'closeout_native_unsealed', reason=str(error), step=step)
            return _finish(root, contracts.settings(root), 'native_outcome_unsealed', step-1, None,
                           reason=str(error), next_role='A')
    return _final_a_result(root, job, handoff_state.read_sealed(root, step))


def _start_closeout(root, cutoff, first_step, reason, *, export_only=False, authorization=None):
    from . import delivery
    authorization_job, settings = (None, None) if authorization is None else authorization
    authorization_step = None if authorization_job is None else authorization_job['step']
    if budget.closeout_state(root)['begin'] is not None:
        return _run_closeout(root)
    if not export_only and authorization_step is None:
        return _start_budget_closeout(root, cutoff, first_step, 'A', reason)
    head = accepted_budget.read(root)
    if head.row(f'job/{first_step:03d}') is not None:
        return _closeout_result(root, 'retained_job_conflict', reason='Closeout cannot replace a prepared scientific task', step=first_step)
    if (root / 'pause.request').exists() or correction.gate(root, cutoff) is not None:
        return _closeout_result(root, 'closeout_blocked', reason='Original pause requires its existing release or exact ack')
    # The cutoff consists of accepted seals; admission consumes their saved facts.
    if authorization is None:
        settings = configuration_updates.current(root)
    policy = settings.get('delivery_policy')
    configured = not export_only and policy is not None and policy['adapter'] is not None
    use_model = configured
    sources, preparation = None, 0.
    if use_model:
        budget.transition(root, 'advance', 'prepare_closeout_inputs')
        at = budget.snapshot(root)['advance_seconds']
        events, _ = budget._events(root)
        nodes = budget._normal_source_refs(root, cutoff + 1, events)
        try:
            sources = delivery._catalogue_sources(root, nodes, settings=settings)
        except delivery.DeliveryUnresolved as error:
            # No accepted external effect or immutable boundary exists yet.
            # Retain the failure without converting a transient preparation
            # problem into permanent operator export authorization.
            delivery.preparation_failure(root, error.code, nodes)
            return _closeout_result(root, 'closeout_preparation_unavailable', reason=error.code,
                diagnostic=getattr(error,'diagnostic',None))
        preparation = budget.snapshot(root)['advance_seconds'] - at
        use_model = (authorization_step is not None
                     or _closeout_funds(root, preparation_seconds=preparation, author_required=authorization_step is None))
    budget.begin_closeout(root, cutoff, first_step, reason, export_only=not configured,
                          delivery_sources=sources, preparation_seconds=preparation, authorization_step=authorization_step)
    if not use_model:
        return _closeout_result(root, 'closeout_budget_unavailable' if configured else 'exported_unsubmitted',
            reason='closeout_budget_unavailable' if configured else 'export_only')
    return _run_closeout(root)


def _run_delivery_actions(root, job, result):
    from . import delivery
    if _worker_led_final_required(job):
        return _start_budget_closeout(root, job['step'], job['step'] + 1, 'A', 'final_author_required')
    head = accepted_budget.read(root)
    events, _ = budget._events_from_state(head)
    state = budget.closeout_state(root, events=events)
    policy = contracts.settings(root, job)['delivery_policy']
    if policy['adapter'] is None:
        return _closeout_result(root, 'exported_unsubmitted', reason='No external delivery adapter was configured')
    actions = [row for row in state['actions'] if row['intent']['decision']['step'] == job['step']]
    if actions:
        original = actions[0]['intent']
        completed = actions[-1]['outcome']
        if completed is not None and completed['result']['status'] == 'confirmed' and actions[-1]['intent']['action_kind'] == 'confirm':
            return _closeout_result(root, 'delivery_confirmed')
        if completed is not None and completed['result']['status'] in {'failed', 'rejected', 'engineering_error', 'unclassified'} and completed['result']['cleanup_confirmed']:
            return _closeout_result(root, 'delivery_reselect' if budget.final_a_barrier(root) is None
                and completed['result']['status']=='rejected' else 'delivery_' + completed['result']['status'], reason=completed['result']['note'])
        kind, binding = 'confirm', original['binding']
        if budget.execution_blocked(root, ignore_operation=binding['operation_id']):
            return _closeout_result(root, 'delivery_unknown', reason='Original operation remains live or unverified; never resubmit')
    else:
        try:
            binding = delivery.binding(root, job, result)
        except delivery.DeliveryUnresolved as error:
            return _closeout_result(root, 'closeout_unresolved', reason=error.code,
                diagnostic=getattr(error,'diagnostic',None))
        kind = 'submit'
    direct = budget.direct_delivery_scope(state['begin'], binding['decision'], binding)
    if not actions and budget.final_a_barrier(root) is None:
        successor = (contracts.read_accepted_job(root, job['step']+1, head=head)
            if head.row(f'job/{job["step"]+1:03d}') is not None else None)
        if successor is not None and successor.get('role') == 'A' and successor.get('purpose') == 'closeout':
            return _closeout_result(root, 'closeout_budget_unavailable', reason='final_author_required')
    while True:
        try:
            intent = budget.accept_action(root, kind, binding['operation_id'], binding['decision'], binding,
                                          policy['submit_seconds' if kind == 'submit' else 'confirm_seconds'])
        except budget.DeliveryBlocked as error:
            return _closeout_result(root, 'delivery_unknown', reason=str(error) + '; never resubmit')
        except budget.NodeBudgetUnavailable:
            accepted_actions = [row for row in budget.closeout_state(root)['actions']
                                if row['intent']['decision'] == binding['decision']]
            if not direct and not accepted_actions and budget.final_a_barrier(root) is None:
                return _closeout_result(root, 'closeout_budget_unavailable', reason='final_author_required')
            if (direct or budget.final_a_barrier(root) is not None) and accepted_actions:
                return _closeout_result(root, 'delivery_unknown', reason='Original operation is unverified; '
                    + ('original delivery' if direct else 'final') + ' reconciliation allowance exhausted')
            return _closeout_result(root, 'closeout_budget_unavailable')
        budget.transition(root, 'advance', 'delivery_' + kind)
        remaining = (intent['max_seconds'] if direct or intent.get('final_return') is not None else
                     budget_limits.minimum(intent['max_seconds'], budget.snapshot(root)['seconds_remaining']))
        reply = delivery.invoke(root, intent, remaining,
            on_process=lambda phase, identity: budget.action_process(root, intent, phase, identity))
        budget.action_outcome(root, intent, reply)
        if reply['status'] != 'confirmed':
            status = ('delivery_reselect' if budget.final_a_barrier(root) is None and reply['status'] == 'rejected'
                and reply.get('failure_phase') == 'audit' and reply['cleanup_confirmed'] else 'delivery_' + reply['status'])
            return _closeout_result(root, status, reason=reply['note'])
        if kind == 'confirm':
            return _closeout_result(root, 'delivery_confirmed')
        kind = 'confirm'  # First confirmation is explicitly reserved and accepted once.


def _repair_funds(root, *, limits=None):
    settings=configuration_updates.current(root)
    limits=budget.snapshot(root) if limits is None else limits
    meter=native.usage(root)
    worker=(settings.get('node_budget_policy') or {}).get('W')
    if worker is None:return False
    available=budget.execution_available(root,dict(role='W'),limits,meter)
    budget.node_mode(root)
    return (available['tokens']>0 and available['seconds']>0
        and budget.effective_max_steps(root)-budget.used_steps(root)>=1)


def _run_direct_delivery(root, begin):
    """Consume only the ordinary A's exact choice; failure grants no new science."""
    from . import delivery
    step=begin['authorization_step']
    head = accepted_budget.read(root)
    raw = contracts.read_accepted_job(root, step, head=head)
    job = handoff_state.material_inputs(root, raw, sources={}, base=head.base, source=None)
    result=handoff_state.read_sealed(root, step)
    if job['role']!='A' or job.get('purpose') is not None or result['next_action']!='deliver' or step!=begin['source_cutoff']:
        raise ValueError('Original direct delivery authorization changed')
    if _worker_led_final_required(job):
        return _start_budget_closeout(root, step, begin['first_step'], 'A', 'final_author_required')
    try:
        delivery.prepare_binding(root,job,result)
    except delivery.PreparationUnavailable as error:
        return _closeout_result(root,'closeout_preparation_unavailable',reason=error.code,step=step,
            diagnostic=getattr(error,'diagnostic',None))
    except delivery.DeliveryUnresolved as error:
        return _closeout_result(root,'closeout_unresolved',reason=error.code,step=step,
            diagnostic=getattr(error,'diagnostic',None))
    delivered=_run_delivery_actions(root,job,result)
    if delivered['status']=='delivery_reselect':
        return _closeout_result(root,'delivery_rejected',reason=delivered.get('reason'),step=step)
    return delivered


def _run_closeout(root):
    from . import delivery,engineering
    begin = budget.closeout_state(root)['begin']
    if begin is None:
        raise ValueError('Closeout continuation has no immutable boundary')
    if begin['mode'] == 'final':
        return _run_final(root, begin)
    if begin['mode'] == 'export_only':
        return _closeout_result(root, 'exported_unsubmitted', reason=begin['stop_reason'])
    if (root / 'pause.request').exists() or correction.gate(root, begin['source_cutoff']) is not None:
        return _closeout_result(root, 'closeout_blocked', reason='Original pause remains effective')
    final = budget.final_a_barrier(root)
    if final is not None:
        return _collect_final_a(root, final)
    if begin.get('authorization_step') is not None:
        return _run_direct_delivery(root, begin)
    initial_repair=None
    from . import fork_runtime
    fork = fork_runtime.bootstrap(root)
    selected_closeout = fork is not None and fork['next_step'] == begin['first_step']
    if selected_closeout:
        fork_runtime.build_selected_job(root, begin['first_step'])
    head = accepted_budget.read(root)
    first_prepared = head.row(f'job/{begin["first_step"]:03d}') is not None
    if first_prepared:
        first_job = contracts.read_accepted_job(root, begin['first_step'], head=head)
        initial_repair = first_job.get('engineering_repair')
        closeout_settings = configuration_updates.policy_for_job(root, first_job, base=head.base, head=head)
    else:
        closeout_settings = configuration_updates.policy_for_new_job(root, begin['first_step'], base=head.base, head=head)
    if closeout_settings.get('selection_policy') and not first_prepared:
        try:
            stopped = shortlist.screen(root, begin)  # Freeze candidate facts before the first closeout A.
        except delivery.DeliveryUnresolved as error:
            return _closeout_result(root, 'closeout_preparation_unavailable', reason=error.code,
                diagnostic=getattr(error,'diagnostic',None))
        if stopped is not None:return _closeout_result(root,stopped)
    parents = []
    source_numbers = budget.scientific_steps(root, begin['source_cutoff'] + 1)
    for role in ('H', 'W', 'A'):
        matching = [step for step in source_numbers if fork_runtime.source_job(root, step)['role'] == role]
        if matching:
            parents.append(matching[-1])
    instruction = ('Choose a scientifically justified frozen candidate to retain or replace for delivery within the remaining authorization. '
        'Candidate availability is not scientific qualification. Declared required adapter audits gate delivery; absent optional audit/smoke capabilities provide no qualification. '
        'Do not perform or manufacture mechanical audit qualification. '
        'Use next_action=deliver to explicitly authorize adapter delivery and candidate_recommendation for its exact candidate. '
        'Use finish to decline delivery or wait to pause. Neither delivery nor finish asserts global goal completion. '
        'Explain science, limitations and unmet objectives. E only extracts scientific evidence; control resolves, packages and submits originals. '
        'Exploration is closed; continue_w/revise_h/extract require bounded clarification, never automatic dispatch.')
    if closeout_settings.get('selection_policy') and shortlist.marker(root) is not None:
        instruction = ('Consider the complete closeout.comparison catalogue and compare relevant alternatives by the same goal criteria in scientific_result. '
            'Explicitly name candidate_recommendation and explain its scientific evidence; null supplies no delivery choice. '
            'Declared required adapter audits gate delivery; absent optional audit/smoke capabilities provide no qualification. '
            'Use next_action=deliver to explicitly authorize adapter delivery, finish to decline, or wait to pause. '
            'Explain science, limitations and unmet objectives; global completion remains unasserted. '
            'E extracts scientific evidence only. Exploration is closed; new H/W/E requests require bounded clarification.')
    if begin['stop_reason'] == 'engineering_repair_budget_unavailable':
        instruction += ' The proposed W repair was not executed at its budget boundary. Judge only accepted originals and retain this missing repair as a limitation.'
    from . import engineering
    repair=initial_repair
    if repair:parents=sorted({repair['decision_step'],repair['source']['step']})
    author_request, corrections = None, 0
    if selected_closeout:
        original_route = fork['route']
        parents, instruction = original_route['parents'], original_route['instruction']
        author_request = original_route['author_correction']
    # A preserved unused repair may occupy the last granted slot.
    last_step = max(begin['first_step'], budget.historical_step_limit(root)) + 1
    if fork_runtime.is_fork(root):
        # Include a denial boundary so exhaustion can journal FINAL. Logical
        # labels cannot determine how many new closeout actions fit.
        last_step = max(last_step, begin['first_step'] + budget.effective_max_steps(root) + 1)
    for step in range(begin['first_step'], last_step + 1):
        head = accepted_budget.read(root)
        if head.row(f'job/{step:03d}') is None:
            configuration_updates.bind_new_job(root, step)
            head = accepted_budget.read(root)
        prepared_job = (contracts.read_accepted_job(root, step, head=head)
            if head.row(f'job/{step:03d}') is not None else None)
        closeout_settings = (configuration_updates.policy_for_job(root, prepared_job, base=head.base, head=head)
            if prepared_job is not None else
            configuration_updates.policy_for_new_job(root, step, base=head.base, head=head))
        if head.row(f'job/{step:03d}') is None:
            from . import control_operations
            control_operations.apply_pending_budget(root)
        record = _record(root, step)
        if not (record / 'result-identity.json').exists():
            if (root / 'pause.request').exists() or correction.gate(root, begin['source_cutoff']) is not None:
                return _closeout_result(root, 'closeout_blocked', reason='Original pause remains effective', step=step)
            if author_request is not None and corrections > semantic.MAX_AUTHOR_CORRECTIONS:
                return _closeout_result(root, 'closeout_unresolved', reason='semantic_correction_limit', step=step)
            if (record / 'native-intent.json').exists():
                closed_early = _closeout_native_call(root, step, begin=begin, repair=repair)
                if closed_early is not None:
                    return closed_early
            else:
                if repair is not None:
                    successor = (contracts.read_accepted_job(root, step+1, head=head)
                        if head.row(f'job/{step+1:03d}') is not None else None)
                    prepared_author = (successor is not None and successor.get('role') == 'A'
                        and successor.get('purpose') == 'closeout'
                        and successor.get('source_cutoff') == begin['source_cutoff'])
                    if not _repair_funds(root) or prepared_author:
                        return _start_budget_closeout(root, begin['source_cutoff'], step, 'W', 'engineering_repair_budget_unavailable')

                if not budget.task_step_available(root, step):
                    return _start_budget_closeout(root, begin['source_cutoff'], step, 'W' if repair else 'A', 'bounded_steps_exhausted')
                if repair is None and not _closeout_funds(root, preparation_seconds=begin['preparation_seconds'], step=step):
                    return _start_budget_closeout(root, begin['source_cutoff'], step, 'W' if repair else 'A', 'closeout_budget_unavailable')
                budget.transition(root, 'advance', 'closeout_engineering_repair_admission' if repair else 'closeout_author_admission')
                if prepared_job is not None:
                    prior = prepared_job
                    if prior.get('purpose') != 'closeout' or prior.get('source_cutoff') != begin['source_cutoff'] or prior.get('direct_originals',prior['direct_refs']) != [dict(path=f'inputs/parents/{parent:03d}/conclusion.json',size_bytes=execution.raw(root,parent).stat().st_size) for parent in parents]:
                        return _closeout_result(root, 'retained_job_conflict', step=step)
                if repair is None and closeout_settings.get('selection_policy') is not None:
                    stopped=shortlist.screen(root,begin,before_step=step)
                    if stopped is not None:return _closeout_result(root,stopped,step=step)
                try:
                    if selected_closeout and step == fork['next_step']:
                        prepared_job = fork_runtime.build_selected_job(root, step)
                    else:
                        prepared_job = contracts.build_job(root, step, 'W' if repair else 'A', parents,
                            instruction=engineering.public(repair)['scope'] if repair else instruction, purpose='closeout',
                            source_cutoff=begin['source_cutoff'], delivery_sources=engineering.sources(root,step),
                            author_correction=author_request if repair is None else None, engineering_repair=repair)
                except engineering.RepairUnavailable as error:
                    return _closeout_result(root,str(error),step=step)
                closed_early = _closeout_native_call(root, step, begin=begin, repair=repair, launch=True)
                if closed_early is not None:
                    return closed_early
        job = prepared_job
        result = handoff_state.read_sealed(root, step)
        final = _final_a_result(root, job, result)
        if final is not None:
            return final
        if job['role']=='W':
            repair=None
            parents=sorted({step,*engineering.steps(root,step),*parents})
            instruction='Judge the bounded implementation repair and new candidate from exact evidence. Old delivery authorization does not cover new bytes. Use deliver only for an explicit new choice, or report unresolved science.'
            author_request=None
            continue
        if result['next_action'] == 'audit':
            from . import candidate_audit
            audit_status = candidate_audit.execute(root, job, result)
            outcome=candidate_audit._outcome(root,step)
            receipt=(outcome or {}).get('result')
            if audit_status in {'candidate_audit_unknown','candidate_audit_usage_unknown',
                    'candidate_audit_originals_unavailable'}:
                parents,author_request=sorted({step,*engineering.steps(root,step)}),None
                instruction=_audit_followup_instruction(receipt)+' Exploration remains closed.'
                continue
            if audit_status is not None:
                return _closeout_result(root,audit_status,step=step)
            if receipt['note'] == 'candidate_audit_reserve_unavailable':
                return _start_budget_closeout(root, begin['source_cutoff'], step+1, 'A', receipt['note'])
            repair=engineering.request(root,step)
            if repair is not None or receipt['status'] in {'engineering_error','unclassified'}:
                if repair is None:return _closeout_result(root,'candidate_audit_'+receipt['status'],reason=receipt['note'],step=step)
                try:engineering.admit(root,repair,step+1)
                except engineering.RepairUnavailable as error:return _closeout_result(root,str(error),step=step)
            parents, author_request = sorted({step,*engineering.steps(root,step),*([repair['source']['step']] if repair else [])}), None
            instruction = 'Reassess the requested candidate using the bound audit receipt; exploration remains closed.'
            continue
        if result['next_action'] in {'finish', 'wait'}:
            return _closeout_result(root, 'exported_unsubmitted' if result['next_action'] == 'finish' else 'closeout_waiting',
                reason='scientific_delivery_declined' if result['next_action'] == 'finish' else 'scientific_wait', step=step)
        # There is no implicit replacement or retention on missing choice/qualification.
        try:
            delivery.prepare_binding(root, job, result)
        except delivery.PreparationUnavailable as error:
            repair=engineering.request(root,step)
            if repair is None:return _closeout_result(root,'closeout_preparation_unavailable',reason=error.code,step=step,
                diagnostic=getattr(error,'diagnostic',None))
            try:engineering.admit(root,repair,step+1)
            except engineering.RepairUnavailable as blocked:return _closeout_result(root,str(blocked),step=step)
            parents=sorted({step,repair['source']['step'],*engineering.steps(root,step)})
            author_request=None
            continue
        except delivery.DeliveryUnresolved as error:
            corrections += 1
            source = semantic._source(root, step)
            author_request = dict(root=author_request['root'] if author_request else source, source=source,
                                  reason=author_request['reason'] if author_request else error.code)
            parents = [step]
            instruction = ('Correct only this unresolved delivery choice: ' + error.code + '. '
                +(getattr(error,'diagnostic',None)+'. ' if getattr(error,'diagnostic',None) is not None else '')+
                'Use deliver to explicitly authorize adapter delivery of an exact candidate, audit for qualification, finish to decline or wait. '
                'extract means scientific evidence extraction; it never authorizes copying or submission. Exploration is closed.')
            continue
        delivered = _run_delivery_actions(root, job, result)
        if delivered['status']=='delivery_engineering_error':
            repair=engineering.request(root,step)
            if repair is None:return delivered
            try:engineering.admit(root,repair,step+1)
            except engineering.RepairUnavailable as error:return _closeout_result(root,str(error),step=step)
        elif delivered.get('reason') == 'final_author_required':
            parents, author_request = [step], None
            instruction = 'No original submission was accepted before the host budget boundary. Return the final scientific decision and retain missing work and limitations.'
            continue
        elif delivered['status'] != 'delivery_reselect':
            return delivered
        parents, author_request = sorted({step,*engineering.steps(root,step),*([repair['source']['step']] if repair else [])}), None
        from . import candidate_refs
        instruction = ('The completed public audit rejected candidate '
            + str(candidate_refs.public_reference(root,job,result.get('candidate_recommendation'))) + ': ' + delivered.get('reason', '')
            + '. Select an alternative candidate with deliver, request audit, decline with finish or wait. '
            'No unknown external operation may be repeated; original science and budget remain binding.')
    return _start_budget_closeout(root, begin['source_cutoff'], last_step + 1, 'A', 'bounded_steps_exhausted')


def closeout(root, *, export_only=False):
    from .protocol import require_current
    require_current(root)
    root = Path(root).resolve()
    with _writer(root), _inactive_on_error(root):
        from . import candidate_audit
        candidate_audit.settle_preflights(root)
        if budget.closeout_state(root)['begin'] is not None:
            return _closeout_result(root, 'exported_unsubmitted', reason='operator_export_only') if export_only else _run_closeout(root)
        from . import accepted_budget, fork_runtime, originals
        head = accepted_budget.read(root)
        events, _ = budget._events_from_state(head)
        fork = fork_runtime.bootstrap(root)
        if fork is None:
            cutoff = 0
            steps = range(1, budget.historical_step_limit(root) + 1)
            first = max(head.job_steps(), default=0) + 1
        else:
            steps = head.job_steps()
            # The frozen selection remains reserved even if operator closeout
            # precedes its first preparation. A new FINAL cannot replace it.
            first = max([fork['next_step'], *steps]) + 1
            inherited = [source for source in originals.source_sequence(root, first) if source.inherited]
            for source in inherited:
                handoff_state.read_sealed(root, source.step)
            cutoff = max((source.step for source in inherited
                if not originals.source_job(source).get('final_only')), default=0)
        resumed = budget.normal_resume(root, events=events)
        if resumed is not None:
            visible = set(budget.scientific_steps(root, first, events=events))
            steps = [number for number in steps if number in visible or number >= resumed['first_step']]
        unavailable = budget.unavailable_consultation_steps(steps, events=events)
        for step in steps:
            if step in unavailable:
                continue
            record = _record(root, step)
            if (record / 'result-identity.json').exists():
                handoff_state.read_sealed(root, step)
                if fork is None or not fork_runtime.source_job(root, step).get('final_only'):
                    cutoff = step
            elif not export_only and (record / 'native-intent.json').exists() and _terminal_success(root, execution.record(root, step)):
                continuation.seal_or_repair(root, step,inventory=contracts.accept_current_inventory(root,step));cutoff = step
            else:
                break
        if not (root / 'host-started.json').exists():
            contracts.write(root / 'host-started.json', budget.clock_stamp())
        return _start_closeout(root, cutoff, first, 'operator_closeout', export_only=export_only)


def worker_closeout(root: Path, step: int, *, max_tokens, max_seconds, authorization_note,
                    successor=False, authorization_statement=None):
    """One explicit author-only continuation, followed by the existing A closeout."""
    from . import author_closeout
    root=Path(root).resolve()
    with _writer(root),_inactive_on_error(root,'author_closeout_failed'):
        if budget.closeout_state(root)['begin'] is not None:return _run_closeout(root)
        if type(step) is not int or not 0<step<=budget.historical_step_limit(root):
            raise ValueError('Exact original W step required')
        if successor:
            author_closeout.start_successor(root,step,max_tokens=max_tokens,max_seconds=max_seconds,
                authorization_note=authorization_note,authorization_statement=authorization_statement,wait_fn=_native_call)
            return _start_closeout(root,step,step+1,'operator_author_closeout_successor')
        if authorization_statement is not None:
            raise ValueError('Successor authorization fields require explicit --successor')
        paths=execution.records(root,step)
        if len(paths)>1:
            intent=contracts.read(paths[-1]/'native-intent.json')
            author_closeout.validate_intent(root,contracts.read(root/'jobs'/f'{step:03d}.json'),intent)
            _native_call(root,step)  # Collect this accepted turn; never submit another.
        else:
            author_closeout.start(root,step,max_tokens=max_tokens,max_seconds=max_seconds,authorization_note=authorization_note,wait_fn=_native_call)
        return _start_closeout(root,step,step+1,'operator_author_closeout')


def worker_resume(root: Path, step: int, *, expected_attempt=None, after_interrupt=False,
        native_intent_ref=None, new_context=False):
    """Explicitly accept one continuation, or collect its already accepted work."""
    from .protocol import require_current
    require_current(root)
    root = Path(root).resolve()
    with _writer(root), _inactive_on_error(root, 'worker_resume_failed'):
        return _worker_resume_locked(root, step,expected_attempt=expected_attempt,
            after_interrupt=after_interrupt,native_intent_ref=native_intent_ref,new_context=new_context)


def _worker_resume_locked(root, step, *, expected_attempt=None, after_interrupt=False,
        native_intent_ref=None, new_context=False):
    """Original resume gates under an already-held controller writer."""
    try:
        if type(step) is not int or not 0 < step <= budget.historical_step_limit(root):
            raise ValueError('An exact prepared node is required')
        if expected_attempt is not None and (type(expected_attempt) is not int or expected_attempt < 0):
            raise ValueError('Expected attempt must be an exact nonnegative integer')
        options=dict(expected_attempt=expected_attempt)
        if after_interrupt:
            options.update(after_interrupt=True,native_intent_ref=native_intent_ref,new_context=new_context)
        _native_call(root, step, operation=partial(continuation.start,**options))
        return _run(root)
    except (continuation.ResumeUnavailable, budget.NodeBudgetUnavailable) as error:
        if isinstance(error,_AutomaticRecoveryUnavailable):
            return _run(root)
        if not after_interrupt and isinstance(error, budget.NodeBudgetUnavailable) and error.reason == 'worker_resume_budget_unavailable':
            return _run(root)
        budget.inactive(root, 'worker_resume_unavailable')
        return dict(status='worker_resume_unavailable', reason=getattr(error, 'reason', str(error)), usage=native.usage(root))
    except Exception:
        # A replacement can fail its required preflight again. Report that
        # exact retained attempt through the ordinary controller owner; do not
        # turn this request into a second replacement or hide its next action.
        current=execution.record(root,step)
        if (current/'native-outcome.json').exists():
            from . import native_recovery
            outcome=contracts.native_outcome(current)
            if outcome.get('stop_reason') in native_recovery.PRELAUNCH_REASONS:
                intent=contracts.read(contracts.regular(current/'native-intent.json'))
                if native_recovery.attempt_not_submitted(outcome,intent=intent):
                    return _run(root)
        raise


def execution_recover(root: Path, step: int):
    """Append verified same-call terminal evidence without changing old seals or jobs."""
    from . import execution_recovery
    root=Path(root).resolve()
    with _writer(root),_inactive_on_error(root,'execution_recovery_failed'):
        result=execution_recovery.create(root,step)
        budget.inactive(root,'execution_recovery_complete')
        return result


def execution_resume(root: Path, step: int, call_id: str, *, max_seconds,
                     authorization_note, request_valid_seconds=None, maintenance=None):
    """Finite operator progress of the same call; never restart its scientific author."""
    from . import execution_resume as recovery
    root=Path(root).resolve()
    if maintenance is not None:
        if request_valid_seconds is not None:
            raise ValueError('Maintenance cannot renew or dispatch an execution request')
        with _writer(root):
            return recovery.maintain(root,step,call_id,action=maintenance,max_seconds=max_seconds,
                authorization_note=authorization_note)
    with _writer(root),_inactive_on_error(root,'execution_resume_failed'):
        result=recovery.resume(root,step,call_id,max_seconds=max_seconds,
            authorization_note=authorization_note,request_valid_seconds=request_valid_seconds)
        budget.inactive(root,'execution_resume_complete')
        return result
