"""Editable task copies and the shell boundary before a managed submission."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

from scidiscovery.research_loop import experiment_client, shared_input_views, work_copy
from scidiscovery.research_loop import worker_execution_bridge as bridge


@pytest.fixture
def task(tmp_path):
    work = tmp_path / 'task with spaces'
    (work / 'code').mkdir(parents=True)
    (work / 'inputs').mkdir()
    sealed = work / 'inputs/run.py'
    sealed.write_bytes(b'print("sealed")\n')
    sealed.chmod(0o444)
    return work


def test_copy_rejects_destination_aliases_and_special_files(task):
    sealed = task / 'inputs/run.py'
    (task / 'code/link').symlink_to(sealed)
    (task / 'code/dangling').symlink_to(task / 'absent')
    (task / 'code/alias').symlink_to(task / 'inputs')
    os.link(sealed, task / 'code/hardlink')
    os.mkfifo(task / 'code/pipe')
    (task / 'code/directory').mkdir()
    for target in ('code/link', 'code/dangling', 'code/alias/run.py', 'code/hardlink',
                   'code/pipe', 'code/directory', 'code/../inputs/run.py', 'inputs/run.py',
                   'work/retained-experiments/run.py', 'work/experiment/submit.json', 'work/.task-bin/exp'):
        with pytest.raises(ValueError):
            work_copy.copy_file(task, Path('inputs/run.py'), Path(target))
    assert sealed.read_bytes() == b'print("sealed")\n' and stat.S_IMODE(sealed.stat().st_mode) == 0o444
    assert (task / 'code/link').is_symlink() and (task / 'code/hardlink').samefile(sealed)
    assert (task / 'code/pipe').is_fifo() and not (task / 'absent').exists()


def test_copy_supports_binary_artifacts_and_executable_scratch_files(task):
    source = task / 'inputs/tool'
    source.write_bytes(b'\x00\xff')
    source.chmod(0o555)
    scratch = Path('work/copies/tool')
    work_copy.copy_file(task, Path('inputs/tool'), scratch)
    assert stat.S_IMODE((task / scratch).stat().st_mode) == 0o700
    with pytest.raises(ValueError, match='separate'):
        work_copy.copy_file(task, scratch, scratch)
    work_copy.copy_file(task, scratch, Path('artifacts/tool'))
    assert (task / 'artifacts/tool').read_bytes() == b'\x00\xff'


def test_copy_preserves_prior_draft_on_partial_write(task, monkeypatch):
    target = task / 'code/run.py'
    target.write_bytes(b'previous')
    target.chmod(0o444)

    def fail(original, draft):
        draft.write(original.read(4))
        raise OSError('interrupted transfer')

    monkeypatch.setattr(work_copy.shutil, 'copyfileobj', fail)
    with pytest.raises(OSError, match='interrupted transfer'):
        work_copy.copy_file(task, Path('inputs/run.py'), Path('code/run.py'))
    assert list(target.parent.iterdir()) == [target]
    assert target.read_bytes() == b'previous' and stat.S_IMODE(target.stat().st_mode) == 0o444


@pytest.fixture
def task_shell(task):
    directory = task / bridge.SUBMISSION_DIRECTORY
    directory.mkdir(parents=True)
    launcher = shared_input_views.prepare_experiment_launcher(task, [sys.executable, '-m',
        'scidiscovery.research_loop.worker_execution_bridge', '--submission-directory',
        str(directory), '--same-turn-wait', '--rpc-timeout-seconds=6', '--'])

    def run(preparation):
        return subprocess.run(['/bin/sh', '-c', preparation+' && exec exp run --mechanism example --script code/run.py'],
            cwd=task, env=dict(PATH=experiment_client.child_path(launcher)),
            capture_output=True, text=True, timeout=10)
    return run


@pytest.mark.process_e2e
@pytest.mark.parametrize('replace', [False, True])
def test_work_copy_edits_the_bytes_run_by_the_submitted_command(task, task_shell, replace):
    sealed = task / 'inputs/run.py'
    target = task / 'code/run.py'
    if replace:
        target.write_bytes(b'print("old")\n')
        target.chmod(0o444)
        previous = target.stat()
        # Darwin also exposes assigned inputs through read-only link views.
        (task / 'inputs/view.py').symlink_to(sealed)
    directory = task / bridge.SUBMISSION_DIRECTORY

    def host():
        # Exercise the real client with a test responder and a real interpreter.
        request = directory / 'submit.json'
        deadline = time.monotonic() + 6
        while not request.exists():
            if time.monotonic() >= deadline:
                pytest.fail('No experiment submission')
            time.sleep(.01)
        submission = json.loads(request.read_bytes())
        assert submission['arguments'] == ['run', '--mechanism', 'example', '--script', 'code/run.py']
        executed = subprocess.run([sys.executable, '-I', submission['arguments'][-1]], cwd=task,
                                  timeout=3, capture_output=True, check=True)
        bridge._publish(directory / 'response.json', bridge._encoded(dict(
            code=0, request=submission, submission_ref=submission['submission_ref'],
            result=dict(status='collected', call_id='test-call'))))
        return executed.stdout

    source = 'inputs/view.py' if replace else 'inputs/run.py'
    with ThreadPoolExecutor(max_workers=1) as pool:
        execution = pool.submit(host)
        result = task_shell(f"""work-copy {source} code/run.py && printf 'print("edited")\\n' >> code/run.py""")
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert execution.result() == b'sealed\nedited\n'
    assert not target.samefile(sealed)
    if replace:
        assert not os.path.samestat(previous, target.stat())
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert sealed.read_bytes() == b'print("sealed")\n' and stat.S_IMODE(sealed.stat().st_mode) == 0o444


@pytest.mark.process_e2e
def test_failed_copy_or_edit_stops_before_experiment_submission(task, task_shell):
    target = task / 'code/run.py'
    target.write_bytes(b'print("old")\n')
    target.chmod(0o444)
    directory = task / bridge.SUBMISSION_DIRECTORY
    result = task_shell('work-copy inputs/missing.py code/run.py')
    assert result.returncode != 0 and 'FileNotFoundError' in result.stderr
    assert target.read_bytes() == b'print("old")\n'
    assert not (directory / 'submit.json').exists()
    result = task_shell('work-copy inputs/run.py code/run.py && printf edit > code/run.py/nonfile')
    assert 'code/run.py/nonfile' in result.stderr
    assert result.returncode != 0 and target.read_bytes() == b'print("sealed")\n'
    assert not (directory / 'submit.json').exists()
