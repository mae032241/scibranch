"""Host-only experiment admission for Harbor's optional batch scheduler."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import logging
import math
from pathlib import Path
import sqlite3
import time

from scidiscovery.research_loop import host_clock

_BINDING = "holdout-pool.json"
EXPERIMENT_ADMISSION_VERSION = 1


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
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=.2)


def register(private_root, container_id, path, task):
    """Bind once, before the host controller or any scientific role starts."""
    with closing(_connect(path)) as db, db:
        changed = db.execute("UPDATE tasks SET container_id=? WHERE name=? AND container_id IS NULL",
            (container_id, task))
        if changed.rowcount != 1:
            raise ValueError("Holdout task is unavailable or already bound")
        wait, = db.execute("SELECT wait_seconds FROM tasks WHERE name=?", (task,)).fetchone()
        if type(wait) not in (int, float) or not 0 < wait < math.inf:
            raise ValueError("Holdout admission requires a finite positive wait")
        db.execute("SELECT task,call_id,state,requested,granted,finished FROM tickets LIMIT 0")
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

    def _remaining(self, end):
        remaining = end - time.monotonic()
        if self.config.get("deadline_epoch") is not None:
            remaining = min(remaining, self.config["deadline_epoch"] - time.time())
        if "research_deadline" in self.config:
            remaining = min(remaining, self.config["research_deadline"]["at_boottime"] - host_clock.boottime())
        return remaining

    def _wait(self, db, call_id, end):
        deadline = self.config.get("research_deadline")
        if deadline is not None and host_clock.boot_id() != deadline["boot_id"]:
            return "The original research deadline belongs to another host boot."
        while True:
            state = db.execute("SELECT state FROM tickets WHERE task=? AND call_id=?",
                (self.binding["task"], call_id)).fetchone()
            remaining = self._remaining(end)
            if remaining <= 0:
                return "The experiment admission wait or research deadline expired."
            if state == ("granted",):
                # The scheduler may expire an unclaimed grant. Claim the exact
                # ticket before acceptance and never infer ownership from a read.
                with db:
                    claimed = db.execute("UPDATE tickets SET state='running' "
                        "WHERE task=? AND call_id=? AND state='granted'", (self.binding["task"], call_id))
                if claimed.rowcount == 1 and self._remaining(end) > 0:
                    return None
                return "The experiment admission grant expired."
            if state != ("queued",):
                return "The scheduler withdrew this experiment request."
            time.sleep(min(.1, remaining))

    @contextmanager
    def reserve(self, instance, call_id):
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
                    note = self._wait(db, call_id, requested + binding["wait_seconds"])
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
            with closing(_connect(Path(self.binding["database"]))) as db, db:
                db.execute("UPDATE tickets SET state=?, finished=? WHERE task=? AND call_id=? "
                    "AND (state='running' OR (state IN ('queued','granted') AND ?='cancelled'))",
                    (state, time.monotonic(), self.binding["task"], call_id, state))
        except (OSError, ValueError, sqlite3.Error) as error:
            # Task cleanup reconciles orphan grants. A pool outage cannot turn a
            # verified native terminal into an unknown scientific call.
            logging.getLogger(__name__).warning("Holdout release failed for %s (%s)", call_id, type(error).__name__)
