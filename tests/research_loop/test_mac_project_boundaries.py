"""macOS project and archive ownership, without invoking any native participant."""
from pathlib import Path
import os
import sys
from types import SimpleNamespace

import pytest

from scidiscovery.research_loop import instance_archive as archive, instance_delete as deletion
from scidiscovery.research_loop import mac_project, project_layout
from scidiscovery.research_loop.experiments import UnsupportedExecution


@pytest.fixture
def project(tmp_path, monkeypatch):
    base = tmp_path / 'base'
    base.mkdir()
    root = tmp_path / 'instance'
    work = root / 'project/nodes/001'
    work.mkdir(parents=True)
    monkeypatch.setattr(project_layout, 'verify_base', lambda *args, **kwargs: None)
    layout = dict(base_root=str(base), editable=[], scratch=['build'], outputs=[])
    return dict(root=root, work=work, job=dict(project=layout), native=dict(intent={}))


@pytest.mark.parametrize('failure', ['dangling', 'loop', 'parent'])
def test_invalid_untracked_project_entry_reports_unsupported(project, failure):
    layout = project['job']['project']
    child = Path(layout['base_root']) / 'untracked'
    if failure == 'parent':
        layout['scratch'] = ['untracked/build']
        child.write_text('not a directory')
    else:
        child.symlink_to(child.name if failure == 'loop' else 'missing')
    with pytest.raises(UnsupportedExecution, match='Project (link|overlay parent)') as error:
        list(mac_project.agent_entries(project, writable=False, context=None))
    assert isinstance(error.value.__cause__, (OSError, RuntimeError))


@pytest.mark.parametrize('reverse', [False, True])
def test_agent_project_rejects_data_volume_alias(project, reverse):
    base = Path(project['job']['project']['base_root'])
    alias = Path('/System/Volumes/Data') / base.relative_to('/')
    project['root'] = alias.parent if reverse else alias / 'instance'
    with pytest.raises(UnsupportedExecution, match='overlaps'):
        mac_project.agent_entries(project, writable=False, context=None)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin path aliases')
@pytest.mark.parametrize('protected', ['gate', 'cwd', 'anchor'])
@pytest.mark.parametrize('entry', ['instance', '.scid-delete-project-guard'])
def test_delete_rejects_protected_data_volume_alias(tmp_path, monkeypatch, protected, entry):
    target = tmp_path / 'instance'
    target.mkdir()
    alias = Path('/System/Volumes/Data') / tmp_path.relative_to('/') / entry / 'private'
    if protected == 'gate':
        monkeypatch.setattr(deletion.owner, '_gate_directory', lambda: alias)
    elif protected == 'cwd':
        monkeypatch.setattr(Path, 'cwd', lambda: alias)
    else:
        monkeypatch.setattr(deletion, '_check_mounts', lambda path: None)
        monkeypatch.setattr(deletion, '_verify_instance', lambda path, request: None)
        monkeypatch.setattr(deletion.owner, '_binding', lambda path: dict(anchor=str(alias)))
    monkeypatch.setattr(deletion, '_perform', lambda *args: pytest.fail('Unexpected retirement'))
    with pytest.raises(deletion.DeleteError, match='owner gates|owner anchor'):
        deletion.delete_instance(target, instance_id='test', settings_ref=dict(path=str(target / 'settings.json')),
                                 operation_id='project-guard')
    assert target.is_dir()


@pytest.mark.parametrize('phase', ['before-register', 'registered', 'published'])
def test_interrupted_scratch_publication_resumes_only_pinned_directory(project, monkeypatch, phase):
    work, root = project['work'], project['root']
    scratch = mac_project.scratch_root(work, 0)
    move = mac_project.atomic_files.rename_exclusive
    pinned = []

    def interrupt(stage, target):
        if target != scratch and phase == 'before-register':
            raise InterruptedError
        if target == scratch:
            pinned.append(stage.stat().st_ino)
            if phase == 'registered':
                raise InterruptedError
        move(stage, target)
        if target == scratch:
            raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(mac_project.atomic_files, 'rename_exclusive', interrupt)
        with pytest.raises(InterruptedError):
            mac_project.agent_entries(project, writable=False, context=None)
    assert scratch.exists() == (phase == 'published')
    list(mac_project.agent_entries(project, writable=False, context=None))
    assert mac_project.registered_scratch(root, work, scratch)
    if pinned:
        assert pinned == [scratch.stat().st_ino]


