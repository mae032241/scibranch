"""Read-only pressure samples for a frozen holdout pool (standard library only)."""

import ctypes
import functools
import json
import math
from pathlib import Path
import re
import subprocess
import sys


def _command(argv, timeout):
    return subprocess.check_output(
        argv, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, timeout=timeout)


def _measure(errors, key, read, *args):
    """Record only the failed operation and cause, never raw Docker output."""
    try:
        return read(*args)
    except subprocess.TimeoutExpired:
        errors.append(key + "_timeout")
    except subprocess.CalledProcessError as exc:
        errors.append(f"{key}_exit_{exc.returncode}")
    except OSError as exc:
        errors.append(f"{key}_errno_{exc.errno}")
    except ValueError:
        errors.append(key + "_invalid")
    return None


def _available_mb(meminfo):
    match = re.search(r"^MemAvailable:\s+(\d+) kB$", meminfo, re.MULTILINE)
    if not match:
        raise ValueError
    return int(match[1]) // 1024


@functools.cache
def _physical_bytes():
    return int(_command(["/usr/sbin/sysctl", "-n", "hw.memsize"], 1))


def _host_memory():
    if sys.platform != "darwin":
        return _available_mb(Path("/proc/meminfo").read_text())
    # Darwin's free percentage is a headroom estimate, not a byte counter.
    report = _command(["/usr/bin/memory_pressure", "-Q"], 1)
    match = re.search(r"System-wide memory free percentage:\s*(\d+)%", report)
    if not match or int(match[1]) > 100:
        raise ValueError
    total = re.search(r"The system has (\d+) ", report)
    size = int(total[1]) if total else _physical_bytes()
    return size * int(match[1]) // (100 * 2**20)


@functools.cache
def _mach_host():
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    return system, system.mach_host_self()


def _cpu_ticks():
    """Host busy and idle counters. Linux guest time is already in user/nice."""
    if sys.platform == "darwin":
        system, host = _mach_host()
        ticks = (ctypes.c_uint * 4)()
        count = ctypes.c_uint(4)
        # HOST_CPU_LOAD_INFO (3): user, system, idle, nice.
        if system.host_statistics(host, 3, ticks, ctypes.byref(count)) != 0:
            raise ValueError
        idle = ticks[2]
    else:
        with Path("/proc/stat").open() as stream:
            ticks = list(map(int, stream.readline().split()[1:9]))
        if len(ticks) != 8:
            raise ValueError
        idle = ticks[3] + ticks[4]
    return sum(ticks) - idle, idle


def _usage(memory, cpu):
    used = re.fullmatch(r"([0-9.]+)([KMGT]?i?B) / [0-9.]+[KMGT]?i?B", memory)
    if not used or memory.endswith(" / 0B") or not cpu.endswith("%"):
        raise ValueError
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    mib = float(used[1]) * 1024 ** (units.index(used[2]) - 2)
    cores = float(cpu[:-1]) / 100
    if not math.isfinite(mib) or not math.isfinite(cores) or cores < 0:
        raise ValueError
    return math.ceil(mib), cores


class Meter:
    """Attribute running Compose services to the exact active work or score session."""

    def __init__(self, tasks, *, docker_argv=("docker",)):
        self.sessions = {task["task"]: task["sessions"] for task in tasks}
        self.score_receipts = {t["task"]: Path(t["score_receipt"]) for t in tasks if "score_receipt" in t}
        self.bounded_scores = {t["task"] for t in tasks if t.get("bounded_score")}
        self.score_sessions = {}
        self.docker = docker_argv
        self.previous = None

    def _projects(self, active, errors):
        layout = ('{{.ID}}\t{{json (.Label "com.docker.compose.project")}}'
                  '\t{{json (.Label "com.docker.compose.service")}}')
        listing = _command([*self.docker, "ps", "--no-trunc", "--filter",
                            "label=com.docker.compose.project", "--format", layout], 1.5)
        groups = {session: {} for session in active}
        for row in listing.splitlines():
            identity, project, service = row.split("\t")
            session = json.loads(project)
            if session in groups and re.fullmatch("[0-9a-f]{64}", identity):
                groups[session][identity] = json.loads(service)
        projects = {}
        for session, services in groups.items():
            main = [key for key, service in services.items() if service == "main"]
            name = active[session]
            if (name in self.bounded_scores and session == self.score_sessions.get(name)
                    and main and (len(services) != 2 or "harbor-docker-egress-control-sidecar" not in services.values())):
                errors.append("score_services_incomplete")
            elif len(main) == 1:
                projects[name] = (main[0], list(services))
            else:
                errors.append("main_ambiguous" if main else "main_missing")
        return projects

    def _stats(self, projects, errors):
        identities = [key for _, services in projects.values() for key in services]
        data = _command([*self.docker, "stats", "--no-stream", "--no-trunc", "--format",
                         "{{.ID}}\t{{.MemUsage}}\t{{.CPUPerc}}", *identities], 4)
        usage = {}
        for row in data.splitlines():
            try:
                identity, memory, cpu = row.split("\t")
                usage[identity] = _usage(memory, cpu)
            except ValueError:
                errors.append("stats_invalid")
        containers = {}
        for name, (main, services) in projects.items():
            # The verifier's egress sidecar shares the score reservation.
            if not all(key in usage for key in services):
                errors.append("stats_incomplete")
                continue
            containers[name] = dict(id=main, memory_mb=sum(usage[key][0] for key in services),
                                    cpu=sum(usage[key][1] for key in services))
        return containers

    def _vm_memory(self, main):
        return _available_mb(_command([*self.docker, "exec", main, "/bin/cat", "/proc/meminfo"], 1.5))

    def _score_session(self, name):
        try:
            receipt = json.loads(self.score_receipts[name].read_bytes())
        except FileNotFoundError:
            return None
        if not isinstance(receipt, dict) or receipt.get("case") != name:
            raise ValueError
        session = receipt.get("verifier_session")
        if session is not None and (not isinstance(session, str) or not session):
            raise ValueError
        return session

    def sample(self, active_work, active_score):
        errors = []
        active = {self.sessions[name][0]: name for name in active_work}
        for name in active_score:
            if name not in self.score_sessions:
                if name in self.score_receipts:
                    session = _measure(errors, "score_receipt", self._score_session, name)
                    if session is None:
                        if not errors:
                            errors.append("score_starting")
                        continue
                    self.score_sessions[name] = session
                else:
                    self.score_sessions[name] = self.sessions[name][1]
            active[self.score_sessions[name]] = name
        vm, containers = None, {}
        if active:
            projects = _measure(errors, "ps", self._projects, active, errors)
            if projects:
                containers = _measure(errors, "stats", self._stats, projects, errors) or {}
                main, _ = next(iter(projects.values()))
                vm = _measure(errors, "vm", self._vm_memory, main)

        host = _measure(errors, "host", _host_memory)
        ticks = _measure(errors, "cpu", _cpu_ticks)
        fraction = None
        if ticks is not None:
            if self.previous is None:
                errors.append("cpu_warmup")
            else:
                busy, idle = (now - old for now, old in zip(ticks, self.previous))
                if min(busy, idle) >= 0 and busy + idle:
                    fraction = busy / (busy + idle)
                else:
                    errors.append("cpu_no_interval")
        self.previous = ticks
        return dict(host_available_mb=host, vm_available_mb=vm, cpu_busy_fraction=fraction,
                    containers=containers, errors=errors)
