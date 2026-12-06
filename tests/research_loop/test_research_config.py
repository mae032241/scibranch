"""Unified configuration uses real preparation validation without native calls."""
import json
import os
import subprocess
import sys

import pytest

from scidiscovery.research_loop import backends, budget, cli, contracts as c, protocol, research_config, search


def declaration(tmp_path, extra='', *, root='instance'):
    public = tmp_path / 'public'
    public.mkdir(exist_ok=True)
    (public / 'objective.md').write_text('Compare alternatives and retain limitations.')
    path = tmp_path / 'research.toml'
    path.write_text(f'''version = 1
[research]
root = {json.dumps(root)}
objective = "public/objective.md"
public_root = "public"
[agent]
launcher = ["never-launched"]
[budget]
max_tokens = 1000
max_seconds = 120
max_steps = 8
''' + extra)
    return path


@pytest.mark.parametrize('entrypoint', ['toml', 'structured', 'controller'])
def test_new_instances_leave_delivery_rework_disabled_by_default(tmp_path, entrypoint):
    from scidiscovery.research_loop import controller
    path = declaration(tmp_path)
    if entrypoint == 'toml':
        settings = research_config.prepare(path, validate_only=True)
    elif entrypoint == 'controller':
        settings = controller.prepare(**research_config.normalize(research_config.load(path)),
            validate_only=True)
    else:
        settings = research_config.prepare(**research_config.load(path), validate_only=True)
    assert settings['delivery_review_policy']['worker_delivery_owner'] is True
    assert settings['delivery_review_policy']['rework_enabled'] is False
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('body,enabled', [('', False), ('rework_enabled = false\n', False),
    ('rework_enabled = true\n', True)])
def test_delivery_rework_requires_explicit_opt_in_and_freezes_default_limits(tmp_path, body, enabled):
    settings = research_config.prepare(declaration(tmp_path,
        '\n[policies.delivery_review]\n' + body), validate_only=True)
    expected = dict(version=1, rework_enabled=enabled,
        min_rework_seconds=600., rework_fraction=.10, max_resume_research=2,
        worker_delivery_owner=True)
    if enabled:
        expected['worker_review_consultation'] = False
    assert settings['delivery_review_policy'] == expected


def test_delivery_review_limits_roundtrip_and_pending_revision(tmp_path):
    from scidiscovery.research_loop import configuration_updates
    path = declaration(tmp_path, '\n[policies.delivery_review]\n'
        'rework_enabled = true\nmin_rework_seconds = 120\nrework_fraction = 0.2\nmax_resume_research = 3\n')
    declared = dict(version=1, rework_enabled=True, min_rework_seconds=120, rework_fraction=.2,
        max_resume_research=3, worker_delivery_owner=True, worker_review_consultation=False)
    frozen = research_config.prepare(path)
    root = tmp_path / 'instance'
    original = (root / 'settings.json').read_bytes()
    assert frozen['delivery_review_policy'] == declared
    document = research_config.to_document(root)
    assert document['policies']['delivery_review'] == declared
    assert research_config.from_document(document, base=tmp_path)['delivery_review_policy'] == declared
    document['policies']['delivery_review']['max_resume_research'] = 1
    configuration_updates.submit(root, document, expected_revision=0)
    assert configuration_updates.editable(root)['delivery_review_policy'] == dict(declared,
        max_resume_research=1)
    assert c.settings(root)['delivery_review_policy'] == declared
    assert (root / 'settings.json').read_bytes() == original


@pytest.mark.parametrize('value', [
    'min_rework_seconds = -1', 'min_rework_seconds = true',
    'min_rework_seconds = inf', 'rework_fraction = -0.1',
    'rework_fraction = 1.1', 'rework_fraction = true',
    'max_resume_research = -1', 'max_resume_research = 1.5',
    'max_resume_research = true', 'unknown = 1', 'version = 2',
])
def test_invalid_delivery_review_limits_reject_before_creation(tmp_path, value):
    path = declaration(tmp_path, '\n[policies.delivery_review]\nrework_enabled = true\n' + value + '\n')
    with pytest.raises(ValueError):
        research_config.prepare(path)
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('value', ['1', '"true"', '[]'])
def test_delivery_rework_opt_in_must_be_boolean(tmp_path, value):
    path = declaration(tmp_path, '\n[policies.delivery_review]\nrework_enabled = ' + value + '\n')
    with pytest.raises(ValueError, match='delivery review policy'):
        research_config.prepare(path, validate_only=True)


@pytest.mark.parametrize('field', ['min_rework_seconds = 600', 'rework_fraction = 0.10',
    'max_resume_research = 2'])
def test_delivery_review_thresholds_require_explicit_rework_selection(tmp_path, field):
    path = declaration(tmp_path, '\n[policies.delivery_review]\n' + field + '\n')
    with pytest.raises(ValueError, match='thresholds require explicit rework_enabled'):
        research_config.prepare(path, validate_only=True)
    path.write_text(path.read_text() + 'rework_enabled = false\n')
    assert research_config.prepare(path, validate_only=True)['delivery_review_policy']['rework_enabled'] is False


@pytest.mark.parametrize('policy', [None, True, [], 'default'])
def test_delivery_review_declaration_requires_a_policy_table(tmp_path, policy):
    document = research_config.read_declaration(declaration(tmp_path))
    document['policies'] = dict(delivery_review=policy)
    with pytest.raises(ValueError, match='policies.delivery_review must be a table'):
        research_config.from_document(document, base=tmp_path)


@pytest.mark.parametrize('value', ['1', '"true"', '[]'])
def test_delivery_rework_enabled_requires_boolean(tmp_path, value):
    path = declaration(tmp_path,
        '\n[policies.delivery_review]\nrework_enabled = ' + value + '\n')
    with pytest.raises(ValueError, match='delivery review policy'):
        research_config.prepare(path)
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('change', ['partial', 'invalid', 'null'])
def test_frozen_delivery_review_settings_require_complete_valid_policy(tmp_path, change):
    settings = research_config.prepare(declaration(tmp_path,
        '\n[policies.delivery_review]\nrework_enabled = true\n'), validate_only=True)
    if change == 'partial':
        settings['delivery_review_policy'].pop('rework_fraction')
    elif change == 'invalid':
        settings['delivery_review_policy']['max_resume_research'] = True
    else:
        settings['delivery_review_policy'] = None
    with pytest.raises(protocol.UnsupportedProtocol, match='delivery review policy'):
        protocol.require_settings_format(settings)


def test_legacy_delivery_review_settings_are_not_added_by_inspection_or_model_edit(tmp_path):
    frozen = research_config.prepare(declaration(tmp_path,
        '\n[policies.delivery_review]\nworker_delivery_owner = false\n'))
    root = tmp_path / 'instance'
    # Retain an old identity that predates the stored policy field.
    frozen.pop('delivery_review_policy', None)
    (root / 'settings.json').write_text(json.dumps(frozen))
    original = (root / 'settings.json').read_bytes()
    assert 'delivery_review_policy' not in research_config.inspect(root=root)['settings']
    document = research_config.to_document(root)
    assert 'delivery_review' not in document['policies']
    document['agent']['model'] = 'new-model'
    revised = research_config.validate_update(root, document)
    assert 'delivery_review_policy' not in revised
    document['policies']['delivery_review'] = dict(rework_enabled=True, max_resume_research=1)
    with pytest.raises(ValueError, match='rework_enabled is immutable'):
        research_config.validate_update(root, document)
    assert (root / 'settings.json').read_bytes() == original


@pytest.mark.parametrize('initial', [False, True])
def test_delivery_rework_selection_is_fixed_for_existing_instance(tmp_path, initial):
    research_config.prepare(declaration(tmp_path, '\n[policies.delivery_review]\n'
        'rework_enabled = ' + str(initial).lower() + '\n'))
    root = tmp_path / 'instance'
    original = (root / 'settings.json').read_bytes()
    document = research_config.to_document(root)
    document['policies']['delivery_review']['rework_enabled'] = not initial
    with pytest.raises(ValueError, match='rework_enabled is immutable'):
        research_config.validate_update(root, document)
    assert (root / 'settings.json').read_bytes() == original


