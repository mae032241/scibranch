from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.install_transaction import (
    _verify_managed_directory,
    begin_transaction,
    mark_managed_directory,
    remove_transaction_target,
    rollback_transaction,
)


@pytest.mark.process_e2e
def test_primary_installer_has_valid_shell_syntax() -> None:
    project_root = Path(__file__).resolve().parents[2]
    completed = subprocess.run(
        ["bash", "-n", str(project_root / "deploy/install.sh")],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.fixture
def thin_shell(tmp_path: Path):
    deploy = Path(__file__).resolve().parents[2] / "deploy"
    environment = {
        **os.environ,
        "SCID_DEPLOY_MODE": "thin",
        "SCID_PYTHON": sys.executable,
        "SCID_INSTALL_ROOT": str(tmp_path / "install root"),
        "SCID_BACKUP_ROOT": str(tmp_path / "backups"),
        "SCID_BIN_ROOT": str(tmp_path / "commands"),
        "SCID_PLUGINS": "",
    }

    def run(body: str, **settings: str):
        return subprocess.run(
            ["/bin/bash", "-c", 'source "$1"\n' + body, "bash", str(deploy / "install.sh")],
            env={**environment, **settings},
            capture_output=True, text=True, timeout=30, check=False,
        )

    return run


@pytest.mark.process_e2e
@pytest.mark.parametrize("plugins", ["", "docker_execution,harbor_execution"])
def test_thin_system_bash_previews_only_selected_plugins(tmp_path, thin_shell, plugins):
    result = thin_shell("""
validate_base_python() { :; }
main --dry-run
if [[ -n "$PLUGIN_SPECIFICATION" ]]; then
    printf 'plugin=%s\\n' "${SELECTED_PLUGINS[@]}"
fi
printf 'distributions=%s\\n' "$SELECTED_PLUGIN_DISTRIBUTIONS"
""", SCID_PLUGINS=plugins)
    assert result.returncode == 0, result.stderr
    platform = 'macOS (Darwin)' if sys.platform == 'darwin' else 'Linux'
    assert f'Host platform: {platform}' in result.stdout.splitlines()
    expected = plugins.split(",") if plugins else []
    lines = [line for line in result.stdout.splitlines() if line.startswith("plugin=")]
    assert lines == [f"plugin={name}" for name in expected]
    distributions = ",".join("scidiscovery-" + name.replace("_", "-") for name in expected)
    assert result.stdout.endswith(f"distributions={distributions}\n")
    assert not list(tmp_path.iterdir())


@pytest.mark.process_e2e
def test_thin_installer_reports_unset_host_type(thin_shell):
    result = thin_shell("unset OSTYPE\nrequire_sources")
    assert result.returncode == 1
    assert "unsupported thin deployment host: unknown" in result.stderr


@pytest.mark.process_e2e
def test_thin_system_bash_reinstall_status_rejects_redirected_parent(tmp_path, thin_shell):
    parent = tmp_path / "redirect"
    parent.symlink_to(tmp_path, target_is_directory=True)
    body = 'exec "$BASH" "$SOURCE_ROOT/deploy/reinstall.sh" status'
    result = thin_shell(body)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("absent or owned by another configuration") == 3
    result = thin_shell(body, SCID_BIN_ROOT=str(parent / "commands"))
    assert result.returncode == 1
    assert "absolute and canonical" in result.stderr
    assert not (tmp_path / "commands").exists()


@pytest.mark.process_e2e
def test_thin_system_bash_owns_lock_until_shell_exit(thin_shell):
    result = thin_shell("""
mkdir "$CLI_ROOT"
thin_deployment_lock
# Keep the lock owner alive. Bash can exec the last command of -c in place,
# closing the only locked descriptor when the contender reopens fd 9.
"$BASH" "$SOURCE_ROOT/deploy/install.sh" uninstall
echo "unexpected concurrent uninstall"
""")
    assert result.returncode == 1
    assert "another thin deployment owns these command paths" in result.stderr
    result = thin_shell("main uninstall")
    assert result.returncode == 0, result.stderr


@pytest.mark.process_e2e
def test_thin_system_bash_publishes_exact_entry_only(tmp_path, thin_shell):
    result = thin_shell("""
mkdir "$CLI_ROOT" "$CLI_ROOT/scid" "$INSTALL_ROOT" "$INSTALL_ROOT/stage"
move_install_tree "$INSTALL_ROOT/stage" "$SITE_ROOT" publish
publish_thin_cli scid-research scidiscovery.research_loop.cli
publish_thin_cli scid scidiscovery.app_cli
""")
    assert result.returncode == 1
    assert "thin command appeared during publication: scid" in result.stderr
    assert (tmp_path / "install root/site").is_dir()
    commands = tmp_path / "commands"
    assert os.access(commands / "scid-research", os.X_OK)
    assert not list((commands / "scid").iterdir())
    assert not list(commands.glob(".thin-cli.*"))


@pytest.mark.process_e2e
def test_thin_system_bash_publication_preserves_competing_directory(tmp_path, thin_shell):
    result = thin_shell("""
PACKAGE_STAGE="$INSTALL_ROOT/new-site"
SKILL_STAGE="$INSTALL_ROOT/new-skills"
mkdir -p "$PACKAGE_STAGE" "$SKILL_STAGE"
validate_thin_targets() { mkdir "$SKILL_ROOT"; }
activate_packages
""")
    assert result.returncode != 0
    root = tmp_path / "install root"
    assert (root / "new-skills").is_dir()
    assert not list((root / "skills").iterdir())
    assert not (root / "site").exists()


@pytest.mark.process_e2e
def test_installer_rejects_removed_case_plugin_before_installation(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[2]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    completed = subprocess.run(
        [str(project_root / "deploy/install.sh"), "--dry-run"],
        cwd=project_root,
        env={**os.environ, "SCID_PLUGINS": "tcad_artifact,ingaas_fig4",
             "SCID_WORKSPACE": str(workspace), "SCID_PYTHON": sys.executable},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode != 0


def test_install_transaction_sqlite_snapshot_restore_remains_compatible(
    tmp_path: Path,
) -> None:
    existing = tmp_path / "database/existing.sqlite3"
    existing.parent.mkdir(parents=True)
    with sqlite3.connect(existing) as connection:
        connection.execute("CREATE TABLE records (value TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO records VALUES ('before')")
    missing = tmp_path / "database/missing.sqlite3"
    outside = tmp_path / "outside-launcher"
    outside.write_text("old launcher\n", encoding="utf-8")
    launcher = tmp_path / "bin/launcher"
    launcher.parent.mkdir()
    launcher.symlink_to(outside)
    missing_config = tmp_path / "config/new.json"
    transaction = tmp_path / "transaction"
    begin_transaction(
        transaction,
        targets=(("launcher", launcher), ("missing-config", missing_config)),
        databases=(("existing", existing), ("missing", missing)),
    )
    launcher.unlink()
    launcher.write_text("new launcher\n", encoding="utf-8")
    missing_config.parent.mkdir()
    missing_config.write_text("new config\n", encoding="utf-8")
    with sqlite3.connect(existing) as connection:
        connection.execute("INSERT INTO records VALUES ('after')")
    with sqlite3.connect(missing) as connection:
        connection.execute("CREATE TABLE records (value TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO records VALUES ('after')")
    for database in (existing, missing):
        for suffix in ("-wal", "-shm"):
            Path(str(database) + suffix).write_bytes(suffix.encode())

    rollback_transaction(transaction)

    with sqlite3.connect(existing) as connection:
        assert connection.execute("SELECT value FROM records").fetchall() == [("before",)]
    assert not missing.exists()
    assert launcher.is_symlink()
    assert launcher.read_text(encoding="utf-8") == "old launcher\n"
    assert not missing_config.exists()
    for database in (existing, missing):
        assert not Path(str(database) + "-wal").exists()
        assert not Path(str(database) + "-shm").exists()


def test_tcad_deployment_examples_declare_both_direct_solvers() -> None:
    project_root = Path(__file__).resolve().parents[2]
    for relative in (
        "plugins/tcad_artifact/config/remote-runner.example.json",
        "plugins/tcad_artifact/config/execution-policy.example.json",
    ):
        value = json.loads((project_root / relative).read_text(encoding="utf-8"))
        direct = {
            item["solver_kind"]: item
            for item in value["tools"]
            if item["solver_kind"] in {"sprocess", "sdevice"}
        }
        assert set(direct) == {"sprocess", "sdevice"}
        assert direct["sprocess"]["executable"].endswith("/sprocess")
        assert direct["sdevice"]["executable"].endswith("/sdevice")
        assert len({item["profile_id"] for item in direct.values()}) == 2
        assert all(item["release_evidence"] for item in direct.values())


@pytest.mark.process_e2e
def test_ssh_runner_installer_cleans_up_without_scope_error(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[2]
    bytecode_before = set((project_root / "plugins/tcad_artifact/tcad_artifact").rglob("remote_runner_py36*.pyc"))
    private_config = tmp_path / "private-runner.json"
    private_config.write_bytes(
        (
            project_root
            / "plugins/tcad_artifact/config/remote-runner.example.json"
        ).read_bytes()
    )
    private_value = json.loads(private_config.read_text(encoding="utf-8"))
    private_value["tools"][0]["executable"] = "/private/bin/sprocess"
    private_value["tools"][1]["executable"] = "/private/bin/sdevice"
    private_config.write_text(json.dumps(private_value), encoding="utf-8")
    remote_root = tmp_path / "remote/.scidiscovery"
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(
        f"""#!{sys.executable}
import os
import pathlib
import sys
import tarfile

root = pathlib.Path(os.environ["SCID_FAKE_REMOTE_ROOT"])
root.mkdir(parents=True)
assert sys.argv[1:-1] == [
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
    "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=unused-known-hosts",
    "-i", "unused-test-key", "-o", "HostKeyAlias=test-vm", "tcad@192.0.2.34",
]
assert "tar --warning=no-timestamp --no-same-owner" in sys.argv[-1]
members = []
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as archive:
    for member in archive:
        assert member.mtime == member.uid == member.gid == 0
        assert not member.uname and not member.gname and not member.pax_headers
        members.append((member.name, member.mode))
        archive.extract(member, root)
assert members == [
    ("bin", 0o750), ("bin/scidiscovery-tcad-ssh-runner", 0o750),
    ("config", 0o750), ("config/runner.json", 0o640),
]
print("fake SSH extraction: pass")
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o750)
    fake_vmrun = tmp_path / "vmrun"
    fake_vmrun.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'192.0.2.34\\r\\n')\n",
        encoding="utf-8",
    )
    fake_vmrun.chmod(0o750)
    environment = {
        **os.environ,
        "SCID_PROJECT_ROOT": str(project_root),
        "SCID_PYTHON": sys.executable,
        "SCID_SSH_EXE": str(fake_ssh),
        "SCID_SSH_DESTINATION": "",
        "SCID_SSH_IDENTITY": "unused-test-key",
        "SCID_SSH_DESTINATION_FALLBACK": "tcad@192.0.2.10",
        "SCID_VMRUN_EXE": str(fake_vmrun),
        "SCID_VMX_PATH": "fixture.vmx",
        "SCID_SSH_HOST_KEY_ALIAS": "test-vm",
        "SCID_SSH_KNOWN_HOSTS": "unused-known-hosts",
        "SCID_REMOTE_RUNNER_ROOT": str(remote_root),
        "SCID_REMOTE_RUNNER_CONFIG": str(private_config),
        "SCID_FAKE_REMOTE_ROOT": str(remote_root),
    }
    completed = subprocess.run(
        ["/bin/bash", str(project_root / "deploy/install_ssh_tcad_runner.sh"), "install"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    runner = remote_root / "bin/scidiscovery-tcad-ssh-runner"
    assert runner.is_file()
    assert runner.read_bytes().startswith(b"#!/usr/bin/env python3\n")
    assert runner.stat().st_mode & 0o111
    config = json.loads((remote_root / "config/runner.json").read_text())
    assert config["exchange_root"] == str(remote_root / "exchange")
    assert config["result_root"] == str(remote_root / "state/runs")
    assert set(
        (project_root / "plugins/tcad_artifact/tcad_artifact").rglob(
            "remote_runner_py36*.pyc"
        )
    ) == bytecode_before


@pytest.mark.process_e2e
def test_ssh_runner_install_requires_an_explicit_private_config(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).resolve().parents[2]
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_ssh.chmod(0o750)

    completed = subprocess.run(
        [str(project_root / "deploy/install_ssh_tcad_runner.sh"), "install"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            key: value
            for key, value in {
                **os.environ,
                "SCID_PROJECT_ROOT": str(project_root),
                "SCID_PYTHON": sys.executable,
                "SCID_SSH_EXE": str(fake_ssh),
                "SCID_SSH_DESTINATION": "tcad@192.0.2.34",
            }.items()
            if key != "SCID_REMOTE_RUNNER_CONFIG"
        },
        timeout=10,
        check=False,
    )

    assert completed.returncode == 66
    assert "SCID_REMOTE_RUNNER_CONFIG" in completed.stderr


@pytest.mark.process_e2e
def test_ssh_runner_install_rejects_an_unedited_example_copy(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).resolve().parents[2]
    private_config = tmp_path / "private-runner.json"
    private_config.write_bytes(
        (
            project_root
            / "plugins/tcad_artifact/config/remote-runner.example.json"
        ).read_bytes()
    )
    private_config.chmod(0o600)
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_ssh.chmod(0o750)

    completed = subprocess.run(
        [str(project_root / "deploy/install_ssh_tcad_runner.sh"), "install"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "SCID_PROJECT_ROOT": str(project_root),
            "SCID_PYTHON": sys.executable,
            "SCID_SSH_EXE": str(fake_ssh),
            "SCID_SSH_DESTINATION": "tcad@192.0.2.34",
            "SCID_REMOTE_RUNNER_CONFIG": str(private_config),
        },
        timeout=10,
        check=False,
    )

    assert completed.returncode != 0


@pytest.mark.process_e2e
def test_ssh_runner_code_upgrade_reuses_transport_and_preserves_config(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).resolve().parents[2]
    remote_root = tmp_path / "remote/scidiscovery-tcad"
    (remote_root / "bin").mkdir(parents=True)
    (remote_root / "config").mkdir()
    remote_runner = remote_root / "bin/scidiscovery-tcad-ssh-runner"
    remote_runner.write_bytes(b"#!/usr/bin/env python3\n# old runner\n")
    remote_runner.chmod(0o750)
    remote_config = remote_root / "config/runner.json"
    config_bytes = b'{"private":"must-remain-byte-identical"}\n'
    remote_config.write_bytes(config_bytes)

    resolver = tmp_path / "resolve-vm"
    resolver.write_text(
        f"#!{sys.executable}\nprint('192.0.2.34')\n",
        encoding="utf-8",
    )
    resolver.chmod(0o750)
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(
        f"""#!{sys.executable}
import os
import pathlib
import sys
import tarfile

root = pathlib.Path(os.environ["SCID_FAKE_REMOTE_ROOT"])
assert sys.argv[1:-1] == [
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes",
    "-p", "22", "-o", "HostKeyAlias=test-vm",
    "-o", "UserKnownHostsFile=" + str(root.parents[1] / "known hosts"), "tcad@192.0.2.34",
]
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as archive:
    names = []
    for member in archive:
        assert member.mtime == member.uid == member.gid == 0
        names.append(member.name)
        archive.extract(member, root)
    assert names == [
        "bin",
        "bin/scidiscovery-tcad-ssh-runner",
    ]
    assert all(not name.startswith("config") for name in names)
print("fake SSH code-only extraction: pass")
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o750)
    transport = tmp_path / "tcad-transport.json"
    transport.write_text(
        json.dumps(
            {
                "max_transfer_bytes": 1024 * 1024,
                "transfer_chunk_bytes": 65536,
                "ssh_executable": str(fake_ssh),
                "identity_file": None,
                "destination": "tcad@192.0.2.10",
                "destination_resolver": [str(resolver)],
                "port": 22,
                "host_key_alias": "test-vm",
                "known_hosts_file": str(tmp_path / "known hosts"),
                "remote_helper": str(remote_runner),
                "remote_config": str(remote_config),
                "remote_exchange_root": str(remote_root / "exchange"),
                "connect_timeout_seconds": 5,
                "operation_timeout_seconds": 30,
            }
        ),
        encoding="utf-8",
    )
    transport.chmod(0o640)

    completed = subprocess.run(
        [
            "/bin/bash",
            str(project_root / "deploy/install_ssh_tcad_runner.sh"),
            "upgrade-code",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "SCID_PROJECT_ROOT": str(project_root),
            "SCID_PYTHON": sys.executable,
            "SCID_TCAD_TRANSPORT_CONFIG": str(transport),
            "SCID_FAKE_REMOTE_ROOT": str(remote_root),
        },
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert remote_config.read_bytes() == config_bytes
    assert remote_runner.read_bytes() == (
        project_root
        / "plugins/tcad_artifact/tcad_artifact/remote_runner_py36.py"
    ).read_bytes()


@pytest.mark.process_e2e
@pytest.mark.parametrize("failure,expected_status", [
    ("exit", 37), ("timeout", 124), ("binding", 1),
    ("not-executable", 126), ("missing-interpreter", 127),
    ("SIGHUP", 129), ("SIGTERM", 143), ("SIGINT", 130),
    ("timeout_ESRCH", 124), ("SIGTERM_EPERM", 143),
])
def test_ssh_runner_failure_preserves_status_and_cleans_up(tmp_path, failure, expected_status):
    failure, _, cleanup_error = failure.partition("_")
    project_root = Path(__file__).resolve().parents[2]
    scratch = tmp_path / "temporary files"
    scratch.mkdir()
    fake_ssh = tmp_path / "ssh"
    environment = {}
    # An orphaned child would hold the captured output pipes open past the test timeout.
    script = "#!/bin/sh\necho ssh-called >&2\nexit 37\n"
    if failure == "timeout":
        script = "#!/bin/sh\necho ssh-called >&2\ntrap '' TERM\nsleep 15 &\nwait\n"
    elif failure == "missing-interpreter":
        script = f"#!{tmp_path}/missing-interpreter\n"
    elif failure.startswith("SIG"):
        script = "#!/bin/sh\nexec sleep 15\n"
    if failure.startswith("SIG") or cleanup_error:
        # Interrupt the supervisor after exec succeeds but before Popen returns.
        # A second interruption must not prevent the group from being killed.
        (tmp_path / "sitecustomize.py").write_text("""
import os
import signal
import subprocess
import sys

class InterruptOnLaunch(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.args[0] == os.environ["TEST_FAKE_SSH"] and os.environ["TEST_INTERRUPT"]:
            print("ssh-called", file=sys.stderr)
            os.kill(os.getpid(), getattr(signal, os.environ["TEST_INTERRUPT"]))

    def wait(self, timeout=None):
        result = super().wait(timeout)
        if self.args[0] == os.environ["TEST_FAKE_SSH"]:
            print("ssh-reaped", file=sys.stderr)
        return result

kill_group = os.killpg
def interrupt_cleanup(pid, signum):
    os.kill(os.getpid(), signal.SIGINT)
    kill_group(pid, signum)
    print("group-killed", file=sys.stderr)
    if os.environ["TEST_CLEANUP_ERROR"] == "ESRCH":
        raise ProcessLookupError
    if os.environ["TEST_CLEANUP_ERROR"] == "EPERM":
        raise PermissionError

subprocess.Popen = InterruptOnLaunch
os.killpg = interrupt_cleanup
""", encoding="utf-8")
        environment = {
            "PYTHONPATH": str(tmp_path),
            "TEST_FAKE_SSH": str(fake_ssh),
            "TEST_INTERRUPT": failure if failure.startswith("SIG") else "",
            "TEST_CLEANUP_ERROR": cleanup_error,
        }
    fake_ssh.write_text(script, encoding="utf-8")
    fake_ssh.chmod(0o640 if failure == "not-executable" else 0o750)
    transport = tmp_path / "transport.json"
    transport.write_text(json.dumps({
        "max_transfer_bytes": 1024 * 1024,
        "ssh_executable": str(fake_ssh),
        "destination": "tcad@192.0.2.10",
        "remote_helper": "/home/tcad/bin/scidiscovery-tcad-ssh-runner",
        "remote_config": "/home/tcad/config/runner.json",
        "remote_exchange_root": "/home/tcad/exchange",
        "operation_timeout_seconds": 1,
    }), encoding="utf-8")
    transport.chmod(0o666 if failure == "binding" else 0o640)
    completed = subprocess.run(
        ["/bin/bash", str(project_root / "deploy/install_ssh_tcad_runner.sh"), "upgrade-code"],
        env={
            **os.environ,
            **environment,
            "TMPDIR": str(scratch),
            "SCID_PROJECT_ROOT": str(project_root),
            "SCID_PYTHON": sys.executable,
            "SCID_TCAD_TRANSPORT_CONFIG": str(transport),
        },
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert completed.returncode == expected_status, completed.stderr
    started = failure not in {"binding", "not-executable", "missing-interpreter"}
    assert completed.stderr.count("ssh-called") == int(started)
    if failure.startswith("SIG") or cleanup_error:
        assert "group-killed" in completed.stderr
        assert "ssh-reaped" in completed.stderr
    if sys.platform == "darwin" and cleanup_error == "EPERM":
        assert "Cannot stop SSH group" not in completed.stderr
    if expected_status in (126, 127):
        assert "Cannot start SSH" in completed.stderr
    if failure == "binding":
        assert "must not be group/world writable" in completed.stderr
    if failure == "timeout":
        assert "timed out after 1s" in completed.stderr
    assert "unbound variable" not in completed.stderr
    assert not list(scratch.iterdir())


@pytest.mark.process_e2e
def test_ssh_runner_code_upgrade_rejects_mismatched_remote_binding(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).resolve().parents[2]
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_ssh.chmod(0o750)
    transport = tmp_path / "tcad-transport.json"
    transport.write_text(
        json.dumps(
            {
                "max_transfer_bytes": 1024 * 1024,
                "transfer_chunk_bytes": 65536,
                "ssh_executable": str(fake_ssh),
                "destination": "tcad@192.0.2.10",
                "remote_helper": "/home/tcad/scidiscovery-tcad/bin/scidiscovery-tcad-ssh-runner",
                "remote_config": "/home/tcad/other/config/runner.json",
                "remote_exchange_root": "/home/tcad/scidiscovery-tcad/exchange",
            }
        ),
        encoding="utf-8",
    )
    transport.chmod(0o640)

    completed = subprocess.run(
        [
            str(project_root / "deploy/install_ssh_tcad_runner.sh"),
            "upgrade-code",
            "--dry-run",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "SCID_PROJECT_ROOT": str(project_root),
            "SCID_PYTHON": sys.executable,
            "SCID_TCAD_TRANSPORT_CONFIG": str(transport),
        },
        timeout=10,
        check=False,
    )
    assert completed.returncode != 0


@pytest.mark.process_e2e
def test_ssh_runner_full_install_reuses_active_transport(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).resolve().parents[2]
    remote_root = tmp_path / "remote/scidiscovery-tcad"
    remote_root.mkdir(parents=True)
    resolver = tmp_path / "resolve-vm"
    resolver.write_text(
        f"#!{sys.executable}\nprint('192.0.2.44')\n",
        encoding="utf-8",
    )
    resolver.chmod(0o750)
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text(
        f"""#!{sys.executable}
import io
import os
import shlex
import subprocess
import sys
import tarfile

assert "tcad@192.0.2.44" in sys.argv
payload = sys.stdin.buffer.read()
assert payload[257:265] == b"ustar\\x0000"
with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as archive:
    names = archive.getnames()
assert names == [
    "bin",
    "bin/scidiscovery-tcad-ssh-runner",
    "config",
    "config/runner.json",
]
# Only the simulated Linux endpoint needs GNU tar and sha256sum.
remote = shlex.split(sys.argv[-1])
assert remote[:2] == ["bash", "-lc"]
assert "tar --warning=no-timestamp --no-same-owner" in remote[2]
if sys.platform == "darwin":
    remote = ["/bin/bash", "-c",
        'tar() {{ shift; /usr/bin/tar "$@"; }}\\n'
        'sha256sum() {{ /usr/bin/shasum -a 256 "$@"; }}\\n' + remote[2]]
completed = subprocess.run(
    remote,
    input=payload,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    check=False,
)
sys.stdout.buffer.write(completed.stdout)
sys.stderr.buffer.write(completed.stderr)
raise SystemExit(completed.returncode)
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o750)
    remote_runner = remote_root / "bin/scidiscovery-tcad-ssh-runner"
    remote_config = remote_root / "config/runner.json"
    transport = tmp_path / "tcad-transport.json"
    transport.write_text(
        json.dumps(
            {
                "max_transfer_bytes": 1024 * 1024,
                "transfer_chunk_bytes": 65536,
                "ssh_executable": str(fake_ssh),
                "destination": "tcad@192.0.2.10",
                "destination_resolver": [str(resolver)],
                "remote_helper": str(remote_runner),
                "remote_config": str(remote_config),
                "remote_exchange_root": str(remote_root / "exchange"),
            }
        ),
        encoding="utf-8",
    )
    transport.chmod(0o640)
    private_config = tmp_path / "private-runner.json"
    value = json.loads(
        (
            project_root
            / "plugins/tcad_artifact/config/remote-runner.example.json"
        ).read_text(encoding="utf-8")
    )
    fake_tools = tmp_path / "tools"
    fake_tools.mkdir()
    for item in value["tools"]:
        executable = fake_tools / item["solver_kind"]
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o750)
        item["executable"] = str(executable)
        item["environment"] = {}
    private_config.write_text(json.dumps(value), encoding="utf-8")
    private_config.chmod(0o600)

    completed = subprocess.run(
        [
            "/bin/bash",
            str(project_root / "deploy/install_ssh_tcad_runner.sh"),
            "install-from-transport",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "SCID_PROJECT_ROOT": str(project_root),
            "SCID_PYTHON": sys.executable,
            "SCID_TCAD_TRANSPORT_CONFIG": str(transport),
            "SCID_REMOTE_RUNNER_CONFIG": str(private_config),
            "SCID_FAKE_REMOTE_ROOT": str(remote_root),
        },
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    installed = json.loads(remote_config.read_text(encoding="utf-8"))
    assert installed["exchange_root"] == str(remote_root / "exchange")
    assert installed["state_root"] == str(remote_root / "state")
    assert installed["result_root"] == str(remote_root / "state/runs")
    assert {item["solver_kind"] for item in installed["tools"]} == {
        "sprocess",
        "sdevice",
    }


def test_deployment_sources_are_machine_neutral() -> None:
    project_root = Path(__file__).resolve().parents[2]
    paths = [
        project_root / "deploy/install.sh",
        project_root / "deploy/install_ssh_tcad_runner.sh",
        *sorted((project_root / "plugins/tcad_artifact/config").glob("*.json")),
    ]
    rendered = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    assert not re.search(
        r"\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
        r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b",
        rendered,
    )
    assert not re.search(
        r"(?:/home/(?!user(?:/|$)|tcad(?:/|$))[A-Za-z0-9._-]+/|"
        r"C:[/\\]Users[/\\](?!user(?:[/\\]|$))[A-Za-z0-9._-]+[/\\])",
        rendered,
        re.IGNORECASE,
    )
    assert 'SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"' in rendered
    install_script = (project_root / "deploy/install.sh").read_text(encoding="utf-8")
    assert "-name build" in install_script
    assert "pyproject.toml LICENSE README.md" in install_script
    assert '"$SOURCE_ROOT/pyproject.toml" "$SOURCE_ROOT/LICENSE" "$SOURCE_ROOT/README.md"' in install_script


@pytest.mark.parametrize("content", ["/home/" + "private-person/state",
                                       "192." + "168.1.1", "BEGIN " + "PRIVATE KEY"])
def test_release_scan_still_rejects_sensitive_test_fixtures(tmp_path, content):
    import runpy
    release = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/build_git_release.py"))
    path = tmp_path / "tests/fixtures/injected.txt"
    path.parent.mkdir(parents=True)
    path.write_text(content)
    with pytest.raises(RuntimeError, match="release scan failed"):
        release["_scan_release"](tmp_path)


def test_managed_directory_marker_names_owner_without_reading_scientific_contents(tmp_path,monkeypatch):
    target=tmp_path/"managed";target.mkdir()
    scientific=target/"data.csv";scientific.write_bytes(b"scientific original")
    nested=target/"skills";nested.mkdir();(nested/"SKILL.md").write_text("Exact selected Skill.")
    marker=target/".scidiscovery-managed.json"
    temporary=target/"..scidiscovery-managed.json.tmp"
    original_open=Path.open
    def open_selected(path,*args,**kwargs):
        assert path in (marker,temporary), "Must not read scientific originals or Skills"
        return original_open(path,*args,**kwargs)
    def no_scan(*args,**kwargs):
        pytest.fail("Ownership marker must not scan directory entries")
    monkeypatch.setattr(Path,"open",open_selected)
    monkeypatch.setattr(Path,"rglob",no_scan)
    monkeypatch.setattr(Path,"iterdir",no_scan)
    mark_managed_directory(target,name="selected-skills")
    _verify_managed_directory(target,name="selected-skills")
    assert json.loads(marker.read_bytes())==dict(manager="scidiscovery-install",name="selected-skills",schema_version=2)


@pytest.mark.parametrize("mutation",["manager","name","schema","extra","format"])
def test_managed_directory_rejects_changed_owner_marker(tmp_path,mutation):
    target=tmp_path/"managed";target.mkdir()
    mark_managed_directory(target,name="selected-skills")
    marker=target/".scidiscovery-managed.json"
    value=json.loads(marker.read_bytes())
    if mutation=="manager":value["manager"]="another-manager"
    elif mutation=="name":value["name"]="another-directory"
    elif mutation=="schema":value["schema_version"]=1
    elif mutation=="extra":value["content_sha256"]="retired-content-checksum"
    marker.write_bytes(json.dumps(value,sort_keys=True,separators=(",",":")).encode()+(b"\n" if mutation=="format" else b""))
    with pytest.raises(RuntimeError,match="ownership has changed"):
        _verify_managed_directory(target,name="selected-skills")


@pytest.mark.parametrize("operation",["mark","verify"])
@pytest.mark.parametrize("redirect",["root","marker"])
def test_managed_directory_rejects_symlink_root_or_marker(tmp_path,operation,redirect):
    actual=tmp_path/"actual";actual.mkdir()
    mark_managed_directory(actual,name="selected-skills")
    target=actual
    if redirect=="root":
        target=tmp_path/"linked";target.symlink_to(actual,target_is_directory=True)
    else:
        marker=actual/".scidiscovery-managed.json"
        external=tmp_path/"owner.json";marker.rename(external);marker.symlink_to(external)
    function=mark_managed_directory if operation=="mark" else _verify_managed_directory
    with pytest.raises(RuntimeError):function(target,name="selected-skills")


@pytest.mark.parametrize("mismatch",["name","path","owner"])
def test_managed_directory_removal_requires_exact_transaction_target_and_owner(tmp_path,mismatch):
    target=tmp_path/"managed";target.mkdir();(target/"data.csv").write_bytes(b"original")
    mark_managed_directory(target,name="selected-skills")
    transaction=tmp_path/"transaction"
    begin_transaction(transaction,targets=(("skills",target),))
    other=tmp_path/"other";other.mkdir();mark_managed_directory(other,name="selected-skills")
    with pytest.raises(RuntimeError):
        remove_transaction_target(transaction,name="different" if mismatch=="name" else "skills",
            path=other if mismatch=="path" else target,
            managed_directory_name="different-owner" if mismatch=="owner" else "selected-skills")
    assert target.is_dir() and (target/"data.csv").read_bytes()==b"original"
    assert other.is_dir()


def test_managed_directory_removal_uses_owner_marker_after_contents_change(tmp_path):
    target=tmp_path/"managed";target.mkdir();(target/"data.csv").write_bytes(b"original")
    mark_managed_directory(target,name="selected-skills")
    transaction=tmp_path/"transaction"
    begin_transaction(transaction,targets=(("skills",target),))
    (target/"data.csv").write_bytes(b"updated scientific bytes")
    remove_transaction_target(transaction,name="skills",path=target,managed_directory_name="selected-skills")
    assert not target.exists()
    rollback_transaction(transaction)
    assert (target/"data.csv").read_bytes()==b"original"
    _verify_managed_directory(target,name="selected-skills")


@pytest.mark.parametrize("symlink", [False, True])
def test_darwin_cli_transaction_preserves_original_group(tmp_path, monkeypatch, symlink):
    from deploy import install_transaction as transaction
    from types import SimpleNamespace
    target = tmp_path / "bin/scid"
    target.parent.mkdir()
    if symlink:
        target.symlink_to("original")
    else:
        target.write_text("original")
    backup = tmp_path / "private/backup"
    real_stat = Path.lstat
    def metadata(path):
        if path == target:
            return SimpleNamespace(st_uid=501, st_gid=0, st_mode=real_stat(path).st_mode)
        return real_stat(path)
    monkeypatch.setattr(transaction, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(transaction.os, "geteuid", lambda: 501)
    monkeypatch.setattr(transaction.os, "chown", lambda *a, **kw: pytest.fail("group is inherited"))
    begin_transaction(backup, targets=[("scid", target)])
    target.unlink()
    target.write_text("new")
    rollback_transaction(backup)
    assert (os.readlink(target) if symlink else target.read_text()) == "original"
