"""New-instance execution defaults, distinct from per-call hard ceilings."""
from __future__ import annotations

import math


UNLIMITED_RESEARCH_MAX_SECONDS = 86_400


def prepare_configuration(configuration, *, initial_research_seconds):
    """Resolve omitted limits from the initial declaration, never live usage.

    Providers opt in at their preparation callback. Existing frozen settings
    remain unchanged. A historical explicit max_seconds still doubles as the
    default unless a separate default_timeout_seconds is explicitly supplied.
    """
    value = dict(configuration)
    if 'max_seconds' in value:
        return value
    if initial_research_seconds is not None and (
            type(initial_research_seconds) not in (int, float)
            or not 0 < initial_research_seconds < float('inf')):
        raise ValueError('Initial research seconds must be positive and finite or unlimited')
    if 'default_timeout_seconds' not in value:
        value['default_timeout_seconds'] = (900 if initial_research_seconds is None else
            max(1, math.floor(min(initial_research_seconds / 8, 900))))
    ceiling = initial_research_seconds
    if ceiling is None:
        ceiling = UNLIMITED_RESEARCH_MAX_SECONDS
        default = value['default_timeout_seconds']
        if type(default) is int and default > ceiling:
            ceiling = default
    value['max_seconds'] = ceiling
    return value