@pytest.mark.parametrize('rework', [False, True])
@pytest.mark.parametrize('owner', [False, True])
def test_worker_delivery_owner_and_rework_are_independent_selections(tmp_path, rework, owner):
    from scidiscovery.research_loop import guidance
    path = declaration(tmp_path, '\n[policies.delivery_review]\n'
        'rework_enabled = ' + str(rework).lower() + '\n'
        'worker_delivery_owner = ' + str(owner).lower() + '\n')
    settings = research_config.prepare(path)
    root = tmp_path / 'instance'
    assert settings['delivery_review_policy']['rework_enabled'] is rework
    assert settings['delivery_review_policy']['worker_delivery_owner'] is owner
    expected_w = dict(role='W', worker_delivery_owner=owner)
    if rework and owner:
        assert settings['delivery_review_policy']['worker_review_consultation'] is False
        expected_w['worker_review_consultation'] = False
    else:
        assert 'worker_review_consultation' not in settings['delivery_review_policy']
    assert settings['role_guidance']['W'] == guidance.role_instruction(expected_w)
    for role in 'HAE':
        assert settings['role_guidance'][role] == guidance.ADVISORY_WORKER_FIRST[role]
    assert research_config.to_document(root)['policies']['delivery_review'] == settings['delivery_review_policy']
    job = c.build_job(root, 1, 'W', [])
    assert ('delivery_review_state' in job) is rework
    assert job.get('worker_delivery_owner', False) is owner
    assert job.get('worker_review_consultation', True) is (not (rework and owner))


def test_worker_delivery_owner_alone_keeps_rework_disabled(tmp_path):
    settings = research_config.prepare(declaration(tmp_path,
        '\n[policies.delivery_review]\nworker_delivery_owner = true\n'))
    assert settings['delivery_review_policy']['rework_enabled'] is False
    job = c.build_job(tmp_path / 'instance', 1, 'W', [])
    assert job['worker_delivery_owner'] is True
    assert 'delivery_review_state' not in job


@pytest.mark.parametrize('value', ['1', '"true"', '[]'])
def test_worker_delivery_owner_requires_boolean(tmp_path, value):
    path = declaration(tmp_path,
        '\n[policies.delivery_review]\nworker_delivery_owner = ' + value + '\n')
    with pytest.raises(ValueError, match='delivery review policy'):
        research_config.prepare(path)
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('value', ['0', '"false"', '[]'])
def test_worker_review_consultation_requires_boolean(tmp_path, value):
    path = declaration(tmp_path,
        '\n[policies.delivery_review]\nrework_enabled = true\nworker_review_consultation = ' + value + '\n')
    with pytest.raises(ValueError, match='delivery review policy'):
        research_config.prepare(path)
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('explicit', [False, True])
def test_worker_review_consultation_explicit_selection_roundtrips(tmp_path, explicit):
    from scidiscovery.research_loop import guidance
    path = declaration(tmp_path, '\n[policies.delivery_review]\n'
        f'rework_enabled = true\nworker_review_consultation = {str(explicit).lower()}\n')
    settings = research_config.prepare(path, validate_only=True)
    assert settings['delivery_review_policy']['worker_review_consultation'] is explicit
    expected_w = dict(role='W', worker_delivery_owner=True)
    if not explicit:
        expected_w['worker_review_consultation'] = False
    assert settings['role_guidance']['W'] == guidance.role_instruction(expected_w)


def test_worker_delivery_owner_revision_roundtrip_preserves_old_jobs(tmp_path):
    from scidiscovery.research_loop import configuration_updates, guidance
    from test_history_handoff import finish
    research_config.prepare(declaration(tmp_path,
        '\n[policies.delivery_review]\nworker_delivery_owner = false\n'))
    root = tmp_path / 'instance'
    first, _, _ = finish(root, 1, 'W', [])
    original = (root / 'jobs/001.json').read_bytes()
    document = research_config.to_document(root)
    document['policies']['delivery_review'] = dict(worker_delivery_owner=True)
    configuration_updates.submit(root, document, expected_revision=0)
    second, _, _ = finish(root, 2, 'W', [1])
    selected = configuration_updates.for_job(root, second)
    owner_text = guidance.role_instruction(dict(role='W', worker_delivery_owner=True))
    assert selected['role_guidance']['W'] == second['native_role_instruction'] == owner_text
    assert selected['delivery_review_policy']['rework_enabled'] is False
    document = research_config.to_document(root, selected)
    document['policies']['delivery_review']['worker_delivery_owner'] = False
    configuration_updates.submit(root, document, expected_revision=1)
    third = c.build_job(root, 3, 'W', [2])
    restored = configuration_updates.for_job(root, third)
    assert restored['role_guidance']['W'] == third['native_role_instruction'] == guidance.ADVISORY_WORKER_FIRST['W']
    assert configuration_updates.for_job(root, second)['role_guidance']['W'] == owner_text
    assert (root / 'jobs/001.json').read_bytes() == original
    assert 'worker_delivery_owner' not in first
    assert not any('delivery_review_state' in job for job in (first, second, third))


def test_worker_delivery_owner_preserves_custom_worker_guidance(tmp_path):
    from scidiscovery.research_loop import guidance
    options = research_config.load(declaration(tmp_path))
    custom = dict(guidance.ADVISORY_WORKER_FIRST, W='Explicit custom Worker instructions.')
    settings = research_config.prepare(**dict(options, role_guidance=custom,
        delivery_review_policy=dict(worker_delivery_owner=True)))
    assert settings['role_guidance'] == custom
    root = tmp_path / 'instance'
    document = research_config.to_document(root)
    document['policies']['delivery_review']['worker_delivery_owner'] = False
    assert research_config.validate_update(root, document)['role_guidance'] == custom


@pytest.mark.parametrize('seconds,expected', [(120, 15), (3600, 450), (7200, 900),
    (10800, 900), (20, 2), (.5, 1), (None, 900)])
@pytest.mark.parametrize('entrypoint', ['toml', 'structured', 'controller'])
def test_new_managed_local_timeout_defaults_use_initial_research_budget(
        tmp_path, seconds, expected, entrypoint):
    from scidiscovery.research_loop import controller
    path = declaration(tmp_path, '\n[executor]\nmode = "local"\n')
    options = research_config.load(path)
    options['max_seconds'] = seconds
    if seconds is None:
        options['node_budget_policy'] = worker_targets()
    if entrypoint == 'toml':
        text = path.read_text().replace('max_seconds = 120',
            'max_seconds = ' + ('"unlimited"' if seconds is None else str(seconds)))
        if seconds is None:
            for role, target in worker_targets().items():
                text += (f'\n[budget.node_targets.{role}]\n'
                    f'max_seconds = {target["max_seconds"]}\n'
                    f'max_observed_tokens = {target["max_observed_tokens"]}\n')
        path.write_text(text)
        settings = research_config.prepare(path, validate_only=True)
    elif entrypoint == 'controller':
        settings = controller.prepare(**research_config.normalize(options), validate_only=True)
    else:
        settings = research_config.prepare(**options, validate_only=True)
    execution = settings['execution_config']['configuration']
    assert execution['default_timeout_seconds'] == expected
    assert execution['max_seconds'] == (86400 if seconds is None else seconds)
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('source', ['inline', 'file'])
@pytest.mark.parametrize('explicit,expected', [
    ({}, dict(default_timeout_seconds=15, max_seconds=120)),
    (dict(max_seconds=65), dict(max_seconds=65)),
    (dict(default_timeout_seconds=40), dict(default_timeout_seconds=40, max_seconds=120)),
    (dict(default_timeout_seconds=40, max_seconds=90),
        dict(default_timeout_seconds=40, max_seconds=90)),
    (dict(default_timeout_seconds=140), dict(default_timeout_seconds=140, max_seconds=120)),
])
def test_timeout_preparation_distinguishes_raw_explicit_limits_including_config_file(
        tmp_path, source, explicit, expected):
    options = research_config.load(declaration(tmp_path))
    configuration = dict(run_argv=[sys.executable], **explicit)
    selected = dict(executor='local_execution:command', configuration=configuration)
    if source == 'file':
        plugin = tmp_path / 'execution.json'
        plugin.write_text(json.dumps(configuration))
        selected = dict(executor='local_execution:command', config_file=str(plugin))
    options['execution_config'] = selected
    settings = research_config.prepare(**options, validate_only=True)
    assert settings['execution_config']['configuration'] == dict(run_argv=[sys.executable], **expected)
    assert configuration == dict(run_argv=[sys.executable], **explicit)
    assert options['execution_config'] == selected


