"""Optional native metadata stays behind the Backend boundary and exact context."""
import json
from pathlib import Path

import pytest

from scidiscovery.research_loop import backends, configuration_form, model_catalog, pi_backend, session_store


def test_render_queries_only_selected_backend_with_declared_context(tmp_path, monkeypatch):
    calls = []
    def load(name, **context):
        calls.append((name, context))
        return model_catalog.unavailable('custom text')
    monkeypatch.setattr(model_catalog, 'load', load)
    draft = configuration_form.blank(base=tmp_path)
    draft['document']['agent'] = dict(backend='codex', launcher=['./chosen-codex'],
        native=dict(features=dict(fast_mode=False)))
    html = configuration_form.render(draft, edit=True)
    assert calls == [('codex', dict(launcher=['./chosen-codex'],
        native=dict(features=dict(fast_mode=False)), base=str(tmp_path)))]
    assert 'data-catalog-note="pi"' not in html


def test_optional_backend_catalog_uses_generic_boundary_and_context_cache(tmp_path, monkeypatch):
    calls = []
    class Custom(backends.Protocol):
        @classmethod
        def model_catalog(cls, context):
            calls.append(context)
            return dict(models=[dict(id='custom/exact:id[1]', label='exact', efforts=[], tiers=[])],
                source='custom native metadata', fetched_at=None, error=None)
    monkeypatch.setitem(backends._PROVIDERS, 'custom-catalog', Custom)
    monkeypatch.setattr(model_catalog, '_CACHE', {})
    context = dict(launcher=['./chosen', '--metadata-context'], native=dict(profile='one'), base=tmp_path)
    first = model_catalog.load('custom-catalog', **context)
    # Callers cannot mutate subsequent cached metadata.
    first['models'][0]['id'] = 'changed'
    second = model_catalog.load('custom-catalog', **context)
    assert second['models'][0]['id'] == 'custom/exact:id[1]' and len(calls) == 1
    model_catalog.load('custom-catalog', **dict(context, launcher=['./other']))
    model_catalog.load('custom-catalog', **dict(context, native=dict(profile='two')))
    model_catalog.load('custom-catalog', **dict(context, base=tmp_path / 'other'))
    assert len(calls) == 4
    assert calls[0] == dict(launcher=['./chosen', '--metadata-context'], native=dict(profile='one'), base=str(tmp_path))
    assert model_catalog.load('protocol')['models'] == []


def test_pi_catalog_native_context_and_declared_package_profile(tmp_path, monkeypatch):
    calls = []
    def listing(argv, **context):
        calls.append((argv, context))
        return 'provider model thinking\nacme exact:id[1] yes\n'
    monkeypatch.setattr(pi_backend, '_catalog_output', listing)
    monkeypatch.setattr(model_catalog, '_CACHE', {})
    agent = tmp_path / 'agent-one'
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent))
    context = dict(launcher=['./chosen-pi'], native=dict(resource_mode='closed'), base=tmp_path)
    assert model_catalog.load('pi', **context)['models'][0]['id'] == 'acme/exact:id[1]'
    assert model_catalog.load('pi', **context)['models'] and len(calls) == 1
    # A different inherited native directory cannot reuse the first catalog.
    agent_two = tmp_path / 'agent-two'
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent_two))
    assert model_catalog.load('pi', **context)['models'] and len(calls) == 2
    assert calls[-1][1]['env']['PI_CODING_AGENT_DIR'] == str(agent_two)
    # A configured profile admits its cached packages through the existing
    # native policy. The metadata command remains offline with no extensions.
    agent_two.mkdir()
    (agent_two / 'settings.json').write_text(json.dumps(dict(packages=['npm:cached-native-package'])))
    configured = model_catalog.load('pi', **dict(context, native=dict(resource_mode='configured')))
    assert configured['models'][0]['id'] == 'acme/exact:id[1]' and len(calls) == 3
    assert '--offline' in calls[-1][0] and '--no-extensions' in calls[-1][0]
    assert calls[-1][1]['env']['PI_OFFLINE'] == '1'
    # A different declared launcher triggers fresh observation; closed still
    # refuses those same package settings before any metadata process.
    unavailable = model_catalog.load('pi', **dict(context, launcher=['./other-pi']))
    assert unavailable['models'] == [] and unavailable['error'] and len(calls) == 3


