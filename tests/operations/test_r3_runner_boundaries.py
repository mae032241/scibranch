"""Small real local processes and files; no TCAD binary, installer, or SSH host."""
import json
import subprocess
import sys
import time

import pytest

from tcad_artifact import remote_runner_py36
from tests.operations.process_state import assert_stopped, pid_present
from tests.operations.tcad_policy_fixtures import policy_fields


# Solver and child have bounded lifetimes even if the worker fails.
FAKE_SOLVER = '''
from pathlib import Path
import os, signal, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(15)"])
Path("child.pid").write_text(str(child.pid))
mode = sys.argv[1]
if mode == "wall":
    Path("case-one.started").touch()
    time.sleep(0.6)
    Path("case-one.done").touch()
    Path("case-two.started").touch()
    time.sleep(0.8)
    Path("case-two.done").touch()
elif mode == "files":
    Path("first.bin").write_bytes(b"a" * 12000)
    Path("second.bin").write_bytes(b"b" * 12000)
    time.sleep(10)
elif mode == "stdout":
    os.write(1, b"log-data" * 4096)
    time.sleep(10)
elif mode == "parent_exit":
    Path("parent-done").touch()
'''


@pytest.mark.skipif(sys.platform != 'linux', reason='Remote worker requires Linux /proc boot and process identities')
@pytest.mark.parametrize("mode", ["wall", "files", "stdout", "parent_exit"])
def test_real_runner_enforces_shared_limits_and_reaps_children(tmp_path, mode):
    work = tmp_path / "work"
    work.mkdir()
    (work / "fake_solver.py").write_text(FAKE_SOLVER)
    fields = policy_fields()
    job = {
        "runner_policy": {**fields["runner"], "sample_interval_seconds": 0.02,
                          "terminate_grace_seconds": 0.1, "transfer_chunk_bytes": 1024},
        "archive_entries": [], "executable": sys.executable,
        "arguments": ["fake_solver.py", mode], "environment": {},
        "execution_purpose": "production", "expected_outputs": [],
        "limits": {"max_storage_bytes": 16384 if mode in {"files", "stdout"} else 131072,
                   "cpu_time_seconds": 5, "wall_time_seconds": 1 if mode == "wall" else 4,
                   "max_memory_bytes": 268435456, "max_output_bytes": 1048576},
    }
    (tmp_path / "runtime.json").write_text(json.dumps(job))
    command = [sys.executable, "-c",
        "import runpy,sys; raise SystemExit(runpy.run_path(sys.argv[1])['_run_worker']({},sys.argv[2]))",
        remote_runner_py36.__file__, str(tmp_path)]
    started = time.monotonic()
    completed = subprocess.run(command, capture_output=True, timeout=15)
    elapsed = time.monotonic() - started
    manifest = json.loads((tmp_path / "output_manifest.json").read_text())
    assert elapsed < 8, (elapsed, manifest)
    assert (tmp_path / "done").is_file() and not (tmp_path / "running").exists()
    assert manifest["resource_usage"]["accounting"] == "sampled_logical_files"
    assert manifest["resource_usage"]["hard_quota"] is False
    child_pid = int((work / "child.pid").read_text())
    solver_pid = int((tmp_path / "solver_pid").read_text())
    assert not pid_present(solver_pid)
    assert_stopped(child_pid)
    if mode == "parent_exit":
        assert completed.returncode == 0 and manifest["terminal_state"] == "succeeded", manifest
    else:
        assert completed.returncode == 124 and manifest["terminal_state"] == "failed", manifest
        expected = "wall_time_exceeded" if mode == "wall" else "total_storage_exceeded"
        assert manifest["error"] == expected, manifest
    if mode == "wall":
        assert (work / "case-one.done").exists() and (work / "case-two.started").exists()
        assert not (work / "case-two.done").exists(), "case two received a reset wall budget"
    elif mode in {"files", "stdout"}:
        usage = manifest["resource_usage"]
        assert usage["observed_storage_high_water_bytes"] > job["limits"]["max_storage_bytes"]
        assert usage["storage_overshoot_bytes"] > 0
        if mode == "files":
            assert all((work / name).stat().st_size < job["limits"]["max_storage_bytes"]
                       for name in ("first.bin", "second.bin")), "must exercise aggregate files, not one-file cap"
        else:
            assert (tmp_path / "worker.log").stat().st_size >= 32768


# These tests exercise real supervised child lifecycle and restart behavior.
pytestmark = pytest.mark.process_e2e
