"""Frozen entry point for fresh holdout batches using the rolling resource pool.

The preparation step copies this file and holdout_pool.py into a fresh run.
launch.py verifies the scheduler digest and sets ROOT before calling main().
The pinned one-case driver retains ownership of original claims and cleanup.
"""

import argparse
from contextlib import ExitStack
import fcntl
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess


ROOT = Path(__file__).resolve().parent


def binding(path):
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def freeze_scheduler(root, plan, *, work_memory_mb=None, elastic=None):
    """Bind the pool to a new prepared schedule, before its manifest is sealed."""
    pool_source = Path(__file__).with_name("holdout_pool.py")
    pool = load_module(binding(pool_source), "holdout_pool_freeze")
    if work_memory_mb is None:
        work_memory_mb = 20480 if elastic is not None else pool.WORK_MEMORY_MB
    admission = pool.admission_config(work_memory_mb=work_memory_mb)
    if elastic is not None:
        source = Path(__file__).with_name("pool_admission.py")
        controller = load_module(binding(source), "pool_policy")
        settings = controller.policy(**elastic)
        admission.update(work_slots=settings["work_slots"], elastic=settings)
        # Individual CPU limits and actual grant totals are still enforced.
        admission.pop("work_cpus")
    tasks = [task for wave in plan["waves"] for task in wave["tasks"]]
    if any(task.get("defer_verification") is not True for task in tasks):
        raise ValueError("Rolling work needs separate scoring on every case")
    pool_path = root / "holdout_pool.py"
    runner_path = root / "run_holdout_pool.py"
    shutil.copyfile(pool_source, pool_path)
    shutil.copyfile(Path(__file__), runner_path)
    if elastic is not None:
        for name in ("pool_admission", "pool_metrics"):
            target = root / (name + ".py")
            shutil.copyfile(Path(__file__).with_name(target.name), target)
            plan[name] = binding(target)
    plan["single_case_driver"] = plan["scheduler"]
    plan["scheduler"] = binding(runner_path)
    plan["pool_module"] = binding(pool_path)
    for key in ("waves", "disjoint_waves", "scoring", "require_cleanup_between_waves"):
        plan.pop(key, None)
    plan["tasks"] = tasks
    plan["admission"] = admission


