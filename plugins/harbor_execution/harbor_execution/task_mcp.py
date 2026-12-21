"""Declared task-only MCP transport for one original Harbor container.

This minimal stdio server has no host execution or Docker management tool.
The scientific agent can execute commands and query exact retained call evidence.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

if __package__:
    from .process_guard import COMMAND_MAX_SECONDS, atomic_json
else:
    from process_guard import COMMAND_MAX_SECONDS, atomic_json


MAX_REQUEST = 1024 * 1024
MAX_COMMAND = 64 * 1024
# JSON can expand each accepted command/binding byte into a six-byte escape.
MAX_ORIGINAL = 6 * (MAX_COMMAND + 16 * 1024) + 4096
MAX_NATIVE_RESPONSE = 2 * 1024 * 1024
MAX_RECEIPT = 16 * 1024
TASK_PYTHON = "/usr/local/bin/python"
TOOL = dict(name="task_exec", description=(
    "Run a finite shell command in the original task container and its original working directory. "
    "Follow the original task instruction for editable artifacts, file paths, dependencies, data, "
    "scratch locations, and allowed operations."),
    inputSchema=dict(type="object", properties=dict(
        command=dict(type="string", description="A shell command to run inside the task container."),
        timeout_seconds=dict(type="number", minimum=.01, maximum=COMMAND_MAX_SECONDS,
            description=f"Finite maximum wall time for this command, at most {COMMAND_MAX_SECONDS:g} seconds.")),
        required=["command"], additionalProperties=False),
    annotations=dict(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))

QUERY_TOOL = dict(name="task_call", description=(
    "Read the receipt and actually retained logs for an original task_exec call_id. "
    "This never executes or resubmits its command and does not extend its deadline."),
    inputSchema=dict(type="object", properties=dict(call_id=dict(type="string", pattern="^[0-9a-f]{32}$")),
        required=["call_id"], additionalProperties=False),
    annotations=dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))


def call_original(root, call_id, binding):
    """Accept only a registered original in this exact binding's call namespace."""
    if not isinstance(call_id, str) or not re.fullmatch(r"[0-9a-f]{32}", call_id):
        raise ValueError("a registered canonical call_id is required")
    path = Path(root) / ("task-call-" + call_id + ".json")
    with path.open("rb") as stream:
        raw = stream.read(MAX_ORIGINAL + 1)
    if len(raw) > MAX_ORIGINAL:
        raise ValueError("original task-call exceeds its bound")
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get("call_id") != call_id
            or value.get("receipt") != "/tmp/native-codex-instrumentation-r1/call-" + call_id + ".json"
            or any(value.get(key) != binding[key] for key in
                ("container_id", "user", "workdir", "container_runner", "command_mode", "deadline_epoch") if key in binding)):
        raise ValueError("the original task-call binding differs")
    return value


def registered_calls(root):
    # One nonrecursive enumeration of this transport's exact control namespace.
    return sorted(path.name[10:-5] for path in Path(root).iterdir()
        if re.fullmatch(r"task-call-[0-9a-f]{32}\.json", path.name))


_PYTHON_READER = """import os, stat, sys
directory, name = os.path.split(sys.argv[2])
try:
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    os.close(parent)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            sys.exit(45)
        sys.stdout.buffer.write(stream.read(int(sys.argv[3])))
except FileNotFoundError:
    sys.exit(44)
except OSError as error:
    print(error.strerror, file=sys.stderr)
    sys.exit(45)
"""


def evidence_command(binding, path, limit):
    # The task can remove its working directory. Read the absolute original
    # from a stable cwd with the same image tools used by its command mode.
    argv = ["docker", "exec", "--user", binding["user"], "--workdir", "/", binding["container_id"]]
    if binding["command_mode"] == "python":
        return [*argv, TASK_PYTHON, "-I", "-B", "-S", "-c", _PYTHON_READER, "native-read", path, str(limit)]
    return [*argv, "/bin/bash", "-p", "-c",
        '[[ ! -L "$1" && ! -L "${1%/*}" ]] || exit 45; [[ -e "$1" ]] || exit 44; '
        '[[ -f "$1" ]] || exit 45; head -c "$2" -- "$1"', "native-read", path, str(limit)]