@pytest.mark.parametrize('legacy', [False, True])
def test_external_scratch_removal_refuses_replacement_but_allows_next_attempt(project, legacy):
    work, root = project['work'], project['root']
    scratch = mac_project.scratch_root(work, 0)
    if legacy:
        scratch.mkdir()
        pin = mac_project.views._binding(root, work).parent / (scratch.name + '.json')
        mac_project.atomic_files.publish_bytes(pin, mac_project.contracts.json_bytes(
            mac_project._scratch_identity(work, scratch)))
    else:
        mac_project.agent_entries(project, writable=False, context=None)
    assert mac_project.registered_scratch(root, work, scratch)
    scratch.rmdir()
    with pytest.raises(UnsupportedExecution, match='scratch directory is missing') as error:
        mac_project.agent_entries(project, writable=False, context=None)
    assert isinstance(error.value.__cause__, FileNotFoundError)
    assert not scratch.exists()
    project['native']['intent']['attempt'] = 1
    list(mac_project.agent_entries(project, writable=False, context=None))
    assert mac_project.registered_scratch(root, work, mac_project.scratch_root(work, 1))


@pytest.mark.parametrize('location', ['target', 'staging'])
def test_interrupted_scratch_registration_never_replaces_unowned_data(project, monkeypatch, location):
    work = project['work']
    scratch = mac_project.scratch_root(work, 0)
    move = mac_project.atomic_files.rename_exclusive
    staged = []

    def interrupt(stage, target):
        if target == scratch:
            staged.append(stage)
            raise InterruptedError
        move(stage, target)

    with monkeypatch.context() as patch:
        patch.setattr(mac_project.atomic_files, 'rename_exclusive', interrupt)
        with pytest.raises(InterruptedError):
            mac_project.agent_entries(project, writable=False, context=None)
    if location == 'target':
        scratch.mkdir()
    original = (scratch if location == 'target' else staged[0]) / 'original'
    original.write_text('preserve')
    with pytest.raises(UnsupportedExecution, match='scratch directory changed'):
        mac_project.agent_entries(project, writable=False, context=None)
    assert original.read_text() == 'preserve'


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin native scratch')
@pytest.mark.parametrize('state', ['registered', 'existing', 'replaced', 'unaccepted', 'wrong-attempt'])
def test_only_owned_project_scratch_is_excluded_from_archive(project, state):
    work, root = project['work'], project['root']
    scratch = mac_project.scratch_root(work, 0)
    if state == 'existing':
        scratch.mkdir()
        with pytest.raises(UnsupportedExecution, match='unregistered project scratch'):
            mac_project.agent_entries(project, writable=False, context=None)
        assert not mac_project.registered_scratch(root, work, scratch)
    else:
        for _ in range(2):
            list(mac_project.agent_entries(project, writable=False, context=None))
    rows = {'job/001': dict(role='W')}
    if state != 'unaccepted':
        rows['attempt/native-evidence:001'] = dict(step=1, intent=dict(attempt=int(state == 'wrong-attempt')))
    head = SimpleNamespace(row=rows.get)
    if state == 'replaced':
        scratch.rename(root.parent / 'prior')
        scratch.mkdir()
        with pytest.raises(archive.files.ArchiveError, match='scratch registration'):
            list(archive._inventory(root, head=head))
        return
    if state == 'registered':
        (scratch / 'alias').symlink_to(root)
        os.mkfifo(scratch / 'pipe')
    preserved = scratch / 'ordinary'
    preserved.write_text('preserve')
    inventory = {root / row['path']: row for row in archive._inventory(root, head=head)}
    if state == 'registered':
        assert inventory[scratch]['reason'] == 'verified_project_attempt_scratch'
        assert preserved not in inventory
    else:
        assert inventory[preserved]['kind'] == 'file'
    assert preserved.read_text() == 'preserve'
