"""Trusted macOS Pi launch and managed workspace lifecycle."""
import sys
from pathlib import Path

import pytest

from scidiscovery.research_loop import mac_pi_host


def test_host_pi_direct_launch_keeps_private_inbox_out_of_env(monkeypatch, tmp_path):
    monkeypatch.setenv('SCID_TURN_INPUT', '/private/inbox')
    monkeypatch.setenv('OPENAI_API_KEY', 'private-key')
    monkeypatch.setenv('HTTPS_PROXY', 'private-proxy')
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path))
    monkeypatch.setattr(mac_pi_host.subprocess, 'Popen', lambda argv, **kw: (argv, kw))
    argv, kw = mac_pi_host.launch(['/installed/pi', '--mode', 'rpc'], stdin=-1, stdout=-1)
    assert argv == ['/installed/pi', '--mode', 'rpc']
    assert not {'SCID_TURN_INPUT', 'OPENAI_API_KEY', 'HTTPS_PROXY'}.intersection(kw['env'])
    assert kw['env']['PI_CODING_AGENT_DIR'] == str(tmp_path)


@pytest.mark.parametrize('workspace', ['read-only', 'workspace-write'])
@pytest.mark.parametrize('mode', ['closed', 'configured'])
def test_host_pi_frozen_and_public_permissions_precede_launch(monkeypatch, workspace, mode):
    import copy
    from scidiscovery.research_loop import backends, public_output
    monkeypatch.setattr(sys, 'platform', 'darwin')
    options = dict(workspace=workspace, network=True, web='disabled' if mode == 'closed' else 'live',
        subagents=False, resource_mode=mode)
    settings = backends.configuration('pi', ['pi'], options)
    permissions = settings['native_permissions']
    from scidiscovery.research_loop import native
    assert native._probe_workspace_allowed(permissions) is (workspace == 'workspace-write')
    assert permissions['requested']['workspace'] == workspace
    assert permissions['effective']['workspace'] == 'host'
    assert permissions['effective']['subagents'] is (None if mode == 'configured' else False)
    assert permissions['enforcement']['workspace'] == 'mac_pi_host'
    assert permissions['enforcement']['network'] == 'unrestricted'
    assert 'Linux' not in str(permissions)
    assert 'no OS-level filesystem or network isolation' in str(permissions)
    assert settings['native_capabilities']['complete_native_authorship'] is False
    # Old instances claimed Linux permissions at freeze time on both role and default paths.
    settings['native_permissions'] = dict(enforcement=dict(workspace='host_readonly_mounts'))
    settings['native_capabilities']['complete_native_authorship'] = True
    settings['role_backends'] = {'A': copy.deepcopy(settings)}
    original = copy.deepcopy(settings)
    public = public_output.settings_view(settings)
    for row in (public, public['role_backends']['A']):
        assert row['native_permissions'] == permissions
        assert row['native_capabilities']['complete_native_authorship'] is False
    assert backends.selected(settings).complete_authorship is False
    assert settings == original