def test_unlimited_research_retains_explicit_timeout_default_above_fallback_cap(tmp_path):
    options = research_config.load(declaration(tmp_path))
    options.update(max_seconds=None, node_budget_policy=worker_targets(),
        execution_config=dict(executor='local_execution:command',
            configuration=dict(run_argv=[sys.executable], default_timeout_seconds=100000)))
    settings = research_config.prepare(**options, validate_only=True)
    assert settings['execution_config']['configuration'] == dict(run_argv=[sys.executable],
        default_timeout_seconds=100000, max_seconds=100000)


def test_frozen_legacy_timeout_is_retained_on_inspection_and_unrelated_revision(tmp_path):
    path = declaration(tmp_path)
    options = research_config.load(path)
    options['execution_config'] = dict(executor='local_execution:command',
        configuration=dict(run_argv=[sys.executable], max_seconds=65))
    settings = research_config.prepare(**options)
    root = tmp_path / 'instance'
    job = c.build_job(root, 1, 'W', [])
    originals = [root / 'settings.json', root / 'jobs/001.json']
    before = {item: item.read_bytes() for item in originals}
    inspected = research_config.inspect(root=root)
    assert inspected['settings']['execution_config'] == settings['execution_config']
    document = research_config.to_document(root)
    document['agent']['model'] = 'another-model'
    revised = research_config.validate_update(root, document)
    assert revised['execution_config'] == settings['execution_config']
    assert 'default_timeout_seconds' not in revised['execution_config']['configuration']
    assert {item: item.read_bytes() for item in originals} == before
    from scidiscovery.research_loop import configuration_updates
    assert configuration_updates.for_job(root, job)['execution_config'] == settings['execution_config']


@pytest.mark.parametrize('unsupported_signature', [ValueError, TypeError, 'positional_only'])
def test_preparation_timeout_context_preserves_callbacks_without_keyword_opt_in(
        monkeypatch, unsupported_signature):
    from scidiscovery.operations.execution import ExecutionInterfaceRegistration
    from scidiscovery.operations.runtime_plugins import RuntimePluginFactory
    from scidiscovery.research_loop import experiments
    calls = []
    if unsupported_signature == 'positional_only':
        def configure(configuration, source, initial_research_seconds=..., /, *, binding):
            assert initial_research_seconds is ...
            calls.append((configuration, source, binding))
            return configuration
    else:
        class Configure:
            @property
            def __signature__(self):
                raise unsupported_signature('public callback has no inspectable signature')

            def __call__(self, configuration, source, *, binding):
                calls.append((configuration, source, binding))
                return configuration
        configure = Configure()
    declared = ExecutionInterfaceRegistration('third_party', '1',
        RuntimePluginFactory(lambda _: None, configure=configure))
    monkeypatch.setattr(experiments, 'registration', lambda executor: (declared, 'binding'))
    selected = dict(executor='third_party:binding', configuration=dict(setting=9))
    assert experiments.operator_configuration(selected, initial_research_seconds=120) == selected
    assert calls == [(dict(setting=9), None, 'binding')]


@pytest.mark.parametrize('allowed', [False, True])
def test_early_receipt_permission_requires_explicit_operator_opt_in(tmp_path, allowed):
    path = declaration(tmp_path, '\n[executor]\nmode = "local"\nallow_early_receipt = '
        + str(allowed).lower() + '\n')
    settings = research_config.prepare(path, validate_only=True)
    assert settings.get('allow_early_receipt', False) is allowed
    document = research_config.to_document(tmp_path / 'instance', settings)
    assert document['executor'].get('allow_early_receipt', False) is allowed
    assert research_config.load(path)['allow_early_receipt'] is allowed


def test_early_receipt_defaults_off_without_amending_historical_settings(tmp_path):
    settings = research_config.prepare(declaration(tmp_path), validate_only=True)
    assert 'allow_early_receipt' not in settings
    document = research_config.to_document(tmp_path / 'instance', settings)
    assert 'allow_early_receipt' not in document['executor']


@pytest.mark.parametrize('value', ['1', '"true"', '[]'])
def test_early_receipt_rejects_non_boolean_declarations(tmp_path, value):
    path = declaration(tmp_path, '\n[executor]\nallow_early_receipt = ' + value + '\n')
    with pytest.raises(ValueError, match='allow_early_receipt must be boolean'):
        research_config.prepare(path, validate_only=True)


def test_early_receipt_configuration_revision_keeps_sealed_node_permission(tmp_path):
    from scidiscovery.research_loop import configuration_updates
    from test_history_handoff import finish
    root = tmp_path / 'instance'
    research_config.prepare(declaration(tmp_path, '\n[executor]\nmode = "local"\n'))
    first, _, _ = finish(root, 1, 'W', [])
    document = research_config.to_document(root)
    document['executor']['allow_early_receipt'] = True
    configuration_updates.submit(root, document, expected_revision=0)
    second, _, _ = finish(root, 2, 'W', [1])
    assert configuration_updates.for_job(root, first).get('allow_early_receipt', False) is False
    assert configuration_updates.for_job(root, second)['allow_early_receipt'] is True
    document = research_config.to_document(root, configuration_updates.for_job(root, second))
    document['executor']['allow_early_receipt'] = False
    configuration_updates.submit(root, document, expected_revision=1)
    third = c.build_job(root, 3, 'W', [2])
    assert configuration_updates.for_job(root, second)['allow_early_receipt'] is True
    assert configuration_updates.for_job(root, third).get('allow_early_receipt', False) is False


def worker_capability_declaration(tmp_path, monkeypatch, extra=''):
    launcher = tmp_path / 'codex'
    launcher.write_text('# synthetic launcher identity; never executed\n')
    launcher.chmod(0o700)
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'native-home'))
    monkeypatch.setattr(backends.shutil, 'which', lambda executable: str(launcher))
    monkeypatch.setattr(backends.Codex, 'launch', lambda *a, **k: pytest.fail('inspector launched a model'))
    config = declaration(tmp_path, '\n[executor]\nmode = "external"\n' + extra)
    config.write_text(config.read_text().replace('launcher = ["never-launched"]',
        'launcher = ' + json.dumps([str(launcher)])))
    return config


@pytest.mark.parametrize('extra,expected', [
    ('', True),
    ('\n[permissions]\nsubagents = false\n', False),
    ('\n[permissions]\nsubagents = false\n[agent.roles.W]\nsubagents = true\n', True),
    ('\n[permissions]\nsubagents = true\n[agent.roles.W]\nsubagents = false\n', False),
    ('\n[agent.workers.solo]\nsubagents = false\n[agent.roles.W]\nworker = "solo"\n', False),
])
def test_inspector_projects_effective_worker_permissions_without_changing_originals(
        tmp_path, monkeypatch, extra, expected):
    config = worker_capability_declaration(tmp_path, monkeypatch,
        extra + '\n[policies]\nformal_review = true\n')
    original = config.read_bytes()
    checked = research_config.inspect(config=config)
    summary = checked['worker_capabilities']
    assert summary['scope'] == 'configuration' and summary['role'] == 'W'
    assert summary['native_permissions']['effective']['subagents'] is expected
    assert summary['native_subagents']['status'] == 'supported'
    assert summary['complete_native_authorship_supported'] is (not expected)
    assert summary['formal_review'] == dict(opted_in=True, qualification_guaranteed=False)
    accounting = summary['token_accounting']
    assert accounting['reported_tokens'] == 'lower_bound'
    assert accounting['complete_coverage_guaranteed'] is False
    assert accounting['subagent_usage_coverage'] == ('unknown' if expected else 'not_enabled')
    assert config.read_bytes() == original and not (tmp_path / 'instance').exists()
    research_config.prepare(config)
    root = tmp_path / 'instance'
    frozen = (root / 'settings.json').read_bytes()
    inspected = research_config.inspect(root=root)
    assert inspected['worker_capabilities'] == dict(summary, scope='frozen')
    assert (root / 'settings.json').read_bytes() == frozen
    assert config.read_bytes() == original


