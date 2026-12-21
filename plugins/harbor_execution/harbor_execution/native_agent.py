"""Harbor adapter for one actual vanilla host Codex exec invocation.

Only task-container transport and bounded lifecycle instrumentation are added.
There are no framework research roles, model choices, qualification mechanisms,
solution hints, retries, native-home remapping, or copied credentials.
"""
from __future__ import annotations

import asyncio
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import re
import sys
import time

from harbor.agents.base import BaseAgent
from harbor.environments.docker.docker import DockerEnvironment

from . import supported_host
from .process_guard import COMMAND_MAX_SECONDS, atomic_json, finish_cleanup, stop_transport
from .task_mcp import MAX_RECEIPT, accept_receipt, call_original, evidence_command, registered_calls


MODEL = "gpt-6.1-sol"
CONTAINER_ROOT = "/tmp/native-codex-instrumentation-r1"
RESPONSE_LIMIT = 4 * 1024 * 1024
PREFLIGHT_SECONDS = 120.0
PREFLIGHT_COMMAND = "printf '%s\\n' 'native-task-exec-ready'"
APPROVAL_DENIAL = "MCP tool call requires approval, but approval policy is never"


def native_workspace(trial_logs):
    """Derive scratch from an accepted canonical Harbor log path, without IO."""
    trial_logs = Path(trial_logs)
    trial_name = trial_logs.parent.name
    if (not trial_logs.is_absolute() or trial_logs.name != "agent"
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", trial_name)):
        raise ValueError("native scratch requires Harbor's exact named trial log directory")
    identity = hashlib.sha256(str(trial_logs).encode("utf-8")).hexdigest()
    return Path("/tmp") / ("native-codex-" + trial_name + "-" + identity)


def native_argv(codex_command, workspace, binding_path, *, ephemeral=True, reasoning_effort="xhigh"):
    """The sole native launcher configuration; global permissions are inherited."""
    server_config = dict(command=sys.executable,
        args=[str(Path(__file__).with_name("task_mcp.py")), "--binding", str(binding_path)],
        startup_timeout_sec=30, tool_timeout_sec=COMMAND_MAX_SECONDS + 25, enabled=True)
    argv = [codex_command, "exec", "--json", "--skip-git-repo-check", "-C", str(workspace),
        "-m", MODEL, "-c", "model_reasoning_effort=" + json.dumps(reasoning_effort),
        "-c", "features.multi_agent=false", "-c", 'service_tier="default"']
    if ephemeral:
        argv.append("--ephemeral")
    for key, value in server_config.items():
        argv += ["-c", "mcp_servers.original_task." + key + "=" + json.dumps(value)]
    # User-authorized task-container execution only; no server/global grant.
    for tool in ("task_exec", "task_call"):
        argv += ["-c", 'mcp_servers.original_task.tools.' + tool + '.approval_mode="approve"']
    argv.append("-")
    return argv


def task_approval_denied(event):
    """Inspect only native transport metadata, never reasoning or tool output."""
    item = event.get("item", {}) if isinstance(event, dict) else {}
    if (not isinstance(item, dict) or item.get("type") != "mcp_tool_call"
            or item.get("server") != "original_task" or item.get("tool") not in ("task_exec", "task_call")):
        return False
    error = item.get("error")
    if isinstance(error, dict):
        error = error.get("message")
    return isinstance(error, str) and APPROVAL_DENIAL in error


def first_task_ready(path, *, deadline_epoch):
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(16 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(raw) > 16 * 1024:
        raise RuntimeError("native task admission receipt exceeds its bound")
    value = json.loads(raw)
    call_id = value.get("call_id", "") if isinstance(value, dict) else ""
    if (not re.fullmatch(r"[0-9a-f]{32}", call_id)
            or value.get("receipt") != CONTAINER_ROOT + "/call-" + call_id + ".json"
            or value.get("server") != "original_task" or value.get("tool") != "task_exec"
            or value.get("cleanup_confirmed") is not True
            or type(value.get("returncode")) is not int or value["returncode"] != 0
            or type(value.get("confirmed_at")) not in (float, int)
            or not math.isfinite(value["confirmed_at"]) or value["confirmed_at"] > deadline_epoch):
        raise RuntimeError("native task admission lacks a successful original command receipt")
    return value


async def command(argv, *, timeout=30, env=None):
    process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
        start_new_session=True)
    async def read_bounded(stream):
        chunks, size = [], 0
        while True:
            block = await stream.read(min(65536, RESPONSE_LIMIT + 1 - size))
            if not block:
                return b"".join(chunks)
            chunks.append(block)
            size += len(block)
            if size > RESPONSE_LIMIT:
                raise RuntimeError("native transport response exceeded its bound")
    try:
        stdout, stderr, _ = await asyncio.wait_for(asyncio.gather(
            read_bounded(process.stdout), read_bounded(process.stderr), process.wait()), timeout)
    except BaseException:
        await stop_transport(process)
        raise
    if process.returncode != 0:
        raise RuntimeError("native transport command failed; no automatic retry is permitted")
    return stdout


class NativeCodexHarborAgent(BaseAgent):
    def __init__(self, logs_dir, model_name=None, *, max_seconds, max_tokens,
                 codex_command="codex", native_version="0.166.0", ephemeral=True,
                 service_tier_config="default", command_mode="python", reasoning_effort="xhigh", **kwargs):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        if model_name not in (None, MODEL):
            raise ValueError("the native baseline model identity is frozen")
        if max_seconds is not None and (type(max_seconds) not in (int, float)
                or not math.isfinite(max_seconds) or max_seconds <= 0):
            raise ValueError("max_seconds must be None or finite and positive")
        if max_tokens is not None and (type(max_tokens) not in (int, float)
                or not math.isfinite(max_tokens) or max_tokens <= 0):
            raise ValueError("max_tokens must be None or finite and positive")
        if not isinstance(codex_command, str) or not codex_command or "\x00" in codex_command:
            raise ValueError("an explicit original native Codex command is required")
        if not isinstance(ephemeral, bool):
            raise ValueError("ephemeral must be a boolean supported by the original CLI")
        if service_tier_config != "default":
            raise ValueError("the native service tier is frozen to default")
        if reasoning_effort not in ("low", "medium", "high", "xhigh"):
            raise ValueError("reasoning_effort must be a supported explicit native setting")
        if command_mode not in ("python", "shell"):
            raise ValueError("command_mode must explicitly select python or shell transport")
        if max_seconds is None and command_mode == "shell":
            raise ValueError("an omitted overall time limit requires python command transport")
        overlay = self.extra_env
        if any(key in overlay and overlay[key] != os.environ.get(key) for key in ("HOME", "CODEX_HOME")):
            raise ValueError("native HOME and CODEX_HOME must remain original")
        self.host_env = {**os.environ, **overlay}
        self.seconds = float(max_seconds) if max_seconds is not None else None
        self.max_tokens = max_tokens
        self.codex_command = codex_command
        self.native_version = native_version
        self.ephemeral = ephemeral
        self.service_tier_config = service_tier_config
        self.command_mode = command_mode
        self.reasoning_effort = reasoning_effort
        # This entry owns canonicalizing the original log identity once. Batch
        # preflight uses the same accepted <trials_dir>/<trial_name>/agent path.
        trial_logs = Path(logs_dir).resolve()
        self.workspace = native_workspace(trial_logs)
        self.root = trial_logs / "native-codex"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.binding = None
        self.guard = None
        self.admission_offset = 0
        self.admission_pending = b""
        self.task_process_baseline = None

    @staticmethod
    def name():
        return "native-host-codex-single-agent"

    def version(self):
        return "1"

    async def setup(self, environment):
        if not supported_host(version("harbor")) or type(environment) is not DockerEnvironment:
            raise ValueError("native baseline requires Harbor 0.25.0 with Docker on Linux or macOS")
        if list(type(environment).runtime().engine) != ["docker"]:
            raise ValueError("the original local Docker runtime is required")
        located = await environment._run_docker_compose_command(["ps", "--all", "--quiet", "main"], timeout_sec=15)
        identifiers = (located.stdout or "").split()
        if len(identifiers) != 1 or not re.fullmatch(r"[0-9a-f]{12,64}", identifiers[0]):
            raise ValueError("the original main task container identity is not unique")
        inspected = json.loads(await command(["docker", "inspect", identifiers[0]], timeout=15))
        if not isinstance(inspected, list) or len(inspected) != 1:
            raise ValueError("original task container inspection was not confirmed")
        item = inspected[0]
        container = item.get("Id", "")
        labels = item.get("Config", {}).get("Labels", {})
        project = re.sub(r"[^a-z0-9_-]", "-", environment.session_id.lower())
        if not re.match(r"^[a-z0-9]", project):
            project = "0" + project
        if (not re.fullmatch(r"[0-9a-f]{64}", container) or not container.startswith(identifiers[0])
                or item.get("State", {}).get("Running") is not True
                or labels.get("com.docker.compose.service") != "main"
                or labels.get("com.docker.compose.project") != project):
            raise ValueError("canonical task container differs from this original Harbor environment")
        resolved = environment._resolve_user(None)
        user = str(resolved) if resolved is not None else item.get("Config", {}).get("User") or "0"
        workdir = item.get("Config", {}).get("WorkingDir") or "/"
        if not isinstance(workdir, str) or not workdir.startswith("/") or "\x00" in workdir:
            raise ValueError("the original task working directory is invalid")
        self.binding = dict(container_id=container, user=user,
            workdir=workdir, command_mode=self.command_mode, container_runner=CONTAINER_ROOT +
            ("/shell_command.sh" if self.command_mode == "shell" else "/container_command.py"))
        atomic_json(self.root / "original-container.json", dict(**self.binding,
            image_id=item.get("Image"), session_id=environment.session_id, context_id=str(environment.context_id)))
        await command(["docker", "exec", "--user", user, container, "mkdir", "-p", CONTAINER_ROOT], timeout=15)
        if self.command_mode == "shell":
            await command(["docker", "exec", "--user", user, "--workdir", workdir, container,
                "/bin/bash", "-p", "-c", "for name in bash setsid timeout head mkfifo mktemp date cat mv rm sleep; do "
                "command -v \"$name\" >/dev/null || exit 1; done"], timeout=15)
        sources = ("shell_command.sh",) if self.command_mode == "shell" else ("process_guard.py", "container_command.py")
        for name in sources:
            source = Path(__file__).with_name(name)
            await command(["docker", "cp", str(source), container + ":" + CONTAINER_ROOT + "/" + name], timeout=15)
        # Capture only process identities, before any native scientific call.
        # This is an observation within the trusted same-user lifecycle boundary.
        self.task_process_baseline = await self.task_processes()
        atomic_json(self.root / "task-process-baseline.json", dict(
            container_id=container, processes=self.task_process_baseline))
        # No task data is downloaded, replaced, or inspected by the harness.
        self.workspace.mkdir(mode=0o700, parents=False, exist_ok=False)

    def usage(self, context):
        meter_path = self.root / "meter.json"
        try:
            meter = json.loads(meter_path.read_text())
        except FileNotFoundError:
            return
        observed = meter.get("observed_usage", {})
        for key, field in (("input_tokens", "n_input_tokens"),
                           ("cached_input_tokens", "n_cache_tokens"),
                           ("output_tokens", "n_output_tokens")):
            if type(observed.get(key)) is int and observed[key] >= 0:
                setattr(context, field, observed[key])

    async def freeze_container(self):
        if self.binding is None:
            return
        container = self.binding["container_id"]
        await command(["docker", "stop", "--time", "2", container], timeout=10)
        inspected = json.loads(await command(["docker", "inspect", container], timeout=5))
        if len(inspected) != 1 or inspected[0].get("State", {}).get("Running") is not False:
            raise RuntimeError("the original task container did not confirm stopping")

    async def finish_host(self):
        if self.guard is not None and self.guard.returncode is None:
            try:
                self.guard.terminate()
            except ProcessLookupError:
                pass  # The asyncio watcher can still be delivering the exit code.
            await asyncio.wait_for(self.guard.wait(), 20)
        if self.guard is not None:
            try:
                receipt = json.loads((self.root / "host-terminal.json").read_text())
            except (OSError, ValueError) as error:
                raise RuntimeError(f"native host cleanup unconfirmed ({type(error).__name__} reading terminal "
                    f"receipt, guard exit {self.guard.returncode}); see private guard.stderr") from error
            if receipt.get("reason") == "supervisor_error":
                raise RuntimeError(f"native supervisor_error ({receipt.get('error_type')}, errno {receipt.get('errno')}, "
                    f"child started {receipt.get('child_started')}, cleanup confirmed {receipt.get('cleanup_confirmed')}, "
                    f"exit code {receipt.get('returncode')}); "
                    "see private guard.stderr")
            if receipt.get("cleanup_confirmed") is not True:
                raise RuntimeError("native host process cleanup was not confirmed")
            return receipt

    async def task_processes(self):
        """Observe exact container process identities, without command text or env."""
        raw = await command(["docker", "top", self.binding["container_id"],
            "-eo", "pid,lstart"], timeout=5)
        lines = raw.decode().splitlines()
        if not lines or lines[0].split() != ["PID", "STARTED"]:
            raise RuntimeError("original task-container process observation has an invalid header")
        processes = []
        for line in lines[1:]:
            parts = line.split()
            if len(parts) != 6 or not parts[0].isdigit():
                raise RuntimeError("original task-container process identity is invalid")
            processes.append(dict(pid=int(parts[0]), started=" ".join(parts[1:])))
        if not processes:
            raise RuntimeError("original live task-container process observation is empty")
        return processes

    async def reconcile_task_command(self):
        """Account for every registered original; never resubmit or infer activity."""
        call_ids = registered_calls(self.root)
        if not call_ids:
            raise RuntimeError("native completed without a dispatched task command; not admitted for grading")
        observations = []
        for call_id in call_ids:
            original = call_original(self.root, call_id, self.binding)
            destination = self.root / ("task-call-" + call_id + "-terminal.json")
            observed = dict(call_id=call_id, receipt=original["receipt"])
            try:
                raw = await command(evidence_command(self.binding, original["receipt"], MAX_RECEIPT + 1),
                    timeout=3)
                terminal = accept_receipt(raw, call_id)
                with destination.open("xb") as output:
                    output.write(raw)
                observed.update(receipt_status="available", terminal=terminal)
            except (RuntimeError, OSError, ValueError, asyncio.TimeoutError) as error:
                observed.update(receipt_status="unavailable", error=type(error).__name__ + ": " + str(error)[:512])
            observations.append(observed)
        # Always refresh at delivery: a command can leave a process outside its
        # original process group even when its own receipt reported cleanup.
        processes = await self.task_processes()
        baseline = self.task_process_baseline
        # Docker's formatted lstart can drift between observations. Retain it
        # for diagnostics; compare PID membership in this bound live container.
        baseline_pids = {item["pid"] for item in baseline} if baseline is not None else set()
        extra = [item for item in processes if item["pid"] not in baseline_pids]
        reconciliation = dict(calls=observations, cleanup_basis="container_process_observation",
            processes=processes, additional_processes=extra)
        atomic_json(self.root / "task-command-reconciliation.json", reconciliation)
        if baseline is None:
            raise RuntimeError("original task-container process baseline is unavailable; staticity is unconfirmed")
        if extra:
            raise RuntimeError("original task-container has independently observed additional active processes; "
                "stable delivery is not confirmed; see task-command-reconciliation.json")
        reconciliation["cleanup_confirmed"] = True
        atomic_json(self.root / "task-command-reconciliation.json", reconciliation)
        return reconciliation

    def admission_denied(self):
        try:
            with (self.root / "native.jsonl").open("rb") as stream:
                stream.seek(self.admission_offset)
                block = stream.read(64 * 1024)
        except FileNotFoundError:
            return False
        self.admission_offset += len(block)
        self.admission_pending += block
        while b"\n" in self.admission_pending:
            line, self.admission_pending = self.admission_pending.split(b"\n", 1)
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if task_approval_denied(event):
                return True
        if len(self.admission_pending) > 1024 * 1024:
            self.admission_pending = b""
        return False

    async def run(self, instruction, environment, context):
        if self.binding is None:
            raise RuntimeError("setup must bind the original task container first")
        started = time.time()
        deadline = started + self.seconds if self.seconds is not None else None
        preflight_deadline = (min(deadline, started + PREFLIGHT_SECONDS)
            if deadline is not None else started + PREFLIGHT_SECONDS)
        binding_path = self.root / "task-binding.json"
        atomic_json(binding_path, dict(**self.binding, deadline_epoch=deadline))
        prompt = self.root / "instruction.md"
        time_instruction = (
            f"This invocation has {self.seconds:.12f} seconds of research time, overriding the task's "
            "nominal time allowance. " if self.seconds is not None else
            "This invocation has no overall research time limit, overriding the task's original "
            "28800-second time allowance. ")
        token_instruction = (
            f"The observed token target is {self.max_tokens} including cached input plus "
            "output; native usage may be available only at completion. " if self.max_tokens is not None else
            "This invocation has no overall token limit. Native usage is metered for reporting only "
            "and may be available only at completion. ")
        token_enforcement = "soft_observed" if self.max_tokens is not None else "none"
        prompt.write_text(instruction + "\n\n" + (
            "Runtime navigation: task paths refer to your original task container, whose original "
            "working directory, interpreter, dependencies, data, and permissions are preserved. "
            "Before scientific analysis, make your first tool call to original_task.task_exec "
            f"with command {json.dumps(PREFLIGHT_COMMAND)} and timeout_seconds 5. "
            "This harmless printf checks the authorized task transport. Proceed only after it "
            "succeeds with cleanup_confirmed true; if access is denied or it fails, stop immediately. "
            "Use task_call with an original call_id to inspect retained evidence after a lost response; "
            "never resubmit that original command. Different independent task_exec requests remain available. "
            "Use the declared task_exec MCP tool to run commands there with the original interpreter, "
            "dependencies, data, and permissions. The host working directory is isolated transport "
            "scratch space. Follow the original task instruction for editable artifacts, file paths, "
            "scratch locations, and allowed operations. "
            "Do not start other agents, inspect host benchmark sources, or seek online task solutions. "
            + time_instruction + token_instruction + "Finish by leaving your chosen "
            "task artifacts at the locations specified by the original instruction. "
            "The independent official verifier runs after this invocation.\n"))
        argv = native_argv(self.codex_command, self.workspace, binding_path, ephemeral=self.ephemeral,
            reasoning_effort=self.reasoning_effort)
        atomic_json(self.root / "native-profile.json", dict(model=MODEL, reasoning_effort=self.reasoning_effort,
            service_tier="default", ephemeral=self.ephemeral, native_version=self.native_version,
            max_research_seconds=self.seconds, token_target=self.max_tokens, token_target_enforcement=token_enforcement,
            native_permissions="original_defaults", home_preserved=True, codex_home_preserved=True,
            command_mode=self.command_mode,
            task_tool_approval="original_task.task_exec and read-only task_call: approve (execution preflight required)",
            task_tool_preflight_seconds=PREFLIGHT_SECONDS,
            additional_instrumentation=("task-scoped stdio MCP execution and evidence-query tools and finite watchdog"
                if deadline is not None else "task-scoped stdio MCP execution and evidence-query tools and bounded lifecycle instrumentation"),
            scientific_roles="one vanilla native Codex CLI agent", started_at=started, deadline_epoch=deadline))
        guard_argv = [sys.executable, "-B", str(Path(__file__).with_name("process_guard.py")),
            "--receipt", str(self.root / "host-terminal.json"),
            "--stdout", str(self.root / "native.jsonl"), "--stderr", str(self.root / "native.stderr"),
            "--stdin", str(prompt), "--meter", str(self.root / "meter.json")]
        if deadline is not None:
            guard_argv += ["--deadline-epoch", str(deadline)]
        if self.max_tokens is not None:
            guard_argv += ["--token-target", str(self.max_tokens)]
        guard_argv += ["--cwd", str(self.workspace), "--", *argv]
        guard_finished = False
        ready = None
        try:
            with (self.root / "guard.stderr").open("xb") as errors:
                self.guard = await asyncio.create_subprocess_exec(*guard_argv,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                    stderr=errors, env=self.host_env)
            waiter = asyncio.create_task(self.guard.wait())
            while self.guard.returncode is None:
                self.usage(context)
                if ready is None:
                    if self.admission_denied():
                        raise RuntimeError("native task tool admission failed: approval required under preserved policy never")
                    ready = first_task_ready(self.root / "task-first-ready.json", deadline_epoch=preflight_deadline)
                    if ready is None and time.time() >= preflight_deadline:
                        raise RuntimeError("native task tool admission failed: no successful command within 120 seconds")
                try:
                    await asyncio.wait_for(asyncio.shield(waiter), 2)
                except asyncio.TimeoutError:
                    pass
                if deadline is not None and time.time() > deadline + 25:
                    raise RuntimeError("native finite guard did not confirm terminal cleanup in its allowance")
            self.usage(context)
            guard_finished = True
            receipt = await self.finish_host()
            reason, code = receipt.get("reason"), receipt.get("returncode")
            if (reason not in ("exited", "deadline") or type(code) is not int
                    or (reason == "exited" and code != 0) or receipt.get("log_truncated")):
                raise RuntimeError(f"original native Codex invocation failed (reason {reason}, exit code {code}, "
                    f"log truncated {receipt.get('log_truncated', False)}); see private native.stderr; no retry performed")
            if ready is None:
                if self.admission_denied():
                    raise RuntimeError("native task tool admission failed: approval required under preserved policy never")
                ready = first_task_ready(self.root / "task-first-ready.json", deadline_epoch=preflight_deadline)
            if ready is None:
                raise RuntimeError("native completed without successful task tool admission; not admitted for grading")
            # Reconcile every original tool call after native descendants stop.
            # Keep Harbor's original live-container artifact/verifier lifecycle.
            task_reconciliation = await self.reconcile_task_command()
            context.metadata = dict(native_cli=True, native_single_agent=True,
                native_ephemeral=self.ephemeral, native_version=self.native_version,
                native_completion_reason=receipt["reason"], token_target_enforcement=token_enforcement,
                task_tool_admission="confirmed", first_task_call_id=ready["call_id"],
                task_call_ids=[item["call_id"] for item in task_reconciliation["calls"]],
                task_cleanup_basis=task_reconciliation["cleanup_basis"],
                declared_instrumentation=("task-scoped stdio MCP execution tool; finite host/container guards"
                    if deadline is not None else "task-scoped stdio MCP execution tool; finite command and cleanup bounds"))
        except BaseException as original:
            async def cleanup():
                errors = []
                for stop in ([self.freeze_container] if guard_finished else [self.finish_host, self.freeze_container]):
                    try:
                        await stop()
                    except Exception as error:
                        errors.append(error)
                if not guard_finished:
                    self.usage(context)
                if errors:
                    raise RuntimeError("native cleanup failed: " + ", ".join(
                        f"{type(error).__name__}: {error}" for error in errors)) from errors[0]
            try:
                await finish_cleanup(cleanup())
            except Exception as cleanup_error:
                raise original from cleanup_error
            raise
