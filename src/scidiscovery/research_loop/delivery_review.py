"""Pure immutable pre-delivery scope carried by the existing return binding."""
KINDS = frozenset({'delivery_review', 'delivery_correction'})


def policy(value=None):
    """Normalize a finite, domain-independent research rework ceiling."""
    defaults = dict(version=1, rework_enabled=False, min_rework_seconds=900., rework_fraction=.15,
        max_resume_research=2)
    if value is None:
        return defaults
    if not isinstance(value, dict) or set(value) - set(defaults) - {'worker_delivery_owner'}:
        raise ValueError('Invalid delivery review policy')
    if ('rework_enabled' not in value
            and set(value) & {'min_rework_seconds', 'rework_fraction', 'max_resume_research'}):
        raise ValueError('Delivery review thresholds require explicit rework_enabled = true or false')
    selected = dict(defaults, **value)
    if (type(selected['version']) is not int or selected['version'] != 1
            or type(selected['rework_enabled']) is not bool
            or type(selected['min_rework_seconds']) not in (int, float)
            or not 0 <= selected['min_rework_seconds'] < float('inf')
            or type(selected['rework_fraction']) not in (int, float)
            or not 0 <= selected['rework_fraction'] <= 1
            or type(selected['max_resume_research']) is not int or selected['max_resume_research'] < 0
            or 'worker_delivery_owner' in selected and type(selected['worker_delivery_owner']) is not bool):
        raise ValueError('Invalid delivery review policy')
    return selected


def _lineage(job, sources, *, gap_rework=False):
    """Retain verifiable bounds from exact direct sources produced by the owner."""
    if job['step'] == 1:
        return dict(lineage_known=True, resume_research_used=0)
    previous = job['step'] - 1
    latest_parent = max((int(ref['path'].split('/')[2])
        for ref in job.get('direct_refs', [])), default=previous)
    known, complete = [], False
    for ref in job.get('direct_refs', []):
        number = int(ref['path'].split('/')[2])
        facts = sources.get(number)
        if facts is None:
            continue
        original = facts['job']
        observed = validate_state(original)
        used = observed['resume_research_used'] if observed is not None else 0
        returned = scope(original) == 'delivery_review' and facts['payload'].get('next_action') == 'resume_research'
        if returned:
            used += 1
        if observed is not None or returned:
            known.append(used)
            gap_resumed = job.get('normal_resume') is not None or job.get('worker_continuity_version') == 3
            gap_parent = (gap_rework and job['role'] == 'W' and number == latest_parent
                and (gap_resumed
                    or scope(original) == 'delivery_review'
                    and facts['payload'].get('next_action') in {'resume_research', 'continue_w'}))
            if observed is not None and (number == previous or gap_parent):
                complete = observed['lineage_known']
    # Preserve verifiable lower bounds even across forks or pre-policy ancestry;
    # unknown history is neither proof of failure nor a fresh allowance.
    return dict(lineage_known=complete, resume_research_used=max(known, default=0))


def freeze_state(job, *, sources, selected, limits):
    """Freeze counter lineage and the research balance, excluding FINAL time."""
    selected = policy(selected)
    parent_steps = [int(ref['path'].split('/')[2]) for ref in job.get('direct_refs', [])]
    latest_parent = max(parent_steps, default=job['step'] - 1)
    source = sources.get(latest_parent)
    rework_parent = (job['role'] == 'W' and source is not None
        and scope(source['job']) == 'delivery_review'
        and source['payload'].get('next_action') in {'resume_research', 'continue_w'}
        and 'window' in source['job'].get('delivery_review_state', {}))
    # v1 froze numeric adjacency, including an unknown lineage across a skipped
    # FINAL slot. Replay those originals without upgrading their state or view.
    gap_resumed = job.get('normal_resume') is not None or job.get('worker_continuity_version') == 3
    gap_parent = (job['role'] == 'W' and source is not None
        and latest_parent != job['step'] - 1
        and (rework_parent or gap_resumed))
    version = (2 if gap_parent
        and (job.get('delivery_review_state') or {}).get('version') != 1 else 1)
    state = dict(version=version, **_lineage(job, sources, gap_rework=version == 2),
        max_resume_research=selected['max_resume_research'])
    if scope(job) == 'delivery_review':
        total = limits['max_seconds']
        state['window'] = dict(seconds_remaining=limits['seconds_remaining'], total_seconds=total,
            rework_seconds=max(selected['min_rework_seconds'],
                0. if total is None else selected['rework_fraction'] * total))
    # Only the immediate W return is a fresh rework admission. Its handoffs and
    # accepted native originals retain existing admission/recovery semantics.
    if rework_parent:
        state['rework_window_seconds'] = source['job']['delivery_review_state']['window']['rework_seconds']
    return state