def accept_receipt(raw, call_id):
    if len(raw) > MAX_RECEIPT:
        raise ValueError("original receipt exceeds its bound")
    terminal = json.loads(raw)
    if not isinstance(terminal, dict) or terminal.get("call_id") != call_id:
        raise ValueError("original receipt call_id differs")
    return terminal


def clean_reason(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return "TimeoutExpired: original transport response exceeded " + str(error.timeout) + " seconds"
    return type(error).__name__ + ": " + "".join(
        char if char.isprintable() else " " for char in str(error))


def command_succeeded(result):
    return (result.get("reason") == "exited" and result.get("cleanup_confirmed") is True
        and type(result.get("returncode")) is int and result["returncode"] == 0
        and not result.get("transport_error") and not result.get("error")
        and result.get("output_complete", True) is True)


def publish_first_ready(root, call_id, receipt, result):
    """Publish one immutable transport fact after a real successful command."""
    if not command_succeeded(result):
        return
    temporary = Path(root) / ("task-first-ready-" + call_id + ".pending")
    target = Path(root) / "task-first-ready.json"
    atomic_json(temporary, dict(server="original_task", tool="task_exec", call_id=call_id,
        receipt=receipt, returncode=0, cleanup_confirmed=True, confirmed_at=time.time()))
    try:
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


class TaskTransport:
    def __init__(self, binding_path):
        self.control_root = Path(binding_path).parent
        raw = Path(binding_path).read_bytes()
        if len(raw) > 16 * 1024:
            raise ValueError("binding exceeds its bound")
        self.binding = json.loads(raw)
        self.container = self.binding["container_id"]
        if not re.fullmatch(r"[0-9a-f]{64}", self.container):
            raise ValueError("a canonical original container is required")
        self.user = self.binding["user"]
        if not isinstance(self.user, str) or not self.user or "\x00" in self.user:
            raise ValueError("original effective user is required")
        self.workdir = self.binding["workdir"]
        if not isinstance(self.workdir, str) or not self.workdir.startswith("/") or "\x00" in self.workdir:
            raise ValueError("original task working directory is required")
        self.deadline = self.binding["deadline_epoch"]
        if self.deadline is not None and (type(self.deadline) not in (int, float)
                or not math.isfinite(self.deadline)):
            raise ValueError("original deadline must be null or finite")
        self.runner = self.binding["container_runner"]
        self.command_mode = self.binding["command_mode"]
        if self.command_mode not in ("python", "shell"):
            raise ValueError("an explicit original-image command mode is required")
        if self.deadline is None and self.command_mode == "shell":
            raise ValueError("an omitted overall time limit requires python command transport")
        expected = "/tmp/native-codex-instrumentation-r1/" + (
            "shell_command.sh" if self.command_mode == "shell" else "container_command.py")
        if self.runner != expected:
            raise ValueError("task runner path differs")

    def _reason(self, error):
        return clean_reason(error).replace(self.container, "[original container]").replace(
            self.runner, "[original runner]").replace(str(self.control_root), "[task control]")[:512]

    def _read_file(self, path, limit):
        argv = evidence_command(self.binding, path, limit)
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=8, check=False)
        if result.returncode == 44:
            return None
        if result.returncode != 0:
            raise RuntimeError("original evidence read failed (exit " + str(result.returncode) + "): "
                + result.stderr[:512].decode(errors="replace"))
        if len(result.stdout) > limit:
            raise ValueError("original evidence exceeds its bound")
        return result.stdout

    def query(self, arguments):
        if not isinstance(arguments, dict) or set(arguments) != {"call_id"}:
            raise ValueError("task_call requires only a registered call_id")
        original = call_original(self.control_root, arguments["call_id"], self.binding)
        call_id, receipt = original["call_id"], original["receipt"]
        value = dict(call_id=call_id, receipt=receipt, original={key: original[key] for key in ("call_id", "receipt", "command",
                "submitted_at", "timeout_seconds", "deadline_epoch")},
            receipt_status="missing", logs={})
        try:
            raw = self._read_file(receipt, MAX_RECEIPT + 1)
            if raw is not None:
                value.update(receipt_status="available", terminal=accept_receipt(raw, call_id))
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            value.update(receipt_status="unavailable", receipt_error=self._reason(error))
        for name in ("stdout", "stderr"):
            if self.command_mode == "python":
                value["logs"][name] = dict(status="not_retained")
                continue
            try:
                raw = self._read_file(receipt[:-5] + "/" + name + ".raw", 128 * 1024 + 1)
                value["logs"][name] = (dict(status="missing") if raw is None else
                    dict(status="available", text=raw[:128 * 1024].decode(errors="replace"),
                        truncated=len(raw) > 128 * 1024))
            except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                value["logs"][name] = dict(status="unavailable", error=self._reason(error))
        return value

    def _shell_result(self, call_id):
        evidence = self.query(dict(call_id=call_id))
        if evidence["receipt_status"] != "available":
            raise RuntimeError(evidence.get("receipt_error", "original receipt is missing"))
        value = dict(evidence["terminal"], logs=evidence["logs"])
        for name, log in evidence["logs"].items():
            value[name] = log.get("text", "")
            if log["status"] != "available":
                value["output_complete"] = False
        return value

    def execute(self, arguments):
        if not isinstance(arguments, dict) or set(arguments) - {"command", "timeout_seconds"}:
            raise ValueError("task_exec arguments are invalid")
        command = arguments.get("command")
        if not isinstance(command, str) or not command or "\x00" in command or len(command.encode()) > MAX_COMMAND:
            raise ValueError("a bounded command is required")
        timeout = arguments.get("timeout_seconds", 60)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not .01 <= timeout <= COMMAND_MAX_SECONDS:
            raise ValueError(f"timeout_seconds must be finite, positive, and at most {COMMAND_MAX_SECONDS:g}")
        timeout = float(timeout)
        if self.deadline is not None:
            remaining = self.deadline - time.time()
            if remaining <= 0:
                return dict(returncode=None, reason="research_deadline", cleanup_confirmed=True,
                            stdout="", stderr="The research deadline has been reached.")
            timeout = min(timeout, remaining)
        call_id = uuid4().hex
        receipt = "/tmp/native-codex-instrumentation-r1/call-" + call_id + ".json"
        original = dict(self.binding, call_id=call_id, receipt=receipt,
            submitted_at=time.time(), command=command, timeout_seconds=timeout)
        raw_original = json.dumps(original, ensure_ascii=False, allow_nan=False).encode()
        if len(raw_original) > MAX_ORIGINAL:
            raise ValueError("original task-call exceeds its bound before dispatch")
        # Exclusive creation precedes Docker or any other execution side effect.
        with (self.control_root / ("task-call-" + call_id + ".json")).open("xb") as stream:
            stream.write(raw_original)
            stream.flush()
            os.fsync(stream.fileno())
        argv = ["docker", "exec", "--user", self.user, "--workdir", self.workdir, self.container]
        if self.command_mode == "shell":
            argv += ["/bin/bash", "-p", self.runner, command, format(timeout, ".6f"),
                str(int(self.deadline)), receipt, call_id]
        else:
            argv += [TASK_PYTHON, "-B", self.runner]
            if self.deadline is not None:
                argv += ["--deadline-epoch", str(self.deadline)]
            argv += ["--timeout-seconds", str(timeout), "--command", command,
                "--receipt", receipt, "--call-id", call_id]
        try:
            atomic_json(self.control_root / "task-latest-call.json", original)
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=timeout + 8, check=False)
            if len(result.stdout) > MAX_NATIVE_RESPONSE:
                raise ValueError("task transport response exceeds its bound")
            if result.returncode != 0:
                # A terminal receipt can prove cleanup even when response/log transfer failed.
                evidence = self.query(dict(call_id=call_id))
                value = evidence.get("terminal", {})
                if value.get("cleanup_confirmed") is not True:
                    raise RuntimeError("task transport failed (exit " + str(result.returncode) + "): "
                        + result.stderr[:512].decode(errors="replace"))
                value = dict(value, evidence=evidence, output_complete=False,
                    transport_returncode=result.returncode,
                    transport_error=self._reason(RuntimeError("task transport failed (exit "
                        + str(result.returncode) + "): " + result.stderr[:512].decode(errors="replace"))))
            else:
                value = self._shell_result(call_id) if self.command_mode == "shell" else json.loads(result.stdout)
            if not isinstance(value, dict):
                raise ValueError("task transport response must be an object")
            value = dict(value, call_id=call_id, receipt=receipt)
            if value.get("cleanup_confirmed") is not True:
                value["reconciliation" if value.get("error") else "error"] = (
                    "original command cleanup is unconfirmed; query this call_id; do not resubmit")
            publish_first_ready(self.control_root, call_id, receipt, value)
            return value
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            # Only the diagnostic is bounded. Keep the original query key and
            # no-replay guidance intact even for a full-length Docker stderr.
            raise OriginalCallError("original call_id=" + call_id + "; receipt=" + receipt
                + "; query task_call; do not resubmit this original command; " + self._reason(error)) from error


