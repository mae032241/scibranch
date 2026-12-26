"""Deterministic admission tests for the local holdout process pool."""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path

import pytest


_MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts/acceptance/holdout_pool.py"
_SPEC = importlib.util.spec_from_file_location("_holdout_pool_under_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_POOL = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _POOL
_SPEC.loader.exec_module(_POOL)
run_pool = _POOL.run_pool


def task(name, *, cpus=1, memory_mb=1024, verifier=None):
    return {
        "task": name,
        "environment": {"cpus": cpus, "memory_mb": memory_mb},
        "verifier": verifier,
        "bounded_score": verifier is not None,
    }


def light_verifier(*, cpus=1, memory_mb=1024):
    return {"cpus": cpus, "memory_mb": memory_mb}


class FakeProcess:
    def __init__(self, harness, item, phase):
        self.harness = harness
        self.name = item["task"]
        self.phase = phase
        self.finish_at = harness.now + harness.durations.get((self.name, phase), 1)
        self.returncode = None
        self.waited = False
        self.terminated = False

    def poll(self):
        if self.returncode is None and self.harness.now >= self.finish_at:
            self.returncode = self.harness.exit_codes.get((self.name, self.phase), 0)
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15
        self.harness.events.append(("terminate", self.name, self.phase))

    def wait(self, timeout=None):
        assert self.poll() is not None, "wait must not block on a running child"
        self.waited = True
        self.harness.events.append(("wait", self.name, self.phase))
        return self.returncode


class Harness:
    def __init__(self, *, durations=None, exit_codes=None):
        self.now = 0.0
        self.durations = durations or {}
        self.exit_codes = exit_codes or {}
        self.events = []
        self.processes = []
        self.snapshots = []
        self.active_at_start = []
        self.completed = set()

    def start(self, item, phase):
        name = item["task"]
        assert not any(p.name == name and p.phase == phase for p in self.processes), (
            "each phase may be launched only once"
        )
        # A child whose exit was observed must be reaped before its replacement.
        assert all(p.waited for p in self.processes if p.poll() is not None)
        active = [(p.name, p.phase) for p in self.processes if p.poll() is None]
        self.active_at_start.append((name, phase, active))
        self.events.append(("start", name, phase))
        process = FakeProcess(self, item, phase)
        self.processes.append(process)
        return process

    def work_done(self, item, code):
        name = item["task"]
        assert self.process(name, "work").waited
        self.events.append(("work_done", name, code))
        self.completed.add((name, "work"))
        return {"task": name, "status": "awaiting_verification" if code == 0 else "failed"}

    def score_done(self, item, code):
        name = item["task"]
        assert self.process(name, "score").waited
        self.events.append(("score_done", name, code))
        self.completed.add((name, "score"))
        return {"task": name, "status": "graded" if code == 0 else "failed"}

    def publish(self, progress):
        self.snapshots.append((copy.deepcopy(progress), set(self.completed)))

    def sleep(self, seconds):
        self.now += max(seconds, 0.05)
        assert self.now < 1000, "pool did not make progress"

    def process(self, name, phase):
        return next(p for p in self.processes if (p.name, p.phase) == (name, phase))

    def run(self, tasks, *, host_cpus=16, host_memory_mb=16384, **overrides):
        callbacks = {
            "start": self.start,
            "work_done": self.work_done,
            "score_done": self.score_done,
            "publish": self.publish,
            "sleep": self.sleep,
        }
        callbacks.update(overrides)
        return run_pool(tasks, host_cpus=host_cpus, host_memory_mb=host_memory_mb, **callbacks)


@pytest.mark.parametrize(
    ("cpus", "memory_mb", "host_cpus", "host_memory_mb", "expected"),
    [
        (3, 1024, 8, 16384, 2),
        (1, 3072, 16, 8192, 2),
        (5, 1024, 32, 32768, 2),
        (1, 5120, 32, 32768, 2),
        (1, 1024, 16, 16384, 3),
    ],
)
def test_work_admission_respects_cpu_memory_and_three_child_limit(
    cpus, memory_mb, host_cpus, host_memory_mb, expected
):
    harness = Harness()
    tasks = [task(str(index), cpus=cpus, memory_mb=memory_mb) for index in range(6)]

    harness.run(tasks, host_cpus=host_cpus, host_memory_mb=host_memory_mb)

    peak = max(
        1 + sum(phase == "work" for _, phase in active)
        for _, started_phase, active in harness.active_at_start
        if started_phase == "work"
    )
    assert peak == expected
    assert len(harness.processes) == 2 * len(tasks)
    assert all(process.waited for process in harness.processes)


def test_pending_work_backfills_a_smaller_task_when_the_next_task_does_not_fit():
    harness = Harness()
    tasks = [task("large_a", memory_mb=8192), task("large_b", memory_mb=8192), task("small", memory_mb=4096)]

    harness.run(tasks, host_memory_mb=12288)

    work_starts = [(name, active) for name, phase, active in harness.active_at_start if phase == "work"]
    assert [name for name, _ in work_starts] == ["large_a", "small", "large_b"]
    assert ("large_a", "work") in work_starts[1][1]


def test_only_one_score_process_runs_at_a_time():
    harness = Harness(durations={(str(index), "score"): 2 for index in range(5)})
    tasks = [task(str(index), verifier=light_verifier()) for index in range(5)]

    harness.run(tasks)

    score_starts = [active for _, phase, active in harness.active_at_start if phase == "score"]
    assert len(score_starts) == len(tasks)
    assert all(not any(phase == "score" for _, phase in active) for active in score_starts)


def test_light_verifier_inclusive_resource_boundary_can_overlap_work():
    harness = Harness(durations={("long", "work"): 5})
    tasks = [task("boundary", verifier=light_verifier(cpus=4, memory_mb=4096)), task("long")]

    harness.run(tasks)

    active = next(active for name, phase, active in harness.active_at_start if (name, phase) == ("boundary", "score"))
    assert ("long", "work") in active


@pytest.mark.parametrize("verifier", [None, {}, {"cpus": 1}, {"memory_mb": 1024}])
def test_unspecified_verifier_resources_run_alone(verifier):
    harness = Harness(durations={("long", "work"): 5})
    ordinary = task("ordinary", verifier=verifier)
    assert not _POOL.score_may_overlap(ordinary)

    harness.run([ordinary, task("long")])

    score_starts = [(name, active) for name, phase, active in harness.active_at_start if phase == "score"]
    assert score_starts == [("ordinary", []), ("long", [])]


@pytest.mark.parametrize(
    "verifier",
    [{"cpus": 5}, {"memory_mb": 4097}, light_verifier(cpus=5), light_verifier(memory_mb=4097)],
)
def test_explicitly_oversized_verifiers_wait_for_all_work_and_ordinary_scores(verifier):
    harness = Harness(durations={("long", "work"): 5})
    deferred = task("deferred", verifier=verifier)
    assert not _POOL.score_may_overlap(deferred)

    harness.run([deferred, task("long", verifier=light_verifier())])

    score_order = [name for name, phase, _ in harness.active_at_start if phase == "score"]
    assert score_order == ["long", "deferred"]
    deferred_active = next(active for name, phase, active in harness.active_at_start if (name, phase) == ("deferred", "score"))
    assert deferred_active == []


@pytest.mark.parametrize(
    ("host_cpus", "host_memory_mb", "verifier"),
    [(4, 8192, light_verifier(cpus=2)), (8, 4096, light_verifier(memory_mb=2048))],
)
def test_light_score_must_fit_combined_host_resources(host_cpus, host_memory_mb, verifier):
    harness = Harness(durations={("long", "work"): 5})
    tasks = [
        task("short", verifier=verifier),
        task("long", cpus=3, memory_mb=3072),
    ]

    harness.run(tasks, host_cpus=host_cpus, host_memory_mb=host_memory_mb)

    active = next(
        active
        for name, phase, active in harness.active_at_start
        if (name, phase) == ("short", "score")
    )
    assert ("long", "work") not in active


@pytest.mark.parametrize(("host_memory_mb", "work_memory_mb"), [(6144, 3072), (2048, 1024)])
def test_unspecified_verifier_memory_reserves_capacity_and_can_run_alone(host_memory_mb, work_memory_mb):
    harness = Harness(durations={("long", "work"): 5})
    tasks = [task("short"), task("long", memory_mb=work_memory_mb)]

    assert harness.run(tasks, host_memory_mb=host_memory_mb) == 0

    active = next(active for name, phase, active in harness.active_at_start if (name, phase) == ("short", "score"))
    assert ("long", "work") not in active


def test_completed_task_is_published_before_the_longest_work_finishes():
    harness = Harness(durations={("long", "work"): 8})
    tasks = [task("short", verifier=light_verifier()), task("long")]

    harness.run(tasks)

    assert any(
        progress["score"].get("short", {}).get("status") == "graded"
        and ("short", "score") in completed
        and ("long", "work") not in completed
        for progress, completed in harness.snapshots
    )


def test_nonzero_work_is_reaped_and_does_not_launch_its_score():
    harness = Harness(exit_codes={("failed", "work"): 1})

    harness.run([task("failed"), task("success")])

    assert ("work_done", "failed", 1) in harness.events
    assert not any(p.name == "failed" and p.phase == "score" for p in harness.processes)
    assert all(p.waited for p in harness.processes)
    assert ("success", "score") in harness.completed


def test_callback_failure_cleans_up_running_children_before_propagating():
    harness = Harness(durations={("long", "work"): 10})

    def fail_work_done(item, code):
        harness.work_done(item, code)
        raise RuntimeError("cannot record completed work")

    with pytest.raises(RuntimeError, match="cannot record completed work"):
        harness.run([task("short"), task("long")], work_done=fail_work_done)

    assert harness.process("long", "work").terminated
    assert all(process.waited for process in harness.processes)
    assert not any(process.phase == "score" for process in harness.processes)


def test_start_failure_cleans_up_already_started_children():
    harness = Harness()

    def fail_second_start(item, phase):
        if item["task"] == "second":
            raise RuntimeError("child creation failed")
        return harness.start(item, phase)

    with pytest.raises(RuntimeError, match="child creation failed"):
        harness.run([task("first"), task("second")], start=fail_second_start)

    assert harness.process("first", "work").terminated
    assert harness.process("first", "work").waited


@pytest.mark.parametrize("resources", [{"cpus": 9, "memory_mb": 1024}, {"cpus": 1, "memory_mb": 8193}])
def test_oversized_work_is_rejected_before_any_child_starts(resources):
    harness = Harness()

    with pytest.raises(ValueError):
        harness.run([task("fits"), task("oversized", **resources)], host_cpus=8, host_memory_mb=8192)

    assert harness.processes == []


@pytest.mark.parametrize("work_memory_mb", [None, True, 0, -1, float("inf"), float("nan"), "16384"])
def test_invalid_work_memory_cap_is_rejected_before_any_child_starts(work_memory_mb):
    harness = Harness()

    with pytest.raises(ValueError, match="work pool memory_mb"):
        harness.run([task("fits")], work_memory_mb=work_memory_mb)

    assert harness.processes == []


def test_custom_work_memory_cap_controls_individual_and_combined_admission():
    oversized = task("large", memory_mb=14336)
    with pytest.raises(ValueError, match="Work resources exceed"):
        Harness().run([oversized], host_memory_mb=32768)
    assert Harness().run([oversized], host_memory_mb=32768, work_memory_mb=16384) == 0

    tasks = [task(str(index), memory_mb=8192) for index in range(3)]
    for cap, expected in [(12288, 1), (16384, 2)]:
        harness = Harness()
        assert harness.run(tasks, host_memory_mb=32768, work_memory_mb=cap) == 0
        peak = max(1 + sum(phase == "work" for _, phase in active)
                   for _, started_phase, active in harness.active_at_start
                   if started_phase == "work")
        assert peak == expected


def load_runner():
    path = _MODULE_PATH.with_name("run_holdout_pool.py")
    spec = importlib.util.spec_from_file_location("_holdout_runner_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("work_memory_mb", [12288, 16384])
def test_freeze_scheduler_records_selected_work_memory_cap(tmp_path, work_memory_mb):
    runner = load_runner()
    plan = {"waves": [{"tasks": [{"task": "case", "defer_verification": True}]}],
            "scheduler": {"path": "driver", "sha256": "original"}}

    if work_memory_mb == 12288:
        runner.freeze_scheduler(tmp_path, plan)
    else:
        runner.freeze_scheduler(tmp_path, plan, work_memory_mb=work_memory_mb)

    assert plan["admission"] == _POOL.admission_config(work_memory_mb=work_memory_mb)
    assert plan["single_case_driver"] == {"path": "driver", "sha256": "original"}
    assert plan["pool_module"] == runner.binding(tmp_path / "holdout_pool.py")
    assert plan["scheduler"] == runner.binding(tmp_path / "run_holdout_pool.py")


def test_freeze_scheduler_rejects_invalid_cap_before_mutation(tmp_path):
    runner = load_runner()
    plan = {"waves": [{"tasks": []}], "scheduler": {"path": "driver"}}
    original = copy.deepcopy(plan)

    with pytest.raises(ValueError, match="work pool memory_mb"):
        runner.freeze_scheduler(tmp_path, plan, work_memory_mb=0)

    assert plan == original
    assert not (tmp_path / "holdout_pool.py").exists()


@pytest.mark.parametrize("check_only", [True, False])
def test_runner_uses_frozen_cap_for_check_and_execution(tmp_path, monkeypatch, check_only):
    import json
    from types import SimpleNamespace

    runner = load_runner()
    plan = {"admission": _POOL.admission_config(work_memory_mb=16384),
            "pool_module": {"path": "pool"}, "single_case_driver": {"path": "driver"},
            "runtime": {"pythonpath": []}}
    (tmp_path / "schedule.json").write_text(json.dumps(plan))
    tasks = [task("large", memory_mb=14336)]
    calls = []
    driver = SimpleNamespace(
        run_command=lambda *args: ["ignored"], require_idle=lambda tasks: None,
        digest=lambda path: "digest",
    )

    def execute(items, **kwargs):
        calls.append((items, kwargs["work_memory_mb"]))
        return 0

    pool = SimpleNamespace(admission_config=_POOL.admission_config,
                           validate_resources=_POOL.validate_resources,
                           score_may_overlap=_POOL.score_may_overlap, run_pool=execute)
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "load_module", lambda entry, name: pool if name == "holdout_pool" else driver)
    monkeypatch.setattr(runner, "resource_tasks", lambda *args: (tasks, 16, 32768, str(tmp_path)))
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(sys, "argv", ["run_holdout_pool.py", *(["--check"] if check_only else [])])

    assert runner.main() == 0
    assert calls == ([] if check_only else [(tasks, 16384)])


def test_runner_rejects_inconsistent_frozen_admission_before_resource_checks(tmp_path, monkeypatch):
    import json

    runner = load_runner()
    admission = _POOL.admission_config(work_memory_mb=16384)
    admission["work_slots"] = 4
    (tmp_path / "schedule.json").write_text(json.dumps({"admission": admission, "pool_module": {}}))
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "load_module", lambda *args: _POOL)
    monkeypatch.setattr(sys, "argv", ["run_holdout_pool.py", "--check"])

    with pytest.raises(ValueError, match="Frozen admission limits differ"):
        runner.main()


def test_static_unbounded_score_waits_even_with_small_declared_main():
    harness = Harness(durations={("long", "work"): 5})
    short = dict(task("short", verifier=light_verifier()), bounded_score=False)
    assert harness.run([short, task("long")]) == 0
    assert ("short", "score", []) in harness.active_at_start


def test_two_schedules_cannot_claim_same_daemon_until_release(tmp_path):
    from contextlib import ExitStack

    runner = load_runner()
    with ExitStack() as first, ExitStack() as second:
        runner.claim_daemon(first, str(tmp_path))
        runner.claim_daemon(second, str(tmp_path) + '-other')
        with pytest.raises(RuntimeError, match="Another local holdout pool"):
            runner.claim_daemon(second, str(tmp_path))
        first.close()
        runner.claim_daemon(second, str(tmp_path))