def test_inspector_does_not_infer_authorship_or_metering_from_disabled_subagents(tmp_path):
    config = declaration(tmp_path, '\n[agent.roles.W]\nsubagents = false\n')
    original = config.read_bytes()
    summary = research_config.inspect(config=config)['worker_capabilities']
    assert summary['native_subagents']['status'] == 'unsupported'
    assert summary['native_permissions']['effective']['subagents'] == 'unknown'
    assert summary['complete_native_authorship_supported'] is False
    assert summary['token_accounting']['complete_coverage_guaranteed'] is False
    assert summary['token_accounting']['subagent_usage_coverage'] == 'unknown'
    assert config.read_bytes() == original and not (tmp_path / 'instance').exists()


def test_current_inspector_scopes_worker_capabilities_to_active_revision_with_pending_change(
        tmp_path, monkeypatch):
    from scidiscovery.research_loop import configuration_updates
    config = worker_capability_declaration(tmp_path, monkeypatch)
    research_config.prepare(config)
    root = tmp_path / 'instance'
    document = research_config.to_document(root)
    document['agent']['roles']['W']['subagents'] = False
    configuration_updates.submit(root, document, expected_revision=0)
    c.build_job(root, 1, 'W', [])
    document['agent']['roles']['W']['subagents'] = True
    pending = configuration_updates.submit(root, document, expected_revision=1)
    originals = [config, root / 'settings.json',
        root / 'host-control/configuration/revisions/000001.json',
        root / 'host-control/configuration/revisions/000002.json',
        root / 'host-control/configuration/identities/000001.json',
        root / 'host-control/configuration/identities/000002.json',
        root / 'jobs/001.json']
    before = {path: path.read_bytes() for path in originals}
    inspected = research_config.inspect(root=root, view='current')
    assert inspected['active_revision'] == 1 and inspected['pending_revision'] == 2
    assert inspected['active']['agent']['roles']['W']['subagents'] is False
    assert inspected['pending'] == pending['configuration']
    assert inspected['pending']['agent']['roles']['W']['subagents'] is True
    summary = inspected['worker_capabilities']
    assert summary['scope'] == 'active'
    assert summary['native_permissions']['effective']['subagents'] is False
    assert summary['complete_native_authorship_supported'] is True
    assert 'worker_capabilities' not in inspected['pending']
    frozen = research_config.inspect(root=root)['worker_capabilities']
    assert frozen['scope'] == 'frozen'
    assert frozen['native_permissions']['effective']['subagents'] is True
    assert {path: path.read_bytes() for path in originals} == before


def test_project_declaration_roundtrip_preserves_frozen_identity(tmp_path):
    project = dict(base_root='/exact/base', editable=['src', 'tools'], scratch=['build'], outputs=['out'])
    path = declaration(tmp_path, '\n[project]\nbase_root = "/exact/base"\n'
        'editable = ["src", "tools"]\nscratch = ["build"]\noutputs = ["out"]\n')
    parsed = research_config.from_document(research_config.read_declaration(path), base=tmp_path)
    assert parsed['project'] == project
    frozen = {**project, 'base_identity': dict(object_format='sha256', commit='a' * 64)}
    settings = dict(objective='Original task', public_root=str(tmp_path / 'public'),
        native_launcher_argv=['never-launched'], model='model', project=frozen,
        handoff_protocol=protocol.CURRENT, research_strategy_version=3, advisory_scope_version=1,
        node_budget_mode='soft', final_a_completion_policy=dict(version=1),
        max_tokens=1000, max_seconds=120, max_steps=8)
    document = research_config.to_document(tmp_path / 'instance', settings)
    assert document['project'] == project
    assert 'base_identity' not in document['project']
    assert settings['project'] == frozen


@pytest.mark.parametrize('change', ['replace', 'remove', 'add'])
def test_project_is_immutable_before_operational_revalidation(tmp_path, monkeypatch, change):
    from scidiscovery.research_loop import configuration_updates
    frozen = dict(base_root='/exact/base', editable=['src'], scratch=[], outputs=[],
        base_identity=dict(object_format='sha1', commit='a' * 40))
    settings = dict(objective='Original task', public_root=str(tmp_path / 'public'),
        native_launcher_argv=['never-launched'], model='model',
        handoff_protocol=protocol.CURRENT, research_strategy_version=3, advisory_scope_version=1,
        node_budget_mode='soft', final_a_completion_policy=dict(version=1),
        max_tokens=1000, max_seconds=120, max_steps=8)
    if change != 'add':
        settings['project'] = frozen
    monkeypatch.setattr(c, 'settings', lambda root: settings)
    monkeypatch.setattr(configuration_updates, 'editable', lambda root: settings)
    document = research_config.to_document(tmp_path / 'instance', settings)
    if change == 'remove':
        # Missing means retain unchanged in an operational declaration; an
        # explicit null is an attempted removal of the frozen project.
        document['project'] = None
    else:
        document['project'] = dict(base_root='/another/base', editable=['src'])
    with pytest.raises(ValueError, match='project is immutable'):
        research_config.validate_update(tmp_path / 'instance', document)


def output(capsys):
    return json.loads(capsys.readouterr().out)


def test_legacy_output_byte_fields_roundtrip_without_capacity_relationship(tmp_path):
    path=declaration(tmp_path,'max_output_item_bytes = 8\nmax_output_total_bytes = 1\n')
    settings=research_config.prepare(path,validate_only=True)
    assert settings['max_output_item_bytes']==8 and settings['max_output_total_bytes']==1
    document=research_config.to_document(tmp_path/'instance',settings)
    parsed=research_config.from_document(document,base=tmp_path)
    assert parsed['max_output_item_bytes']==8 and parsed['max_output_total_bytes']==1
    assert settings['max_output_item_bytes']==8 and settings['max_output_total_bytes']==1


def worker_targets():
    return {role: dict(max_observed_tokens=5_000_000, max_seconds=5400) for role in 'HWAE'}


def test_explicit_w_targets_replace_only_implicit_search_defaults(tmp_path):
    path = declaration(tmp_path)
    options = research_config.load(path)
    options['node_budget_policy'] = worker_targets()
    settings = research_config.prepare(**options)
    root = options['root']
    job = c.build_job(root, 1, 'W', [])
    assert settings['search_policy_origin'] == 'default'
    assert 'node_budget_policy_origin' not in settings
    assert job['search']['limits'] == dict(search.DEFAULT_POLICY,
        max_w_seconds=5400, max_w_observed_tokens=5_000_000)
    assert budget.node_limits(root, job) == worker_targets()['W']
    # A model edit keeps the implicit default implicit, and the retained job
    # still owns its previously frozen effective limits.
    document = research_config.to_document(root)
    assert 'breadth' not in document['budget']
    document['agent']['model'] = 'changed-model'
    edited = research_config.validate_update(root, document)
    assert edited['search_policy_origin'] == 'default'
    assert search.effective_policy(edited) == job['search']['limits']
    document['budget']['breadth'] = dict(search.DEFAULT_POLICY)
    explicit = research_config.validate_update(root, document)
    assert 'search_policy_origin' not in explicit
    assert search.effective_policy(explicit) == search.DEFAULT_POLICY
    legacy = dict(settings)
    legacy.pop('search_policy_origin')
    assert search.effective_policy(legacy) == search.DEFAULT_POLICY
    assert budget.node_limits(root, dict(job, search=dict(job['search'], limits=search.DEFAULT_POLICY)),
        settings=settings) == dict(max_seconds=900., max_observed_tokens=2_000_000)


def test_explicit_breadth_intersects_larger_or_smaller_node_targets(tmp_path):
    options = research_config.load(declaration(tmp_path))
    options.update(node_budget_policy=worker_targets(), search_policy=dict(search.DEFAULT_POLICY))
    settings = research_config.prepare(**options, validate_only=True)
    assert 'search_policy_origin' not in settings
    assert search.effective_policy(settings) == search.DEFAULT_POLICY
    settings['node_budget_policy']['W'] = dict(max_seconds=20, max_observed_tokens=30)
    assert search.effective_policy(settings) == dict(search.DEFAULT_POLICY,
        max_w_seconds=20, max_w_observed_tokens=30)


