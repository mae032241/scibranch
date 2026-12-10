"""Frozen role model choices; omitted roles and fields inherit global defaults."""
from __future__ import annotations

ROLES = ('H', 'W', 'A', 'E')
FIELDS = ('model', 'reasoning_effort', 'service_tier')
BACKEND_FIELDS = ('backend', 'launcher', 'native', 'permissions')
PERMISSION_FIELDS = ('workspace', 'network', 'web', 'subagents')
ROLE_PERMISSION_FIELDS = ('workspace', 'network', 'web')


def _validate_backend_overrides(table, *, label):
    from . import backends
    if 'backend' in table:
        backend = table['backend']
        if not isinstance(backend, str) or not backend.strip():
            raise ValueError(f'{label} backend must be a nonempty string')
        backends.provider(backend)
    if 'launcher' in table:
        launcher = table['launcher']
        if (not isinstance(launcher, (list, tuple)) or not launcher
                or any(not isinstance(item, str) or not item.strip() or '\0' in item for item in launcher)):
            raise ValueError(f'{label} launcher must be a nonempty argv array')
    if 'native' in table and not isinstance(table['native'], dict):
        raise ValueError(f'{label} native options must be a table')
    if 'permissions' in table:
        perms = table['permissions']
        if not isinstance(perms, dict):
            raise ValueError(f'{label} permissions fields are unsupported')
        if 'subagents' in perms:
            raise ValueError(f'{label} permissions.subagents is unsupported; declare subagents directly on the profile')
        if set(perms) - set(ROLE_PERMISSION_FIELDS):
            raise ValueError(f'{label} permissions fields are unsupported')


def normalize(value, defaults, workers=None, skill_sets=None):
    from . import backends
    global_defaults = defaults.get('_global_profile_defaults', defaults)
    base = {key: global_defaults[key] for key in FIELDS}
    global_backend = defaults.get('_global_native_backend') or defaults.get('native_backend') or backends.DEFAULT_BACKEND
    if (not isinstance(base['model'], str) or not base['model'].strip()
            or any(item is not None and (not isinstance(item, str) or not item.strip())
                   for key,item in base.items() if key!='model')):
        raise ValueError('A model and valid optional reasoning effort and service tier are required')
    if not isinstance(value, dict) or set(value) - set(ROLES):
        raise ValueError('Role profiles must name only H, W, A or E')
    workers = {} if workers is None else workers
    if not isinstance(workers, dict):
        raise ValueError('Named Worker profiles must be a table')
    allowed = set(FIELDS) | {'skill_set', 'subagents'} | set(BACKEND_FIELDS)
    for name, worker in workers.items():
        if (not isinstance(name, str) or not name.strip() or not isinstance(worker, dict)
                or set(worker) - allowed):
            raise ValueError('Named Worker profile fields are unsupported')
        if 'subagents' in worker and type(worker['subagents']) is not bool:
            raise ValueError('Native subagents profile declaration must be boolean')
        _validate_backend_overrides(worker, label='Named Worker profile')
    result = {}
    for role in ROLES:
        raw_override = value.get(role, {})
        if not isinstance(raw_override, dict):
            raise ValueError('Role profile must be a table')
        worker_name = raw_override.get('worker')
        if worker_name is not None and (not isinstance(worker_name, str) or worker_name not in workers):
            raise ValueError('Role profile references an unknown named Worker')
        worker_row = workers[worker_name] if worker_name is not None else {}
        merged = {**worker_row, **raw_override}
        if 'native' in worker_row and 'native' in raw_override and isinstance(worker_row['native'], dict) and isinstance(raw_override['native'], dict):
            merged['native'] = {**worker_row['native'], **raw_override['native']}
        elif isinstance(merged.get('native'), dict):
            merged['native'] = dict(merged['native'])
        if 'permissions' in worker_row and 'permissions' in raw_override and isinstance(worker_row['permissions'], dict) and isinstance(raw_override['permissions'], dict):
            merged['permissions'] = {**worker_row['permissions'], **raw_override['permissions']}
        elif isinstance(merged.get('permissions'), dict):
            merged['permissions'] = dict(merged['permissions'])
        override = merged
        if set(override) - (allowed | {'worker'}):
            raise ValueError('Role profile fields must be nonempty model, reasoning_effort or service_tier strings')
        _validate_backend_overrides(override, label='Role profile')
        role_backend = override.get('backend', global_backend)
        if role_backend == global_backend:
            role_base = dict(base)
        else:
            role_defaults = backends.provider(role_backend).profile_defaults()
            role_base = {key: role_defaults.get(key) for key in FIELDS}
        if 'launcher' in override:
            override = dict(override, launcher=list(override['launcher']))
        combined = {**role_base, **override}
        if (not isinstance(combined.get('model'), str) or not combined['model'].strip()
                or any(not (item is None and key!='model' and (role_base[key] is None or role_backend != global_backend))
                       and (not isinstance(item, str) or not item.strip())
                       for key, item in combined.items() if key in FIELDS)):
            raise ValueError('Role profile fields must be nonempty model, reasoning_effort or service_tier strings')
        name = override.get('skill_set')
        if 'subagents' in override and type(override['subagents']) is not bool:
            raise ValueError('Native subagents profile declaration must be boolean')
        if name is not None and (not isinstance(name, str) or skill_sets is None or name not in skill_sets):
            raise ValueError('Role profile references an unknown Skill set')
        result[role] = combined
    return result


