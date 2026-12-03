"""Markdown prompt template loader backed by Python stdlib importlib.resources."""
from __future__ import annotations

from functools import lru_cache
from importlib import resources
import re

_HEADING_RE = re.compile(r'^## ([a-z0-9_]+)$')
_INCLUDE_RE = re.compile(r'\{\{>\s*([a-z0-9_]+)#([a-z0-9_]+)\s*\}\}')
_SLOT_RE = re.compile(r'\{\{([a-z0-9_]+)\}\}')


@lru_cache(maxsize=1)
def template_names() -> tuple[str, ...]:
    """Return sorted stems of all Markdown templates in this package."""
    root = resources.files(__name__)
    return tuple(
        sorted(
            entry.name[:-3]
            for entry in root.iterdir()
            if entry.is_file() and entry.name.endswith('.md')
        )
    )


def _parse_sections(text: str, *, source: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    current: str | None = None
    lines: list[str] = []

    def _flush() -> None:
        if current is None:
            return
        body = '\n'.join(lines).strip('\n')
        if not body.strip():
            raise ValueError(f'Empty prompt section {current!r} in {source}')
        parsed[current] = body

    for line in text.splitlines():
        if line.startswith('## '):
            match = _HEADING_RE.match(line)
            if not match:
                raise ValueError(f'Invalid prompt section heading {line!r} in {source}')
            _flush()
            name = match.group(1)
            if name in parsed:
                raise ValueError(f'Duplicate prompt section {name!r} in {source}')
            current = name
            lines = []
        elif current is not None:
            lines.append(line)
    _flush()
    if not parsed:
        raise ValueError(f'No prompt sections found in {source}')
    return parsed


@lru_cache(maxsize=None)
def _load_sections(name: str) -> dict[str, str]:
    if name not in template_names():
        raise KeyError(f'Unknown prompt template: {name!r}')
    text = resources.files(__name__).joinpath(f'{name}.md').read_text(encoding='utf-8')
    return _parse_sections(text, source=f'{name}.md')


def sections(name: str) -> dict[str, str]:
    """Return cached raw section bodies for `<name>.md`."""
    return dict(_load_sections(name))


def _resolve(name: str, section: str, stack: tuple[tuple[str, str], ...]) -> str:
    key = (name, section)
    if key in stack:
        chain = ' -> '.join(f'{n}#{s}' for n, s in (*stack, key))
        raise ValueError(f'Circular prompt include: {chain}')
    table = sections(name)
    if section not in table:
        raise KeyError(f'Unknown prompt section {section!r} in template {name!r}')
    next_stack = (*stack, key)
    return _INCLUDE_RE.sub(
        lambda m: _resolve(m.group(1), m.group(2), next_stack),
        table[section],
    )


def render(name: str, section: str, /, **values: object) -> str:
    """Resolve includes and strictly substitute `{{var}}` placeholders."""
    expanded = _resolve(name, section, ())
    stripped = _SLOT_RE.sub('', expanded)
    if '{{' in stripped or '}}' in stripped:
        raise KeyError(f'Unresolved template syntax in {name}#{section}')
    placeholders = set(_SLOT_RE.findall(expanded))
    provided = set(values)
    missing = placeholders - provided
    if missing:
        raise KeyError(f'Missing prompt slot(s) for {name}#{section}: {sorted(missing)}')
    extra = provided - placeholders
    if extra:
        raise KeyError(f'Unexpected prompt slot(s) for {name}#{section}: {sorted(extra)}')
    if not placeholders:
        return expanded
    return _SLOT_RE.sub(lambda m: str(values[m.group(1)]), expanded)


def load(name: str, section: str, /) -> str:
    """Load a prompt section with no runtime slots."""
    return render(name, section)
