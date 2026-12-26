"""Operator-only resource accounting for a single, freshly claimed Harbor batch.

The scheduler is the only grant writer. A grant reserves the *container's*
declared limits until a confirmed terminal, not until submit() returns.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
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
    if history is not None and not isinstance(history, dict):
        raise ValueError("Invalid historical memory peaks")
    peaks = {}
    for image, peak in (history or {}).items():
        if type(peak) is not int or peak < 0:
            raise ValueError("Invalid historical memory peak")
        peaks[image] = peak
    return dict(work_slots=work_slots, reserve_mb=reserve_mb, wait_seconds=wait_seconds,
                history=peaks)


def validate_policy(settings):
    if (not isinstance(settings, dict)
            or settings.keys() != {"work_slots", "reserve_mb", "wait_seconds", "history"}
            or settings != policy(**settings)):
        raise ValueError("Invalid frozen resource policy")


def validate_capacity(tasks, settings, host_memory_mb):
    reserve = settings['reserve_mb']
    if any(((t.get('verifier') or {}).get('memory_mb') or 0) + reserve > host_memory_mb for t in tasks):
        raise ValueError("Insufficient Docker memory for this verifier limit plus reserve")
    if any(t['environment']['memory_mb'] + reserve > host_memory_mb
           for t in tasks):
        raise ValueError("Insufficient Docker memory for this work limit plus reserve")


class Admission:
    def __init__(self, root, tasks, settings, meter, cpus, memory_mb, *, clock=time.monotonic):
        self.path = Path(root) / "admission.sqlite"
        self.path.touch(mode=0o600, exist_ok=False)
        self.releases = Path(root) / "admission-releases"
        self.releases.mkdir(mode=0o700)
        # Keep child polling responsive. On contention tick retries without
        # authorizing new work from a stale snapshot.
        self.db = sqlite3.connect(self.path, timeout=.2)
        self.busy_since = None
        self.retiring = set()
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE tasks(name TEXT PRIMARY KEY, container_id TEXT UNIQUE,
              wait_seconds REAL NOT NULL, memory_mb INTEGER NOT NULL,
              cpus REAL NOT NULL, image TEXT NOT NULL, peak_mb INTEGER, peak_cpu REAL);
          CREATE TABLE tickets(seq INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL,
              call_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, requested REAL NOT NULL,
              granted REAL, finished REAL, peak_mb INTEGER, peak_cpu REAL, blocked_by TEXT,
              client_seen REAL, scheduler_seen REAL, missing_since REAL,
              release_deferred INTEGER NOT NULL DEFAULT 0);
          CREATE INDEX completions ON tickets(finished) WHERE state='finished';
          CREATE INDEX outstanding ON tickets(state,seq);
        """)
        with self.db:
            self.db.executemany("INSERT INTO tasks(name,wait_seconds,memory_mb,cpus,image) VALUES (?,?,?,?,?)",
                [(t['task'], settings['wait_seconds'], t['environment']['memory_mb'],
                  t['environment']['cpus'], t['environment_id']) for t in tasks])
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
        self.readings = {}
        self.priority = set()
        self.block = None
        self.log = (Path(root) / 'resources.jsonl').open('x')
        self.output = Path(root) / 'resource-history.json'

    def close(self):
        self.executor.shutdown(wait=True)
        try:
            self.db.execute("PRAGMA busy_timeout=5000")
            self._flush()
            peaks = dict(self.db.execute(
                "SELECT image,max(peak_mb) FROM tasks WHERE peak_mb IS NOT NULL GROUP BY image"))
            self.output.write_text(json.dumps(peaks, indent=2, sort_keys=True) + '\n')
        finally:
            self.log.close()
            self.db.close()

    def _start_sample(self, work, scores, now):
        # Capture the sampled phase and original calls before the asynchronous
        # read. They may have ended by the time the Docker command returns.
        # A reading begun during startup cannot establish an idle baseline,
        # even when registration finishes before the meter returns.
        self.sample_work = set(work).intersection(name for name, in self.db.execute(
            "SELECT name FROM tasks WHERE container_id IS NOT NULL"))
        self.sample_calls = list(self.db.execute(
            "SELECT task,seq FROM tickets WHERE state='running'"))
        self.last_start = now
        self.pending = self.executor.submit(self.meter.sample, [k for k in work if k in self.sample_work], list(scores))

    def _record_peaks(self, sample):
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

    def _flush(self):
        # Resolve confirmed releases before attributing an in-flight sample.
        # Keep both the sample and notices until the transaction commits.
        sample = self.pending.result() if self.pending is not None and self.pending.done() else None
        if sample is None and not self.retiring and not any(self.releases.iterdir()):
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            pending = {p.name for p in self.releases.iterdir() if p.suffix in ('.finished', '.cancelled')}
            now = self.clock()
            if pending:
                self._reconcile(pending, now)
            for name in self.retiring:
                self.db.execute("""UPDATE tickets SET state='retired',finished=?
                    WHERE task=? AND state IN ('queued','granted','running')""", (now, name))
            if sample is not None:
                self._record_peaks(sample)
        self.retiring.clear()
        for name in pending:
            (self.releases / name).unlink(missing_ok=True)
        if sample is not None:
            self.pending = None
            self.sample = sample
            self.sample_at = self.last_start
            self.log.write(json.dumps(dict(at=self.last_start, **sample)) + '\n')
            self.log.flush()

    def _reconcile(self, pending, now):
        # Only match outstanding originals. Repeated notifications after a
        # successful release or task cleanup have no effect.
        rows = self.db.execute("""SELECT seq,task,container_id,call_id,state FROM tickets
            JOIN tasks ON task=name WHERE state IN ('running','granted','queued')""").fetchall()
        for seq, task, container_id, call_id, state in rows:
            identity = [task, container_id, call_id]
            key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            if state == 'running' and key + '.finished' in pending:
                outcome = 'finished'
            elif key + '.cancelled' in pending:
                outcome = 'cancelled'
            else:
                continue
            self.db.execute("UPDATE tickets SET state=?,finished=?,release_deferred=1 WHERE seq=?",
                            (outcome, now, seq))

    def tick(self, work, scores, limits, score_limits):
        last_status = self.granted, self.priority, self.readings
        try:
            self._flush()
            self._schedule(work, scores, limits, score_limits)
        except sqlite3.OperationalError as error:
            # Python 3.10 exposes only the SQLite message.
            if (not getattr(error, "sqlite_errorname", "").startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
                    and str(error) not in ("database is locked", "database table is locked")):
                raise
            now = self.clock()
            if self.busy_since is None:
                self.busy_since = now
            if now - self.busy_since >= max(30, 3 * self.settings['wait_seconds']):
                raise
            # Do not publish speculative grants after a failed COMMIT.
            self.granted, self.priority, self.readings = last_status
            self.block = 'database_busy'
            return
        self.busy_since = None

    def _schedule(self, work, scores, limits, score_limits):
        now = self.clock()
        self.limits = limits
        self.score_limits = score_limits
        self.scores = set(scores)
        if self.pending is None and now - self.last_start >= 2:
            self._start_sample(work, scores, now)
        sample = self.sample
        self.active = set(work)
        self.readings = {}
        self.block = None
        # No write lock for idle or running-only ticks. A waiter arriving
        # after this hint is served next tick, never via a read-lock upgrade.
        writable = self.db.execute(
            "SELECT 1 FROM tickets WHERE state IN ('queued','granted') LIMIT 1").fetchone()
        with self.db:
            # Serialize completion watermarks and grants, including releases
            # delayed past a sample by a busy database.
            self.db.execute("BEGIN IMMEDIATE" if writable else "BEGIN")
            ids = dict(self.db.execute("SELECT name,container_id FROM tasks"))
            now = self.clock()
            if now - self.sample_at > 10:
                self.sample = sample = None
            if sample is not None:
                self.readings = {k:v for k,v in sample['containers'].items()
                                 if (k in work and ids[k] == v['id'])
                                 or (k in scores and ids[k] != v['id'])}
                for name, in self.db.execute(
                        "SELECT DISTINCT task FROM tickets WHERE state='finished' AND finished>=?",
                        (self.sample_at,)):
                    if name in self.active:
                        self.readings.pop(name, None)
            queued = []
            if writable:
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
                queued = self.db.execute("""SELECT seq,task,requested,missing_since
                    FROM tickets WHERE state='queued' ORDER BY seq""").fetchall()
            first = dict(self.db.execute(
                "SELECT task,min(seq) FROM tickets WHERE state IN ('granted','running') GROUP BY task ORDER BY min(seq)"))
            self.granted = set(first)
            self.priority = set()
            protect = False
            for row in queued:
                name = row['task']
                if name not in work or not ids.get(name):
                    continue
                reason = None if name in self.granted else self._blocked(self.granted | {name}, self.scores)
                # Allow backfill until the oldest waiter has aged one interval.
                # Then drain conflicting reservations, but keep independent
                # work that can coexist with that waiter moving.
                # A running container is already fully charged. Blocking that
                # same bridge can prevent reconciliation of its original call.
                if not reason and protect and name not in self.granted and self._blocked(self.priority | {name}, set()):
                    reason = 'older_request'
                if reason:
                    # Ordinary pressure keeps the original ticket indefinitely.
                    # Time only this ticket's own measurement failure. A
                    # different unresolved launch can remain charged indefinitely.
                    missing = None
                    if reason == 'incomplete_sample' and all(ids[k] for k in self.active):
                        missing = row['missing_since'] if row['missing_since'] is not None else now
                        if now - missing >= max(30, 3 * interval):
                            self.db.execute("""UPDATE tickets SET state='meter_unavailable',finished=?
                                WHERE seq=? AND state='queued'""", (now, row['seq']))
                            continue
                    self.db.execute("""UPDATE tickets SET blocked_by=?,missing_since=? WHERE seq=?
                        AND state='queued' AND (blocked_by IS NOT ? OR missing_since IS NOT ?)""",
                        (reason, missing, row['seq'], reason, missing))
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
        # Only confirmed cleanup reaches here. Flush before the next grant
        # or final close, even if the database is temporarily busy.
        self.retiring.add(name)

    def _idle(self, name):
        # Past peaks affect only the idle envelope, never an experiment's hard limit.
        limit = self.limits[name][1]
        previous = self.settings['history'].get(self.tasks[name]['environment_id'], 0)
        floor = min(limit, max(512, min(limit // 2, math.ceil(previous / 4))))
        return max(floor, self.readings.get(name, {}).get('memory_mb', 0))

    def _blocked(self, executing, scores, *, new_work=None):
        sample = self.sample or {}
        reserve = self.settings['reserve_mb']
        idle = self.active - executing
        if new_work:
            executing = executing | {new_work}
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
        host = sample.get('host_available_mb')
        if host is not None and host < reserve:
            return 'host_pressure'
        vm = sample.get('vm_available_mb')
        busy = sample.get('cpu_busy_fraction')
        if len(demand) > 1 and busy is not None and busy >= 0.95:
            return 'cpu_pressure'

        # Docker stats precede MemAvailable. A busy container may already
        # have freed its measured bytes, so never credit them twice. Only
        # work with a fresh idle reading can reuse its resident footprint.
        resting = self.active - self.granted
        credit = sum(min(demand[k], self.readings[k]['memory_mb'])
                     for k in resting & self.readings.keys())
        growth = total - credit
        if vm is not None and vm < growth + reserve:
            # Missing readings can explain some apparent growth. If even
            # perfect reuse cannot help, pressure alone forces a wait.
            unknown = sum(demand[k] for k in resting - self.readings.keys())
            if vm < growth - unknown + reserve:
                return 'vm_pressure'
            return 'incomplete_sample'

        if len(demand) > 1:
            measured = (vm is not None and host is not None
                        and (self.active | self.scores) <= self.readings.keys())
            if not measured or busy is None:
                if new_work or scores - self.scores:
                    return 'incomplete_sample'
                # Without CPU data a single experiment can still use
                # measured memory. Otherwise reserve every idle limit too.
                if not measured or len(executing) + len(scores) > 1:
                    extra = sum(max(0, self.limits[k][1] - demand[k]) for k in idle)
                    if (total + extra + reserve > self.memory
                            or (vm is not None and growth + extra + reserve > vm)):
                        return 'incomplete_sample'
        return None

    def can_start(self, name, phase):
        if self.busy_since is not None:
            return False
        if not self.active and not self.scores:
            # There is no live container to probe for VM memory yet.
            if self.sample is None:
                self.block = 'initial_sample'
                return False
            host = self.sample.get('host_available_mb')
            if host is not None and host < self.settings['reserve_mb']:
                self.block = 'host_pressure'
                return False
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
