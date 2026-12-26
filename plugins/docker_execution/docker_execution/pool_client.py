"""Host-only experiment admission for Harbor's optional batch scheduler."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import logging
import math
from pathlib import Path
import sqlite3
import time

from scidiscovery.research_loop import host_clock

_BINDING = "holdout-pool.json"
EXPERIMENT_ADMISSION_VERSION = 4
_LOCK_TIMEOUT_SECONDS = 2.0


def consume_environment(env):
    path = env.pop("SCIBRANCH_HOLDOUT_POOL", None)
    task = env.pop("SCIBRANCH_HOLDOUT_TASK", None)
    if path is None and task is None:
        return None
    if not path or not Path(path).is_absolute() or not task or not task.strip():
        raise ValueError("Holdout admission requires an absolute pool path and task name")
    return Path(path), task


def _connect(path):
    # Never create a replacement pool after a scheduler or filesystem failure.
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=_LOCK_TIMEOUT_SECONDS)


def register(private_root, container_id, path, task, *, memory_bytes, nano_cpus):
    """Bind once, before the host controller or any scientific role starts."""
    with closing(_connect(path)) as db, db:
        changed = db.execute("UPDATE tasks SET container_id=? WHERE name=? AND container_id IS NULL",
            (container_id, task))
        if changed.rowcount != 1:
            raise ValueError("Holdout task is unavailable or already bound")
        wait, memory, cpus = db.execute(
            "SELECT wait_seconds,memory_mb,cpus FROM tasks WHERE name=?", (task,)).fetchone()
        if memory_bytes != memory * 2**20 or nano_cpus != round(cpus * 10**9):
            raise ValueError("Actual work container limits differ from the holdout reservation")
        if type(wait) not in (int, float) or not 0 < wait < math.inf:
            raise ValueError("Holdout admission requires a finite positive check interval")
        db.execute("SELECT task,call_id,state,requested,granted,finished,client_seen,scheduler_seen FROM tickets LIMIT 0")
        binding = dict(instance=str(private_root / "instance"), container_id=container_id,
            database=str(path), task=task, wait_seconds=wait)
        with (private_root / _BINDING).open("x") as stream:
            json.dump(binding, stream)


class Admission:
    """One host adapter owns the grant through the first possible launch."""
    def __init__(self, config):
        self.config = config
        self.binding = None
        self.grant = None

    def _bind(self, instance):
        if self.binding is None:
            if instance is None:
                raise ValueError("Missing holdout instance")
            data = json.loads((instance.parent / _BINDING).read_text())
            if (not isinstance(data, dict) or data.get("instance") != str(instance)
                    or data.get("container_id") != self.config["container_id"]
                    or not isinstance(data.get("task"), str) or not data["task"]
                    or not isinstance(data.get("database"), str) or not Path(data["database"]).is_absolute()
                    or type(data.get("wait_seconds")) not in (int, float)
                    or not 0 < data["wait_seconds"] < math.inf):
                raise ValueError("Invalid holdout binding")
            self.binding = data
        return self.binding

    def _remaining(self, cutoff):
        remaining = math.inf if cutoff is None else cutoff - host_clock.boottime()
        if self.config.get("deadline_epoch") is not None:
            remaining = min(remaining, self.config["deadline_epoch"] - time.time())
        if "research_deadline" in self.config:
            remaining = min(remaining, self.config["research_deadline"]["at_boottime"] - host_clock.boottime())
        return remaining

    def _wait(self, db, call_id, requested, cancelled, cutoff):
        deadline = self.config.get("research_deadline")
        if deadline is not None and host_clock.boot_id() != deadline["boot_id"]:
            return "The original research deadline belongs to another host boot."
        interval = self.binding["wait_seconds"]
        renew = requested + interval
        key = (self.binding["task"], call_id)
        while True:
            if cancelled is not None and cancelled():
                return "The host cancelled this queued experiment."
            remaining = self._remaining(cutoff)
            if remaining <= 0:
                return "The research deadline expired during admission."
            row = db.execute("SELECT state,scheduler_seen FROM tickets WHERE task=? AND call_id=?", key).fetchone()
            if row and row[0] == "granted":
                # Enforce grant age in the claim itself, even if the scheduler
                # went away while this process was suspended.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    claimed = db.execute("UPDATE tickets SET state='running' "
                        "WHERE task=? AND call_id=? AND state='granted' AND granted>?",
                        (*key, time.monotonic() - 3 * interval))
                if cancelled is not None and cancelled():
                    return "The host cancelled this queued experiment."
                if self._remaining(cutoff) <= 0:
                    return "The research deadline expired during admission."
                if claimed.rowcount == 1:
                    return None
                return "The experiment admission grant expired."
            if row and row[0] == "meter_unavailable":
                return "Resource measurements remain unavailable for safe admission."
            if not row or row[0] != "queued":
                return "The scheduler withdrew this experiment request."
            now = time.monotonic()
            if now >= renew:
                if now - (row[1] if row[1] is not None else requested) >= 3 * interval:
                    return "The experiment scheduler stopped responding."
                with db:
                    db.execute("UPDATE tickets SET client_seen=? WHERE task=? AND call_id=? AND state='queued'",
                               (now, *key))
                renew = now + interval
            time.sleep(min(.1, remaining))

    @contextmanager
    def reserve(self, instance, call_id, *, cancelled=None, cutoff=None):
        queued = False
        try:
            try:
                binding = self._bind(instance)
                with closing(_connect(Path(binding["database"]))) as db:
                    requested = time.monotonic()
                    with db:
                        row = db.execute("INSERT INTO tickets(task,call_id,state,requested) "
                            "SELECT name,?,'queued',? FROM tasks WHERE name=? AND container_id=?",
                            (call_id, requested, binding["task"], binding["container_id"]))
                        if row.rowcount != 1:
                            raise ValueError("Holdout task lost its binding")
                    queued = True
                    note = self._wait(db, call_id, requested, cancelled, cutoff)
            except (OSError, ValueError, sqlite3.Error) as error:
                note = f"Experiment admission unavailable ({type(error).__name__})."
            if note is not None:
                yield dict(status="known_not_started", accepted=False, error="experiment_admission",
                    note=note + " No experiment was accepted or started.")
                return
            self.grant = call_id
            queued = False
            yield None
        finally:
            if queued or self.grant == call_id:
                self._release(call_id, "cancelled")
                self.grant = None

    def finished(self, call_id):
        self._release(call_id, "finished")

    def _release(self, call_id, state):
        try:
            if self.binding is None:
                # Recovery has the original accepted host configuration only.
                from scidiscovery.research_loop import experiment_client
                self._bind(experiment_client._configuration_root(self.config, allow_standalone=False))
            path = Path(self.binding["database"])
            try:
                with closing(_connect(path)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE tickets SET state=?, finished=? WHERE task=? AND call_id=? "
                        "AND (state='running' OR (state IN ('queued','granted') AND ?='cancelled'))",
                        (state, time.monotonic(), self.binding["task"], call_id, state))
            except sqlite3.OperationalError as error:
                # Python 3.10 exposes only the SQLite message.
                if (not getattr(error, "sqlite_errorname", "").startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
                        and str(error) not in ("database is locked", "database table is locked")):
                    raise
                # The scheduler can reconcile this exact release even if the
                # client exits now. A zero-byte marker is complete on creation.
                identity = [self.binding["task"], self.binding["container_id"], call_id]
                key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                (path.parent / "admission-releases" / f"{key}.{state}").touch(mode=0o600)
                logging.getLogger(__name__).warning("Deferred holdout release for %s (%s)", call_id, state)
        except (OSError, ValueError, sqlite3.Error) as error:
            # Task cleanup reconciles orphan grants. A pool outage cannot turn a
            # verified native terminal into an unknown scientific call.
            logging.getLogger(__name__).warning("Holdout release failed for %s (%s)", call_id, type(error).__name__)