def test_config_inspection_explains_independent_effective_worker_targets(tmp_path):
    tables='\n[budget.breadth]\nmax_w_seconds=70\nmax_w_observed_tokens=500\nmax_requested_repairs=2\n'
    for role in 'HWAE':
        tables+=f'\n[budget.node_targets.{role}]\nmax_seconds=50\nmax_observed_tokens=650\n'
    config=declaration(tmp_path,tables)
    checked=research_config.inspect(config=config)
    expected=dict(max_seconds=dict(value=50,source='node_targets.W'),
        max_observed_tokens=dict(value=500,source='breadth'))
    assert checked['effective_worker_targets']==expected
    settings=research_config.prepare(config)
    assert research_config.inspect(root=tmp_path/'instance')['effective_worker_targets']==expected
    settings['search_policy']['max_w_seconds']=50
    assert search.effective_worker_targets(settings)['max_seconds']==dict(value=50,source='equal')
    settings['search_policy']=dict(search.DEFAULT_POLICY)
    settings['search_policy_origin']='default'
    assert search.effective_worker_targets(settings)['max_seconds']==dict(value=50,source='node_targets.W')


def test_generated_budget_tables_roundtrip_without_becoming_explicit(tmp_path, monkeypatch):
    config = worker_capability_declaration(tmp_path, monkeypatch)
    config.write_text(config.read_text().replace('max_tokens = 1000', 'max_tokens = 10000000')
        .replace('max_seconds = 120', 'max_seconds = 10800'))
    settings = research_config.prepare(config)
    root = tmp_path / 'instance'
    assert settings['search_policy_origin'] == settings['node_budget_policy_origin'] == 'default'
    assert all(row['source']=='default' for row in search.effective_worker_targets(settings).values())
    assert search.effective_policy(settings) == search.DEFAULT_POLICY
    document = research_config.to_document(root)
    assert not {'breadth', 'node_targets'} & document['budget'].keys()
    normalized = research_config.normalize(research_config.from_document(document, base=tmp_path))
    assert normalized['search_policy_origin'] == normalized['node_budget_policy_origin'] == 'default'
    document['agent']['model'] = 'another-model'
    edited = research_config.validate_update(root, document)
    assert edited['search_policy_origin'] == edited['node_budget_policy_origin'] == 'default'
    assert search.effective_policy(edited) == search.DEFAULT_POLICY
    document['budget']['node_targets'] = worker_targets()
    explicit = research_config.validate_update(root, document)
    assert 'node_budget_policy_origin' not in explicit
    assert explicit['search_policy_origin'] == 'default'
    assert search.effective_policy(explicit) == dict(search.DEFAULT_POLICY,
        max_w_seconds=5400, max_w_observed_tokens=5_000_000)


@pytest.mark.parametrize('value',[0,1,'true',None])
def test_execution_wake_permission_requires_boolean(value):
    from scidiscovery.research_loop import continuation
    with pytest.raises(ValueError,match='explicit finite attempts'):
        continuation.policy(dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn',
            execution_wake=value),[sys.executable])


def test_narrow_wake_permission_preserves_legacy_full_resume():
    from scidiscovery.research_loop import continuation
    full=dict(max_attempts=2,protocol='codex_exec_resume',usage_scope='turn')
    assert continuation.wake_allowed(full)
    assert not continuation.wake_allowed(None)
    output=dict(full,output_only=True,output_repair=True)
    assert not continuation.wake_allowed(output)
    assert not continuation.wake_allowed(dict(output,execution_wake=False))
    assert continuation.wake_allowed(dict(output,execution_wake=True))


def normalization_options(tmp_path, **options):
    return dict(root=tmp_path / 'instance', objective=tmp_path / 'objective.md',
        public_root=tmp_path / 'public', launcher=['codex'],
        max_tokens=1000, max_seconds=120, max_steps=8, **options)


def test_standard_defaults_separate_automatic_recovery_from_output_only(tmp_path, monkeypatch):
    binary = tmp_path / 'codex'
    binary.write_text('not invoked')
    home = tmp_path / 'inherited-home'
    monkeypatch.setattr(backends.shutil, 'which', lambda executable: str(binary))
    monkeypatch.setenv('CODEX_HOME', str(home))
    options = normalization_options(tmp_path, native_options=dict(network=False, web='cached'))
    prepared = research_config.normalize(options)
    policy = prepared['resume_policy']
    assert policy['output_only'] and policy['output_repair']
    assert policy['automatic_recovery'] == dict(enabled=True, max_attempts=8, max_continues=8,
        max_retries=8, initial_backoff_seconds=5, max_backoff_seconds=300, jitter_fraction=0, max_wait_seconds=1800)
    assert policy['native_home'] == str(home)
    assert prepared['native_options'] == options['native_options']
    assert 'resume_policy' not in options and not home.exists()
    policy['automatic_recovery']['max_retries'] = 0
    assert research_config.normalize(options)['resume_policy']['automatic_recovery']['max_retries'] == 8


def test_new_standard_worker_context_windows_default_and_explicit_roundtrip(tmp_path, monkeypatch):
    from scidiscovery.research_loop import checkpoint
    monkeypatch.setattr(backends.shutil, 'which', lambda executable: str(tmp_path / 'codex'))
    prepared = research_config.normalize(normalization_options(tmp_path))
    assert prepared['worker_fragment_policy'] == dict(context='same_session', max_context_windows=1,
        context_handoff_version=2)
    path = declaration(tmp_path, '\n[policies]\nworker_context="new_context"\nworker_context_windows=1\n')
    parsed = research_config.load(path)
    assert parsed['worker_fragment_policy'] == dict(context='new_context', max_context_windows=1)
    assert checkpoint.policy(parsed['worker_fragment_policy']) == parsed['worker_fragment_policy']
    explicit=research_config.normalize(normalization_options(tmp_path,
        worker_fragment_policy=dict(context='new_context',max_context_windows=2)))
    assert explicit['worker_fragment_policy']==dict(context='new_context',max_context_windows=2,context_handoff_version=2)
    for invalid in (0, 3, True, '2', None):
        with pytest.raises(ValueError, match='context windows'):
            checkpoint.policy(dict(context='same_session', max_context_windows=invalid))
    assert checkpoint.policy(dict(context='same_session')) == dict(context='same_session')


@pytest.mark.parametrize('maximum', [1, 2])
def test_worker_context_projection_roundtrips_window_limit_and_handoff_version(tmp_path, maximum):
    settings = dict(objective='Original task', public_root=str(tmp_path / 'public'),
        native_launcher_argv=['codex'], model='model', handoff_protocol=protocol.CURRENT,
        research_strategy_version=3, advisory_scope_version=1, node_budget_mode='soft', final_a_completion_policy=dict(version=1),
        max_tokens=1000, max_seconds=120, max_steps=8,
        worker_fragment_policy=dict(context='same_session', context_handoff_version=2))
    settings['worker_fragment_policy']['max_context_windows'] = maximum
    document = research_config.to_document(tmp_path / 'instance', settings)
    assert document['policies']['worker_context_windows'] == maximum
    assert research_config.from_document(document, base=tmp_path)['worker_fragment_policy'] == settings['worker_fragment_policy']


@pytest.mark.parametrize('mode', ['legacy', 'disabled', 'custom', 'protocol'])
def test_automatic_recovery_defaults_do_not_expand_explicit_or_custom_launchers(tmp_path, monkeypatch, mode):
    options = normalization_options(tmp_path)
    legacy = dict(max_attempts=2, protocol='codex_exec_resume', usage_scope='turn',
        output_repair=True, output_only=True)
    if mode in {'legacy', 'disabled'}:
        options['resume_policy'] = dict(legacy)
        if mode == 'disabled':
            options['resume_policy']['automatic_recovery'] = dict(enabled=False)
    elif mode == 'custom':
        options['launcher'] = ['codex', '--declared-argument']
    elif mode == 'protocol':
        options.update(native_backend='protocol', model='declared-model')
    monkeypatch.setattr(backends.shutil, 'which', lambda executable: pytest.fail('must retain explicit launcher'))
    prepared = research_config.normalize(options)
    assert prepared.get('resume_policy') == options.get('resume_policy')
    assert prepared['launcher'] == options['launcher']


