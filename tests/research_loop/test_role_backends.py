"""Tests for per-role native backend overrides (e.g. W on Codex, H/A on Pi)."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from scidiscovery.research_loop import (
    backends,
    budget,
    continuation,
    contracts,
    controller,
    fork_runtime,
    native,
    profiles,
    progress,
    research_config,
)


def _write_fake_executable(path: Path, body: str) -> Path:
    path.write_text('#!' + sys.executable + '\n' + body, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _base_codex_doc(tmp_path: Path, *, network: bool = False) -> dict:
    pub = tmp_path / 'public'
    pub.mkdir(exist_ok=True)
    obj = pub / 'objective.md'
    if not obj.exists():
        obj.write_text('Test mixed-backend scientific objective.\n', encoding='utf-8')
    return {
        'version': 1,
        'research': {
            'root': str(tmp_path / 'instance'),
            'objective': str(obj),
            'public_root': str(pub),
        },
        'agent': {
            'backend': 'codex',
            'launcher': ['codex'],
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'high',
            'service_tier': 'default',
        },
        'permissions': {
            'workspace': 'workspace-write',
            'network': network,
            'web': 'disabled',
            'subagents': False,
        },
        'budget': {
            'max_tokens': 500000,
            'max_seconds': 1800,
            'max_steps': 12,
        },
        'executor': {'mode': 'external'},
    }


def test_mixed_codex_and_pi_roles_normalize_prepare_and_freeze(tmp_path, monkeypatch):
    fake_codex = _write_fake_executable(tmp_path / 'codex', 'import sys; sys.exit(0)\n')
    fake_pi = _write_fake_executable(tmp_path / 'pi', 'import sys; sys.exit(0)\n')
    monkeypatch.setattr('shutil.which', lambda name: str(fake_codex) if name == 'codex' else (str(fake_pi) if name == 'pi' else None))
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex-home'))
    (tmp_path / 'codex-home').mkdir()

    doc = _base_codex_doc(tmp_path, network=False)
    doc['agent']['native'] = {'features': {'fast_mode': True}}
    doc['agent']['roles'] = {
        'H': {
            'backend': 'pi',
            'model': 'anthropic/claude-opus-4-6',
            'reasoning_effort': 'high',
            'permissions': {'network': True},
        },
        'A': {'worker': 'advisor'},
    }
    doc['agent']['workers'] = {'advisor': {
        'backend': 'pi', 'model': 'google/gemini-3-pro',
        'reasoning_effort': 'medium', 'permissions': {'network': True}}}

    parsed = research_config.from_document(doc, base=tmp_path)
    normalized = research_config.normalize(parsed, default_resume=True)
    settings = controller.prepare(**normalized)

    # Global backend stays Codex with offline sandbox and fast_mode.
    assert settings['native_backend'] == 'codex'
    assert settings['native_options']['network'] is False
    assert settings['native_options']['features'] == {'fast_mode': True}
    assert settings['resume_policy']['protocol'] == 'codex_exec_resume'

    # Only overridden roles appear in frozen role_backends.
    assert set(settings['role_backends']) == {'H', 'A'}
    for role, expected_model, expected_effort in (
        ('H', 'anthropic/claude-opus-4-6', 'high'),
        ('A', 'google/gemini-3-pro', 'medium'),
    ):
        assert profiles.selected(settings, role) == dict(
            model=expected_model, reasoning_effort=expected_effort, service_tier=None)
        assert profiles.selected_backend(settings, role) == 'pi'
        role_cfg = backends.role_settings(settings, role)
        assert role_cfg['native_backend'] == 'pi'
        assert role_cfg['native_launcher_argv'] == [str(fake_pi)]
        assert role_cfg['native_options'] == dict(
            workspace='workspace-write', network=True, web='disabled', subagents=False)
        assert 'features' not in role_cfg['native_options']
        assert role_cfg['resume_policy']['protocol'] == 'pi_rpc_v1'
        assert 'native_home' not in role_cfg['resume_policy']
        assert backends.selected(role_cfg).name == 'pi'

    # Non-overridden roles inherit global Codex cleanly.
    for role in ('W', 'E'):
        assert profiles.selected(settings, role) == dict(
            model='gpt-6.1-sol', reasoning_effort='high', service_tier='default')
        assert profiles.selected_backend(settings, role) == 'codex'
        assert backends.selected(backends.role_settings(settings, role)).name == 'codex'

    # Round-trip declaration retains per-role backend overrides.
    reconstructed = research_config.to_document(tmp_path / 'instance', settings)
    assert reconstructed['agent']['roles']['H']['backend'] == 'pi'
    assert reconstructed['agent']['roles']['H']['permissions'] == {'network': True}
    assert reconstructed['agent']['roles']['A']['worker'] == 'advisor'


def _install_fake_launchers(tmp_path: Path, monkeypatch):
    fake_codex = _write_fake_executable(tmp_path / 'codex', 'import sys; sys.exit(0)\n')
    fake_pi = _write_fake_executable(tmp_path / 'pi', 'import sys; sys.exit(0)\n')
    monkeypatch.setattr('shutil.which', lambda name: str(fake_codex) if name == 'codex' else (str(fake_pi) if name == 'pi' else None))
    codex_home = tmp_path / 'codex-home'
    codex_home.mkdir(exist_ok=True)
    monkeypatch.setenv('CODEX_HOME', str(codex_home))
    return fake_codex, fake_pi


def test_single_backend_config_omits_role_backends_for_backward_compat(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=False)
    doc['agent']['roles'] = {'H': {'model': 'gpt-6.1-terra', 'reasoning_effort': 'xhigh'}}
    parsed = research_config.from_document(doc, base=tmp_path)
    normalized = research_config.normalize(parsed, default_resume=True)
    settings = controller.prepare(**normalized)
    assert 'role_backends' not in settings
    assert profiles.selected(settings, 'H') == dict(
        model='gpt-6.1-terra', reasoning_effort='xhigh', service_tier='default')


def test_role_switching_to_pi_fails_closed_without_explicit_model_or_network(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    # Missing model on cross-backend role must not silently inherit Codex model.
    doc_no_model = _base_codex_doc(tmp_path, network=True)
    doc_no_model['agent']['roles'] = {'H': {'backend': 'pi', 'reasoning_effort': 'high'}}
    with pytest.raises(ValueError, match='model'):
        research_config.normalize(research_config.from_document(doc_no_model, base=tmp_path), default_resume=True)

    # Inheriting network=false into Pi must fail closed (no silent permission elevation).
    doc_offline = _base_codex_doc(tmp_path, network=False)
    doc_offline['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    with pytest.raises(ValueError, match='network=true'):
        research_config.normalize(research_config.from_document(doc_offline, base=tmp_path), default_resume=True)

    # Subagents=true on a Pi role must fail closed even when global is Codex.
    doc_subagents = _base_codex_doc(tmp_path, network=True)
    doc_subagents['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high', 'subagents': True},
    }
    with pytest.raises(ValueError, match='subagents'):
        controller.prepare(**research_config.normalize(
            research_config.from_document(doc_subagents, base=tmp_path), default_resume=True))


def test_reverse_mix_pi_global_with_codex_role_and_named_worker(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    pub = tmp_path / 'public'
    pub.mkdir()
    obj = pub / 'objective.md'
    obj.write_text('Pi global with Codex H.\n', encoding='utf-8')
    doc = {
        'version': 1,
        'research': {'root': str(tmp_path / 'instance'), 'objective': str(obj), 'public_root': str(pub)},
        'agent': {
            'backend': 'pi',
            'launcher': ['pi'],
            'model': 'openai-codex/gpt-6.1-sol',
            'reasoning_effort': 'high',
            'workers': {
                'codex_advisor': {
                    'backend': 'codex',
                    'model': 'gpt-6.1-sol',
                    'reasoning_effort': 'xhigh',
                    'service_tier': 'default',
                },
            },
            'roles': {
                'H': {'worker': 'codex_advisor'},
            },
        },
        'permissions': {'workspace': 'workspace-write', 'network': True, 'web': 'disabled', 'subagents': False},
        'budget': {'max_tokens': 500000, 'max_seconds': 1800, 'max_steps': 12},
        'executor': {'mode': 'external'},
    }
    normalized = research_config.normalize(research_config.from_document(doc, base=tmp_path), default_resume=True)
    settings = controller.prepare(**normalized)
    assert settings['native_backend'] == 'pi'
    assert set(settings['role_backends']) == {'H'}
    assert profiles.selected_backend(settings, 'W') == 'pi'
    assert profiles.selected_backend(settings, 'H') == 'codex'
    assert profiles.selected(settings, 'H') == dict(
        model='gpt-6.1-sol', reasoning_effort='xhigh', service_tier='default')
    assert backends.selected(backends.role_settings(settings, 'H')).name == 'codex'


def test_job_backend_binding_completion_and_fork_detection(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=True)
    doc['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'

    # Prepare job 1 (W -> codex) and check frozen native_backend + completion protocol.
    job_w = contracts.build_job(root, 1, 'W', [], 'Start research.')
    assert job_w['native_backend'] == 'codex'
    assert profiles.binding(settings, job_w)['native_backend'] == 'codex'

    codex_outcome = dict(returncode=0, stop_reason=None, cleanup='observed_group_cleaned',
        native_backend='codex', metering=dict(source='turn.completed'))
    pi_outcome = dict(returncode=0, stop_reason=None, cleanup='observed_group_cleaned',
        native_backend='pi', metering=dict(source='pi.agent_settled'))
    assert budget.native_completion_known(codex_outcome, settings, job=job_w) is True
    assert budget.native_completion_known(pi_outcome, settings, job=job_w) is False

    # Check H role completion protocol expects Pi ('agent_end'), not Codex.
    job_h = dict(step=2, role='H', native_profile=profiles.selected(settings, 'H'), native_backend='pi')
    assert budget.native_completion_known(pi_outcome, settings, job=job_h) is True
    assert budget.native_completion_known(codex_outcome, settings, job=job_h) is False

    # Tampered backend in job or intent fails closed.
    bad_job = dict(job_w, native_backend='pi')
    with pytest.raises(ValueError, match='Frozen native job backend changed'):
        profiles.for_job(settings, bad_job)
    with pytest.raises(ValueError, match='Frozen native intent backend changed'):
        profiles.validate_intent(settings, job_w, dict(
            native_profile=job_w['native_profile'], native_backend='pi', native_subagents=job_w['native_subagents']))

    # Fork comparison detects role_backends changes.
    altered = json.loads(json.dumps(settings))
    altered['role_backends']['H']['native_backend'] = 'codex'
    assert 'role_backends' in fork_runtime.changed_task_settings(settings, altered)


def test_mixed_backend_validate_launcher_resolves_per_step_resume_policy(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)

    # Instance 1: step 1 as W (codex)
    doc1 = _base_codex_doc(tmp_path, network=True)
    doc1['research']['root'] = str(tmp_path / 'inst-w')
    doc1['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    controller.prepare(**research_config.normalize(
        research_config.from_document(doc1, base=tmp_path), default_resume=True))
    root_w = tmp_path / 'inst-w'
    contracts.build_job(root_w, 1, 'W', [], 'Start research.')
    w_limits = continuation.validate_launcher(root_w, 1)
    assert w_limits['protocol'] == 'codex_exec_resume'

    # Instance 2: step 1 as H (pi) in the same mixed codex+pi config
    doc2 = _base_codex_doc(tmp_path, network=True)
    doc2['research']['root'] = str(tmp_path / 'inst-h')
    doc2['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    controller.prepare(**research_config.normalize(
        research_config.from_document(doc2, base=tmp_path), default_resume=True))
    root_h = tmp_path / 'inst-h'
    contracts.build_job(root_h, 1, 'H', [], 'Advise W.')
    h_limits = continuation.validate_launcher(root_h, 1)
    assert h_limits['protocol'] == 'pi_rpc_v1'
    assert 'native_home' not in h_limits


def test_mixed_backend_progress_projects_each_roles_native_events(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    from scidiscovery.research_loop import execution

    # W (codex) projects Codex events; H (pi) projects Pi events under the same mixed settings.
    doc1 = _base_codex_doc(tmp_path, network=True)
    doc1['research']['root'] = str(tmp_path / 'prog-w')
    doc1['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    controller.prepare(**research_config.normalize(
        research_config.from_document(doc1, base=tmp_path), default_resume=True))
    root_w = tmp_path / 'prog-w'
    contracts.build_job(root_w, 1, 'W', [], 'Start research.')
    rec1 = execution.origin(root_w, 1)
    rec1.mkdir(parents=True, exist_ok=True)
    (rec1 / 'native.jsonl').write_text(
        json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Codex W draft'}}) + '\n',
        encoding='utf-8')
    p1 = progress.read(root_w, 1)
    assert [ev['text'] for ev in p1['events'] if ev.get('type') == 'message'] == ['Codex W draft']

    doc2 = _base_codex_doc(tmp_path, network=True)
    doc2['research']['root'] = str(tmp_path / 'prog-h')
    doc2['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    controller.prepare(**research_config.normalize(
        research_config.from_document(doc2, base=tmp_path), default_resume=True))
    root_h = tmp_path / 'prog-h'
    contracts.build_job(root_h, 1, 'H', [], 'Consult H.')
    rec2 = execution.origin(root_h, 1)
    rec2.mkdir(parents=True, exist_ok=True)
    (rec2 / 'native.jsonl').write_text(
        json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Pi H advice'}]}}) + '\n',
        encoding='utf-8')
    p2 = progress.read(root_h, 1)
    assert [ev['text'] for ev in p2['events'] if ev.get('type') == 'message'] == ['Pi H advice']


def test_public_settings_view_sanitizes_role_backend_host_paths(tmp_path, monkeypatch):
    from scidiscovery.research_loop import public_output
    fake_codex, fake_pi = _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=True)
    doc['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    view = public_output.settings_view(settings)
    serialized = json.dumps(view)
    assert str(fake_codex) not in serialized
    assert str(fake_pi) not in serialized
    assert 'launcher' not in view['role_profiles']['H']
    assert view['role_backends']['H']['native_backend'] == 'pi'
    assert view['role_backends']['H']['native_options']['network'] is True


def test_operational_update_preserves_and_revises_role_backends(tmp_path, monkeypatch):
    from scidiscovery.research_loop import configuration_updates
    _fake_codex, fake_pi = _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=True)
    doc['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'

    editable_doc = research_config.to_document(root, settings)
    # Operational edit: switch H's Pi model and also move A onto Pi with explicit executable.
    editable_doc['agent']['roles']['H']['model'] = 'google/gemini-3-pro'
    editable_doc['agent']['roles']['A'] = {
        'backend': 'pi',
        'launcher': [str(fake_pi)],
        'model': 'anthropic/claude-sonnet-4-6',
        'reasoning_effort': 'medium',
    }
    saved = configuration_updates.submit(root, editable_doc)
    assert saved['status'] == 'configuration_saved'
    updated = configuration_updates.current(root)
    assert set(updated['role_backends']) == {'H', 'A'}
    assert profiles.selected(updated, 'H')['model'] == 'google/gemini-3-pro'
    assert profiles.selected_backend(updated, 'A') == 'pi'
    assert profiles.selected(updated, 'A')['model'] == 'anthropic/claude-sonnet-4-6'


def test_mixed_backend_protocol_and_pi_live_step_dispatch_contract(tmp_path, monkeypatch):
    """Verify native.execute_native / run_native dispatches W on protocol and H on pi in one instance."""
    fake_codex, fake_pi = _install_fake_launchers(tmp_path, monkeypatch)
    # Build a Codex global + Pi H instance and verify each role builds its own native command & transport.
    doc = _base_codex_doc(tmp_path, network=False)
    doc['agent']['roles'] = {
        'H': {
            'backend': 'pi',
            'model': 'anthropic/claude-opus-4-6',
            'reasoning_effort': 'high',
            'permissions': {'network': True},
        },
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'

    # W gets Codex adapter with offline network=False and Codex launch command.
    job_w = contracts.build_job(root, 1, 'W', [], 'Start research.')
    w_settings = backends.role_settings(settings, job=job_w)
    w_backend = backends.selected(w_settings).for_job(job_w)
    assert w_backend.name == 'codex'
    assert w_backend.permissions(w_settings)['effective']['network'] is False
    w_args = w_backend.launch(
        profiles.selected(settings, 'W'),
        contracts.workspace(root, 1),
        tmp_path / 'pending-w.json',
        tmp_path / 'schema-w.json',
        'W instruction',
    )
    assert w_args[0] == str(fake_codex)

    # H gets Pi adapter with explicit network=True and Pi RPC launch command.
    job_h = dict(step=2, role='H', native_profile=profiles.selected(settings, 'H'), native_backend='pi')
    h_settings = backends.role_settings(settings, job=job_h)
    h_backend = backends.selected(h_settings).for_job(job_h)
    assert h_backend.name == 'pi'
    assert h_backend.permissions(h_settings)['effective']['network'] is True
    h_home = tmp_path / 'h-home'
    h_home.mkdir()
    h_work = tmp_path / 'h-work'
    h_work.mkdir()
    h_backend.bind_attempt(h_home, h_work, None)
    h_args = h_backend.launch(
        profiles.selected(settings, 'H'),
        h_work,
        tmp_path / 'pending-h.json',
        tmp_path / 'schema-h.json',
        'H instruction',
    )
    assert h_backend.launcher == [str(fake_pi)]
    assert 'scidiscovery.research_loop.pi_transport' in h_args
    assert 'anthropic/claude-opus-4-6' in h_backend._profile['model']
    assert h_backend._profile['reasoning_effort'] == 'high'


def test_execution_home_isolates_pi_role_from_codex_home_and_vice_versa(tmp_path, monkeypatch):
    from scidiscovery.research_loop import accepted_budget, execution
    _install_fake_launchers(tmp_path, monkeypatch)
    codex_home = (tmp_path / 'codex-home').resolve()

    # Pi H has a private step directory even under a global Codex policy.
    doc1 = _base_codex_doc(tmp_path, network=True)
    doc1['research']['root'] = str(tmp_path / 'home-codex-global')
    doc1['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    s1 = controller.prepare(**research_config.normalize(
        research_config.from_document(doc1, base=tmp_path), default_resume=True))
    root1 = tmp_path / 'home-codex-global'
    job1 = contracts.build_job(root1, 1, 'H', [], 'Consult H.')
    rec1 = execution.origin(root1, 1)
    rec1.mkdir(parents=True, exist_ok=True)
    intent1 = dict(step=1, task_ref=contracts.record_ref(root1 / 'jobs/001.json'), **profiles.binding(s1, job1))
    accepted_budget.accept_native(root1, 1, rec1, intent1)
    assert execution.home(root1, 1, 0) == Path(s1['pi_session_root'])/'001'
    assert execution.home(root1, 1, 0) != codex_home

    # Codex H keeps the login source separate from the shared scientific store.
    pub = tmp_path / 'public'
    obj = pub / 'objective.md'
    doc2 = {
        'version': 1,
        'research': {'root': str(tmp_path / 'home-pi-global'), 'objective': str(obj), 'public_root': str(pub)},
        'agent': {
            'backend': 'pi', 'launcher': ['pi'], 'model': 'openai-codex/gpt-6.1-sol', 'reasoning_effort': 'high',
            'roles': {
                'H': {'backend': 'codex', 'model': 'gpt-6.1-sol', 'reasoning_effort': 'high', 'service_tier': 'default'},
            },
        },
        'permissions': {'workspace': 'workspace-write', 'network': True, 'web': 'disabled', 'subagents': False},
        'budget': {'max_tokens': 500000, 'max_seconds': 1800, 'max_steps': 12},
        'executor': {'mode': 'external'},
    }
    s2 = controller.prepare(**research_config.normalize(
        research_config.from_document(doc2, base=tmp_path), default_resume=True))
    root2 = tmp_path / 'home-pi-global'
    job2 = contracts.build_job(root2, 1, 'H', [], 'Consult H.')
    rec2 = execution.origin(root2, 1)
    rec2.mkdir(parents=True, exist_ok=True)
    intent2 = dict(step=1, task_ref=contracts.record_ref(root2 / 'jobs/001.json'), **profiles.binding(s2, job2))
    accepted_budget.accept_native(root2, 1, rec2, intent2)
    assert execution.home(root2, 1, 0) == Path(s2['codex_store']['home']) != codex_home
    assert s2['codex_store']['login'] == str(codex_home)


def test_public_cleaner_and_settings_view_redact_role_native_writable_roots_and_paths(tmp_path, monkeypatch):
    from scidiscovery.research_loop import public_output
    fake_codex, fake_pi = _install_fake_launchers(tmp_path, monkeypatch)
    secret_root = tmp_path / 'private-host-mount'
    secret_root.mkdir()
    doc = _base_codex_doc(tmp_path, network=True)
    doc['agent']['roles'] = {
        'A': {
            'backend': 'codex',
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'medium',
            'native': {'sandbox_workspace_write': {'writable_roots': [str(secret_root)]}},
        },
        'H': {
            'backend': 'pi',
            'model': 'anthropic/claude-opus-4-6',
            'reasoning_effort': 'high',
        },
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    view = public_output.settings_view(settings)
    assert str(secret_root) not in json.dumps(view)
    assert 'native' not in view['role_profiles']['A']
    clean = public_output.cleaner(tmp_path / 'instance', settings)
    redacted = clean(f'paths: {secret_root} {fake_pi} {fake_codex}')
    assert str(secret_root) not in redacted
    assert str(fake_pi) not in redacted
    assert str(fake_codex) not in redacted


def test_operational_update_switches_role_to_pi_without_explicit_launcher_and_progress_uses_revision(tmp_path, monkeypatch):
    from scidiscovery.research_loop import configuration_updates, execution
    _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=True)
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'

    # Move H from Codex to Pi via operational update WITHOUT specifying launcher manually.
    editable_doc = research_config.to_document(root, settings)
    editable_doc.setdefault('agent', {}).setdefault('roles', {})['H'] = {
        'backend': 'pi',
        'model': 'anthropic/claude-opus-4-6',
        'reasoning_effort': 'high',
    }
    saved = configuration_updates.submit(root, editable_doc)
    assert saved['status'] == 'configuration_saved'

    # Step 1 created after the revision binds the new Pi backend; progress.read must decode Pi events!
    job_h = contracts.build_job(root, 1, 'H', [], 'Consult H on Pi.')
    assert job_h['native_backend'] == 'pi'
    rec = execution.origin(root, 1)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / 'native.jsonl').write_text(
        json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Revised Pi advice'}]}}) + '\n',
        encoding='utf-8')
    out = progress.read(root, 1)
    assert [ev['text'] for ev in out['events'] if ev.get('type') == 'message'] == ['Revised Pi advice']


def test_pi_global_explicit_same_backend_role_inherits_model_and_validates(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    pub = tmp_path / 'public'
    pub.mkdir()
    obj = pub / 'objective.md'
    obj.write_text('Pi global explicit backend role.\n', encoding='utf-8')
    doc = {
        'version': 1,
        'research': {'root': str(tmp_path / 'instance'), 'objective': str(obj), 'public_root': str(pub)},
        'agent': {
            'backend': 'pi',
            'launcher': ['pi'],
            'model': 'openai-codex/gpt-6.1-sol',
            'reasoning_effort': 'high',
            'roles': {
                'H': {'backend': 'pi', 'reasoning_effort': 'medium'},
            },
        },
        'permissions': {'workspace': 'workspace-write', 'network': True, 'web': 'disabled', 'subagents': False},
        'budget': {'max_tokens': 500000, 'max_seconds': 1800, 'max_steps': 12},
        'executor': {'mode': 'external'},
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    assert profiles.selected(settings, 'H') == dict(
        model='openai-codex/gpt-6.1-sol', reasoning_effort='medium', service_tier=None)


def test_terminal_success_uses_step_role_backend_for_unknown_usage_step(tmp_path, monkeypatch):
    from scidiscovery.research_loop import execution
    _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=True)
    doc['agent']['roles'] = {
        'H': {'backend': 'pi', 'model': 'anthropic/claude-opus-4-6', 'reasoning_effort': 'high'},
    }
    controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'
    contracts.build_job(root, 1, 'H', [], 'Consult H.')
    rec = execution.origin(root, 1)
    rec.mkdir(parents=True, exist_ok=True)
    raw = rec / 'science-output.json'
    raw.write_text('{"summary":"ok"}\n', encoding='utf-8')
    contracts.write(rec / 'native-outcome.json', dict(
        returncode=0, stop_reason=None, cleanup='observed_group_cleaned',
        native_backend='pi', metering=dict(source='pi.agent_settled'),
        usage=dict(unknown_steps=[1]), raw_ref=dict(path=str(raw), size_bytes=raw.stat().st_size),
    ))
    assert controller._terminal_success(root, rec) is True


def test_terminal_technical_restart_validates_retained_codex_role_home(tmp_path, monkeypatch):
    from scidiscovery.research_loop import execution
    from test_prelaunch_technical_stop import stopped_outcome

    job = dict(step=1, role='H')
    home = str(tmp_path / 'codex-home')
    policy = dict(native_backend='pi', resume_policy=dict(protocol='pi_rpc_v1', output_only=True),
        role_backends={'H': dict(native_backend='codex', resume_policy=dict(
            protocol='codex_exec_resume', output_only=True, native_home=home))})
    first = execution.origin(tmp_path, 1)
    current = first / 'continuations/001'
    first.mkdir(parents=True)
    original = stopped_outcome()
    contracts.write(first / 'native-outcome.json', original)
    restart = dict(attempt=1, continuation_kind='technical_restart', context_mode='new_context',
        native_home_mode='retained', native_home=home, technical_restart=dict(source_attempt=0,
            outcome_ref=contracts.record_ref(first / 'native-outcome.json')))
    identity = dict(boot_id='boot', pid=1, start_ticks=1, pgid=1, sid=1, ppid=1)
    task_ref = dict(path=str(tmp_path / 'jobs/001.json'))
    facts = dict(stream=dict(size_bytes=0), native_process_present=False, unexpected_activity=False,
        receipt=dict(identity, task_ref=task_ref), binding=task_ref, running=False)
    processes = {name: dict(identity, task_ref=dict(path=str(current / 'native-intent.json')))
        for name in ('runner-process.json', 'native-process.json')}
    outcome = dict(execution_processes={name: dict(path=str(current / name)) for name in processes})
    receipts = [(first, {}, original, None, False), (current, restart, outcome, None, False)]

    def check_budget(root, accepted_job, accepted_receipts, **kwargs):
        assert kwargs['policy'] is policy and accepted_receipts is receipts
    monkeypatch.setattr(budget, 'node_limits', lambda root, job, *, settings: None)
    monkeypatch.setattr(budget, '_attempt_consumption_from_facts', check_budget)
    execution._accept_current_terminal_from_facts(tmp_path, job, [first, current], [{}, restart], outcome,
        processes=processes, receipts=receipts, policy=policy, payload=None, task_ref=task_ref,
        technical_facts=[facts])


def test_role_and_worker_permissions_subagents_rejected_in_favor_of_single_profile_subagents_field(tmp_path, monkeypatch):
    from scidiscovery.research_loop import configuration_updates
    _install_fake_launchers(tmp_path, monkeypatch)

    # Fresh role.permissions.subagents is rejected with guidance to use role.subagents.
    doc_role = _base_codex_doc(tmp_path, network=False)
    doc_role['agent']['roles'] = {'W': {'permissions': {'subagents': False}}}
    with pytest.raises(ValueError, match=r'permissions\.subagents is unsupported'):
        research_config.from_document(doc_role, base=tmp_path)

    # Named worker permissions.subagents is likewise rejected.
    doc_worker = _base_codex_doc(tmp_path, network=False)
    doc_worker['agent']['workers'] = {'shared': {'permissions': {'subagents': True}}}
    with pytest.raises(ValueError, match=r'permissions\.subagents is unsupported'):
        research_config.from_document(doc_worker, base=tmp_path)

    # Direct profiles.normalize and controller.prepare callers also reject permissions.subagents.
    with pytest.raises(ValueError, match=r'permissions\.subagents is unsupported'):
        profiles.normalize({'W': {'permissions': {'subagents': False}}},
            dict(model='gpt-6.1-sol', reasoning_effort='high', service_tier='default', native_backend='codex'))

    # Operational update rejects role.permissions.subagents and cleanly honors role.subagents=False.
    doc = _base_codex_doc(tmp_path, network=False)
    doc['permissions'].pop('subagents')
    doc['agent']['roles'] = {'H': {'subagents': False}}
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'
    assert settings['role_profiles']['W']['subagents'] is True
    assert settings['role_profiles']['H']['subagents'] is False

    bad_update = research_config.to_document(root, settings)
    bad_update['agent']['roles']['H']['permissions'] = {'subagents': True}
    with pytest.raises(ValueError, match=r'permissions\.subagents is unsupported'):
        configuration_updates.submit(root, bad_update)
    assert configuration_updates.current(root)['role_profiles']['H']['subagents'] is False

    editable_doc = research_config.to_document(root, settings)
    editable_doc['agent']['roles']['W'] = {'backend': 'codex', 'subagents': False}
    saved = configuration_updates.submit(root, editable_doc)
    assert saved['status'] == 'configuration_saved'

    updated = configuration_updates.current(root)
    assert updated['role_profiles']['W']['subagents'] is False
    assert updated['role_backends']['W']['native_options']['subagents'] is False

    job_w = contracts.build_job(root, 1, 'W', [], 'Run W without subagents.')
    assert job_w['native_subagents'] is False
    w_settings = backends.role_settings(updated, job=job_w)
    w_backend = backends.selected(w_settings).for_job(job_w)
    w_args = w_backend.launch(
        profiles.selected(updated, 'W'),
        contracts.workspace(root, 1),
        tmp_path / 'pending-w.json',
        tmp_path / 'schema-w.json',
        'W instruction',
    )
    assert 'features.multi_agent=false' in w_args
    assert 'features.multi_agent=true' not in w_args


def test_named_worker_subagents_overridden_by_role_subagents_consistent_to_job_build(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    for role in ('W', 'H'):
        doc = _base_codex_doc(tmp_path, network=False)
        doc['research']['root'] = str(tmp_path / f'inst-{role.lower()}')
        doc['agent']['workers'] = {'shared_w': {'backend': 'codex', 'subagents': True}}
        doc['agent']['roles'] = {
            'W': {'worker': 'shared_w', 'subagents': False},
            'H': {'worker': 'shared_w', 'subagents': False},
        }
        settings = controller.prepare(**research_config.normalize(
            research_config.from_document(doc, base=tmp_path), default_resume=True))
        root = tmp_path / f'inst-{role.lower()}'
        assert settings['role_profiles'][role]['subagents'] is False
        assert settings['role_backends'][role]['native_options']['subagents'] is False
        job = contracts.build_job(root, 1, role, [], f'Run {role}.')
        assert job['native_subagents'] is False
        r_settings = backends.role_settings(settings, job=job)
        assert backends.selected(r_settings).for_job(job).permissions(r_settings)['effective']['subagents'] is False


def test_pi_role_flat_subagents_false_overrides_global_codex_subagents_true(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=True)
    doc['permissions']['subagents'] = True
    doc['agent']['roles'] = {
        'H': {
            'backend': 'pi',
            'model': 'anthropic/claude-opus-4-6',
            'reasoning_effort': 'high',
            'subagents': False,
        },
        'W': {
            'backend': 'pi',
            'model': 'openai-codex/gpt-6.1-sol',
            'reasoning_effort': 'high',
            'subagents': False,
        },
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'

    for role in ('H', 'W'):
        assert settings['role_profiles'][role]['subagents'] is False
        assert settings['role_backends'][role]['native_options']['subagents'] is False
    job_h = contracts.build_job(root, 1, 'H', [], 'Advise W.')
    assert job_h['native_subagents'] is False
    h_settings = backends.role_settings(settings, job=job_h)
    assert backends.selected(h_settings).for_job(job_h).permissions(h_settings)['effective']['subagents'] is False


def test_pi_role_does_not_inherit_ungranted_resume_permissions_from_backend_defaults(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    fake_codex = str((tmp_path / 'codex').resolve())
    doc = _base_codex_doc(tmp_path, network=True)
    doc['agent']['launcher'] = [fake_codex]
    doc['agent']['roles'] = {
        'H': {
            'backend': 'pi',
            'model': 'anthropic/claude-opus-4-6',
            'reasoning_effort': 'high',
        },
    }
    # Explicit global resume policy does NOT grant output_repair or execution_wake.
    doc['policies'] = {'resume': {'max_attempts': 2}}
    doc['budget']['node_targets'] = {
        role: {'max_observed_tokens': 200000, 'max_seconds': 900} for role in 'HWAE'
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'

    assert not settings['resume_policy'].get('output_repair')
    assert not settings['resume_policy'].get('execution_wake')
    h_resume = settings['role_backends']['H']['resume_policy']
    assert h_resume['protocol'] == 'pi_rpc_v1'
    assert not h_resume.get('output_repair')
    assert not h_resume.get('output_only')
    assert not h_resume.get('execution_wake')

    contracts.build_job(root, 1, 'H', [], 'Advise W.')
    h_limits = continuation.validate_launcher(root, 1)
    assert h_limits['protocol'] == 'pi_rpc_v1'
    assert not h_limits.get('output_repair')
    assert not h_limits.get('execution_wake')


def test_pi_global_with_codex_h_and_empty_skills_passes_skill_projection_before_launch(tmp_path, monkeypatch):
    from scidiscovery.research_loop import skill_supply
    _install_fake_launchers(tmp_path, monkeypatch)
    pub = tmp_path / 'public'
    pub.mkdir()
    obj = pub / 'objective.md'
    obj.write_text('Pi global with Codex H and explicit empty skills.\n', encoding='utf-8')
    doc = {
        'version': 1,
        'research': {'root': str(tmp_path / 'instance'), 'objective': str(obj), 'public_root': str(pub)},
        'agent': {
            'backend': 'pi',
            'launcher': ['pi'],
            'model': 'openai-codex/gpt-6.1-sol',
            'reasoning_effort': 'high',
            'roles': {
                'H': {
                    'backend': 'codex',
                    'model': 'gpt-6.1-sol',
                    'reasoning_effort': 'xhigh',
                    'service_tier': 'default',
                },
            },
        },
        'skills': {'sets': {}},
        'permissions': {'workspace': 'workspace-write', 'network': True, 'web': 'disabled', 'subagents': False},
        'budget': {'max_tokens': 500000, 'max_seconds': 1800, 'max_steps': 12},
        'executor': {'mode': 'external'},
    }
    settings = controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'

    # Before H launches, native.py builds role_settings(settings, job=job_h) and calls project_skills().
    job_h = contracts.build_job(root, 1, 'H', [], 'Advise W from Codex.')
    h_settings = backends.role_settings(settings, job=job_h)
    h_backend = backends.selected(h_settings).for_job(job_h)
    assert h_backend.name == 'codex'
    assert skill_supply.binding(h_settings, job_h)['items'] == []
    skill_supply.validate(root, h_settings)
    assert h_backend.project_skills(root, h_settings, job_h) == {}


def test_same_backend_role_explicit_relative_launcher_resolves_for_resume(tmp_path, monkeypatch):
    from scidiscovery.research_loop import configuration_updates
    fake_codex, _fake_pi = _install_fake_launchers(tmp_path, monkeypatch)
    doc = _base_codex_doc(tmp_path, network=False)
    doc['agent']['roles'] = {
        'H': {
            'backend': 'codex',
            'launcher': ['codex'],
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'high',
        },
    }
    normalized = research_config.normalize(research_config.from_document(doc, base=tmp_path), default_resume=True)
    settings = controller.prepare(**normalized)
    root = tmp_path / 'instance'

    assert settings['native_launcher_argv'] == [str(fake_codex)]
    assert settings['role_backends']['H']['native_launcher_argv'] == [str(fake_codex)]
    contracts.build_job(root, 1, 'H', [], 'Advise W.')
    h_limits = continuation.validate_launcher(root, 1)
    assert h_limits['protocol'] == 'codex_exec_resume'

    # Operational update with same-backend relative launcher must also resolve cleanly.
    editable_doc = research_config.to_document(root, settings)
    editable_doc['agent']['roles']['A'] = {
        'backend': 'codex',
        'launcher': ['codex'],
        'model': 'gpt-6.1-sol',
        'reasoning_effort': 'medium',
    }
    saved = configuration_updates.submit(root, editable_doc)
    assert saved['status'] == 'configuration_saved'
    updated = configuration_updates.current(root)
    assert updated['role_backends']['A']['native_launcher_argv'] == [str(fake_codex)]


def test_w_on_protocol_under_codex_global_does_not_require_codex_compactions_cadence(tmp_path, monkeypatch):
    _install_fake_launchers(tmp_path, monkeypatch)
    fake_proto = _write_fake_executable(tmp_path / 'proto-agent', 'import sys; sys.exit(0)\n')
    doc = _base_codex_doc(tmp_path, network=False)
    doc['agent']['roles'] = {
        'W': {
            'backend': 'protocol',
            'launcher': [str(fake_proto)],
            'model': 'proto-worker-v1',
        },
    }
    parsed = research_config.from_document(doc, base=tmp_path)
    normalized = research_config.normalize(parsed, default_resume=True)
    assert normalized.get('worker_fragment_policy') is None
    settings = controller.prepare(**normalized)

    assert settings['native_backend'] == 'codex'
    assert settings['resume_policy']['protocol'] == 'codex_exec_resume'
    assert settings['role_backends']['W']['native_backend'] == 'protocol'
    assert settings['role_backends']['W']['resume_policy'] is None
    assert settings.get('worker_fragment_policy') is None


def test_managed_wait_capability_uses_w_role_backend_not_global_codex_resume_policy(tmp_path, monkeypatch):
    from scidiscovery.research_loop import managed_wait
    _install_fake_launchers(tmp_path, monkeypatch)
    fake_proto = _write_fake_executable(tmp_path / 'proto-agent', 'import sys; sys.exit(0)\n')
    doc = _base_codex_doc(tmp_path, network=False)
    doc['agent']['roles'] = {
        'W': {
            'backend': 'protocol',
            'launcher': [str(fake_proto)],
            'model': 'proto-worker-v1',
        },
    }
    controller.prepare(**research_config.normalize(
        research_config.from_document(doc, base=tmp_path), default_resume=True))
    root = tmp_path / 'instance'
    job_w = contracts.build_job(root, 1, 'W', [], 'Run W on protocol.')
    cap = managed_wait.capability(root, job_w)
    assert cap['wake_authorized'] is False
    assert cap['unavailable_reason'] == 'worker_resume_unsupported'


def test_nonstandard_codex_wrapper_on_path_passes_both_global_and_role_launcher(tmp_path, monkeypatch):
    fake_codex, _fake_pi = _install_fake_launchers(tmp_path, monkeypatch)
    fake_wrapper = _write_fake_executable(tmp_path / 'review-wrapper', 'import sys; sys.exit(0)\n')
    monkeypatch.setattr(
        'shutil.which',
        lambda name: str(fake_codex) if name == 'codex' else (str(fake_wrapper) if name == 'review-wrapper' else None),
    )

    # Case 1: PATH custom wrapper as global launcher passes preparation without default resume.
    doc_global = _base_codex_doc(tmp_path, network=False)
    doc_global['research']['root'] = str(tmp_path / 'inst-global')
    doc_global['agent']['launcher'] = ['review-wrapper']
    s_global = controller.prepare(**research_config.normalize(
        research_config.from_document(doc_global, base=tmp_path), default_resume=True))
    assert s_global['native_launcher_argv'] == ['review-wrapper']
    assert s_global.get('resume_policy') is None

    # Case 2: Same PATH custom wrapper as H.launcher under global standard codex also passes
    # cleanly without forcibly inheriting standard codex_exec_resume onto the non-standard wrapper.
    doc_role = _base_codex_doc(tmp_path, network=False)
    doc_role['research']['root'] = str(tmp_path / 'inst-role')
    doc_role['agent']['roles'] = {
        'H': {
            'backend': 'codex',
            'launcher': ['review-wrapper'],
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'high',
        },
    }
    s_role = controller.prepare(**research_config.normalize(
        research_config.from_document(doc_role, base=tmp_path), default_resume=True))
    assert s_role['resume_policy']['protocol'] == 'codex_exec_resume'
    assert s_role['role_backends']['H']['native_launcher_argv'] == ['review-wrapper']
    assert s_role['role_backends']['H']['resume_policy'] is None


def test_custom_codex_role_inherits_explicit_resume_for_same_launcher(tmp_path):
    launcher = [str(_write_fake_executable(tmp_path / 'review-wrapper', 'pass'))]
    doc = _base_codex_doc(tmp_path)
    doc['agent'].update(launcher=launcher, roles={'H': {'launcher': launcher}})
    options = research_config.from_document(doc, base=tmp_path)
    options.update(resume_policy=dict(max_attempts=1),
        node_budget_policy={role: dict(max_observed_tokens=5000, max_seconds=30) for role in 'HWAE'})
    settings = controller.prepare(**research_config.normalize(options))
    assert settings['resume_policy']['launcher_files'][0]['invoked_path'] == launcher[0]
    assert settings['role_backends']['H']['resume_policy'] == settings['resume_policy']
