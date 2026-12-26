"""Resource-bounded admission for one-shot holdout work and scoring processes.

The caller owns process construction, result interpretation, and verification
that each completed process has released its containers and other resources.
Completion callbacks must finish that verification before returning.
"""

from copy import deepcopy
import math
from numbers import Real
import time


MAX_WORK = 3
WORK_CPUS = 12
WORK_MEMORY_MB = 12288
LIGHT_SCORE_CPUS = 4
LIGHT_SCORE_MEMORY_MB = 4096


def _positive(value, label, *, optional=False):
    if value is None and optional:
        return None
    if (isinstance(value, bool) or not isinstance(value, Real)
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{label} must be a finite positive number")
    return value


def admission_config(*, work_memory_mb=WORK_MEMORY_MB):
    """Return the supported pool limits with a per-run work memory cap."""
    work_memory_mb = _positive(work_memory_mb, "work pool memory_mb")
    return dict(work_slots=MAX_WORK, work_cpus=WORK_CPUS, work_memory_mb=work_memory_mb,
                score_slots=1, overlap_score_cpus=LIGHT_SCORE_CPUS,
                overlap_score_memory_mb=LIGHT_SCORE_MEMORY_MB)


def _resources(task, field, *, optional=False):
    value = task.get(field)
    if value is None and optional:
        return None, None
    if not isinstance(value, dict):
        raise ValueError(f"{task['task']} {field} resources must be a mapping")
    return (
        _positive(value.get("cpus"), f"{task['task']} {field} cpus", optional=optional),
        _positive(value.get("memory_mb"), f"{task['task']} {field} memory_mb",
                  optional=optional),
    )


def validate_resources(tasks, host_cpus, host_memory_mb, *, work_memory_mb=WORK_MEMORY_MB):
    """Reject invalid or individually impossible requests before any launch.

    Unknown verifier dimensions reserve the ordinary scoring slot's resources.
    """
    work_memory_mb = admission_config(work_memory_mb=work_memory_mb)["work_memory_mb"]
    host_cpus = _positive(host_cpus, "host cpus")
    host_memory_mb = _positive(host_memory_mb, "host memory_mb")
    names = set()
    for task in tasks:
        name = task.get("task")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("Tasks must have unique, nonempty string names")
        names.add(name)
        cpus, memory = _resources(task, "environment")
        if cpus > min(WORK_CPUS, host_cpus) or memory > min(work_memory_mb, host_memory_mb):
            raise ValueError(f"Work resources exceed the available pool or host: {name}")
        cpus, memory = _resources(task, "verifier", optional=True)
        if ((cpus is not None and cpus > host_cpus)
                or (memory is not None and memory > host_memory_mb)):
            raise ValueError(f"Verifier resources exceed the available host: {name}")


def score_may_overlap(task):
    """Only a confirmed bounded score can share the host with work."""
    if not task.get("bounded_score"):
        return False
    cpus, memory = _resources(task, "verifier", optional=True)
    return (cpus is not None and cpus <= LIGHT_SCORE_CPUS
            and memory is not None and memory <= LIGHT_SCORE_MEMORY_MB)


def _completed_result(callback, task, code):
    result = callback(task, code)
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        raise ValueError(f"Completion callback must return a status for {task['task']}")
    return deepcopy(result)


def _stop_children(processes):
    # Attempt every terminate before waiting, even if one child is broken.
    for process in processes:
        try:
            running = process.poll() is None
        except Exception:
            running = True
        if running:
            try:
                process.terminate()
            except Exception:
                pass
    for process in processes:
        try:
            process.wait()
        except Exception:
            pass


def run_pool(tasks, *, start, work_done, score_done, publish,
             host_cpus, host_memory_mb, work_memory_mb=WORK_MEMORY_MB, sleep=time.sleep, admission=None):
    """Run each admitted phase once and publish isolated progress snapshots.

    ``start(task, phase)`` returns a process with poll/terminate/wait methods.
    ``work_done`` and ``score_done`` receive the task and exit code after wait,
    and return a result dictionary containing ``status``. They must verify
    cleanup before returning; raising aborts admission and reaps all children.
    """
    tasks = list(tasks)
    validate_resources(tasks, host_cpus, host_memory_mb, work_memory_mb=work_memory_mb)
    by_name = {task["task"]: task for task in tasks}
    work_resources = {name: _resources(task, "environment") for name, task in by_name.items()}
    score_resources = {}
    for name, task in by_name.items():
        cpus, memory = _resources(task, "verifier", optional=True)
        score_resources[name] = (
            cpus if cpus is not None else min(LIGHT_SCORE_CPUS, host_cpus),
            memory if memory is not None else min(LIGHT_SCORE_MEMORY_MB, host_memory_mb),
        )
    light_scores = {name for name, task in by_name.items() if score_may_overlap(task)}
    pending = list(by_name)
    ready = set()
    active_work = {}
    active_score = {}
    progress = {"phase": "work", "work": {}, "score": {}}

    def report(*, complete=False):
        progress["phase"] = (
            "complete" if complete else "work" if pending or active_work else "score"
        )
        progress["active_work"] = list(active_work)
        progress["active_score"] = next(iter(active_score), None)
        progress["pending_work"] = list(pending)
        progress["pending_score"] = [name for name in by_name if name in ready]
        publish(deepcopy(progress))

    def fits(name, phase):
        if admission is not None:
            return admission.can_start(name, phase)
        cpus, memory = (work_resources if phase == "work" else score_resources)[name]
        used_cpus, used_memory = usage()
        return used_cpus + cpus <= host_cpus and used_memory + memory <= host_memory_mb

    def usage():
        cpus = sum(work_resources[name][0] for name in active_work)
        memory = sum(work_resources[name][1] for name in active_work)
        for name in active_score:
            score_cpus, score_memory = score_resources[name]
            cpus += score_cpus
            memory += score_memory
        return cpus, memory

    try:
        report()
        # A completed child may still have a retirement awaiting commit.
        while (pending or ready or active_work or active_score
               or (admission is not None and admission.busy_since is not None)):
            changed = False
            for name, process in list(active_work.items()):
                code = process.poll()
                if code is None:
                    continue
                process.wait()
                del active_work[name]
                result = _completed_result(work_done, by_name[name], code)
                if admission is not None:
                    admission.retire(name)
                progress["work"][name] = result
                if result["status"] == "awaiting_verification":
                    ready.add(name)
                elif result["status"] == "graded":
                    progress["score"][name] = {
                        "status": "graded", "work_status": "graded", "scoring_skipped": True,
                    }
                else:
                    progress["score"][name] = {
                        "status": "not_admitted", "work_status": result["status"],
                    }
                report()
                changed = True
            for name, process in list(active_score.items()):
                code = process.poll()
                if code is None:
                    continue
                process.wait()
                del active_score[name]
                progress["score"][name] = _completed_result(score_done, by_name[name], code)
                report()
                changed = True

            if admission is not None:
                admission.tick(active_work, active_score, work_resources, score_resources)

            # Unbounded or oversized verifiers run alone after all work.
            if not active_score:
                light = [name for name in by_name if name in ready and name in light_scores]
                candidates = light
                if not candidates and not pending and not active_work:
                    candidates = [name for name in by_name if name in ready]
                for name in candidates:
                    if not fits(name, "score"):
                        continue
                    active_score[name] = start(by_name[name], "score")
                    ready.remove(name)
                    report()
                    changed = True
                    break

            # A fresh sample and exact container binding must precede each
            # additional elastic start, including a start after scoring.
            if admission is not None and changed:
                continue
            while pending and len(active_work) < (admission.slots if admission else MAX_WORK):
                work_cpus = sum(work_resources[name][0] for name in active_work)
                work_memory = sum(work_resources[name][1] for name in active_work)
                candidate = next((
                    name for name in pending
                    if (admission is not None or work_cpus + work_resources[name][0] <= WORK_CPUS)
                    and work_memory + work_resources[name][1] <= work_memory_mb
                    and fits(name, "work")
                ), None)
                if candidate is None:
                    break
                active_work[candidate] = start(by_name[candidate], "work")
                pending.remove(candidate)
                report()
                changed = True
                if admission is not None:
                    break
            if admission is not None:
                status = admission.status()
                if progress.get("resources") != status:
                    progress["resources"] = status
                    report()
            if not changed:
                sleep(0.1)
        if admission is not None:
            progress["resources"] = admission.status()
        report(complete=True)
        return int(
            any(result["status"] not in {"graded", "awaiting_verification"}
                for result in progress["work"].values())
            or any(result["status"] != "graded" for result in progress["score"].values())
        )
    finally:
        _stop_children([*active_work.values(), *active_score.values()])
