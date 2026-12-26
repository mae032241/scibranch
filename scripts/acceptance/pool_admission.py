"""Operator-only resource accounting for a single, freshly claimed Harbor batch.

The scheduler is the only grant writer. A grant reserves the *container's*
declared limits until a confirmed terminal, not until submit() returns.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import sqlite3
import time


def policy(*, work_slots=4, reserve_mb=1024, wait_seconds=10, history=None):
    if any(type(x) is not int or x <= 0 for x in (work_slots, reserve_mb, wait_seconds)):
        raise ValueError("Positive integer slots, reserve and queue check interval required")
    if wait_seconds > 30:
        raise ValueError("Queue check interval must be at most 30 seconds")
    peaks = {}
    for image, peak in (history or {}).items():
        if type(peak) is not int or peak < 0:
            raise ValueError("Invalid historical memory peak")
        peaks[image] = peak
    return dict(work_slots=work_slots, reserve_mb=reserve_mb, wait_seconds=wait_seconds,
                history=peaks)


def validate(tasks, settings, host_memory_mb):
    if settings != policy(**settings):
        raise ValueError("Invalid frozen resource policy")
    if any(t['environment']['memory_mb'] + settings['reserve_mb'] > host_memory_mb
           for t in tasks):
        raise ValueError("Insufficient Docker memory for this work limit plus reserve")


class Admission:
    def __init__(self, root, tasks, settings, meter, cpus, memory_mb, *, clock=time.monotonic):
        self.path = Path(root) / "admission.sqlite"
        self.path.touch(mode=0o600, exist_ok=False)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE tasks(name TEXT PRIMARY KEY, container_id TEXT UNIQUE,
              wait_seconds REAL NOT NULL, image TEXT NOT NULL, peak_mb INTEGER, peak_cpu REAL);
          CREATE TABLE tickets(seq INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL,
              call_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, requested REAL NOT NULL,
              granted REAL, finished REAL, peak_mb INTEGER, peak_cpu REAL, blocked_by TEXT,
              client_seen REAL, scheduler_seen REAL);
          CREATE INDEX outstanding ON tickets(state,seq);
        """)
        with self.db:
            self.db.executemany("INSERT INTO tasks(name,wait_seconds,image) VALUES (?,?,?)",
                [(t['task'], settings['wait_seconds'], t['environment_id']) for t in tasks])
        self.settings = settings
        self.slots = settings['work_slots']
        self.tasks = {t['task']: t for t in tasks}
        self.memory = memory_mb
        self.cpus = cpus
        self.meter = meter
        self.clock = clock
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.sample = None
        self.pending = None
        self.last_start = -math.inf
        self.sample_at = -math.inf
        self.active = set()
        self.granted = set()
        self.priority = set()
        self.block = None
        self.log = (Path(root) / 'resources.jsonl').open('x')
        self.output = Path(root) / 'resource-history.json'

    def close(self):
        self.executor.shutdown(wait=True)
        try:
            if self.pending is not None:
                self._collect_sample()
            peaks = dict(self.db.execute(
                "SELECT image,max(peak_mb) FROM tasks WHERE peak_mb IS NOT NULL GROUP BY image"))
            self.output.write_text(json.dumps(peaks, indent=2, sort_keys=True) + '\n')
        finally:
            self.log.close()
            self.db.close()

    def _start_sample(self, work, scores, now):
        # Capture the sampled phase and original calls before the asynchronous
        # read. They may have ended by the time the Docker command returns.
        self.sample_work = set(work)
        self.sample_calls = list(self.db.execute(
            "SELECT task,seq FROM tickets WHERE state='running'"))
        self.last_start = now
        self.pending = self.executor.submit(self.meter.sample, list(work), list(scores))

    def _collect_sample(self):
        sample = self.pending.result()
        self.pending = None
        self.sample = sample
        self.sample_at = self.last_start
        with self.db:
            for name in self.sample_work & sample['containers'].keys():
                usage = sample['containers'][name]
                values = (usage['memory_mb'], usage['cpu'])
                matched = self.db.execute("""UPDATE tasks SET peak_mb=max(coalesce(peak_mb,0),?),
                    peak_cpu=max(coalesce(peak_cpu,0),?) WHERE name=? AND container_id=?""",
                    (*values, name, usage['id']))
                if matched.rowcount:
                    self.db.executemany("""UPDATE tickets SET peak_mb=max(coalesce(peak_mb,0),?),
                        peak_cpu=max(coalesce(peak_cpu,0),?) WHERE seq=? AND state='running'""",
                        [(*values, seq) for task, seq in self.sample_calls if task == name])
        self.log.write(json.dumps(dict(at=self.last_start, **sample)) + '\n')
        self.log.flush()

    def _sample(self, work, scores, now):
        # Sampling must never hold the database write lock or delay child reaping.
        if self.pending is not None and self.pending.done():
            self._collect_sample()
        if self.pending is None and now - self.last_start >= 2:
            self._start_sample(work, scores, now)
        if now - self.sample_at > 10:
            self.sample = None

    def tick(self, work, scores, limits, score_limits):
        now = self.clock()
        self.limits = limits
        self.score_limits = score_limits
        self.scores = set(scores)
        self._sample(work, scores, now)
        sample = self.sample
        self.active = set(work)
        self.readings = {}
        self.block = None
        with self.db:
            ids = dict(self.db.execute("SELECT name,container_id FROM tasks"))
            if sample is not None:
                self.readings = {k:v for k,v in sample['containers'].items()
                                 if (k in work and ids[k] == v['id'])
                                 or (k in scores and ids[k] != v['id'])}
            # CAS with client acknowledgement. A running ticket may belong
            # to an uncertain launch and must never expire on a timer.
            # Keep the original arrival time for ordering and accounting.
            # Only abandoned waiters and unclaimed grants can expire here.
            interval = self.settings['wait_seconds']
            stale = now - 3 * interval
            self.db.execute("""UPDATE tickets SET state='expired',finished=?
                WHERE (state='queued' AND coalesce(client_seen,requested)<=?)
                   OR (state='granted' AND granted<=?)""", (now, stale, stale))
            self.db.execute("""UPDATE tickets SET scheduler_seen=?
                WHERE state='queued' AND coalesce(scheduler_seen,requested)<=?""",
                (now, now - interval))
            first = dict(self.db.execute(
                "SELECT task,min(seq) FROM tickets WHERE state IN ('granted','running') GROUP BY task ORDER BY min(seq)"))
            self.granted = set(first)
            self.priority = set()
            protect = False
            for row in self.db.execute("SELECT seq,task,requested FROM tickets WHERE state='queued' ORDER BY seq").fetchall():
                name = row['task']
                if name not in work or not ids.get(name):
                    continue
                reason = self._blocked(self.granted | {name}, self.scores)
                # Allow backfill until the oldest waiter has aged one interval.
                # Then drain conflicting reservations, but keep independent
                # work that can coexist with that waiter moving.
                # A running container is already fully charged. Blocking that
                # same bridge can prevent reconciliation of its original call.
                if not reason and protect and name not in self.granted and self._blocked(self.priority | {name}, set()):
                    reason = 'older_request'
                if reason:
                    self.db.execute("UPDATE tickets SET blocked_by=? WHERE seq=? AND state='queued' AND blocked_by IS NOT ?",
                                    (reason, row['seq'], reason))
                    self.block = reason
                    if not self.priority:
                        protect = now - row['requested'] >= interval
                        self.priority = {name}
                        # Model the capacity after incompatible calls drain.
                        # A younger conflicting reservation cannot be carried
                        # into this view or it would block all other tasks.
                        for task, seq in first.items():
                            if seq > row['seq'] and not self._blocked(self.priority | {task}, set()):
                                self.priority.add(task)
                    continue
                if self.db.execute("""UPDATE tickets SET state='granted',granted=?
                                      WHERE seq=? AND state='queued'""", (now, row['seq'])).rowcount:
                    if self.priority and name not in self.granted:
                        self.priority.add(name)
                    self.granted.add(name)

    def retire(self, name):
        # Called only after the original owner confirms container cleanup.
        with self.db:
            self.db.execute("""UPDATE tickets SET state='retired',finished=?
                WHERE task=? AND state IN ('queued','granted','running')""", (self.clock(), name))

    def _idle(self, name):
        # Past peaks affect only the idle envelope, never an experiment's hard limit.
        limit = self.limits[name][1]
        previous = self.settings['history'].get(self.tasks[name]['environment_id'], 0)
        floor = min(limit, max(512, min(limit // 2, math.ceil(previous / 4))))
        return max(floor, self.readings.get(name, {}).get('memory_mb', 0))

    def _blocked(self, executing, scores, *, new_work=None):
        sample = self.sample
        reserve = self.settings['reserve_mb']
        idle = self.active - executing
        if new_work:
            idle = idle | {new_work}
            # Check the quiescent envelope too. An active small job must not
            # strand a subsequent large experiment behind the idle floors.
            floors = {k:self._idle(k) for k in self.active | {new_work}}
            largest = max(self.limits[k][1] - floor for k, floor in floors.items())
            if sum(floors.values()) + largest + reserve > self.memory:
                return 'idle_capacity'
        cpu = sum(self.limits[k][0] for k in executing) + sum(self.score_limits[k][0] for k in scores)
        if cpu > self.cpus:
            return 'cpu_reservations'
        # Charge live experiments and scoring at their full caps. Count each
        # container once even if it owns multiple concurrent experiment calls.
        demand = {k:self.limits[k][1] for k in executing}
        demand.update({k:self._idle(k) for k in idle})
        demand.update({k:self.score_limits[k][1] for k in scores})
        if not executing and idle:
            # Retain space to run even the largest admitted experiment.
            heavy = max(idle, key=lambda k: self.limits[k][1] - demand[k])
            demand[heavy] = self.limits[heavy][1]
        total = sum(demand.values())
        if total + reserve > self.memory:
            return 'memory_reservations'
        # With a missing meter never add work/score overlap. Still allow
        # one experiment, or concurrent calls that fit full reservations.
        sample = sample or {}
        if sample.get('host_available_mb') is not None and sample['host_available_mb'] < reserve:
            return 'host_pressure'
        vm = sample.get('vm_available_mb')
        remaining = sum(max(0, mb - self.readings.get(k, {}).get('memory_mb', 0))
                        for k, mb in demand.items())
        if vm is not None and vm < remaining + reserve:
            return 'vm_pressure'
        if len(demand) > 1:
            complete = (vm is not None and sample.get('host_available_mb') is not None
                        and sample.get('cpu_busy_fraction') is not None
                        and (self.active | self.scores) <= self.readings.keys())
            if not complete:
                if new_work or scores - self.scores:
                    return 'incomplete_sample'
                if len(executing) + len(scores) > 1:
                    if (sum(self.limits[k][1] for k in self.active)
                            + sum(self.score_limits[k][1] for k in scores) + reserve > self.memory):
                        return 'incomplete_sample'
            elif sample['cpu_busy_fraction'] >= 0.95:
                return 'cpu_pressure'
        return None

    def can_start(self, name, phase):
        if not self.active and not self.scores:
            # No task container from which to sample the VM. Admit one job
            # under the original single-job host checks, then require telemetry.
            return True
        scores = self.scores | {name} if phase == 'score' else self.scores
        new_work = name if phase == 'work' else None
        reason = self._blocked(self.granted, scores, new_work=new_work)
        if not reason and self.priority and self._blocked(self.priority, scores, new_work=new_work):
            reason = 'older_request'
        if reason:
            self.block = reason
        return reason is None

    def status(self):
        return dict(granted_tasks=sorted(self.granted), queue_blocked=bool(self.priority),
                    pressure=self.block, measured_tasks=sorted(self.readings))