def selected(settings, role):
    if role not in ROLES:
        raise ValueError('Unknown scientific role for native profile')
    return {key: value for key, value in normalize(settings.get('role_profiles', {}), settings,
        settings.get('worker_profiles'), (settings.get('skills') or {}).get('sets', {}))[role].items() if key in FIELDS}


def selected_backend(settings, role):
    if role not in ROLES:
        raise ValueError('Unknown scientific role for native backend')
    from . import backends
    overrides = settings.get('role_backends') if isinstance(settings, dict) else None
    if isinstance(overrides, dict) and role in overrides:
        return overrides[role].get('native_backend', backends.DEFAULT_BACKEND)
    return settings.get('_global_native_backend', settings.get('native_backend', backends.DEFAULT_BACKEND))


def for_job(settings, job):
    from . import skill_supply
    skill_supply.for_job(settings, job)
    profile = selected(settings, job['role'])
    if (settings.get('role_profiles') is not None or 'native_profile' in job) and job.get('native_profile') != profile:
        raise ValueError('Frozen native job profile changed')
    expected_backend = selected_backend(settings, job['role'])
    if (settings.get('role_backends') is not None or 'native_backend' in job) and job.get('native_backend') != expected_backend:
        raise ValueError('Frozen native job backend changed')
    native_subagents(settings, job)
    return profile


def native_subagents(settings, job):
    """Validate one role permission without changing the model-only profile."""
    value = normalize(settings.get('role_profiles', {}), settings,
        settings.get('worker_profiles'), (settings.get('skills') or {}).get('sets', {}))[job['role']]
    if 'subagents' not in value and 'native_subagents' not in job:
        return None
    expected = value.get('subagents')
    if (type(expected) is not bool or type(job.get('native_subagents')) is not bool
            or job['native_subagents'] is not expected):
        raise ValueError('Frozen native job subagent permission changed')
    return expected


def binding(settings, job):
    profile = for_job(settings, job)
    result = dict(native_profile=profile)
    if 'native_backend' in job:
        result['native_backend'] = job['native_backend']
    if 'native_subagents' in job:
        result['native_subagents'] = native_subagents(settings, job)
    if 'skill_binding' in job:
        result['skill_binding'] = job['skill_binding']
    return result


def validate_intent(settings, job, intent):
    profile = for_job(settings, job)
    if intent.get('skill_binding') != job.get('skill_binding'):
        raise ValueError('Frozen native intent Skill binding changed')
    if ('native_profile' in job or 'native_profile' in intent) and intent.get('native_profile') != profile:
        raise ValueError('Frozen native intent profile changed')
    if ('native_backend' in job or 'native_backend' in intent) and intent.get('native_backend') != job.get('native_backend'):
        raise ValueError('Frozen native intent backend changed')
    if ('native_subagents' in job) != ('native_subagents' in intent) or (
            'native_subagents' in job and (type(intent['native_subagents']) is not bool
                or intent['native_subagents'] is not job['native_subagents'])):
        raise ValueError('Frozen native intent subagent permission changed')
    return profile
