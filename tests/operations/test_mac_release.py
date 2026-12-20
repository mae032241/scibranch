"""Source checks for macOS packaging, without building or installing a wheel."""

import json
from pathlib import Path

import pytest

from scripts import build_git_release as release, installed_candidates


def test_retired_domain_plugin_is_not_installable(tmp_path):
    from deploy.plugin_selection import resolve_plugins
    root = Path(__file__).resolve().parents[2]
    assert 'plugins/cov_execution' not in release.SOURCE_TREES
    with pytest.raises(ValueError, match='unknown local plugin'):
        resolve_plugins(root, 'cov_execution')
    with pytest.raises(ValueError, match='candidate cohort'):
        installed_candidates.create_environment(root, tmp_path, cohort='cov')


def test_retired_entry_point_is_never_loaded(monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import experiments, skill_supply
    entry = SimpleNamespace(name='cov_execution', load=lambda: pytest.fail('loaded retired plugin'))
    registry = SimpleNamespace(select=lambda **kwargs: [entry])
    monkeypatch.setattr(experiments.importlib.metadata, 'entry_points', lambda: registry)
    with pytest.raises(experiments.UnsupportedExecution, match='retired'):
        experiments.registration('cov_execution:experiment')
    assert skill_supply._provider(entry, 'another.launcher') is None


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_offline_dependencies_follow_psutil_platform_marker(monkeypatch, tmp_path, platform):
    copied = []
    monkeypatch.setattr(installed_candidates.sys, "platform", platform)
    monkeypatch.setattr(installed_candidates, "_copy_runtime_distribution",
                        lambda name, destination: copied.append(name))
    installed_candidates._supply_runtime_dependencies(tmp_path)
    assert ("psutil" in copied) == (platform == "darwin")


def test_mac_acceptance_tools_ship_with_image_recipes(tmp_path):
    root = Path(__file__).resolve().parents[2]
    directory = Path("scripts/acceptance")
    lock = json.loads((root / directory / "mac_images.json").read_text())
    for name in (
        "mac_codex_handoff.py", "mac_colima.py", "mac_harbor.py",
        "mac_images.py", "mac_images.json", "mac_pi_probe.py", "mac_pi_worker.py",
        *lock["prepared_bases"].values(),
    ):
        relative = directory / name
        assert relative.as_posix() in release.TOOLS
        assert (root / relative).is_file()
        release._copy_path(root / relative, tmp_path / relative)
    release._scan_release(tmp_path)
    assert "docs/MAC_LINUX_PARITY_AUDIT.zh-CN.md" not in release.DOCUMENTS
    assert "docs/MAC_NATIVE_AGENT_PLAN.zh-CN.md" not in release.DOCUMENTS


def test_source_tree_copy_excludes_local_records(tmp_path):
    source = tmp_path / "tests"
    source.mkdir()
    for name in (".DS_Store", "AGENTS.md", ".coverage"):
        (source / name).write_bytes(b"private")
    (source / ".trial").mkdir()
    (source / ".trial" / "receipt.json").write_text("{}")
    (source / "fixture.json").write_bytes(b"{}\n")
    output = tmp_path / "output"
    release._copy_path(source, output)
    assert list(output.iterdir()) == [output / "fixture.json"]


@pytest.mark.parametrize("home", ["/Users/" + "local-person", "/Volumes/SSD/Users/" + "local.name/file"])
def test_release_scan_rejects_mac_home_paths(tmp_path, home):
    fixture = tmp_path / "fixture.txt"
    fixture.write_text(home)
    with pytest.raises(RuntimeError, match="machine-specific user home path: fixture.txt"):
        release._scan_release(tmp_path)
    fixture.write_text(""""/Users/user" '/Users/user' /Users/user/example C:/Users/run.py""")
    release._scan_release(tmp_path)
    fixture.write_text('"/Users/' + 'user.local"')
    with pytest.raises(RuntimeError, match='machine-specific user home path'):
        release._scan_release(tmp_path)
