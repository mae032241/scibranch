"""Host and Compose samples without a Docker daemon or live host counters."""

from io import StringIO
import subprocess
from types import SimpleNamespace

import pytest

from scripts.acceptance import pool_metrics as metrics


WORK, SCORE, SIDE, OTHER = (x * 64 for x in "abcd")
TASKS = [dict(task=name, sessions=[name + "-work", name + "-score"]) for name in ("one", "two")]
DOCKER = ["docker", "--context", "test"]


def project(identity, session, service="main"):
    return f'{identity}\t"{session}"\t"{service}"\n'


@pytest.fixture
def docker(monkeypatch):
    calls = []
    results = {
        "ps": (project(WORK, "one-work") + project(SCORE, "two-score")
               + project(SIDE, "two-score", "egress") + project(OTHER, "one-work-more")
               + project("e" * 64, "two-work") + project("f" * 64, "one-score")),
        "stats": (f"{SCORE}\t2.1MiB / 4GiB\t50%\n{SIDE}\t512KiB / 3MiB\t25%\n"
                  f"{WORK}\t1.25GiB / 8GiB\t201.00%\n"),
        "exec": "MemAvailable:   4096000 kB\n",
    }

    def run(argv, *, stdin, stderr, text, timeout):
        assert argv[:3] == DOCKER
        assert stdin == stderr == subprocess.DEVNULL and text and 0 < timeout <= 4
        calls.append(argv[3:])
        result = results[argv[3]]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(metrics.subprocess, "check_output", run)
    monkeypatch.setattr(metrics, "sys", SimpleNamespace(platform="linux"))
    ticks = iter(["cpu 10 0 0 20 0 0 0 0 3 0", "cpu 15 0 0 30 5 0 0 0 6 0"])
    files = {"/proc/stat": SimpleNamespace(open=lambda: StringIO(next(ticks))),
             "/proc/meminfo": SimpleNamespace(read_text=lambda: "MemAvailable:  8192000 kB\n")}
    monkeypatch.setattr(metrics, "Path", files.__getitem__)
    return metrics.Meter(TASKS, docker_argv=DOCKER), results, calls


def test_exact_active_phase_main_ids_and_combined_score_services(docker):
    meter, _, calls = docker
    assert meter.sample([], []) == dict(host_available_mb=8000, vm_available_mb=None,
                                        containers={}, cpu_busy_fraction=None, errors=["cpu_warmup"])
    assert not calls
    assert meter.sample(["one"], ["two"]) == dict(
        host_available_mb=8000, vm_available_mb=4000, cpu_busy_fraction=0.25, errors=[],
        containers={"one": dict(id=WORK, memory_mb=1280, cpu=2.01),
                    "two": dict(id=SCORE, memory_mb=4, cpu=0.75)})
    ps, stats, read = calls
    assert "--no-trunc" in ps and "label=com.docker.compose.project" in ps
    assert stats[:4] == ["stats", "--no-stream", "--no-trunc", "--format"]
    assert stats[5:] == [WORK, SCORE, SIDE]
    assert read == ["exec", WORK, "/bin/cat", "/proc/meminfo"]


def test_ambiguous_missing_or_short_id_never_reaches_stats_or_exec(docker):
    meter, results, calls = docker
    results["ps"] = project(WORK, "one-work") + project(OTHER, "one-work") + project(SCORE[:12], "two-score")
    sample = meter.sample(["one"], ["two"])
    assert sample["containers"] == {} and sample["vm_available_mb"] is None
    assert sample["errors"] == ["main_ambiguous", "main_missing", "cpu_warmup"]
    assert len(calls) == 1


def test_partial_or_stopped_service_never_counts_as_zero(docker):
    meter, results, _ = docker
    results["stats"] = results["stats"].replace("512KiB / 3MiB", "0B / 0B")
    results["exec"] = "MemFree: 1024 kB"
    sample = meter.sample(["one"], ["two"])
    assert list(sample["containers"]) == ["one"]
    assert sample["vm_available_mb"] is None
    assert sample["errors"] == ["stats_invalid", "stats_incomplete", "vm_invalid", "cpu_warmup"]


def test_command_errors_redacted_and_no_stale_usage(docker):
    meter, results, _ = docker
    assert meter.sample(["one"], [])["containers"]
    results["stats"] = subprocess.TimeoutExpired("secret", 4)
    results["exec"] = subprocess.CalledProcessError(126, "secret", stderr="secret")
    sample = meter.sample(["one"], [])
    assert sample["containers"] == {} and sample["vm_available_mb"] is None
    assert sample["errors"] == ["stats_timeout", "vm_exit_126"]
    assert sample["host_available_mb"] == 8000


def test_darwin_pressure_and_mach_counters(monkeypatch):
    reports = iter(["System-wide memory free percentage: 25%\n", "unavailable"])
    ticks = iter([(2, 3, 4, 5), (3, 5, 7, 5)])

    def statistics(host, kind, counters, count):
        assert host == 10 and kind == 3
        counters[:] = next(ticks)
        return 0

    def read(argv, timeout):
        assert argv == ["/usr/bin/memory_pressure", "-Q"]
        return next(reports)

    monkeypatch.setattr(metrics, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(metrics, "_mach_host", lambda: (SimpleNamespace(host_statistics=statistics), 10))
    monkeypatch.setattr(metrics, "_physical_bytes", lambda: 24 * 2**30)
    monkeypatch.setattr(metrics, "_command", read)
    meter = metrics.Meter(TASKS)
    assert meter.sample([], [])["host_available_mb"] == 6144
    sample = meter.sample([], [])
    assert sample["host_available_mb"] is None and sample["errors"] == ["host_invalid"]
    assert sample["cpu_busy_fraction"] == 0.5


def test_invalid_score_metadata_keeps_work_measurements(docker, tmp_path):
    meter, _, _ = docker
    receipt = tmp_path / "score-receipt.json"
    meter.score_receipts["two"] = receipt
    receipt.write_text('{"case":"two","verifier_session":[]}')
    sample = meter.sample(["one"], ["two"])
    assert list(sample["containers"]) == ["one"]
    assert "score_receipt_invalid" in sample["errors"]


def test_score_regrade_uses_fresh_project_and_sidecar(docker, tmp_path):
    meter, results, calls = docker
    receipt = tmp_path / "score-receipt.json"
    meter.score_receipts["two"] = receipt
    assert not meter.sample([], ["two"])["containers"]
    assert not calls
    receipt.write_text('{"case":"two","verifier_session":"new-score"}')
    results["ps"] += project("f"*64, "new-score")
    results["stats"] += f'{"f"*64}\t10MiB / 4GiB\t50%\n'
    assert meter.sample([], ["two"])["containers"]["two"]["id"] == "f"*64


@pytest.mark.parametrize('side', ['', 'unexpected', 'harbor-docker-egress-control-sidecar'])
def test_bounded_score_needs_its_exact_sidecar(docker, side):
    meter, results, _ = docker
    meter.bounded_scores.add("two")
    results["ps"] = project(WORK, "one-work") + project(SCORE, "two-score")
    if side:
        results["ps"] += project(SIDE, "two-score", side)
    sample = meter.sample(["one"], ["two"])
    assert "one" in sample["containers"]
    if side == 'harbor-docker-egress-control-sidecar':
        assert sample["containers"]["two"]["memory_mb"] == 4
    else:
        assert "two" not in sample["containers"]
        assert "score_services_incomplete" in sample["errors"]
