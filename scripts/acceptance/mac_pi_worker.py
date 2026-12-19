"""Check installed Pi Worker binding under Seatbelt. Stop before any model prompt."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

from scidiscovery.research_loop import (
    backends, contracts as c, controller, mac_pi_sandbox, pi_transport,
    shared_input_views as views,
)
from scidiscovery.research_loop.storage_policy import Deadline


def handshake(command, work):
    argv, launch = mac_pi_sandbox.transport_launcher(command[4:])
    proof = pi_transport.observation_proof(json.loads(argv[argv.index('--observation-proof') + 1]))
    child, provider, model, thinking, path, skills = pi_transport._arguments(
        argv[argv.index('--'):], observation=proof)
    if skills or proof['workspace'] != str(work):
        raise ValueError('Expected a closed Worker with a bound observer')
    binding = pi_transport.Binding(provider, model, thinking, path, '', observation=proof)
    with launch(child, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True) as process:
        timer = threading.Timer(25, process.kill)
        timer.start()
        try:
            request = binding.start()
            while True:
                if request is not None:
                    kind = request['type']
                    if kind == 'prompt' and binding.observer_bound:
                        print('PASS Worker model, thinking level and observer bound before prompt')
                        return
                    if kind not in {'get_state', 'set_model', 'set_thinking_level', 'get_commands'}:
                        raise RuntimeError('Unexpected Worker request or missing observer')
                    process.stdin.write(json.dumps(request) + '\n')
                    process.stdin.flush()
                line = process.stdout.readline()
                if not line:
                    raise RuntimeError(f'Pi stopped or timed out during {kind}')
                event = json.loads(line)
                request = None
                if event['type'] == 'response':
                    print('PASS' if event['success'] else 'FAIL', kind, flush=True)
                    request = binding.response(event)
                elif event['type'] == 'extension_ui_request':
                    frame = pi_transport.observation_start_frame(event)
                    if frame:
                        binding.event(frame)
                else:
                    binding.event(event)
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
            finally:
                timer.cancel()


def check(base, model):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/research_loop'))
    try:
        from test_history_handoff import finish
    finally:
        sys.path.pop(0)
    public = base / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Compare a calibration revision.')
    root = base / 'instance'
    profile = dict(model=model, reasoning_effort='low', service_tier=None)
    options = dict(workspace='workspace-write', network=True, subagents=False, web='disabled')
    controller.prepare(root, objective, public, ['pi'], max_tokens=30000, max_seconds=180,
        max_steps=6, **profile, native_options=options, native_backend='pi',
        experiment_mode='external', search_policy=None)
    finish(root, 1, 'H', [], action='experiment')
    job = c.build_job(root, 2, 'W', [1])
    work = c.workspace(root, 2)
    settings = c.settings(root)
    facts = views.load_source_facts(root, job, work, policy=settings)
    policy = backends.role_settings(settings, job=job)
    home = root / 'native-homes/002'
    backend = backends.selected(policy).for_job(job)
    backend.bind_attempt(home, work)
    args = backend.launch(profile, work, None, None, 'probe')
    backend.stage_notice(work)
    context = Deadline(30)
    launch = backend.load_launch_facts(root, job, work, home=home, args=args, context=context,
        selected_code=[], source_facts=facts, policy=policy)
    try:
        print('PASS Worker Seatbelt preflight', flush=True)
        command, _ = backend.prepare_launch(args, work, 0, {}, launch, context)
        handshake(command, work)
    finally:
        launch['release_view'](root, work)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', required=True, help='Installed Pi provider/model')
    options = parser.parse_args()
    if sys.platform != 'darwin':
        raise SystemExit('Requires macOS')
    with tempfile.TemporaryDirectory(prefix='scid-pi-worker-') as folder:
        check(Path(folder).resolve(), options.model)