def validate_state(job):
    state = job.get('delivery_review_state')
    if state is None:
        return None
    required = {'version', 'lineage_known', 'resume_research_used', 'max_resume_research'}
    if (not isinstance(state, dict) or not required <= set(state)
            or set(state) - required - {'window', 'rework_window_seconds'}
            or type(state['version']) is not int or state['version'] not in (1, 2)
            or state['version'] == 2 and job['role'] != 'W'
            or type(state['lineage_known']) is not bool
            or any(type(state[key]) is not int or state[key] < 0
                for key in ('resume_research_used', 'max_resume_research'))):
        raise ValueError('Invalid immutable delivery review state')
    window = state.get('window')
    if (scope(job) == 'delivery_review') != (window is not None):
        raise ValueError('Delivery review window changed its frozen scope')
    if window is not None and (not isinstance(window, dict)
            or set(window) != {'seconds_remaining', 'total_seconds', 'rework_seconds'}
            or any(value is not None and (type(value) not in (int, float)
                or not 0 <= value < float('inf')) for value in window.values())
            or window['rework_seconds'] is None):
        raise ValueError('Invalid immutable delivery review window')
    if 'rework_window_seconds' in state and (job['role'] != 'W'
            or type(state['rework_window_seconds']) not in (int, float)
            or not 0 <= state['rework_window_seconds'] < float('inf')):
        raise ValueError('Invalid delivery rework admission window')
    return state


def validate_state_parent(job, *, sources, selected):
    """Replay the immutable counter, never resample the historical clock."""
    state = validate_state(job)
    if state is None:
        if selected is not None and selected.get('rework_enabled') is True:
            raise ValueError('Enabled delivery rework requires its immutable state')
        return  # Older and explicitly disabled policies keep their contract.
    if selected is None or selected.get('rework_enabled') is not True:
        raise ValueError('Delivery review state requires its original policy')
    window = state.get('window', {})
    expected = freeze_state(job, sources=sources, selected=selected,
        limits=dict(max_seconds=window.get('total_seconds'), seconds_remaining=window.get('seconds_remaining')))
    if state != expected:
        raise ValueError('Delivery review state changed its exact parent lineage or policy')


def rework_reason(job, *, seconds_remaining=None):
    """One pure gate for schema, fresh output, routing and admission."""
    state = validate_state(job)
    if state is None:
        return None
    if scope(job) == 'delivery_review':
        if state['resume_research_used'] >= state['max_resume_research']:
            return 'delivery_review_rework_limit'
        window = state['window']
        remaining = window['seconds_remaining'] if seconds_remaining is None else seconds_remaining
        if remaining is not None and remaining < window['rework_seconds']:
            return 'delivery_review_rework_window'
    elif 'rework_window_seconds' in state and seconds_remaining is not None:
        if seconds_remaining < state['rework_window_seconds']:
            return 'delivery_review_rework_window'
    return None


def binding(job):
    value = job.get('evidence_return')
    if not isinstance(value, dict) or value.get('kind') not in KINDS:
        return None
    version = job.get('research_strategy_version')
    if (type(version) is not int or version != 3 or set(value) != {'kind', 'step', 'corrections_used'}
            or type(value['step']) is not int or not 0 < value['step'] < job['step']
            or type(value['corrections_used']) is not int or value['corrections_used'] not in (0, 1)
            or job['role'] != ('A' if value['kind'] == 'delivery_review' else 'W')
            or value['kind'] == 'delivery_correction' and value['corrections_used'] != 1
            or job.get('purpose') is not None or job.get('formal_review') or job.get('final_only')
            or job.get('final_report') or job.get('engineering_repair') or job.get('author_correction')
            or job.get('correction_request')):
        raise ValueError('Invalid immutable delivery review scope')
    return dict(value)


def scope(job):
    value = binding(job)
    return value['kind'] if value is not None else None


def make(kind, step, corrections_used):
    return dict(kind=kind, step=step, corrections_used=corrections_used)


def validate_parent(job, facts):
    """Validate only the exact direct parent already loaded by the job owner."""
    value = binding(job)
    if value is None:
        return
    source = facts.get(value['step'])
    if source is None or ('direct_refs' in job and not any(
            ref['path']==f'inputs/parents/{value["step"]:03d}/conclusion.json' for ref in job['direct_refs'])):
        raise ValueError('Delivery review requires its exact direct source')
    parent, payload = source['job'], source['payload']
    prior = binding(parent)
    if parent.get('research_strategy_version') != job.get('research_strategy_version'):
        raise ValueError('Delivery review cannot upgrade an original scientific task')
    if value['kind'] == 'delivery_review':
        valid = (parent['role'] == 'W' and (
            value['corrections_used'] == 0 and prior is None and payload.get('stage_intent') == 'decision'
            or value['corrections_used'] == 1 and prior is not None and prior['kind'] == 'delivery_correction'
                and payload.get('stage_intent') in {'decision', 'continue'}))
        valid = valid or (parent['role']=='A' and prior is None and value['corrections_used']==0
            and payload.get('next_action') in {'finish','deliver'}
            and not parent.get('purpose') and not parent.get('formal_review')
            and not parent.get('final_only') and not parent.get('final_report'))
    else:
        valid = (prior is not None and (
            parent['role'] == 'A' and prior['kind'] == 'delivery_review' and prior['corrections_used'] == 0
                and payload.get('next_action') == 'continue_w'
            or parent['role'] == 'W' and prior['kind'] == 'delivery_correction'
                and payload.get('stage_intent') in {'handoff', 'continue'}))
    if not valid:
        raise ValueError('Delivery review scope or correction allowance changed')