def test_toml_automatic_recovery_roundtrips_independent_policy(tmp_path):
    path = declaration(tmp_path, '''
[policies.resume]
max_attempts = 2
protocol = "codex_exec_resume"
usage_scope = "turn"
output_only = true
output_repair = true
[policies.resume.automatic_recovery]
enabled = false
max_continues = 1
max_retries = 4
initial_backoff_seconds = 0.5
max_backoff_seconds = 2
jitter_fraction = 0
max_wait_seconds = 5
''')
    options = research_config.load(path)
    policy = options['resume_policy']
    assert policy['output_only'] is True
    assert policy['automatic_recovery'] == dict(enabled=False, max_continues=1, max_retries=4,
        initial_backoff_seconds=.5, max_backoff_seconds=2, jitter_fraction=0, max_wait_seconds=5)
    settings = research_config.prepare(validate_only=True,
        **{key: value for key, value in options.items() if key != 'resume_policy'})
    settings['resume_policy'] = policy
    document = research_config.to_document(tmp_path / 'instance', settings)
    assert document['policies']['resume'] == policy
    assert research_config.from_document(document, base=tmp_path)['resume_policy'] == policy


@pytest.mark.parametrize('state,bound,query,wake,verified,expected',[
    ('running',True,True,True,False,'return_control'),
    ('running',True,True,False,False,'poll_original'),
    ('accepted',True,True,False,False,'poll_original'),
    ('submitted',True,True,False,False,'poll_original'),
    ('queued',True,True,False,False,'poll_original'),
    ('cancelling',True,True,False,False,'poll_original'),
    ('running',False,True,True,False,'reconcile_or_stop'),
    ('running',True,False,True,False,'reconcile_or_stop'),
    ('running',True,False,False,False,'reconcile_or_stop'),
    ('unknown',True,True,False,False,'reconcile_or_stop'),
    ('unknown',True,True,True,False,'reconcile_or_stop'),
    ('unknown',True,True,True,True,'reconcile_or_stop'),
    ('known_success',True,True,True,False,'reconcile_or_stop'),
    ('known_failed',True,True,True,False,'reconcile_or_stop'),
    ('known_success',True,True,True,True,'consume_terminal'),
    ('succeeded',True,True,True,False,'reconcile_or_stop'),
    ('succeeded',True,True,True,True,'consume_terminal'),
    ('known_failed',True,True,True,True,'consume_terminal'),
    ('failed',True,True,True,True,'consume_terminal'),
    ('cancelled',True,True,True,True,'consume_terminal'),
    ('cancelled',True,True,False,False,'reconcile_or_stop'),
    ('cancelled',True,True,False,True,'consume_terminal'),
])
def test_executor_and_host_share_handoff_rules(state,bound,query,wake,verified,expected):
    from scidiscovery.research_loop import managed_wait
    assert managed_wait.handoff_action(state,original_bound=bound,query=query,
        wake_authorized=wake,terminal_verified=verified)==expected


def test_research_plugin_file_is_relative_to_declaration_and_freezes_once(tmp_path, monkeypatch):
    from scidiscovery.operations.execution import ExecutionInterfaceRegistration
    from scidiscovery.operations.runtime_plugins import RuntimePluginFactory
    from scidiscovery.research_loop import experiments
    calls = []
    def configure(config, source, *, binding):
        assert binding == 'binding'
        calls.append(source)
        return config
    def build(_):
        raise AssertionError('configuration must not build a runtime')
    declared = ExecutionInterfaceRegistration('third_party', '1', RuntimePluginFactory(
        build, configure=configure, requires_config_file=True))
    monkeypatch.setattr(experiments, 'registration', lambda executor: (declared, 'binding'))
    plugin = tmp_path / 'plugin.toml'; plugin.write_text('setting = 9\n')
    config = declaration(tmp_path, '\n[executor.config]\nexecutor = "third_party:binding"\nconfig_file = "plugin.toml"\n')
    monkeypatch.chdir(tmp_path.parent)
    settings = research_config.prepare(config)
    assert settings['execution_config'] == dict(executor='third_party:binding', configuration={'setting': 9})
    plugin.write_text('invalid TOML = [')
    assert research_config.inspect(root=tmp_path/'instance')['settings']['execution_config'] == settings['execution_config']
    assert calls == [plugin]


def test_real_tcad_registration_rejects_invalid_file_before_instance_creation(tmp_path, monkeypatch):
    import importlib.metadata
    from scidiscovery.plugin_configuration import PluginConfigurationError
    from scidiscovery.research_loop import experiments
    from tcad_artifact import managed_execution as managed
    entry = importlib.metadata.EntryPoint(name='tcad_execution',
        value='tcad_artifact.managed_execution:REGISTRATION', group=experiments.GROUP)
    original = importlib.metadata.entry_points
    class Installed:
        def select(self, **kwargs):
            if kwargs == dict(group=experiments.GROUP, name='tcad_execution'):
                return [entry]
            return original().select(**kwargs)
    monkeypatch.setattr(importlib.metadata, 'entry_points', lambda: Installed())
    monkeypatch.setattr(managed, 'build_adapter', lambda *a, **k: pytest.fail('configuration built a TCAD adapter'))
    plugin = tmp_path / 'tcad.toml'; plugin.write_text('transport = "invalid"\n')
    config = declaration(tmp_path, '\n[executor.config]\nexecutor = "tcad_execution:tcad"\nconfig_file = "tcad.toml"\n')
    assert experiments.registration('tcad_execution:tcad') == (managed.REGISTRATION, 'tcad')
    before = sorted(tmp_path.rglob('*'))
    with pytest.raises(PluginConfigurationError) as caught:
        research_config.prepare(config)
    assert caught.value.code == 'tcad_configuration_invalid'
    assert caught.value.plugin_id == 'tcad_execution'
    assert not (tmp_path / 'instance').exists()
    assert sorted(tmp_path.rglob('*')) == before


def test_basic_token_budget_edit_retains_all_other_declaration_semantics(tmp_path):
    path = declaration(tmp_path, '\n[permissions]\nweb = "cached"\nnetwork = false\n')
    for original in (path.read_text(), path.read_text().replace('max_tokens = 1000\n', '')):
        edited = research_config.with_token_budget(original, 1234)
        expected = research_config.tomllib.loads(original)
        expected['budget']['max_tokens'] = 1234
        assert research_config.tomllib.loads(edited) == expected
        assert '[permissions]\nweb = "cached"\nnetwork = false' in edited
    assert research_config.read_declaration(path)['budget']['max_tokens'] == 1000
    for invalid in (None, 0, -1, True, '1000'):
        with pytest.raises(ValueError, match='positive integer'):
            research_config.with_token_budget(path.read_text(), invalid)


def test_basic_budget_editor_fails_closed_for_unsupported_layout():
    original = 'budget = {max_tokens = 1, max_steps = 2, max_seconds = 3}\n'
    with pytest.raises(ValueError, match='advanced editor'):
        research_config.with_token_budget(original, 1000)