class OriginalCallError(RuntimeError):
    """A sanitized diagnostic with the immutable reference already attached."""



def handle(transport, request):
    method = request.get("method")
    if method == "initialize":
        requested = request.get("params", {}).get("protocolVersion", "2024-11-05")
        supported = {"2024-11-05", "2025-03-26", "2025-06-18"}
        return dict(protocolVersion=requested if requested in supported else "2024-11-05",
            capabilities=dict(tools=dict(listChanged=False)),
            serverInfo=dict(name="original-harbor-task-exec", version="1"))
    if method == "ping":
        return {}
    if method == "tools/list":
        return dict(tools=[TOOL, QUERY_TOOL])
    if method == "tools/call":
        params = request.get("params", {})
        if params.get("name") not in ("task_exec", "task_call"):
            raise ValueError("unknown task tool")
        try:
            result = (transport.execute if params["name"] == "task_exec" else transport.query)(
                params.get("arguments", {}))
            return dict(content=[dict(type="text", text=json.dumps(result, ensure_ascii=False))],
                isError=params["name"] == "task_exec" and not command_succeeded(result))
        except (ValueError, RuntimeError, OSError) as error:
            text = str(error) if isinstance(error, OriginalCallError) else transport._reason(error)
            return dict(content=[dict(type="text", text=text)], isError=True)
    if method == "resources/list":
        return dict(resources=[])
    if method == "prompts/list":
        return dict(prompts=[])
    raise ValueError("unsupported MCP method")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binding", required=True)
    args = parser.parse_args()
    transport = TaskTransport(args.binding)
    while True:
        line = sys.stdin.buffer.readline(MAX_REQUEST + 1)
        if not line:
            return 0
        if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
            return 2
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("JSON-RPC object required")
            if "id" not in request:
                continue
            response = dict(jsonrpc="2.0", id=request["id"], result=handle(transport, request))
        except (ValueError, KeyError, TypeError):
            response = dict(jsonrpc="2.0", id=request.get("id") if isinstance(request, dict) else None,
                error=dict(code=-32600, message="Invalid or unsupported task transport request"))
        sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    raise SystemExit(main())
