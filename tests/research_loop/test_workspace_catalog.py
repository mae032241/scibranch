"""Explicit UI navigation persistence and identity binding; no research effects."""
import json
from pathlib import Path
import stat

import pytest

from scidiscovery.research_loop import workspace_catalog as catalog


def test_catalog_retains_all_explicit_entries_and_refuses_identity_rebinding(tmp_path):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    for number in range(103):
        root = tmp_path / str(number)
        catalog.remember(workspace, 'instances', dict(root=str(root), goal_id=str(number)))
    rows = catalog.load(workspace, 'instances')
    assert len(rows) == 103
    assert stat.S_IMODE((workspace / '.scid-ui/instances.json').stat().st_mode) == 0o600
    first = rows[0]
    with pytest.raises(ValueError, match='identity changed'):
        catalog.remember(workspace, 'instances', dict(first, goal_id='replacement'))
    assert catalog.load(workspace, 'instances') == rows
    catalog.remember(workspace, 'instances', first, remove=True)
    assert catalog.load(workspace, 'instances') == rows[1:]


def test_catalog_rejects_unsupported_format_and_symlink_without_touching_target(tmp_path):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    directory = workspace / '.scid-ui'; directory.mkdir()
    path = directory / 'instances.json'
    path.write_text(json.dumps(dict(version=2, instances=[]))); path.chmod(0o600)
    with pytest.raises(ValueError, match='Unsupported'):
        catalog.load(workspace, 'instances')
    frozen = path.read_bytes()
    with pytest.raises(ValueError, match='Unsupported'):
        catalog.remember(workspace, 'instances', dict(root=str(tmp_path / 'known'), goal_id='one'))
    assert path.read_bytes() == frozen
    target = tmp_path / 'target.json'; path.rename(target); path.symlink_to(target)
    with pytest.raises(OSError):
        catalog.load(workspace, 'instances')
    assert target.read_bytes() == frozen


def test_catalog_updates_preserve_unrelated_bad_rows_for_ui_diagnostics(tmp_path):
    directory = tmp_path / '.scid-ui'; directory.mkdir()
    path = directory / 'instances.json'
    path.write_text(json.dumps(dict(version=1, instances=[dict(root='invalid')]))); path.chmod(0o600)
    good = dict(root=str(tmp_path / 'known'), goal_id='one')
    catalog.remember(tmp_path, 'instances', good)
    assert catalog.load(tmp_path, 'instances') == [dict(root='invalid'), good]


def settings_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / 'settings.json').write_text('{}')
    return path


def test_discovery_observes_only_supported_workspace_layouts(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    expected = {
        settings_directory(workspace / 'direct'),
        settings_directory(workspace / 'instance'),
        settings_directory(workspace / 'case' / 'instance'),
        settings_directory(workspace / 'trials' / 'trial-one' / 'agent/scidiscovery-host/instance'),
        settings_directory(workspace / 'case' / 'trials' / 'trial-two' / 'agent/scidiscovery-host/instance'),
        settings_directory(workspace / 'direct-trial' / 'agent/scidiscovery-host/instance'),
        settings_directory(workspace / 'agent/scidiscovery-host/instance'),
    }
    excluded = {
        settings_directory(workspace / 'arbitrary' / 'deeper' / 'instance'),
        settings_directory(workspace / '.trial/runtime_snapshots/copy/instance'),
        settings_directory(workspace / '.git/instance'),
        settings_directory(workspace / 'trials/.hidden/agent/scidiscovery-host/instance'),
    }
    allowed = {workspace, workspace / 'trials', workspace / 'case/trials'}
    observed = []
    original = catalog.os.scandir
    def scandir(path):
        assert Path(path) in allowed, f'Unrecognized directory enumeration: {path}'
        observed.append(Path(path))
        return original(path)
    monkeypatch.setattr(catalog.os, 'scandir', scandir)
    roots, errors = catalog.discover(workspace)
    assert set(roots) == expected and not (set(roots) & excluded)
    assert len(roots) == len(expected) and not errors
    assert set(observed) == allowed
    assert not (workspace / '.scid-ui').exists()


def test_discovery_rejects_symlink_components_and_settings_without_following_targets(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    outside = settings_directory(tmp_path / 'outside')
    (workspace / 'linked-child').symlink_to(outside, target_is_directory=True)
    (workspace / 'linked-case').mkdir()
    (workspace / 'linked-case/instance').symlink_to(outside, target_is_directory=True)
    (workspace / 'linked-settings').mkdir()
    (workspace / 'linked-settings/settings.json').symlink_to(outside / 'settings.json')
    (workspace / 'linked-trials').mkdir()
    (workspace / 'linked-trials/trials').symlink_to(outside, target_is_directory=True)
    (workspace / 'trials/trial').mkdir(parents=True)
    (workspace / 'trials/trial/agent').symlink_to(outside, target_is_directory=True)
    good = settings_directory(workspace / 'good')
    original = catalog.os.scandir
    def scandir(path):
        assert Path(path) in {workspace, workspace / 'trials'}
        return original(path)
    monkeypatch.setattr(catalog.os, 'scandir', scandir)
    roots, errors = catalog.discover(workspace)
    assert roots == [good] and not errors
    assert (outside / 'settings.json').read_text() == '{}'


def test_discovery_reports_finite_observation_truncation_with_partial_results(tmp_path):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    root = settings_directory(workspace / 'instance')
    settings_directory(workspace / 'later')
    roots, errors = catalog.discover(workspace, limit=4)
    assert roots == [root]
    assert len(errors) == 1 and 'truncated after 4 observations' in errors[0]
    assert 'incomplete' in errors[0]


def test_discovery_isolates_a_concrete_metadata_read_failure(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    good = settings_directory(workspace / 'good')
    blocked = settings_directory(workspace / 'blocked')
    original = Path.lstat
    def lstat(path, *args, **kwargs):
        if path == blocked / 'settings.json':
            raise PermissionError('fixture metadata denied')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'lstat', lstat)
    roots, errors = catalog.discover(workspace)
    assert roots == [good]
    assert len(errors) == 1 and 'PermissionError' in errors[0]
    assert str(blocked / 'settings.json') in errors[0] and 'fixture metadata denied' in errors[0]