def test_real_cli_config_check_is_read_only_and_prepare_freezes_effective_fields(tmp_path, capsys, monkeypatch):
    config = declaration(tmp_path, '''
[agent.roles.W]
model = "worker-model"
[permissions]
workspace = "danger-full-access"
network = true
web = "cached"
[ui]
port = 7000
approval_secret_file = "private/operator.key"
''')
    # Credential references are not files to import, copy, or disclose as science.
    monkeypatch.chdir(tmp_path.parent)
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob('*'))
    code = cli.main(['config-check', '--config', str(config)])
    checked = output(capsys)
    assert code == 0, checked
    assert checked['source'] == 'research_config'
    assert checked['effective_worker_targets']==search.effective_worker_targets(checked['settings'])
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob('*')) == before
    assert not (tmp_path / 'instance').exists()
    assert cli.main(['prepare', '--config', str(config)]) == 0
    assert output(capsys)['status'] == 'prepared'
    root = tmp_path / 'instance'
    original = (root / 'settings.json').read_bytes()
    settings = c.settings(root)
    assert settings['native_options']['network'] is True
    assert settings['native_options']['workspace'] == 'danger-full-access'
    assert settings['role_profiles']['W']['model'] == 'worker-model'
    assert settings['role_profiles']['H']['model'] == research_config.DEFAULT_MODEL
    assert settings['ui']['approval_secret_file'] == str(tmp_path / 'private/operator.key')
    assert not (tmp_path / 'private').exists()
    config.write_text('invalid TOML = [')
    assert cli.main(['config-inspect', '--root', str(root)]) == 0
    assert output(capsys)['settings'] == settings
    assert (root / 'settings.json').read_bytes() == original
    job = c.build_job(root, 1, 'H', [])
    science = json.dumps(c.read(c.workspace(root, 1) / 'science-task.json'))
    assert 'approval_secret_file' not in science
    assert 'operator.key' not in science
    assert job['native_profile']['model'] == research_config.DEFAULT_MODEL


@pytest.mark.process_e2e
@pytest.mark.parametrize('command', ['config-check', 'prepare'])
def test_cli_accepts_initial_editable_seed_above_legacy_byte_limit(tmp_path, capsys, monkeypatch, command):
    from scidiscovery.research_loop import code_versions
    monkeypatch.setitem(code_versions.DEFAULT_LIMITS,'max_file_bytes',8)
    base = tmp_path / 'base'
    (base / 'src').mkdir(parents=True)
    seed=b'# code seed above the legacy byte quota\n'
    (base/'src/main.py').write_bytes(seed)
    environment = dict(PATH=os.defpath, HOME=os.devnull, GIT_CONFIG_NOSYSTEM='1',
        GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.invalid',
        GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.invalid', LC_ALL='C')
    for arguments in [('init', '--quiet', '--template='), ('add', '--', 'src/main.py'),
                      ('commit', '--quiet', '-m', 'editable seed above legacy byte quota')]:
        subprocess.run(['git', '-C', str(base), *arguments], env=environment,
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    launcher=tmp_path/'codex';launcher.write_text('# synthetic launcher identity; never executed\n');launcher.chmod(0o700)
    monkeypatch.setenv('CODEX_HOME',str(tmp_path/'native-home'))
    config = declaration(tmp_path, '\n[project]\nbase_root = ' + json.dumps(str(base)) + '\neditable = ["src"]\n'
        '\n[permissions]\nworkspace = "workspace-write"\nnetwork = false\nweb = "disabled"\nsubagents = false\n'
        '\n[agent.native.sandbox_workspace_write]\nwritable_roots = []\nnetwork_access = false\n'
        'exclude_tmpdir_env_var = false\nexclude_slash_tmp = false\n')
    config.write_text(config.read_text().replace('launcher = ["never-launched"]',
        'launcher = '+json.dumps([str(launcher)])))
    original = config.read_bytes()
    assert cli.main([command, '--config', str(config)]) == 0
    result=output(capsys)
    if command=='prepare':
        assert result['status']=='prepared' and (tmp_path/'instance').is_dir()
    else:
        assert result['source']=='research_config' and not (tmp_path/'instance').exists()
    assert (base/'src/main.py').read_bytes()==seed
    assert config.read_bytes() == original


def test_toml_and_existing_cli_flags_share_defaults(tmp_path, capsys):
    config = declaration(tmp_path)
    assert cli.main(['prepare', '--config', str(config)]) == 0
    output(capsys)
    assert cli.main(['prepare', '--root', str(tmp_path / 'flags'),
        '--objective', str(tmp_path / 'public/objective.md'), '--public-root', str(tmp_path / 'public'),
        '--native-launcher-json', '["never-launched"]', '--max-tokens', '1000',
        '--max-seconds', '120', '--max-steps', '8']) == 0
    output(capsys)
    a, b = (c.settings(tmp_path / name) for name in ('instance', 'flags'))
    for settings in (a, b):
        for key in ('goal_id', 'source_provenance'):
            settings.pop(key)
    assert a == b


@pytest.mark.parametrize('extra, expected', [
    ('\n[permissions]\nnetwrok = true\n', 'unknown netwrok'),
    ('\n[agent.native]\napi_key = "private-value-must-not-appear"\n', 'unknown api_key'),
    ('\n[ui]\nport = -1\n', 'ui.port'),
    ('\n[budget.correction]\nreview_after = 0\npause_after = 2\n', 'positive integer'),
    ('\n[budget.breadth]\ninitial_calls = 1\n', 'Search policy'),
])
def test_meaningful_typos_and_invalid_policy_reject_before_creation(tmp_path, capsys, extra, expected):
    config = declaration(tmp_path, extra)
    assert cli.main(['prepare', '--config', str(config)]) == 1
    result = output(capsys)
    assert expected in result['error']
    assert 'private-value-must-not-appear' not in result['error']
    assert not (tmp_path / 'instance').exists()


def test_config_cannot_mix_an_override_or_write_existing_instance(tmp_path, capsys):
    config = declaration(tmp_path)
    assert cli.main(['prepare', '--config', str(config), '--model', 'other']) == 1
    rejected = output(capsys)
    assert rejected['status'] == 'error'
    assert isinstance(rejected['error'], str) and rejected['error']
    assert not (tmp_path / 'instance').exists()
    assert cli.main(['prepare', '--config', str(config)]) == 0
    output(capsys)
    original = (tmp_path / 'instance/settings.json').read_bytes()
    assert cli.main(['prepare', '--config', str(config)]) == 1
    rejected = output(capsys)
    assert rejected['status'] == 'error'
    assert isinstance(rejected['error'], str) and rejected['error']
    assert (tmp_path / 'instance/settings.json').read_bytes() == original


def test_protocol_configuration_requires_its_own_model(tmp_path):
    path = declaration(tmp_path)
    path.write_text(path.read_text().replace('[agent]', '[agent]\nbackend = "protocol"'))
    with pytest.raises(ValueError, match='explicit model'):
        research_config.prepare(path, validate_only=True)
    assert not (tmp_path / 'instance').exists()


@pytest.mark.parametrize('enabled', [True, False])
def test_policy_preview_and_prepared_instance_agree_without_preview_artifacts(tmp_path, capsys, enabled):
    value = str(enabled).lower()
    config = declaration(tmp_path, f'\n[policies]\nformal_review = {value}\nexecution_authority = {value}\n')
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob('*'))
    assert cli.main(['config-check', '--config', str(config)]) == 0
    preview = output(capsys)['settings']
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob('*')) == before
    assert cli.main(['prepare', '--config', str(config)]) == 0
    output(capsys)
    root = tmp_path / 'instance'
    prepared = c.settings(root)
    for key in ('formal_review_policy', 'execution_authority_policy'):
        assert (key in preview) is enabled
        assert (key in prepared) is enabled
        if enabled:
            assert preview[key] == {'version': 1}
            assert prepared[key]['version'] == preview[key]['version']
            assert (root / prepared[key]['contract']['path']).is_file()
        else:
            assert not (root / 'qualification/review-contract.json').exists()
            assert not (root / 'execution-authority/contract.json').exists()


def test_policy_preview_rejects_authority_without_review_before_creation(tmp_path, capsys):
    config = declaration(tmp_path, '\n[policies]\nformal_review = false\nexecution_authority = true\n')
    assert cli.main(['config-check', '--config', str(config)]) == 1
    rejected = output(capsys)
    assert rejected['status'] == 'error'
    assert isinstance(rejected['error'], str) and rejected['error']
    assert not (tmp_path / 'instance').exists()