@pytest.mark.parametrize('mode', ['closed', 'configured'])
def test_legacy_pi_role_fork_only_changes_host_facts(monkeypatch, mode):
    import copy
    from scidiscovery.research_loop import backends, fork_runtime
    options = dict(workspace='read-only', network=True, web='disabled' if mode == 'closed' else 'live',
        subagents=False, resource_mode=mode)
    monkeypatch.setattr(sys, 'platform', 'linux')
    legacy = backends.configuration('pi', ['pi'], options)
    source = dict(role_backends={'A': legacy})
    original = copy.deepcopy(source)
    monkeypatch.setattr(sys, 'platform', 'darwin')
    host = backends.configuration('pi', ['pi'], options, existing=legacy)
    child = dict(role_backends={'A': host})
    assert fork_runtime.changed_task_settings(source, child) == []
    assert source == original
    for field, update in (
        ('native_options', dict(workspace='workspace-write')),
        ('native_capabilities', dict(complete_native_authorship=True)),
        ('native_capabilities', dict(session_resume=False)),
        ('native_permissions', dict(effective=dict(workspace='read-only'))),
    ):
        altered = copy.deepcopy(child)
        altered['role_backends']['A'][field].update(update)
        assert fork_runtime.changed_task_settings(source, altered) == ['role_backends']
    monkeypatch.setattr(sys, 'platform', 'linux')
    assert fork_runtime.changed_task_settings(source, child) == ['role_backends']


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin host permissions')
@pytest.mark.parametrize('role_override', [False, True])
def test_fork_legacy_pi_assessment_drops_review_choice(tmp_path, monkeypatch, role_override):
    from scidiscovery.research_loop import contracts as c, controller, fork_runtime, fork_service
    from scidiscovery.research_loop import formal_review, pi_backend, qualification
    from test_history_handoff import finish

    public = tmp_path / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Assess the exact scientific input.')
    parent, child = tmp_path / 'parent', tmp_path / 'child'
    # Reproduce the old permission summary and capability before freezing any
    # originals. No native process, provider or scientific verdict is needed.
    init = pi_backend.Pi.__init__
    def legacy_init(adapter, *args, **kwargs):
        init(adapter, *args, **kwargs)
        adapter._mac_host = False
    with monkeypatch.context() as patch:
        patch.setattr(pi_backend.Pi, '__init__', legacy_init)
        controller.prepare(parent, objective, public, ['pi'], max_tokens=30000, max_seconds=180,
            max_steps=6, model='openai/gpt-5.4', reasoning_effort='low', service_tier=None,
            native_backend='pi', native_options=dict(workspace='workspace-write', network=True,
                web='disabled', subagents=False), experiment_mode='external', search_policy=None,
            role_profiles={'A': dict(backend='pi')} if role_override else None,
            formal_review_policy=dict(version=1))
        original, _, _ = finish(parent, 1, 'A', [])
    assert original['formal_review_choices']['launcher_supported'] is True
    assert ('A' in c.settings(parent).get('role_backends', {})) == role_override
    paths = list(c.task_paths(parent, 1).values()) + [parent / 'settings.json']
    before = {path: path.read_bytes() for path in paths}
    with controller._writer(parent):
        pass
    limits = dict(max_tokens=1000, max_seconds=60, max_steps=2)
    preview = fork_service.preview(parent, 1, child, budget=limits)
    fork_service.create(parent, 1, child, budget=limits, expected_preview_id=preview['preview_id'],
        operation_id='legacy-pi-assessment')
    job = fork_runtime.build_selected_job(child, 1)
    assert job['formal_review_choices'] == dict(launcher_supported=False, unavailable=[])
    formal_review.validate_job(child, job)
    assert fork_runtime.build_selected_job(child, 1) == job
    published = c.task_paths(child, 1)
    assert 'formal_review_capability' not in c.read(published['science_task'])
    assert 'formal_review' not in c.read(published['result_schema'])['properties']['next_action']['enum']
    with pytest.raises(qualification.IntegrityError, match='choice constraints'):
        formal_review.validate_job(child, dict(job, formal_review_choices=original['formal_review_choices']))
    assert {path: path.read_bytes() for path in paths} == before


@pytest.mark.parametrize('role,failure', [('W', 'launcher'), ('W', 'observer'), ('W', 'project'),
                                           *((role, None) for role in 'WHAE')])
