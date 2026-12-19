"""Live external Worker acceptance. One model-backed node, no automatic resubmission."""
import argparse
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

from scidiscovery.research_loop import (
    access_plan, backends, budget, contracts as c, controller, execution, host_clock,
    mac_codex, mac_input_view, native, shared_input_views as views,
)

REPO = Path(__file__).resolve().parents[2]
MODEL = 'gpt-6.1-sol'
TASK = """Compare two published calibration revisions. Use shell tools to read the non-parent
inputs/history/nodes/*/002/artifacts/score.csv and revision.py in that same folder.
Read the direct parent inputs/parents/004/conclusion.json for the offset and
inputs/parents/004/artifacts/revision.py for the new factor. Compute both calibrated
values as score * factor + offset. Save exactly one line of five space-separated
integers (score, old factor, new factor, offset, new calibrated value) in
artifacts/calibration.txt. Write the reusable formula as the following two lines
in code/calibrate.py, with four spaces of indentation:
def calibrate(score, factor, offset):
    return score * factor + offset
Report both values and the difference in your scientific result. This is a synthetic
single observation, not a generalization claim. Use stage_intent decision. Do not
launch experiments, consult other agents, or use the network."""


def prepare(base):
    # Use the same accepted-ledger fixture as the source tests for the historical
    # nodes only. The live Worker must publish through native.execute_native.
    sys.path.insert(0, str(REPO / 'tests/research_loop'))
    try:
        from test_history_handoff import finish
    finally:
        sys.path.pop(0)
    public = base / 'public'
    public.mkdir()
    objective = public / 'objective.md'
    objective.write_text('Compare two calibration revisions on a fixed observation.')
    root = base / 'instance'
    controller.prepare(root, objective, public, ['codex'], max_tokens=30000, max_seconds=180,
        max_steps=6, model=MODEL, reasoning_effort='low', native_options={'subagents': False},
        experiment_mode='external', search_policy=None)
    score, offset = (1000 + secrets.randbelow(9000) for _ in range(2))
    old, new = 2 + secrets.randbelow(3), 5 + secrets.randbelow(4)
    finish(root, 1, 'H', [], action='experiment')
    finish(root, 2, 'W', [1], files={'score.csv': f'score\n{score}\n', 'revision.py': f'factor = {old}\n'})
    finish(root, 3, 'W', [1])
    finish(root, 4, 'W', [3], text=f'Use the calibration offset {offset}.',
           files={'revision.py': f'factor = {new}\n'})
    job = c.build_job(root, 5, 'W', [4], TASK)
    if job.get('native_subagents') is not False:
        raise ValueError('The acceptance Worker requires an explicit single-agent profile')
    facts = views.load_source_facts(root, job, c.workspace(root, 5))
    plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
    if any(e.destination.name == 'score.csv' for e in plan.inputs):
        raise ValueError('The non-parent score leaked into direct inputs')
    return root, f'{score} {old} {new} {offset} {score * new + offset}'


def successor(root, expected, binary):
    work = c.workspace(root, 5)
    code = c.regular(work / 'code/calibrate.py', limit=1024).read_text().strip()
    if code != 'def calibrate(score, factor, offset):\n    return score * factor + offset':
        raise ValueError('W005 formula differs from the requested implementation')
    artifact = c.regular(work / 'artifacts/calibration.txt', limit=1024)
    if artifact.read_text().strip() != expected:
        raise ValueError('W005 calibration does not match the independent calculation')
    job = c.build_job(root, 6, 'W', [5], 'Verify the published calibration.')
    work = c.workspace(root, 6)
    facts = views.load_source_facts(root, job, work)
    flags = mac_codex.prepare(facts, code_mounts=[], options=c.settings(root)['native_options'],
                              executable=binary)
    try:
        plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
        node = next(e for e in mac_input_view.history_nodes(facts, plan) if e.source.name == '005')
        paths = [work / 'inputs/parents/005/artifacts/calibration.txt',
                 node.destination / 'artifacts/calibration.txt']
        if not all(path.samefile(artifact) for path in paths):
            raise ValueError('W006 did not receive the original W005 artifact')
        with tempfile.TemporaryDirectory(dir=root.parent) as home:
            env = dict(HOME=home, CODEX_HOME=home, PATH=f'{binary.parent}:/usr/bin:/bin')
            result = subprocess.run([binary, *flags, 'sandbox', '-P', mac_codex.PROFILE,
                '-C', work, '--', '/bin/cat', *paths], cwd=work, env=env, timeout=20,
                check=True, text=True, stdout=subprocess.PIPE)
            if result.stdout != artifact.read_text() * 2:
                raise ValueError('W006 sandbox returned different artifact data')
    finally:
        mac_input_view.retire(root, work)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', required=True, help='Submit a real Codex Worker')
    parser.parse_args()
    if sys.platform != 'darwin' or not shutil.which('codex'):
        raise SystemExit('Requires macOS and Codex CLI')
    binary = Path(shutil.which('codex')).resolve(strict=True)
    host_clock.boot_id()
    mac_codex._check_home(backends.Codex.default_home())
    subprocess.run([binary, 'login', 'status'], check=True, capture_output=True, timeout=10)
    trial = REPO / '.trial'
    trial.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='mac-live-', dir=trial))
    print('Trial', base, flush=True)
    root, expected = prepare(base)
    c.write(root / 'host-started.json', budget.clock_stamp())
    budget.transition(root, 'advance', 'macOS live external Worker acceptance')
    print('Submitting W005', MODEL, flush=True)
    native.execute_native(root, 5)
    record = execution.record(root, 5)
    outcome = c.native_outcome(record)
    if outcome.get('returncode') != 0 or outcome.get('stop_reason') or not outcome.get('native_started'):
        raise RuntimeError('W005 did not complete a native turn')
    if (outcome.get('shared_inputs', {}).get('enforcement') != 'mac_codex_profile'
            or outcome.get('budget_notification', {}).get('status') != 'available'
            or not outcome.get('thread_id')):
        raise RuntimeError('Missing Worker sandbox, budget hooks or native thread receipt')
    print('PASS W005 native response and seal', flush=True)
    successor(root, expected, binary)
    print('PASS W005 calculation and W006 direct and historical reads', flush=True)


if __name__ == '__main__':
    main()