def load_module(entry, name):
    path = Path(entry["path"])
    if binding(path) != entry:
        raise ValueError(f"Changed scheduler component: {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resource_tasks(plan, driver, environment):
    for key in ("original_manifest", "image_manifest"):
        entry = plan[key]
        if driver.digest(Path(entry["path"])) != entry["sha256"]:
            raise ValueError(f"Changed preparation record: {entry['path']}")
    images = [task[key] for task in plan["tasks"] for key in ("environment_id", "verifier_id")]
    if driver.docker("image", "inspect", "--format", "{{.Id}}", *images) != images:
        raise ValueError("Docker image IDs differ from the prepared schedule")
    daemon = json.loads(driver.docker("info", "--format", "{{json .}}")[0])
    if (daemon.get("MemoryLimit") is not True
            or not any(daemon.get(key) is True for key in ("CpuCfsQuota", "CPUCfsQuota"))):
        raise ValueError("Docker cannot enforce the work pool CPU and memory limits")
    host_cpus, host_memory_mb = daemon["NCPU"], daemon["MemTotal"] // 2**20
    score_capacity = host_memory_mb - plan["admission"].get("elastic", {}).get("reserve_mb", 0)
    tasks = []
    for task in plan["tasks"]:
        data = subprocess.check_output(driver.run_command(plan["runtime"], task, ("--plan",)),
                                       env=environment, timeout=90)
        job, = json.loads(data)["jobs"]
        if "elastic" in plan["admission"] and job.get("experiment_admission") != 4:
            raise ValueError("Elastic mode needs a framework batch with experiment admission")
        roles = job["role_resources"]
        if (job["case"] != task["task"] or job["trial_name"] != task["trial_name"]
                or job["max_seconds"] != task["research_seconds"]
                or job["verifier_seconds"] != task["verifier_seconds"]
                or job["config"]["verifier"]["disable"] is not True
                or job.get("forbid_work_probe") is not True
                or list(roles) != task["sessions"]):
            raise ValueError(f"Case differs from the prepared schedule: {task['task']}")
        work, verifier = roles.values()
        # Bounded execution is available only when the pinned runtime and host
        # support it. Other verifiers must run alone.
        bounded = job.get("overlap_score_resources") or None
        if bounded and (daemon.get("SwapLimit") is not True
                        or bounded["cpus"] > host_cpus or bounded["memory_mb"] > score_capacity):
            bounded = None
        if "elastic" in plan["admission"]:
            task = dict(task, score_receipt=str(Path(job["case_root"]) / "score/score-receipt.json"))
        tasks.append(dict(task, environment=work, verifier=bounded or verifier,
                          bounded_score=bounded is not None))
    return tasks, host_cpus, host_memory_mb, daemon["ID"]


def claim_daemon(stack, identity):
    # Different run directories have independent ledgers. Serialize local
    # launchers for the same user and Docker daemon through child cleanup.
    key = hashlib.sha256(identity.encode()).hexdigest()
    path = Path("/tmp") / f"scibranch-pool-{os.getuid()}-{key}.lock"
    fd = os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError("Holdout daemon lock must be a regular file owned by this user")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError("Another local holdout pool owns this Docker daemon") from None
    return fd


def main():
    with ExitStack() as stack:
        return _run(stack)


def _run(stack):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--check", action="store_true")
    options = parser.parse_args()
    plan = json.loads((ROOT / "schedule.json").read_bytes())
    if options.plan:
        print(json.dumps(plan, indent=2))
        return 0
    pool = load_module(plan["pool_module"], "holdout_pool")
    admission = plan["admission"]
    if not isinstance(admission, dict):
        raise ValueError("Invalid frozen admission configuration")
    expected = pool.admission_config(work_memory_mb=admission.get("work_memory_mb"))
    settings = admission.get("elastic")
    if "elastic" in admission:
        controller = load_module(plan["pool_admission"], "pool_admission")
        controller.validate_policy(settings)
        metrics = load_module(plan["pool_metrics"], "pool_metrics")
        expected.update(work_slots=settings["work_slots"], elastic=settings)
        expected.pop("work_cpus")
    if admission != expected:
        raise ValueError("Frozen admission limits differ from the supported pool configuration")
    work_memory_mb = admission["work_memory_mb"]
    driver = load_module(plan["single_case_driver"], "holdout_case_driver")
    driver.ROOT = ROOT
    runtime = plan["runtime"]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(runtime["pythonpath"]), PYTHONDONTWRITEBYTECODE="1")
    for key in ("SCIBRANCH_HOLDOUT_POOL", "SCIBRANCH_HOLDOUT_TASK"):
        env.pop(key, None)
    tasks, cpus, memory, daemon_id = resource_tasks(plan, driver, env)
    if settings is not None:
        controller.validate_capacity(tasks, settings, memory)
    pool.validate_resources(tasks, cpus, memory, work_memory_mb=work_memory_mb)
    if options.check:
        print(json.dumps({"admission": plan["admission"], "checked": len(tasks),
                          "overlap_eligible": [t["task"] for t in tasks
                                               if pool.score_may_overlap(t)]}))
        return 0
    claim_fd = claim_daemon(stack, daemon_id)
    subprocess.run(driver.run_command(runtime, tasks[0], ("--check",)), env=env, check=True, timeout=120)
    driver.require_idle(tasks)
    with (ROOT / "launch.json").open("x") as stream:
        json.dump(dict(claimed_at=datetime.now(timezone.utc).isoformat(),
                       schedule_sha256=driver.digest(ROOT / "schedule.json"), task_count=len(tasks)), stream)

    gate = None
    if settings is not None:
        gate = controller.Admission(ROOT, tasks, settings, metrics.Meter(tasks), cpus, memory)

    def start(task, phase):
        flags = []
        if phase == "score":
            flags = ["--score", "--case", task["task"]]
            if task["bounded_score"]:
                flags.append("--bounded-score")
        child_env = env
        if gate is not None and phase == "work":
            child_env = dict(env, SCIBRANCH_HOLDOUT_POOL=str(gate.path),
                             SCIBRANCH_HOLDOUT_TASK=task["task"])
        with (ROOT / task["batch_config"]).with_name(phase + ".log").open("a") as output:
            return subprocess.Popen(driver.run_command(runtime, task, flags), env=child_env, stdout=output,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, pass_fds=(claim_fd,))

    def work_done(task, code):
        driver.require_idle([task])
        return dict(returncode=code, status=driver.work_status(task))

    def score_done(task, code):
        state = driver.score_state(task, code)
        if state["status"] == "graded":
            driver.clean_replay_copy(task)
            state["replay_copy_cleanup_confirmed"] = True
        return state

    try:
        return pool.run_pool(tasks, start=start, work_done=work_done, score_done=score_done,
                             publish=lambda progress: driver.write_json(ROOT / "progress.json", progress),
                             host_cpus=cpus, host_memory_mb=memory, work_memory_mb=work_memory_mb,
                             admission=gate)
    finally:
        if gate is not None:
            gate.close()


def interrupt(_signum, _frame):
    raise KeyboardInterrupt