def test_registered_provider_owns_preparation_contract_without_codex_fallback(tmp_path, monkeypatch):
    from pathlib import Path
    from scidiscovery.research_loop import continuation, configuration_form, public_output, skill_supply
    binary=tmp_path/'codex';binary.write_text('never invoked');binary.chmod(0o700)
    public=tmp_path/'public';public.mkdir()
    source=tmp_path/'library';manual=source/'chosen'/'SKILL.md';manual.parent.mkdir(parents=True)
    manual.write_text('---\nname: chosen\ndescription: Provider selection fixture\n---\nExact fixture.\n')
    calls=[]
    class Independent(backends.Protocol):
        name='independent_fixture'
        supports_resume=True
        @staticmethod
        def default_launcher(): return [str(binary)]
        @staticmethod
        def profile_defaults():
            return dict(model='independent-model',reasoning_effort='independent-effort',service_tier='independent-tier')
        @staticmethod
        def default_home():
            calls.append('home');return tmp_path/'independent-home'
        @staticmethod
        def declaration_options(options,*,base):
            return dict(resource=str((Path(base)/options['resource']).resolve()))
        @staticmethod
        def validate_configuration(options):
            return dict(backends.Protocol.validate_configuration({}),**options)
        def default_resume_policy(self):
            calls.append('resume_default')
            return dict(launcher=[str(binary)],policy=dict(max_attempts=1,
                protocol='independent_resume_v1',usage_scope='turn'))
        def validate_resume_policy(self,value):
            calls.append('resume_validate')
            if value['protocol']!='independent_resume_v1' or value['usage_scope']!='turn':
                raise ValueError('Independent resume protocol required')
        def default_experiment_mode(self): return 'external'
        def public_options(self,options): return dict(network=options['network'])
        @staticmethod
        def configuration_fields(): return (dict(path='agent.native.resource',label='Provider resource'),)
        def skill_loading_contract(self,launcher,*,retained=None):
            calls.append('skills')
            value=dict(kind='independent_fixture_cwd',version=1)
            if retained is not None and retained!=value:raise ValueError('Changed provider Skill contract')
            return value
    monkeypatch.setitem(backends._PROVIDERS,Independent.name,Independent)
    def forbidden(*args,**kwargs):
        raise AssertionError('Provider-neutral preparation invoked Codex')
    for method in ('default_launcher','profile_defaults','declaration_options','default_home',
            'default_resume_policy','validate_resume_policy','default_experiment_mode','skill_loading_contract','public_options','configuration_fields'):
        monkeypatch.setattr(backends.Codex,method,forbidden)
    monkeypatch.setattr(skill_supply,'source_root',lambda:source)
    document=dict(version=1,research=dict(root='instance',public_root='public',objective_text='Keep original scope.'),
        agent=dict(backend=Independent.name,native=dict(resource='provider-data'),roles=dict(H=dict(skill_set='selected'))),
        skills=dict(sets=dict(selected=dict(items=['chosen']))),
        budget=dict(max_tokens=1000,max_seconds=120,max_steps=8,
            node_targets={role:dict(max_observed_tokens=500,max_seconds=60) for role in 'HWAE'}))
    options=research_config.from_document(document,base=tmp_path)
    normalized=research_config.normalize(options)
    assert normalized['launcher']==[str(binary)]
    assert normalized['model']=='independent-model'
    assert normalized['reasoning_effort']=='independent-effort'
    assert normalized['service_tier']=='independent-tier'
    assert 'worker_fragment_policy' not in normalized
    settings=research_config.prepare(validate_only=True,**options)
    assert settings['experiment_mode']=='external'
    assert settings['resume_policy']['protocol']=='independent_resume_v1'
    assert settings['native_options']['resource']==str(tmp_path/'provider-data')
    assert settings['skills']['launcher']==dict(kind='independent_fixture_cwd',version=1)
    exported=research_config.to_document(tmp_path/'instance',settings)
    assert exported['agent']['native']==dict(resource=str(tmp_path/'provider-data'))
    assert public_output.settings_view(settings)['native_options']==dict(network=False)
    clean=public_output.cleaner(tmp_path/'instance',settings)
    assert clean(str(tmp_path/'independent-home'))=='[private]'
    assert clean(str(tmp_path/'provider-data'))=='[private]'
    assert {'home','resume_default','resume_validate','skills'}<=set(calls)
    assert Independent.name in configuration_form.render(configuration_form.imported(document,base=tmp_path))
    # Provider validation cannot waive the control-owned finite recovery budget.
    with pytest.raises(ValueError,match='explicit finite attempts'):
        continuation.policy(dict(max_attempts=3,protocol='independent_resume_v1',usage_scope='turn'),
            [str(binary)],backend=Independent.name)
    assert not (tmp_path/'instance').exists()


def test_cli_accepts_registered_backend_before_preparation(tmp_path,monkeypatch,capsys):
    class Independent(backends.Protocol):
        name='cli_provider_fixture'
    monkeypatch.setitem(backends._PROVIDERS,Independent.name,Independent)
    requests=[]
    def prepare(**options):
        requests.append(options)
        return dict(goal_id='fixture-goal')
    monkeypatch.setattr(research_config,'prepare',prepare)
    assert cli.main(['prepare','--root',str(tmp_path/'instance'),
        '--objective',str(tmp_path/'objective.md'),'--public-root',str(tmp_path/'public'),
        '--native-launcher-json','["never-invoked"]','--native-backend',Independent.name,
        '--max-tokens','1000','--max-seconds','60','--max-steps','3'])==0
    assert requests[0]['native_backend']==Independent.name
    assert json.loads(capsys.readouterr().out)['status']=='prepared'


def test_launcher_declaration_preserves_invoked_symlink_identity(tmp_path):
    target=tmp_path/'native.js';target.write_text('Fixture executable.');target.chmod(0o700)
    invoked=tmp_path/'codex';invoked.symlink_to(target)
    document=dict(version=1,research=dict(root='instance',public_root='public',objective_text='Fixture'),
        agent=dict(launcher=['./codex','literal-argument']),
        budget=dict(max_tokens=1000,max_seconds=60,max_steps=3))
    options=research_config.from_document(document,base=tmp_path)
    assert options['launcher']==[str(invoked),'literal-argument']
    assert invoked.resolve()==target


def test_wall_deadline_roundtrip_and_revision_immutability(tmp_path):
    import copy
    from scidiscovery.research_loop import budget, configuration_updates
    deadline=dict(boot_id=budget.clock_stamp()['boot_id'],at_boottime=12345.5)
    config=declaration(tmp_path,'wall_deadline = { boot_id = '+json.dumps(deadline['boot_id'])+
        ', at_boottime = '+str(deadline['at_boottime'])+' }\n')
    research_config.prepare(config)
    root=tmp_path/'instance';frozen=c.settings(root)
    assert frozen['wall_deadline']==deadline and 'active_waiting_policy' not in frozen
    document=research_config.to_document(root)
    assert document['budget']['wall_deadline']==deadline
    assert research_config.from_document(document,base=tmp_path)['wall_deadline']==deadline
    for change in ('remove','boot','extend'):
        changed=copy.deepcopy(document)
        if change=='remove':changed['budget'].pop('wall_deadline')
        elif change=='boot':changed['budget']['wall_deadline']['boot_id']='other-boot'
        else:changed['budget']['wall_deadline']['at_boottime']+=1
        with pytest.raises(ValueError,match='wall_deadline is immutable'):
            configuration_updates.submit(root,changed,expected_revision=0)
    changed=copy.deepcopy(document);changed['agent']['model']='new-model'
    configuration_updates.submit(root,changed,expected_revision=0)
    assert configuration_updates.editable(root)['wall_deadline']==deadline
    assert c.settings(root)==frozen


@pytest.mark.parametrize('deadline',[{},dict(boot_id='',at_boottime=1),dict(boot_id='boot',at_boottime=0),
    dict(boot_id='boot',at_boottime=float('inf')),dict(boot_id='boot',at_boottime=True),
    dict(boot_id='boot',at_boottime=10**500),
    dict(boot_id='boot',at_boottime=1,at_unix=123)])
def test_wall_deadline_rejects_invalid_tuple(tmp_path,deadline):
    document=research_config.read_declaration(declaration(tmp_path))
    document['budget']['wall_deadline']=deadline
    with pytest.raises(ValueError,match='wall_deadline'):
        research_config.from_document(document,base=tmp_path)


def test_validate_update_rejects_non_table_budget(tmp_path):
    research_config.prepare(declaration(tmp_path))
    root=tmp_path/'instance'
    with pytest.raises(ValueError,match='budget must be a table'):
        research_config.validate_update(root,dict(research_config.to_document(root),budget='invalid'))
