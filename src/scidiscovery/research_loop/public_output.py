"""Small public projections. Scientific originals are never rewritten."""
from __future__ import annotations

from pathlib import Path
import re

from . import backends, contracts

_CREDENTIAL = re.compile(r'''(?ix)(["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|session[_-]?token|client[_-]?secret|private[_-]?key|credentials?|token|password|secret|authorization|cookie)["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[^\s,;}]+)''')
_AUTH_SCHEME = re.compile(r'''(?i)\b(Bearer|Basic)\s+[^\s"'<>]+''')
_COOKIE_HEADER = re.compile(r'(?im)^(\s*(?:cookie|set-cookie)\s*:\s*)[^\r\n]+')
_TOKEN = re.compile(r'\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{15,})\b')
_PRIVATE_KEY = re.compile(r'-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|$)', re.S)


def cleaner(root, settings=None):
    """Build once per bounded read; do not traverse native homes or sessions."""
    root = Path(root).resolve()
    settings = contracts.settings(root) if settings is None else settings
    private = {str(root)}
    # Workspace/input error rendering may have no accepted launcher yet.
    try:home=backends.provider(settings.get('native_backend',backends.DEFAULT_BACKEND)).default_home()
    except ValueError:home=None
    if home is not None:private.add(str(home))
    if isinstance(settings.get('role_backends'), dict):
        for role_cfg in settings['role_backends'].values():
            if not isinstance(role_cfg, dict):
                continue
            try:
                role_home = backends.provider(role_cfg.get('native_backend', backends.DEFAULT_BACKEND)).default_home()
            except ValueError:
                role_home = None
            if role_home is not None:
                private.add(str(role_home))
    for value in ((settings.get('resume_policy') or {}).get('native_home'),
                  (settings.get('ui') or {}).get('approval_secret_file')):
        if isinstance(value, str) and value:
            private.add(value)
    # Known host-private declarations may contain nested absolute paths, argv or
    # credential-shaped values. Public science roots remain legitimate content.
    def collect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, str) and re.search(r'(?i)token|password|secret|api.?key', key):
                    if item: private.add(item)
                collect(item)
        elif isinstance(value, list):
            for item in value: collect(item)
        elif isinstance(value, str) and value.startswith('/'):
            private.add(value)
    for key in ('resume_policy', 'codex_store', 'pi_session_root', 'ui', 'native_options', 'native_launcher_argv', 'history_observer', 'delivery_policy',
                'role_backends', 'role_profiles', 'worker_profiles', 'role_profile_declarations'):
        collect(settings.get(key))
    private = sorted(private, key=len, reverse=True)

    def clean(text, limit=16384):
        text = str(text)
        for path in private:
            text = text.replace(path, '[private]')
        text = _PRIVATE_KEY.sub('[credential]', text)
        # Strip schemes before the field matcher can consume just "Bearer"
        # and leave its actual token behind. Keep quoted JSON values atomic.
        text = _AUTH_SCHEME.sub(lambda match: match[1] + ' [credential]', text)
        text = _COOKIE_HEADER.sub(lambda match: match[1] + '[credential]', text)
        text = _CREDENTIAL.sub(lambda match: match[1] + '[credential]', text)
        text = _TOKEN.sub('[credential]', text)
        text = ''.join(character for character in text if character in '\n\t' or ord(character) >= 32)
        return text[:limit]
    return clean


def event(value, clean):
    """Second strict allowlist after the backend's typed event projection."""
    kind = value.get('type')
    if kind in {'session.started', 'turn.completed'}:
        return dict(type=kind)
    if kind in {'message', 'thinking'} and isinstance(value.get('text'), str):
        if not value['text'].strip(): return None
        text = clean(value['text'])
        if not text.strip(): return None
        truncated=value.get('text_truncated') is True or len(value['text'])>16384
        if truncated:text+='\n[显示片段；完整文本保留在原始记录中。]'
        return dict(type=kind, text=text, omitted_characters=max(0, len(value['text']) - 16384),
            **(dict(text_truncated=True) if truncated else {}))
    if kind == 'tool' and isinstance(value.get('tool'), str) and value.get('status') in {'started', 'updated', 'completed', 'failed'}:
        return dict(type=kind, tool=clean(value['tool'], 128), status=value['status'])
    if kind == 'usage' and isinstance(value.get('usage'), dict):
        keys = ('input_tokens', 'cached_input_tokens', 'output_tokens')
        usage = value['usage']
        if all(type(usage.get(key)) is int and usage[key] >= 0 for key in keys):
            return dict(type=kind, usage={key: usage[key] for key in keys})
    return None


def _native_settings(settings, declared, *, role=None):
    """Project frozen declarations within the current backend's capabilities."""
    backend = backends.selected(settings)
    if role is not None:
        profile = (settings.get('role_profiles') or {}).get(role, {})
        if 'subagents' in profile:
            backend = backend.for_job(dict(role=role, native_subagents=profile['subagents']))
            settings = backend.settings
    value = dict(native_permissions=backend.permissions(settings))
    options = declared.get('native_options')
    if isinstance(options, dict):
        value['native_options'] = backend.public_options(options)
    capabilities = declared.get('native_capabilities')
    if isinstance(capabilities, dict):
        public = {key: capabilities[key] for key in
            ('response_schema_transport', 'session_resume', 'complete_native_authorship') if key in capabilities}
        if public.get('complete_native_authorship') is True:
            public['complete_native_authorship'] = backend.complete_authorship
        value['native_capabilities'] = public
    return value


def settings_view(settings):
    """Actual frozen effective settings with host bindings omitted, never defaults."""
    keys = ('handoff_protocol', 'native_backend', 'model', 'reasoning_effort', 'service_tier',
            'role_profiles', 'native_options', 'max_tokens', 'max_seconds', 'max_steps',
            'node_budget_policy', 'role_budget_policy', 'search_policy', 'correction_policy',
            'experiment_mode', 'portfolio_policy', 'max_output_item_bytes', 'max_output_total_bytes')
    value = {key: settings[key] for key in keys if key in settings}
    if isinstance(value.get('role_profiles'), dict):
        value['role_profiles'] = {
            role: {k: v for k, v in row.items() if k not in {'launcher', 'native'}} if isinstance(row, dict) else row
            for role, row in value['role_profiles'].items()}
    value.update(_native_settings(settings, settings))
    if isinstance(settings.get('role_backends'), dict):
        public_roles = {}
        for role, cfg in settings['role_backends'].items():
            if not isinstance(cfg, dict):
                continue
            scoped = backends.role_settings(settings, role)
            entry = dict(native_backend=cfg.get('native_backend', backends.DEFAULT_BACKEND),
                **_native_settings(scoped, cfg, role=role))
            public_roles[role] = entry
        if public_roles:
            value['role_backends'] = public_roles
    # A profile may change delegation without declaring a separate backend.
    # Keep that distinction in the public view, including implicit W defaults.
    for role, profile in (value.get('role_profiles') or {}).items():
        if role in value.get('role_backends', {}) or 'subagents' not in profile:
            continue
        permissions = _native_settings(settings, {}, role=role)['native_permissions']
        if permissions != value['native_permissions']:
            profile['native_permissions'] = permissions
    value['ui'] = {key: item for key, item in settings.get('ui', {}).items() if key in {'port', 'open_browser'}}
    value['ui']['approval_secret_source_configured'] = bool(settings.get('ui', {}).get('approval_secret_file'))
    value['source'] = 'frozen_instance'
    return value