@pytest.mark.parametrize('mode', ['closed', 'configured'])
def test_launch_owns_session_and_registered_view(tmp_path, monkeypatch, role, failure, mode):
    import json
    from scidiscovery.research_loop import backends, contracts as c, controller, mac_input_view
    from scidiscovery.research_loop import pi_backend, pi_transport, shared_input_views as views, turn_input
    from scidiscovery.research_loop.storage_policy import Deadline
    from test_history_handoff import finish
    if sys.platform != 'darwin':
        pytest.skip('macOS launch path')
    profile = dict(model='openai/gpt-5.4', reasoning_effort='low', service_tier=None)
    public = tmp_path/'public'
    public.mkdir()
    objective = public/'objective.md'
    objective.write_text('Check a calibration.')
    root = tmp_path/'instance'
    agent = tmp_path/'agent'
    agent.mkdir()
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent))
    controller.prepare(root, objective, public, ['pi'], max_tokens=30000, max_seconds=180,
        max_steps=6, **profile, native_options=dict(workspace='workspace-write',
            network=True, web='disabled' if mode == 'closed' else 'live', subagents=False, resource_mode=mode), native_backend='pi',
        experiment_mode='external', search_policy=None)
    finish(root, 1, 'H', [], action='experiment')
    job = c.build_job(root, 2, role, [1])
    work = c.workspace(root, 2)
    settings = c.settings(root)
    facts = views.load_source_facts(root, job, work, policy=settings)
    home = Path(settings['pi_session_root'])/'002'
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path/'changed-state'))
    backend = backends.selected(settings).for_job(job)
    backend.bind_attempt(home, work)
    args = backend.launch(profile, work, None, None, 'test')
    backend.stage_notice(work)
    context = Deadline(20)
    entry = None if failure == 'launcher' else sys.executable
    monkeypatch.setattr(mac_pi_host.shutil, 'which', lambda name: entry)
    def acquire():
        return backend.load_launch_facts(root, job, work, home=home, args=args, context=context,
            selected_code=[], source_facts=facts, policy=settings)
    if failure:
        if failure == 'observer':
            Path(backend._observation_proof['extension']).unlink()
        if failure == 'project':
            project = dict(base_root=str(agent), editable=['src'], scratch=[], outputs=[],
                base_identity=dict(object_format='sha1', commit='a'*40))
            settings['project'] = facts['policy']['project'] = project
            job['project'] = facts['job']['project'] = project
        with pytest.raises((OSError, ValueError), match='project base overlaps' if failure == 'project' else None):
            acquire()
        assert not mac_input_view.registered(root, work)
        return
    launch = acquire()
    backend._turn_input = dict(inbox=root/'host-control/inbox')
    env = {}
    command, _ = backend.prepare_launch(args, work, 0, env, launch, context)
    assert env[turn_input.ENV] not in json.dumps(command)
    assert command[:3] == [sys.executable, '-I', '-c']
    assert 'scidiscovery.research_loop.pi_transport' in command[3]
    assert repr(str(Path(views.__file__).resolve().parents[2])) in command[3]
    assert '/usr/bin/sandbox-exec' not in command
    permissions = backend.permissions(settings)
    assert permissions == settings['native_permissions']
    assert backend._launch_evidence['source_readonly'] is False
    assert backend.complete_authorship is False
    assert permissions['enforcement']['workspace'] == 'mac_pi_host'
    assert permissions['effective']['workspace'] == 'host'
    child, *_ = pi_transport._arguments(command[command.index('--'):], observation=backend._observation_proof, resource_mode=mode)
    assert child[child.index('--tools')+1] == pi_backend.PATCH_TOOLS
    assert child[child.index('--session')+1] == str(home/'sessions/pi-session.jsonl')
    assert child[child.index('--session-dir')+1] == str(home/'sessions')
    assert not (root/'native-homes/002').exists()
    assert child.count('--extension') == 2
    assert (work/'inputs/global/objective.md').samefile(objective)
    launch['release_view'](root, work)
    assert not mac_input_view.registered(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS Pi worker')
@pytest.mark.parametrize('substitute', [None, 'manual', 'symlink', 'hardlink'])
def test_selected_pi_skill_uses_exact_installation(tmp_path, monkeypatch, substitute):
    from scripts.acceptance import mac_pi_worker
    from scidiscovery.research_loop import skill_supply
    from test_pi_resources import selected_library

    library = selected_library(tmp_path)
    agent = tmp_path/'agent'
    agent.mkdir()
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(agent))
    monkeypatch.setattr(skill_supply, 'source_root', lambda: library)
    monkeypatch.setattr(mac_pi_host.shutil, 'which', lambda name: sys.executable)
    original = mac_pi_host.load_facts
    def load(*args, **kwargs):
        if substitute == 'manual':
            manual = library/'alpha/SKILL.md'
            manual.unlink()
            manual.symlink_to(library/'beta/SKILL.md')
        else:
            alias = library/'alpha/scripts/alias'
            target = library/'beta/scripts/run.py'
            if substitute == 'symlink':
                alias.symlink_to(target)
            else:
                alias.hardlink_to(target)
        return original(*args, **kwargs)

    seen = []
    def handshake(command, work):
        seen.extend(command[n+1] for n, arg in enumerate(command) if arg == '--skill')

    monkeypatch.setattr(mac_pi_worker, 'handshake', handshake)
    if substitute:
        monkeypatch.setattr(mac_pi_host, 'load_facts', load)
        from scidiscovery.research_loop.experiments import UnsupportedExecution
        with pytest.raises((ValueError, UnsupportedExecution), match='SKILL.md|symlink|hard link'):
            mac_pi_worker.check(tmp_path, 'openai-codex/gpt-6.1-sol', 'alpha')
        assert not seen
    else:
        mac_pi_worker.check(tmp_path, 'openai-codex/gpt-6.1-sol', 'alpha')
        assert seen == [str(library/'alpha/SKILL.md')]
