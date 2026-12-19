"""Trusted macOS Pi launch and managed workspace lifecycle."""
import sys
from pathlib import Path

import pytest

from scidiscovery.research_loop import mac_pi_host


def test_host_pi_direct_launch_keeps_private_inbox_out_of_env(monkeypatch, tmp_path):
    monkeypatch.setenv('SCID_TURN_INPUT', '/private/inbox')
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path))
    monkeypatch.setattr(mac_pi_host.subprocess, 'Popen', lambda argv, **kw: (argv, kw))
    argv, kw = mac_pi_host.launch(['/installed/pi', '--mode', 'rpc'], stdin=-1, stdout=-1)
    assert argv == ['/installed/pi', '--mode', 'rpc']
    assert 'SCID_TURN_INPUT' not in kw['env']
    assert kw['env']['PI_CODING_AGENT_DIR'] == str(tmp_path)


@pytest.mark.parametrize('role,failure', [('W', 'launcher'), ('W', 'observer'),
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
    home = root/'native-homes/002'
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
        with pytest.raises((OSError, ValueError)):
            acquire()
        assert not mac_input_view.registered(root, work)
        return
    launch = acquire()
    backend._turn_input = dict(inbox=root/'host-control/inbox')
    env = {}
    command, _ = backend.prepare_launch(args, work, 0, env, launch, context)
    assert env[turn_input.ENV] not in json.dumps(command)
    assert command[1:4] == ['-I', '-m', 'scidiscovery.research_loop.pi_transport']
    assert '/usr/bin/sandbox-exec' not in command
    permissions = backend.permissions(settings)
    assert permissions['enforcement']['workspace'] == 'mac_pi_host'
    assert permissions['effective']['workspace'] == 'host'
    child, *_ = pi_transport._arguments(command[command.index('--'):], observation=backend._observation_proof, resource_mode=mode)
    assert child[child.index('--tools')+1] == pi_backend.PATCH_TOOLS
    assert child.count('--extension') == 2
    assert (work/'inputs/global/objective.md').samefile(objective)
    launch['release_view'](root, work)
    assert not mac_input_view.registered(root, work)


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS Pi worker')
@pytest.mark.parametrize('substitute', [False, True])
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
        manual = library/'alpha/SKILL.md'
        manual.unlink()
        manual.symlink_to(library/'beta/SKILL.md')
        return original(*args, **kwargs)

    seen = []
    def handshake(command, work):
        seen.extend(command[n+1] for n, arg in enumerate(command) if arg == '--skill')

    monkeypatch.setattr(mac_pi_worker, 'handshake', handshake)
    if substitute:
        monkeypatch.setattr(mac_pi_host, 'load_facts', load)
        with pytest.raises(ValueError, match='SKILL.md'):
            mac_pi_worker.check(tmp_path, 'openai-codex/gpt-6.1-sol', 'alpha')
        assert not seen
    else:
        mac_pi_worker.check(tmp_path, 'openai-codex/gpt-6.1-sol', 'alpha')
        assert seen == [str(library/'alpha/SKILL.md')]