def test_codex_catalog_does_not_borrow_unknown_launcher_context(tmp_path, monkeypatch):
    home = tmp_path / 'codex-home'
    home.mkdir()
    (home / 'models_cache.json').write_text(json.dumps(dict(models=[dict(slug='unrelated-model')])))
    monkeypatch.setenv('CODEX_HOME', str(home))
    monkeypatch.setattr(model_catalog, '_CACHE', {})
    assert model_catalog.load('codex', launcher=['wrapper', '--different-home'])['models'] == []
    assert model_catalog.load('codex', launcher=['/chosen/codex'])['models'] == []
    selected = str(tmp_path/'explicit-profile')
    target = Path(session_store.codex_store(session_store.directory(), selected)['home'])
    target.mkdir(parents=True)
    (target/'models_cache.json').write_text(json.dumps(dict(models=[dict(slug='research-model')])))
    draft = configuration_form.blank(base=tmp_path)
    draft['document']['policies'] = dict(resume=dict(native_home=selected))
    assert configuration_form.load_catalogs(draft)['codex']['models'][0]['id'] == 'research-model'
    assert model_catalog.load('codex')['models'][0]['id'] == 'research-model'


def test_codex_catalog_observes_created_cache_without_waiting_for_ttl(tmp_path, monkeypatch):
    home = tmp_path / 'codex-home'
    home.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(home))
    monkeypatch.setattr(model_catalog, '_CACHE', {})
    context = dict(launcher=['codex'], base=tmp_path)
    assert model_catalog.load('codex', **context)['models'] == []

    path = Path(session_store.codex_store(session_store.directory())['home'])/'models_cache.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(dict(models=[dict(slug='available-model')])))
    assert model_catalog.load('codex', **context)['models'][0]['id'] == 'available-model'

    # Successful observations still retain the normal context-specific TTL.
    path.write_text(json.dumps(dict(models=[dict(slug='newer-model')])))
    assert model_catalog.load('codex', **context)['models'][0]['id'] == 'available-model'


@pytest.mark.parametrize('initial', [
    dict(models=[], error=None),
    dict(models=[dict(id='partial-model')], error='metadata incomplete'),
])
def test_optional_backend_catalog_retries_empty_or_failed_observation(tmp_path, monkeypatch, initial):
    calls = []
    class Custom(backends.Protocol):
        @classmethod
        def model_catalog(cls, context):
            calls.append(context)
            if len(calls) == 1:
                return initial
            return dict(models=[dict(id='available-model')], error=None)
    monkeypatch.setitem(backends._PROVIDERS, 'recovering-catalog', Custom)
    monkeypatch.setattr(model_catalog, '_CACHE', {})
    context = dict(launcher=['fixture'], base=tmp_path)
    assert model_catalog.load('recovering-catalog', **context) == initial
    assert model_catalog.load('recovering-catalog', **context)['models'][0]['id'] == 'available-model'
    assert len(calls) == 2


def test_catalog_does_not_signal_reaped_group(monkeypatch, tmp_path):
    import io
    from types import SimpleNamespace
    process = SimpleNamespace(returncode=0, stdout=io.BytesIO(), pid=100)
    monkeypatch.setattr(pi_backend.subprocess, 'Popen', lambda *a, **kw: process)
    monkeypatch.setattr(pi_backend.selectors, 'DefaultSelector', lambda: SimpleNamespace(
        register=lambda *a: None, get_map=lambda: {}, close=lambda: None))
    monkeypatch.setattr(pi_backend.os, 'killpg', lambda *a: pytest.fail('group already reaped'))
    assert pi_backend._catalog_output(['pi'], base=tmp_path, env={}) == ''
    assert process.stdout.closed


def test_catalog_limit_preserves_error_when_zombie_rejects_signal(monkeypatch, tmp_path):
    import io
    from types import SimpleNamespace
    from scidiscovery.plugin_runtime import collection
    process = SimpleNamespace(returncode=None, stdout=io.BytesIO(), pid=100)
    from scidiscovery.research_loop import darwin_process
    process.wait = lambda timeout: setattr(process, 'returncode', 1)
    monkeypatch.setattr(darwin_process, 'group_absent', lambda pid: process.returncode == 1)
    monkeypatch.setattr(pi_backend.subprocess, 'Popen', lambda *a, **kw: process)
    monkeypatch.setattr(pi_backend.selectors, 'DefaultSelector', lambda: SimpleNamespace(
        register=lambda *a: None, get_map=lambda: {}, close=lambda: None))
    monkeypatch.setattr(pi_backend, 'CATALOG_TIMEOUT_SECONDS', -1)
    monkeypatch.setattr(collection, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(collection, '_exited', lambda *a: True)
    def denied(*args):
        raise PermissionError()
    monkeypatch.setattr(collection.os, 'killpg', denied)
    with pytest.raises(ValueError, match='超时'):
        pi_backend._catalog_output(['pi'], base=tmp_path, env={})
    assert process.stdout.closed and process.returncode == 1


@pytest.mark.process_e2e
def test_catalog_stops_same_group_helper_even_after_both_pipes_close(tmp_path):
    import sys
    from tests.operations.process_state import assert_stopped

    code = """
import subprocess
helper = subprocess.Popen(['/bin/sleep', '8'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(helper.pid)
"""
    result = pi_backend._catalog_output([sys.executable, '-I', '-S', '-c', code], base=tmp_path, env={})
    assert_stopped(int(result))
