"""Inspect a prepared Local command without invoking the Darwin sandbox."""
from pathlib import Path

import pytest

from scidiscovery.research_loop import contracts, execution, experiments, mac_command
from test_mac_local_command import local_case


@pytest.fixture
def alternate_python(local_case, tmp_path, monkeypatch):
    subject, accepted, _, _ = local_case
    target = tmp_path / 'installation/bin/python3'
    target.parent.mkdir(parents=True)
    target.touch(mode=0o700)
    launcher = tmp_path / 'launcher/python'
    launcher.parent.mkdir()
    launcher.symlink_to(target)
    subject.config['run_argv'][0] = accepted['command'][0] = str(launcher)
    accepted['native_attempt'] = dict(number=0)
    prefix = tmp_path / 'framework'
    prefix.mkdir()
    record = tmp_path / 'attempt'
    monkeypatch.setattr(execution, 'record', lambda root, step, number: record)
    contracts.write(record / 'native-execution-permissions.json', dict(
        native_attempt=accepted['native_attempt'], workspace=accepted['cwd'],
        experiment_python=dict(run_argv=subject.config['run_argv'], runtime_roots=[str(prefix)])))
    return subject.config, accepted, launcher, target


def test_selected_launcher_and_target_are_literal_reads(alternate_python):
    config, accepted, launcher, target = alternate_python
    argument = 'quoted $HOME; exit 1'
    accepted['command'].append(argument)
    argv, _, finish = mac_command.local_python(config, accepted, accepted['command'], accepted['cwd'])
    try:
        env = dict(item.split('=', 1) for item in argv[2:argv.index('/usr/bin/sandbox-exec')])
        scratch = Path(env['TMPDIR'])
        assert env['HOME'] == env['XDG_RUNTIME_DIR'] == str(scratch)
        assert scratch.stat().st_mode & 0o777 == 0o700
        assert env['PYTHONDONTWRITEBYTECODE'] == '1'
        profile = argv[argv.index('-p') + 1]
        parameters = {Path(path): name for name, path in
                      (item[2:].split('=', 1) for item in argv if item.startswith('-D'))}
        for path in (launcher, target):
            literal = f'(literal (param "{parameters[path]}"))'
            assert any(line.startswith('(allow file-read* ') and literal in line
                       for line in profile.splitlines())
            for entry in (path, path.parent):
                assert f'(subpath (param "{parameters[entry]}"))' not in profile
        assert 'network-outbound' not in profile
        assert argv[argv.index('/bin/sh'):] == [
            '/bin/sh', '-c', 'umask 077; exec "$@"', 'scid-local', str(launcher),
            '-I', '-B', '-E', '-s', accepted['command'][2], argument]
        finish(None, False, False)
        assert scratch.exists()
    finally:
        finish(1, True, False)
    assert not scratch.parent.exists()


def test_selected_launcher_cannot_read_a_private_target(alternate_python, tmp_path):
    config, accepted, launcher, _ = alternate_python
    private = tmp_path / 'instance/private'
    private.touch(mode=0o700)
    launcher.unlink()
    launcher.symlink_to(private)
    with pytest.raises(experiments.UnsupportedExecution, match='overlaps private controls'):
        mac_command.local_python(config, accepted, accepted['command'], accepted['cwd'])


def test_view_cleanup_error_preserves_preparation_failure(local_case, monkeypatch):
    subject, accepted, _, _ = local_case
    accepted['command'][2] = '/wrong-script'
    remove = mac_command.shutil.rmtree

    def cleanup(view):
        remove(view)
        raise PermissionError('cleanup failed')

    monkeypatch.setattr(mac_command.shutil, 'rmtree', cleanup)
    with pytest.raises(experiments.IntegrityError, match='retained snapshot') as caught:
        mac_command.local_python(subject.config, accepted, accepted['command'], accepted['cwd'])
    assert isinstance(caught.value.__cause__, PermissionError)
