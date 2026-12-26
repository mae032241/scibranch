"""Optional Harbor 0.25 host entry; importing the experiment provider needs no SDK.

The private Compose hook is confined to ``bind_main_container``. Control and
native roles remain on the host; only admitted experiments enter the original
scientific container.
"""
from __future__ import annotations

import asyncio
import datetime
from importlib.metadata import version
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys
import tarfile
import threading
import time
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
from types import MappingProxyType, SimpleNamespace
from uuid import uuid4

from harbor.agents.base import BaseAgent
from harbor.environments.docker.docker import DockerEnvironment

from scidiscovery.research_loop.host_clock import boot_id, boottime
from scidiscovery.research_loop.storage_policy import Deadline

from . import supported_host
from .process_guard import finish_cleanup, stop_transport
from .tbs_holdout_profiles import HOLDOUT12_PROFILES


DOCKER_EXECUTOR = "docker_execution:experiment"
EXPERIMENT_ADMISSION_VERSION = 2
CONTAINER_PYTHON = "/usr/local/bin/python"
MAX_STATUS_BYTES = 4 * 1024 * 1024
MAX_BUNDLE_FILES = 128
EXPORT_SECONDS = 60.
CLEANUP_SECONDS = 45.
PREPARE_SECONDS = 15.
WORKER_STOP_SECONDS = 15.


def validate_worker_guidance(text):
    if not isinstance(text, str) or not text.strip() or '\x00' in text:
        raise ValueError("worker_guidance must be nonempty text without NUL characters")


def closeout_reservation(max_seconds):
    """Reserve the end of the original adapter wall for bounded closeout."""
    if type(max_seconds) not in (int, float) or not math.isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("closeout reservation requires finite positive total max_seconds")
    return min(600., max_seconds / 3.)


async def _await_boottime(awaitable, cutoff):
    """Cancel and join protected work promptly after a same-boot suspend."""
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            if task.done():
                return task.result()
            remaining = cutoff - boottime()
            if remaining <= 0:
                raise TimeoutError("original Harbor trial deadline reached")
            done, _ = await asyncio.wait((task,), timeout=min(.05, remaining))
            if done:
                return task.result()
    except BaseException:
        task.cancel()
        # Cancellation of the caller must still join the child's existing
        # command reaping or cooperative archive-extractor shutdown.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if task.done() and not task.cancelled():
            task.exception()
        raise


# Shared task facts belong here. W's standing rules and the executor capability
# supply working-directory, frozen-code and optional-result instructions.
_TASK_NAVIGATION_COMMON = ("Absolute task paths refer to the original scientific container. "
    "The host public files are the named originals. "
    "Leave final task artifact paths untouched during experiments. Confirmed delivery publishes them. ")


# Immutable declarations pair each original transport shape with its authored navigation.
_TASK_PROFILES = MappingProxyType({
    "symbolic-regression": (
        MappingProxyType(dict(runtime="python", argv=(CONTAINER_PYTHON, "-B", "-u"),
            public_files=(("/app/regressor.py", "regressor.py"),),
            workspace_projection=MappingProxyType(dict(source="/app", copy=("regressor.py",),
                share=("training_data.npz",))),
            artifact="/app/regressor.py", bundle=False)),
        ("The public regressor.py is /app/regressor.py; training data remains at "
            "/app/training_data.npz. The original runtime is Python. Nominate and deliver the retained "
            "regressor.py itself as the artifact. Its exact confirmed bytes go to /app/regressor.py.\n"),
    ),
    "highdim-mediation-debiasing": (
        MappingProxyType(dict(runtime="shell", argv=("/usr/bin/Rscript", "--vanilla"),
            public_files=tuple(("/root/project/" + name, name) for name in
                ("starter_code.R", "helper_functions.R", "evaluation_contract.md", "run_public_check.R")),
            workspace_projection=MappingProxyType(dict(source="/root/project", copy=(
                "starter_code.R", "helper_functions.R", "evaluation_contract.md", "run_public_check.R"), share=())),
            artifact="/root/project", bundle=True, bundle_files=MappingProxyType({name: "/root/project/" + name
                for name in ("starter_code.R", "helper_functions.R")}))),
        ("The original runtime is Rscript, not Python; use R entries. The task workspace "
            "and public data are under /root/project. Public starter_code.R, helper_functions.R, "
            "evaluation_contract.md and run_public_check.R are exact originals from there. Preserve "
            "the task's Rscript command interface. Nominate and deliver one TAR artifact containing "
            "exactly the regular files starter_code.R and helper_functions.R at the archive root; "
            "both confirmed files are published to their original /root/project paths. R can create "
            "this with utils::tar(..., tar='internal'), without external archive tools or new packages. The native "
            "transport bounds the original process group with timeout; detached same-user processes "
            "remain outside this soft boundary.\n"),
    ),
    "small-area-equivalence": (
        MappingProxyType(dict(runtime="python", argv=(CONTAINER_PYTHON, "-B", "-u"),
            public_files=tuple(("/root/" + name, name) for name in
                ("draw_contract.py", "task_contract.json", "validate_submission.py")),
            workspace_projection=MappingProxyType(dict(source="/root", copy=(
                "draw_contract.py", "task_contract.json", "validate_submission.py"), share=("development",))),
            artifact="/app/small_area_submission", bundle=True)),
        ("The original runtime is Python. Public task_contract.json, draw_contract.py and "
            "validate_submission.py are exact originals under /root. Development populations remain "
            "under /root/development. Nominate and deliver one TAR artifact whose only top-level "
            "directory is small_area_submission/, containing solve.py and any authored bundled "
            "resources. Confirmed regular files are published under /app/small_area_submission. "
            "Do not put task_contract.json or draw_contract.py in the TAR: their original container "
            "bytes remain untouched and Harbor collects them under the original task contract.\n"),
    ),
    "diag-chipseq": (
        MappingProxyType(dict(runtime="python", argv=(CONTAINER_PYTHON, "-B", "-u"),
            public_files=(), artifact="/app/output", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=(), share=tuple(
                "data/" + name + ".tsv" for name in ("sample_metadata", "host_ip_counts", "spikein_ip_counts",
                    "input_reference_counts", "input_reference_region_counts", "peak_metadata")))),
            bundle_files=MappingProxyType({name: "/app/output/" + name for name in
                ("sample_qc.tsv", "experiment_summary.tsv", "peak_effects.tsv")}))),
        ("The original runtime is Python; the original environment also provides R, which authored "
            "Python code may invoke as a subprocess. Public inputs remain at /app/data/sample_metadata.tsv, "
            "/app/data/host_ip_counts.tsv, /app/data/spikein_ip_counts.tsv, "
            "/app/data/input_reference_counts.tsv, /app/data/input_reference_region_counts.tsv and "
            "/app/data/peak_metadata.tsv. No public inputs are copied to the host public directory. "
            "Nominate and deliver one TAR artifact containing exactly the regular files sample_qc.tsv, "
            "experiment_summary.tsv and peak_effects.tsv at the archive root. Their exact confirmed bytes "
            "are published to /app/output/sample_qc.tsv, /app/output/experiment_summary.tsv and "
            "/app/output/peak_effects.tsv, respectively.\n"),
    ),
    "genomic-model-ranking": (
        MappingProxyType(dict(runtime="python", argv=(CONTAINER_PYTHON, "-B", "-u"),
            public_files=(), artifact="/app/submission", bundle=True,
            workspace_projection=MappingProxyType(dict(source="/app", copy=(), share=tuple(
                "data/" + name + ".csv" for name in ("examples", "candidate_scores", "baseline_evaluation")))),
            bundle_files=MappingProxyType({name: "/app/submission/" + name for name in
                ("predictions.csv", "model_ranking.json", "predict.py")}))),
        ("The original runtime is Python. Public inputs remain at /app/data/examples.csv, "
            "/app/data/candidate_scores.csv and /app/data/baseline_evaluation.csv. No public inputs are "
            "copied to the host public directory. Nominate and deliver one TAR artifact containing exactly "
            "the regular files predictions.csv, model_ranking.json and predict.py at the archive root. "
            "Their exact confirmed bytes are published to /app/submission/predictions.csv, "
            "/app/submission/model_ranking.json and /app/submission/predict.py, respectively. Preserve "
            "the original task's predict.py command interface.\n"),
    ),
    "eeg-erp-recovery": (
        MappingProxyType(dict(runtime="python", argv=(CONTAINER_PYTHON, "-B", "-u"),
            public_files=(("/app/data/metadata.json", "metadata.json"),),
            workspace_projection=MappingProxyType(dict(source="/app", copy=("data/metadata.json",),
                share=tuple("data/" + name for name in ("eeg.npy", "stimulus_trigger.npy", "events.tsv",
                    "channels.tsv", "dev_reference_features.csv")))),
            artifact="/app/results", bundle=True,
            bundle_files=MappingProxyType({name: "/app/results/" + name for name in
                ("erp_features.csv", "erp_waveforms.csv", "qc_report.json")}))),
        ("The original runtime is Python. Public inputs remain at /app/data/eeg.npy, "
            "/app/data/stimulus_trigger.npy, /app/data/events.tsv, /app/data/channels.tsv, "
            "/app/data/metadata.json and /app/data/dev_reference_features.csv. The host metadata.json "
            "is an exact copy of /app/data/metadata.json; the other inputs stay in the container. "
            "Nominate and deliver one TAR artifact containing exactly the regular files erp_features.csv, "
            "erp_waveforms.csv and qc_report.json at the archive root. Their exact confirmed bytes are "
            "published to /app/results/erp_features.csv, /app/results/erp_waveforms.csv and "
            "/app/results/qc_report.json, respectively.\n"),
    ),
    "ode-law-discovery": (
        MappingProxyType(dict(runtime="python", argv=("/usr/bin/python3", "-B", "-u"),
            public_files=tuple(("/data/" + name, name) for name in
                ("metadata.json", "grammar.json", "check_submission.py")),
            workspace_projection=MappingProxyType(dict(source="/data", copy=(
                "metadata.json", "grammar.json", "check_submission.py"), share=("train_trajectories.csv",
                    "validation_trajectories.csv", "test_initial_conditions.csv"))),
            artifact="/results", bundle=True,
            bundle_files=MappingProxyType({name: "/results/" + name for name in
                ("equations.json", "predictions.csv", "report.md")}))),
        ("The original Python runtime is /usr/bin/python3. Public inputs remain at /data/train_trajectories.csv, "
            "/data/validation_trajectories.csv, /data/test_initial_conditions.csv, /data/metadata.json, "
            "/data/grammar.json and /data/check_submission.py. Host metadata.json, grammar.json and "
            "check_submission.py are exact copies of those original /data files; trajectories stay in the "
            "container. Nominate and deliver one TAR artifact containing exactly the regular files "
            "equations.json, predictions.csv and report.md at the archive root. Their exact confirmed "
            "bytes are published to /results/equations.json, /results/predictions.csv and /results/report.md, "
            "respectively.\n"),
    ),
    "xrd-multiphase-qpa": (
        MappingProxyType(dict(runtime="python", argv=(CONTAINER_PYTHON, "-B", "-u"),
            public_files=tuple(("/workspace/data/" + name, name) for name in
                ("grain_size_um.json", "internal_standard.json", "instrument.json", "xrf.json")),
            workspace_projection=MappingProxyType(dict(source="/workspace", copy=tuple("data/" + name
                for name in ("grain_size_um.json", "internal_standard.json", "instrument.json", "xrf.json")),
                share=("data/patterns", "data/cifs"))),
            artifact="/workspace/output/results.csv", bundle=False)),
        ("The original runtime is Python. Public inputs remain under /workspace/data/patterns/ "
            "and /workspace/data/cifs/, and at /workspace/data/grain_size_um.json, "
            "/workspace/data/internal_standard.json, /workspace/data/instrument.json and "
            "/workspace/data/xrf.json. Host grain_size_um.json, internal_standard.json, instrument.json "
            "and xrf.json are exact copies from those original container paths; patterns and CIFs stay "
            "in the container. Nominate and deliver the retained results.csv itself as the artifact. "
            "Its exact confirmed bytes go to /workspace/output/results.csv.\n"),
    ),
    **HOLDOUT12_PROFILES,
})


def task_shape(profile):
    """Explicit original task inputs and delivery targets; no core dispatch."""
    try:
        shape = _TASK_PROFILES[profile][0]
    except (KeyError, TypeError):
        raise ValueError("unsupported explicit task_profile") from None
    result = dict(shape)
    result["argv"] = list(shape["argv"])
    result["public_files"] = list(shape["public_files"])
    if "workspace_projection" in shape:
        projection = shape["workspace_projection"]
        result["workspace_projection"] = dict(source=projection["source"],
            copy=list(projection["copy"]), share=list(projection["share"]))
    for name in ("bundle_files", "bundle_roots"):
        if name in shape:
            result[name] = dict(shape[name])
    return result


_TOOL_NAMES = ("python", "python3", "cc", "c++", "gcc", "g++", "clang", "clang++", "rustc", "make")


def _tool_inventory(output):
    # Only transmit known command names. Never send raw Docker output, the
    # original PATH, or the location of any executable into a task.
    lines = output.strip().splitlines()
    if len(lines) != 2 or lines[1] != "scid-original-environment-ok" or not lines[0].startswith("scid-tools:"):
        raise ValueError("original task interpreter, packages, or effective root user are unsupported")
    found = lines[0].removeprefix("scid-tools:").split()
    if found != [name for name in _TOOL_NAMES if name in found]:
        raise ValueError("invalid original task command inventory")
    return found


def task_navigation(profile, *, tools=None):
    try:
        navigation = _TASK_PROFILES[profile][1]
    except (KeyError, TypeError):
        raise ValueError("unsupported explicit task_profile") from None
    shape = task_shape(profile)
    projection = shape.get("workspace_projection")
    if tools is not None:
        missing = [name for name in _TOOL_NAMES if name not in tools]
        navigation += ("\nLinux container PATH at setup. Found " + (", ".join(tools) or "none")
            + ". Missing " + (", ".join(missing) or "none") + ". "
            "Host packages are separate. macOS binaries cannot run in Linux.\n")
    if shape["runtime"] == "python":
        navigation += ("Use distinctive Python filenames. Even an unused inspect.py in the script "
            "directory can shadow the standard library and break imports.\n")
    if projection is not None:
        navigation += "Use ./project for the declared " + projection["source"] + " inputs and project commands. "
        if projection["copy"]:
            navigation += "Each call gets fresh copies of the declared project files. "
        if projection["share"]:
            navigation += ("Treat linked public inputs and dependencies as read-only by convention. "
                "Native same-user permissions do not enforce that convention. ")
        navigation += ("Keep builds and outputs local. "
            "Other public inputs remain at their declared absolute container paths.\n")
    return _TASK_NAVIGATION_COMMON + navigation


class _ArchiveReader:
    """Check the same extraction deadline during archive reads and skips."""
    def __init__(self, source, context):
        self.source, self.context = source, context

    def read(self, size=-1):
        # Tar metadata and compressed-member skips may request a larger read.
        # Keep deadline/cancellation checkpoints between native IO chunks.
        remaining = 65536 if size < 0 else size
        chunks = []
        while remaining:
            self.context.remaining_seconds()
            block = self.source.read(min(65536, remaining))
            self.context.remaining_seconds()
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks)

    def seek(self, offset, whence=0):
        self.context.remaining_seconds()
        value = self.source.seek(offset, whence)
        self.context.remaining_seconds()
        return value

    def tell(self):
        self.context.remaining_seconds()
        return self.source.tell()

    def __getattr__(self, name):
        return getattr(self.source, name)


def bundle_delivery_files(artifact, profile, destination, *, context=None):
    """Validate names and stream declared files within one finite IO deadline."""
    context = context or Deadline(120)
    context.remaining_seconds()
    shape = task_shape(profile)
    if not shape["bundle"]:
        raise ValueError("this task delivers its single original file directly")
    exact_files = shape.get("bundle_files")
    roots = shape.get("bundle_roots", {})
    required = set(shape.get("bundle_required", ()))
    excluded = set(shape.get("bundle_exclude", ()))
    destination = Path(destination)
    with Path(artifact).open("rb") as raw, tarfile.open(
            fileobj=_ArchiveReader(raw, context), mode="r:*") as archive:
        selected, names = [], set()
        for index, item in enumerate(archive):
            context.remaining_seconds()
            if index >= MAX_BUNDLE_FILES * 2:
                raise ValueError("delivery TAR exceeds its entry count bound")
            name = item.name.rstrip("/") if item.isdir() else item.name
            path = PurePosixPath(name)
            if (not name or "\0" in name or "\\" in name or path.is_absolute()
                    or path.as_posix() != name or any(part in {"", ".", ".."} for part in name.split("/"))
                    or len(name.encode("utf-8")) > 4096):
                raise ValueError("delivery TAR contains an invalid relative path")
            if name in excluded or any(parent.as_posix() in excluded for parent in path.parents):
                raise ValueError("delivery TAR contains an immutable task original")
            if exact_files is not None or roots:
                allowed = (not item.isdir() and name in (exact_files or {}))
                if item.isdir() and exact_files is not None:
                    allowed = any(member.startswith(name + "/") for member in exact_files)
                if path.parts[0] in roots and (item.isdir() or len(path.parts) >= 2):
                    allowed = True
            else:
                allowed = path.parts[0] == "small_area_submission" and (item.isdir() or len(path.parts) >= 2)
            if not allowed:
                raise ValueError("delivery TAR contains a path outside the editable task artifact")
            if item.isdir():
                continue
            if not item.isfile():
                raise ValueError("delivery TAR entries must be regular files")
            if name in names or item.size < 0:
                raise ValueError("delivery TAR has duplicate files or an invalid declared size")
            names.add(name)
            selected.append((item, path))
        if len(selected) > MAX_BUNDLE_FILES:
            raise ValueError("delivery TAR exceeds its file count bound")
        if exact_files is not None:
            required.update(exact_files)
        if not required.issubset(names):
            raise ValueError("delivery TAR must contain every declared task artifact file")
        if profile == "small-area-equivalence" and "small_area_submission/solve.py" not in names:
            raise ValueError("delivery TAR must include small_area_submission/solve.py")
        if any(PurePosixPath(name).parent.as_posix() in names or
               any(parent.as_posix() in names for parent in PurePosixPath(name).parents)
               for name in names):
            raise ValueError("delivery TAR has conflicting file paths")
        context.remaining_seconds()
        destination.mkdir(mode=0o700)
        delivered = []
        for item, path in sorted(selected, key=lambda row: row[1].as_posix()):
            context.remaining_seconds()
            target = destination / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with archive.extractfile(item) as source, target.open("xb") as stream:
                size = 0
                while True:
                    context.remaining_seconds()
                    block = source.read(65536)
                    context.remaining_seconds()
                    if not block:
                        break
                    size += len(block)
                    if size > item.size:
                        raise ValueError("delivery TAR decompressed file exceeds its declared bound")
                    stream.write(block)
            context.remaining_seconds()
            if size != item.size:
                raise ValueError("delivery TAR file is incomplete")
            target.chmod(0o600 | (item.mode & 0o111))
            if exact_files is not None and path.as_posix() in exact_files:
                original = exact_files[path.as_posix()]
            elif path.parts[0] in roots:
                original = str(PurePosixPath(roots[path.parts[0]]).joinpath(*path.parts[1:]))
            else:
                original = str(PurePosixPath("/app") / path)
            delivered.append((target, original))
    context.remaining_seconds()
    return delivered


async def _bundle_delivery_files(artifact, profile, destination, *, timeout, boottime_deadline=None):
    """Join the local extractor after cancellation before any final upload."""
    deadline = Deadline(min(120., timeout))
    cancelled = threading.Event()
    def remaining_seconds():
        if cancelled.is_set():
            raise TimeoutError("delivery extraction cancelled")
        if boottime_deadline is not None and boottime() >= boottime_deadline:
            raise TimeoutError("original Harbor trial deadline reached during export")
        return deadline.remaining_seconds()
    context = SimpleNamespace(remaining_seconds=remaining_seconds)
    extraction = asyncio.create_task(asyncio.to_thread(bundle_delivery_files,
        artifact, profile, destination, context=context))
    try:
        return await asyncio.shield(extraction)
    except BaseException:
        cancelled.set()
        # A cancelled await does not stop a thread. Join its next cooperative
        # checkpoint before cleanup can finish or anything can be promoted.
        while not extraction.done():
            try:
                await asyncio.shield(extraction)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if extraction.done() and not extraction.cancelled():
            extraction.exception()
        raise


def _toml(value):
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if type(value) in (int, float) and math.isfinite(value):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(part) for part in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(_toml(key) + " = " + _toml(part) for key, part in value.items()) + " }"
    raise ValueError("unsupported template value")


def render_configuration(template, bindings, *, max_seconds, model_name,
                         closeout_seconds=None, wall_deadline=None, available_seconds=None,
                         native_research_deadline=None, native_collection_deadline=None,
                         workspace_projection=None, container_boot_id=None, holdout_pool=False):
    """Render explicit host-only bindings into an ordinary user-owned TOML."""
    if not isinstance(template, str) or len(template.encode("utf-8")) > MAX_STATUS_BYTES:
        raise ValueError("configuration template exceeds its read bound")
    text = template
    for key, value in bindings.items():
        token = "__SCID_" + key + "__"
        if token not in text:
            raise ValueError("configuration template is missing " + token)
        text = text.replace(token, _toml(value))
    if re.search(r"__SCID_[A-Z_]+__", text):
        raise ValueError("configuration template contains an unbound host field")
    if len(text.encode("utf-8")) > MAX_STATUS_BYTES:
        raise ValueError("rendered configuration exceeds its read bound")
    parsed = tomllib.loads(text)
    executor = parsed.get("executor", {})
    if (executor.get("mode") not in (None, "local")
            or executor.get("config", {}).get("executor") not in (
                DOCKER_EXECUTOR, "harbor_execution:experiment")):
        raise ValueError("the host entry requires the registered docker_execution:experiment "
            "or legacy harbor_execution:experiment provider")
    expected_seconds = "unlimited" if max_seconds is None else max_seconds
    if parsed.get("budget", {}).get("max_seconds") != expected_seconds:
        raise ValueError("the research and Harbor deadlines must use the same max_seconds")
    profile = parsed.get("agent", {})
    if model_name is not None and profile.get("model") != model_name:
        raise ValueError("Harbor model_name must match the declared research model")
    provider = executor["config"].setdefault("configuration", {})
    if "holdout_pool" in provider:
        raise ValueError("the original template must leave holdout_pool to this run")
    if holdout_pool:
        provider["holdout_pool"] = True
    if workspace_projection is not None:
        projection = dict(source=workspace_projection["source"],
            copy=list(workspace_projection["copy"]), share=list(workspace_projection["share"]))
        if "workspace_projection" in provider and provider["workspace_projection"] != projection:
            raise ValueError("template workspace_projection differs from this original task profile")
        provider["workspace_projection"] = projection
    # This entry owns Harbor's task-artifact policy even when selecting the
    # shared Docker provider. Standalone Docker users may choose /app scratch.
    container_root = provider.get("container_root")
    if (isinstance(container_root, str)
            and PurePosixPath(container_root).is_relative_to("/app")):
        raise ValueError("container_root must be an exact trial scratch directory outside /app")
    # A translated VM cutoff cannot establish a shared clock for same-turn waiting.
    if "container_boot_id" in provider:
        raise ValueError("the original template must leave container_boot_id to this run")
    if container_boot_id is not None:
        if native_research_deadline is None or container_boot_id == native_research_deadline["boot_id"]:
            raise ValueError("container_boot_id requires a distinct host research clock")
        provider["container_boot_id"] = container_boot_id
    same_turn = wall_deadline is None or (native_research_deadline is not None and container_boot_id is None)
    if not same_turn and provider.get("same_turn_wait") is True:
        raise ValueError("same_turn_wait requires the original same-boot research cutoff; "
            "select same_turn_wait = false for this remote Docker runtime")
    provider.setdefault("same_turn_wait", same_turn)
    if native_research_deadline is not None:
        if native_research_deadline != wall_deadline:
            raise ValueError("native research cutoff must be the exact host wall_deadline")
        if "research_deadline" in provider and provider["research_deadline"] != native_research_deadline:
            raise ValueError("template research cutoff differs from this original run")
        provider["research_deadline"] = dict(native_research_deadline)
    if native_collection_deadline is not None:
        if (not isinstance(native_collection_deadline, dict)
                or set(native_collection_deadline) != {"boot_id", "at_boottime"}
                or native_research_deadline is None
                or native_collection_deadline.get("boot_id") != native_research_deadline["boot_id"]
                or type(native_collection_deadline.get("at_boottime")) not in (int, float)
                or not math.isfinite(native_collection_deadline["at_boottime"])
                or native_collection_deadline["at_boottime"] < native_research_deadline["at_boottime"]):
            raise ValueError("native collection cutoff must preserve the same original boot and total permission")
        if "collection_deadline" in provider and provider["collection_deadline"] != native_collection_deadline:
            raise ValueError("template collection cutoff differs from this original run")
        provider["collection_deadline"] = dict(native_collection_deadline)
    if closeout_seconds is not None:
        if (type(max_seconds) not in (int, float) or not math.isfinite(max_seconds)
                or type(closeout_seconds) not in (int, float) or not math.isfinite(closeout_seconds)
                or not 0 < closeout_seconds < max_seconds):
            raise ValueError("closeout_seconds must fit inside finite total max_seconds")
        if (not isinstance(wall_deadline, dict) or set(wall_deadline) != {"boot_id", "at_boottime"}
                or not isinstance(wall_deadline["boot_id"], str) or not wall_deadline["boot_id"]
                or type(wall_deadline["at_boottime"]) not in (int, float)
                or not math.isfinite(wall_deadline["at_boottime"]) or wall_deadline["at_boottime"] <= 0):
            raise ValueError("closeout requires the absolute boot-bound research wall_deadline")
        if "wall_deadline" in parsed["budget"]:
            raise ValueError("the original template must leave the research wall_deadline to this run")
        delivery = parsed.get("delivery", {})
        side_effects = 0.
        for key, default in (("cleanup_seconds", 15.), ("submit_seconds", 30.), ("confirm_seconds", 30.)):
            value = delivery.get(key, default)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("delivery requires finite positive " + key)
            side_effects += value
        available = closeout_seconds
        if available_seconds is not None:
            if type(available_seconds) not in (int, float) or not math.isfinite(available_seconds):
                raise ValueError("remaining total wall must be finite")
            available = min(available, available_seconds)
        a_seconds = available - side_effects - WORKER_STOP_SECONDS - PREPARE_SECONDS - EXPORT_SECONDS - CLEANUP_SECONDS
        closeout_a = delivery.get("closeout_a", {})
        original_a = closeout_a.get("max_seconds")
        if (type(original_a) not in (int, float) or not math.isfinite(original_a)
                or original_a <= 0 or a_seconds <= 0):
            raise ValueError("closeout reservation cannot fit A, delivery side effects, export and cleanup")
        closeout_a["max_seconds"] = min(original_a, a_seconds)
        parsed["budget"]["max_seconds"] = max_seconds - closeout_seconds
        parsed["budget"]["wall_deadline"] = dict(wall_deadline)
    # Inline tables preserve the parsed TOML data model without a new
    # serializer dependency or fragile edits of comments and dotted keys.
    text = "\n".join(_toml(key) + " = " + _toml(value) for key, value in parsed.items()) + "\n"
    if len(text.encode("utf-8")) > MAX_STATUS_BYTES or tomllib.loads(text) != parsed:
        raise ValueError("narrowed configuration failed its bounded TOML roundtrip")
    return text, parsed


def publish_usage(status, context):
    """Project existing cumulative usage; input_tokens already includes cache."""
    usage = status.get("usage", {})
    if not isinstance(usage, dict):
        return
    for source, target in (("input_tokens", "n_input_tokens"),
                           ("cached_input_tokens", "n_cache_tokens"),
                           ("output_tokens", "n_output_tokens")):
        value = usage.get(source)
        if type(value) is int and value >= 0:
            setattr(context, target, value)


def confirmed_artifact(status, delivery_root):
    """Select solely the exact confirmed directory-delivery operation."""
    closeout = status.get("closeout", {})
    if not isinstance(closeout, dict) or closeout.get("status") != "delivery_confirmed":
        raise ValueError("research has no confirmed directory delivery")
    confirmed = closeout.get("last_confirmed")
    if (not isinstance(confirmed, dict) or confirmed.get("status") != "confirmed"
            or confirmed.get("cleanup_confirmed") is not True
            or not re.fullmatch(r"[0-9a-f]{64}", str(confirmed.get("operation_id", "")))):
        raise ValueError("confirmed delivery operation identity is missing")
    directory = Path(delivery_root) / confirmed["operation_id"]
    manifest_path = directory / "manifest.json"
    artifact = directory / "artifact"
    for path in (manifest_path, artifact):
        if path.resolve() != path or not path.is_file():
            raise ValueError("confirmed delivery requires exact regular files")
    # This is compact delivery handoff metadata, separate from artifact bytes.
    if manifest_path.stat().st_size > MAX_STATUS_BYTES:
        raise ValueError("delivery manifest exceeds the read bound")
    manifest = json.loads(manifest_path.read_text())
    if any(manifest.get(key) != confirmed.get(key) for key in ("operation_id", "candidate_id", "artifact_ref")):
        raise ValueError("directory delivery differs from the confirmed operation")
    if manifest.get("objects", {}).get("artifact") != confirmed.get("artifact_ref"):
        raise ValueError("directory delivery artifact binding differs")
    reference = confirmed.get("artifact_ref", {})
    if type(reference.get("size_bytes")) is not int or artifact.stat().st_size != reference["size_bytes"]:
        raise ValueError("confirmed artifact size differs")
    return artifact


def finished_without_delivery(status, report, *, instance):
    """Recognize the controller's ordinary sealed A finish, without a submission."""
    if (not isinstance(report, dict) or status.get("closeout", {}) is not None
            or report.get("status") != "finish" or report.get("scientific_route") != "finish"
            or report.get("role") != "A" or status.get("instance") != instance
            or not isinstance(report.get("goal_id"), str) or not report["goal_id"]
            or report["goal_id"] != status.get("goal_id")):
        return False
    step = report.get("last_step")
    nodes = status.get("nodes")
    if type(step) is not int or step <= 0 or not isinstance(nodes, list) or not nodes:
        return False
    latest = nodes[-1]
    return (isinstance(latest, dict) and latest.get("step") == step
        and latest.get("role") == "A" and latest.get("state") == "seal_present_unverified")


def technical_pause_hold(status, terminal, *, instance):
    """Only the owner's actionable, clean original stop can retain this trial."""
    if (not isinstance(terminal,dict) or terminal.get('cleanup_confirmed') is not True
            or terminal.get('reason') != 'exited' or type(terminal.get('returncode')) is not int or terminal['returncode'] != 2
            or not isinstance(status,dict) or status.get('instance') != instance
            or not isinstance(status.get('goal_id'),str) or not status['goal_id']):
        return False
    stopped=status.get('technical_stop')
    if (not isinstance(stopped,dict) or stopped.get('phase') not in {'native_prelaunch','native_failure'}
            or stopped.get('stage') != 'technical_pause'
            or stopped.get('repair_scope') != 'worker_attempt'
            or stopped.get('recovery_available') is not True
            or stopped.get('recheck_required') is not True
            or stopped.get('supported_actions') != ['worker-resume']
            or type(stopped.get('pending_step')) is not int or stopped['pending_step'] <= 0
            or type(stopped.get('expected_attempt')) is not int or stopped['expected_attempt'] < 0):
        return False
    failure=stopped['phase']=='native_failure'
    if failure:
        number=stopped['expected_attempt']
        record=Path(instance)/'native-evidence'/f'{stopped["pending_step"]:03d}'
        if number:record=record/'continuations'/f'{number:03d}'
        if (stopped.get('native_intent_ref')!=dict(path=str(record/'native-intent.json'))
                or stopped.get('after_interrupt') is not True or stopped.get('new_context') is not False):
            return False
    elif stopped.get('reason') not in {'native_metadata_unsupported','shared_input_view_unsupported'}:
        return False
    nodes=status.get('nodes')
    if not isinstance(nodes,list) or not nodes:return False
    current=nodes[-1]
    return (isinstance(current,dict) and current.get('step') == stopped['pending_step']
        and current.get('role') == stopped.get('pending_role')
        and (current.get('state') in {'native_outcome_unsealed','automatic_recovery_stopped','automatic_recovery_paused'}
            if failure else current.get('state') == 'native_not_submitted')
        and current.get('technical_stop') == stopped)


def _recovery_action(operation, stopped, *, instance):
    """An explicit accepted operation names this exact retained source."""
    action=operation.get('action') or {}
    expected=action.get('expected_attempt',0)
    source=(stopped.get('phase')!='native_failure' or (
        action.get('after_interrupt') is True
        and action.get('native_intent_ref')==stopped.get('native_intent_ref')
        and action.get('new_context',False) is False))
    return (source and operation.get('kind') == 'controller'
        and action.get('kind') == 'worker_resume'
        and type(action.get('step')) is int and type(expected) is int
        and action.get('step') == stopped['pending_step']
        and expected == stopped['expected_attempt']
        and action.get('job_ref') == dict(path=str(Path(instance)/'jobs'/f'{stopped["pending_step"]:03d}.json')))


def _controller_process(operation):
    operation_id=operation.get('operation_id')
    process=operation.get('process')
    if (not isinstance(operation_id,str) or not re.fullmatch('[0-9a-f]{32}',operation_id)
            or not isinstance(process,dict) or process.get('task_ref') != operation_id
            or not isinstance(process.get('boot_id'),str) or not process['boot_id']
            or any(type(process.get(key)) is not int or process[key] <= 0
                for key in ('pid','start_ticks','pgid','sid','ppid'))):
        raise ValueError('recovery lost its exact controller process identity')
    return process


class _HostCommandError(RuntimeError):
    """Retain bounded diagnostics without placing private output in exceptions."""
    def __init__(self, returncode, stdout, stderr):
        super().__init__(f"bounded host transport failed (exit code {returncode})")
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class _StatusBusy(RuntimeError):
    """A status snapshot could not acquire its existing publication lock."""


async def _command(argv, *, timeout=30, output=None, env=None):
    """Bound transport processes. Scientific host work has its own supervisor."""
    if output is not None:
        with Path(output).open("ab") as stream:
            process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=stream, stderr=stream, start_new_session=True, env=env)
            try:
                await asyncio.wait_for(process.wait(), timeout)
            except BaseException:
                await stop_transport(process)
                raise
        if process.returncode:
            raise RuntimeError("host command failed; see private command log")
        return ""
    process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True, env=env)
    async def read_bounded(stream):
        chunks, size = [], 0
        while True:
            part = await stream.read(min(65536, MAX_STATUS_BYTES + 1 - size))
            if not part:
                return b"".join(chunks)
            chunks.append(part)
            size += len(part)
            if size > MAX_STATUS_BYTES:
                raise ValueError("host response exceeds its read bound")
    try:
        stdout, stderr, _ = await asyncio.wait_for(asyncio.gather(
            read_bounded(process.stdout), read_bounded(process.stderr), process.wait()), timeout)
    except BaseException:
        await stop_transport(process)
        raise
    if process.returncode:
        raise _HostCommandError(process.returncode, stdout.decode(errors="replace"),
            stderr.decode(errors="replace"))
    return stdout.decode()


async def bind_main_container(environment, private_root, task_profile="symbolic-regression"):
    """Pinned private shim: exact main query, canonical inspection, cross-check."""
    if not supported_host(version("harbor")) or type(environment) is not DockerEnvironment:
        raise ValueError("host entry requires Harbor 0.25.0 with local Docker on Linux or macOS")
    engine = list(type(environment).runtime().engine)
    if engine != ["docker"]:
        raise ValueError("only the original local Docker runtime is supported")
    result = await environment._run_docker_compose_command(
        ["ps", "--all", "--quiet", "main"], timeout_sec=15)
    identifiers = (result.stdout or "").split()
    if len(identifiers) != 1 or not re.fullmatch(r"[0-9a-f]{12,64}", identifiers[0]):
        raise ValueError("exact main-service container lookup must return one Docker identity")
    inspected = json.loads(await _command([*engine, "inspect", identifiers[0]]))
    if not isinstance(inspected, list) or len(inspected) != 1:
        raise ValueError("exact main container inspection failed")
    item = inspected[0]
    container_id = item.get("Id", "")
    labels = item.get("Config", {}).get("Labels", {})
    project = re.sub(r"[^a-z0-9_-]", "-", environment.session_id.lower())
    if not re.match(r"^[a-z0-9]", project):
        project = "0" + project
    if (not re.fullmatch(r"[0-9a-f]{64}", container_id)
            or not container_id.startswith(identifiers[0])
            or item.get("State", {}).get("Running") is not True
            or labels.get("com.docker.compose.service") != "main"
            or labels.get("com.docker.compose.project") != project):
        raise ValueError("canonical original container identity does not match this Harbor environment")
    resolved_user = environment._resolve_user(None)
    user = (str(resolved_user) if resolved_user is not None
        else item.get("Config", {}).get("User") or "0")
    shape = task_shape(task_profile)
    projection = shape.get("workspace_projection")
    projection_directories, projection_entries = set(), []
    if projection is not None:
        source = PurePosixPath(projection["source"])
        projection_directories.update((source, *source.parents))
        for mode in ("copy", "share"):
            for relative in projection[mode]:
                original = source / relative
                projection_directories.update(original.parents)
                projection_entries.append((mode, str(original)))
    if shape["runtime"] == "shell":
        readiness = (["-e", 'cat("scid-original-environment-ok\\n")']
            if PurePosixPath(shape["argv"][0]).name == "Rscript"
            else ["-c", "printf '%s\\n' scid-original-environment-ok"])
        projection_checks = ""
        for directory in sorted(projection_directories):
            original = shlex.quote(str(directory))
            projection_checks += "test ! -L " + original + "; test -d " + original + "; "
        for mode, path in projection_entries:
            original = shlex.quote(path)
            projection_checks += "test ! -L " + original + "; "
            projection_checks += ("test -f " + original + "; " if mode == "copy" else
                "{ test -f " + original + " || test -d " + original + "; }; ")
        projection_tools = " ln" if projection is not None and projection["share"] else ""
        probe_argv = ["/bin/bash", "-p", "-c", 'set -e; test "$(id -u)" = 0; '
            'for tool in setsid timeout cat stat mkfifo mkdir sleep date rm mv chmod' + projection_tools + '; do '
            'command -v "$tool" >/dev/null; done; '
            + projection_checks + 'printf "scid-tools:"; for tool in ' + " ".join(_TOOL_NAMES)
            + '; do if type -P "$tool" >/dev/null; then printf " %s" "$tool"; fi; done; '
            + 'printf "\\n"; "$@"', "scid-interpreter-probe", *shape["argv"], *readiness]
    else:
        probe = ("import os,sys; assert sys.platform=='linux' and os.geteuid()==0; ")
        if task_profile == "symbolic-regression":
            probe += ("import numpy,scipy,sklearn; "
                "assert (numpy.__version__,scipy.__version__,sklearn.__version__)==('2.0.0','1.14.0','1.5.0'); ")
        if projection is not None:
            probe += "import stat; "
            for directory in sorted(projection_directories):
                probe += "assert stat.S_ISDIR(os.lstat(" + repr(str(directory)) + ").st_mode); "
            for mode, original in projection_entries:
                probe += "m=os.lstat(" + repr(original) + ").st_mode; assert stat.S_ISREG(m)"
                probe += "; " if mode == "copy" else " or stat.S_ISDIR(m); "
        probe += ("import shutil; print('scid-tools:', *(t for t in " + repr(_TOOL_NAMES)
                  + " if shutil.which(t))); print('scid-original-environment-ok')")
        probe_argv = [shape["argv"][0], "-I", "-c", probe]
    try:
        checked = await _command([*engine, "exec", "--user", user, container_id,
            *probe_argv], timeout=15)
    except RuntimeError as error:
        raise ValueError("original task commands, interpreter, declared workspace sources, or effective root user are unsupported; no components were installed") from error
    # Docker exec already inherits the original container creation environment.
    # Harbor's phase overlay may contain inference credentials for the host agent.
    binding = dict(container_id=container_id, docker_argv=engine, environment={},
        user=user, tools=_tool_inventory(checked),
        memory_bytes=item.get("HostConfig", {}).get("Memory"),
        nano_cpus=item.get("HostConfig", {}).get("NanoCpus"))
    (private_root / "binding.json").write_text(json.dumps({**binding,
        "session_id": environment.session_id, "context_id": str(environment.context_id),
        "image": item.get("Image"), "host_config": item.get("HostConfig", {})}, sort_keys=True))
    return binding


class SciDiscoveryHarborAgent(BaseAgent):
    """Runs the host CLI, publishing only an exact confirmed task artifact."""

    def __init__(self, logs_dir, model_name=None, *, config_template, config_template_text=None,
                 scid_argv=None, max_seconds=1800, poll_seconds=2,
                 task_profile="symbolic-regression", closeout_seconds=None, worker_guidance=None, **kwargs):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        overlay = self.extra_env
        if any(key in overlay and overlay[key] != os.environ.get(key)
                for key in ("HOME", "CODEX_HOME")):
            raise ValueError("agent environment must preserve the original host HOME and CODEX_HOME")
        self._host_env = {**os.environ, **overlay}
        self._pool = None
        if "SCIBRANCH_HOLDOUT_POOL" in self._host_env or "SCIBRANCH_HOLDOUT_TASK" in self._host_env:
            from docker_execution import pool_client
            self._pool = pool_client.consume_environment(self._host_env)
        if max_seconds is not None and (type(max_seconds) not in (int, float)
                or not math.isfinite(max_seconds) or max_seconds <= 0):
            raise ValueError("max_seconds must be None or finite and positive")
        if type(poll_seconds) not in (int, float) or not .05 <= poll_seconds <= 30:
            raise ValueError("poll_seconds must be between .05 and 30")
        self.config_template = Path(config_template)
        if not self.config_template.is_absolute():
            raise ValueError("config_template must name an explicit absolute TOML file")
        if config_template_text is None:
            if not self.config_template.is_file():
                raise ValueError("config_template must name an explicit existing absolute TOML file")
        elif not isinstance(config_template_text, str):
            raise ValueError("config_template_text must be the accepted TOML original text")
        self.config_template_text = config_template_text
        if worker_guidance is not None:
            validate_worker_guidance(worker_guidance)
        self.worker_guidance = worker_guidance
        self.scid_argv = ["scid-research"] if scid_argv is None else list(scid_argv)
        if not self.scid_argv or any(not isinstance(part, str) or not part for part in self.scid_argv):
            raise ValueError("scid_argv must be an explicit command argument list")
        self.max_seconds, self.poll_seconds = max_seconds, poll_seconds
        if closeout_seconds is not None and (max_seconds is None
                or type(closeout_seconds) not in (int, float) or not math.isfinite(closeout_seconds)
                or not 0 < closeout_seconds < max_seconds):
            raise ValueError("closeout_seconds must fit inside finite total max_seconds")
        self.closeout_seconds = closeout_seconds
        self.task_profile = task_profile
        self.shape = task_shape(task_profile)
        self.private_root = Path(logs_dir).absolute() / "scidiscovery-host"
        self.private_root.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.binding = None
        self._runner = None
        self._host_terminal = None

    @staticmethod
    def name():
        return "scidiscovery-host"

    def version(self):
        return "1"

    async def setup(self, environment):
        self.binding = await bind_main_container(environment, self.private_root, self.task_profile)
        if self._pool is not None:
            from docker_execution import pool_client
            pool_client.register(self.private_root, self.binding["container_id"], *self._pool,
                memory_bytes=self.binding["memory_bytes"], nano_cpus=self.binding["nano_cpus"])

    async def _status(self, root, context, timeout=15):
        try:
            original = await _command([*self.scid_argv, "status", "--root", str(root),'--no-live-feedback'],
                timeout=timeout, env=self._host_env)
        except _HostCommandError as error:
            try:
                response = json.loads(error.stdout)
            except (ValueError, TypeError):
                response = None
            if (error.returncode == 1 and isinstance(response, dict)
                    and response.get("status") == "error" and response.get("code") == "status_busy"):
                raise _StatusBusy("status snapshot is busy with accepted publication") from None
            diagnostic = self.private_root / "status-command-error.json"
            diagnostic.write_text(json.dumps(dict(returncode=error.returncode,
                stdout=error.stdout, stderr=error.stderr), allow_nan=False))
            raise RuntimeError(f"host status command failed (exit code {error.returncode}); "
                f"see private diagnostic {diagnostic}") from error
        status = json.loads(original)
        temporary = self.private_root / "final-status.json.part"
        temporary.write_text(original)
        temporary.replace(self.private_root / "final-status.json")
        publish_usage(status, context)
        return status

    async def _operations(self, root, *, timeout):
        response=await _command([*self.scid_argv,'operations','--root',str(root)],
            timeout=timeout,env=self._host_env)
        value=json.loads(response)
        operations=value.get('operations') if isinstance(value,dict) else None
        if not isinstance(operations,list) or any(not isinstance(row,dict) for row in operations):
            raise ValueError('host operation status is malformed')
        return operations

    async def _wait_technical_recovery(self, root, context, *, deadline, monotonic_deadline, initial_status):
        """Observe explicit recovery under this trial's unchanged hard deadline.

        The accepted worker-resume operation already runs the original
        controller after its replacement. This observer never starts a model
        or continues a scientific route on the operator's behalf.
        """
        if deadline is None or monotonic_deadline is None:
            raise RuntimeError('technical pause requires the original finite Harbor deadline')
        instance=str(root.resolve())
        source=dict(initial_status['technical_stop'])
        goal=initial_status.get('goal_id')
        # Cancellation can arrive in the first status/operation await, before
        # an accepted repair has been observed. Retain its exact source first.
        self._technical_hold_binding=dict(instance=instance,goal_id=goal,technical_stop=source)
        cutoff = self._transport_cutoff - EXPORT_SECONDS if self.closeout_seconds is not None else None
        def remaining():
            return cutoff - boottime() if cutoff is not None else self._remaining_wall(deadline, monotonic_deadline)
        async def observe(call):
            return await _await_boottime(call, cutoff) if cutoff is not None else await call
        claimed=None
        while True:
            left=remaining()
            if left <= 0:raise TimeoutError('original Harbor trial deadline reached during technical pause')
            try:
                status=await observe(self._status(root,context,timeout=min(15.,left)))
            except _StatusBusy:
                left=remaining()
                if left <= 0:raise TimeoutError('original Harbor trial deadline reached during technical pause')
                await observe(asyncio.sleep(min(self.poll_seconds,left)))
                continue
            if status.get('instance') != instance or status.get('goal_id') != goal:
                raise ValueError('technical recovery changed the original research identity')
            left=remaining()
            if left <= 0:raise TimeoutError('original Harbor trial deadline reached during technical pause')
            operations=await observe(self._operations(root,timeout=min(15.,left)))
            if remaining() <= 0:raise TimeoutError('original Harbor trial deadline reached during technical pause')
            relevant=[]
            for operation in sorted(operations,key=lambda row:row.get('sequence',0)):
                sequence=operation.get('sequence')
                if type(sequence) is not int or sequence <= 0:continue
                if claimed is None and _recovery_action(operation,source,instance=instance):
                    claimed=sequence
                    self._held_recovery_operation_id=operation.get('operation_id')
                    self._held_recovery_sequence=sequence
                if claimed is not None and sequence >= claimed and operation.get('kind') == 'controller':
                    relevant.append(operation)
            self._recovery_operations=relevant
            if claimed is None and not technical_pause_hold(status,
                    dict(reason='exited',returncode=2,cleanup_confirmed=True),instance=instance):
                raise RuntimeError('original technical pause no longer permits explicit recovery')
            for operation in relevant[-1:]:
                operation_id=operation.get('operation_id')
                if operation.get('status') != 'applied':continue
                process=_controller_process(operation)
                from scidiscovery.research_loop import runtime
                if runtime.process_matches(process,operation_id):continue
                report=operation.get('result')
                if not isinstance(report,dict):raise ValueError('applied recovery has no owner result')
                closeout=status.get('closeout')
                if (isinstance(closeout,dict) and closeout.get('status') == 'delivery_confirmed'
                        or finished_without_delivery(status,report,instance=instance)):
                    return status,report
                if (report.get('status') == 'delivery_confirmed'
                        or report.get('status') == 'finish' and report.get('scientific_route') == 'finish'
                            and report.get('role') == 'A'):
                    continue  # The status read may precede this applied receipt.
                nodes=status.get('nodes') or []
                if nodes and nodes[-1].get('state') in {'running','prepared','waiting'}:
                    continue  # A later explicit accepted owner can race these reads.
                stopped=status.get('technical_stop')
                if isinstance(stopped,dict) and stopped.get('phase') in {'native_prelaunch','native_failure'}:
                    if not technical_pause_hold(status,dict(reason='exited',returncode=2,
                            cleanup_confirmed=True),instance=instance):
                        raise RuntimeError('technical recovery is unavailable under current original gates')
                elif report.get('scientific_route') != 'wait' and report.get('status') != 'paused':
                    raise RuntimeError('explicit recovery did not finish or reach an actionable original pause')
            left=remaining()
            if left <= 0:raise TimeoutError('original Harbor trial deadline reached during technical pause')
            await observe(asyncio.sleep(min(self.poll_seconds,left)))

    def _remaining_wall(self, deadline, monotonic_deadline):
        if self.closeout_seconds is not None:
            return self._transport_cutoff - boottime()
        return min(deadline-time.time(), monotonic_deadline-time.monotonic())

    async def _stop_container(self):
        if self.binding:
            await _command([*self.binding["docker_argv"], "stop", "--time", "2", self.binding["container_id"]], timeout=10)
            state = json.loads(await _command([*self.binding["docker_argv"], "inspect", self.binding["container_id"]], timeout=5))
            if len(state) != 1 or state[0].get("State", {}).get("Running") is not False:
                raise RuntimeError("original task container stopping is unconfirmed")

    async def _stop_host(self):
        if self._runner is not None and self._runner.returncode is None:
            try:
                self._runner.terminate()
            except ProcessLookupError:
                pass
            await asyncio.wait_for(self._runner.wait(), 12)
        if self._runner is not None:
            receipt = self._host_terminal
            if receipt is None:
                receipt = json.loads((self.private_root / "host-terminal.json").read_text())
            if receipt.get("cleanup_confirmed") is not True:
                raise RuntimeError("host descendant cleanup is unconfirmed")

    async def _stop_recovery_owner(self, root):
        binding=getattr(self,'_technical_hold_binding',None)
        held=getattr(self,'_held_recovery_operation_id',None)
        if binding is None and held is None:return
        result=dict(status='cleanup_unknown',cleanup_confirmed=False,held_operation_id=held)
        try:
            if not isinstance(binding,dict) or binding.get('instance') != str(root.resolve()):
                raise ValueError('held recovery source is unavailable')
            operations=await asyncio.wait_for(self._operations(root,timeout=3),3)
            matching=[row for row in operations if type(row.get('sequence')) is int
                and row['sequence'] > 0
                and _recovery_action(row,binding['technical_stop'],instance=binding['instance'])]
            if held is not None:
                matching=[row for row in matching if row.get('operation_id') == held]
            from scidiscovery.research_loop import control_operations
            if not matching:
                if held is not None:raise ValueError('exact held repair operation is unavailable')
                source=binding['technical_stop']
                result=await asyncio.to_thread(control_operations.confirm_no_held_recovery,root,
                    goal_id=binding['goal_id'],step=source['pending_step'],
                    expected_attempt=source['expected_attempt'])
            else:
                original=min(matching,key=lambda row:row['sequence'])
                held=original['operation_id']
                result['held_operation_id']=held
                sequence=original['sequence']
                self._held_recovery_operation_id=held
                self._held_recovery_sequence=sequence
                current=[row for row in operations if row.get('kind') == 'controller'
                    and type(row.get('sequence')) is int
                    and row['sequence'] >= sequence]
                if not current:raise ValueError('held recovery owner is unavailable')
                active=max(current,key=lambda row:row['sequence'])
                result=await asyncio.to_thread(control_operations.stop_held_recovery,root,
                    held_operation_id=held,active_operation_id=active['operation_id'])
        except Exception:
            pass  # The receipt keeps uncertainty; container cleanup still runs.
        finally:
            temporary=self.private_root/'held-recovery-cleanup.json.part'
            temporary.write_text(json.dumps(result,allow_nan=False))
            temporary.replace(self.private_root/'held-recovery-cleanup.json')
        if result.get('cleanup_confirmed') is not True:
            raise RuntimeError('held recovery cleanup_unknown')

    async def run(self, instruction, environment, context):
        started_boot = boottime() if self.closeout_seconds is not None else None
        started = time.time()
        if self.binding is None:
            raise RuntimeError("setup must bind the original Harbor container first")
        from scidiscovery.research_loop.generic_delivery import descriptor
        deadline = None if self.max_seconds is None else started + self.max_seconds
        monotonic_deadline=None if self.max_seconds is None else time.monotonic()+self.max_seconds
        if started_boot is not None:
            self._total_cutoff = started_boot + self.max_seconds
            self._transport_cutoff = self._total_cutoff - CLEANUP_SECONDS
            research_deadline = dict(boot_id=boot_id(),
                at_boottime=started_boot + self.max_seconds - self.closeout_seconds)
        else:
            research_deadline = None

        def transport_timeout(limit, *, total_only=False):
            if deadline is None:
                return limit
            remaining = self._remaining_wall(deadline, monotonic_deadline)
            if remaining <= 0:
                raise TimeoutError("original Harbor trial deadline reached")
            return remaining if total_only else min(limit, remaining)

        root = self.private_root / "instance"
        public = self.private_root / "public"
        public.mkdir()
        delivery = self.private_root / "delivery"
        delivery.mkdir()
        objective = self.private_root / "objective.md"
        objective.write_text(instruction)
        navigation = self.private_root / "navigation.md"
        navigation.write_text(task_navigation(self.task_profile, tools=self.binding.get("tools")))
        completed = False
        async def active():
            nonlocal completed
            container_boot_id = None
            if research_deadline is not None:
                # This read-only preflight belongs to the same total trial
                # budget. Docker contexts may point at a different Linux boot;
                # never interpret a host BOOTTIME cutoff on that remote clock.
                native_boot = await _command([*self.binding["docker_argv"], "exec", "--user", self.binding["user"],
                    self.binding["container_id"], "/bin/sh", "-c", "cat /proc/sys/kernel/random/boot_id"],
                    timeout=transport_timeout(15))
                if len(native_boot.split()) != 1:
                    raise ValueError("original Linux container boot identity unavailable")
                if native_boot.strip() != research_deadline["boot_id"]:
                    container_boot_id = native_boot.strip()
            for original, name in self.shape["public_files"]:
                await asyncio.wait_for(environment.download_file(original, public / name),
                    transport_timeout(120, total_only=True))
            adapter = descriptor(delivery)
            bindings = dict(INSTANCE_ROOT=str(root), OBJECTIVE=str(objective),
                PUBLIC_ROOT=str(public), NAVIGATION=str(navigation),
                DELIVERY_ADAPTER=adapter, CONTAINER_ID=self.binding["container_id"],
                CONTAINER_ROOT="/tmp/scid-" + uuid4().hex,
                DOCKER_ARGV=self.binding["docker_argv"], CONTAINER_ENV=self.binding["environment"],
                CONTAINER_USER=self.binding["user"])
            if deadline is not None:
                bindings["DEADLINE_EPOCH"] = deadline
            if self.config_template_text is None:
                with self.config_template.open("rb") as stream:
                    original = stream.read(MAX_STATUS_BYTES + 1)
                if len(original) > MAX_STATUS_BYTES:
                    raise ValueError("configuration template exceeds its read bound")
                template = original.decode("utf-8")
            else:
                template = self.config_template_text
            for key, value in (("CONTAINER_PYTHON_ARGV", self.shape["argv"]),
                               ("RUNNER_MODE", self.shape["runtime"])):
                if "__SCID_" + key + "__" in template:
                    bindings[key] = value
            text, parsed = render_configuration(template, bindings,
                max_seconds=self.max_seconds, model_name=self.model_name,
                closeout_seconds=self.closeout_seconds, wall_deadline=research_deadline,
                available_seconds=None if started_boot is None else self._total_cutoff-boottime(),
                native_research_deadline=research_deadline, container_boot_id=container_boot_id,
                native_collection_deadline=(dict(boot_id=research_deadline["boot_id"],
                    at_boottime=self._transport_cutoff - EXPORT_SECONDS - WORKER_STOP_SECONDS)
                    if research_deadline is not None else None),
                workspace_projection=self.shape.get("workspace_projection"), holdout_pool=self._pool is not None)
            provider = parsed["executor"]["config"].get("configuration", {})
            if (provider.get("python_argv", [CONTAINER_PYTHON, "-B", "-u"]) != self.shape["argv"]
                    or provider.get("runner_mode", "python") != self.shape["runtime"]):
                raise ValueError("task_profile requires its original runtime argv and runner_mode in the template")
            config = self.private_root / "research.toml"
            config.write_text(text)
            for verb in ("config-check", "prepare"):
                await _command([*self.scid_argv, verb, "--config", str(config)],
                    timeout=transport_timeout(60), output=self.private_root / "prepare.log",
                    env=self._host_env)
            if self.worker_guidance is not None:
                await _command([*self.scid_argv, "guidance-submit", "--root", str(root),
                    "--target", "W", "--scope", "research", "--text=" + self.worker_guidance],
                    timeout=transport_timeout(60), output=self.private_root / "worker-guidance.log",
                    env=self._host_env)
            receipt = self.private_root / "host-terminal.json"
            run_log = self.private_root / "run.log"
            deadline_argv = [] if deadline is None else ["--deadline-epoch", str(deadline)]
            if started_boot is not None:
                deadline_argv = ["--deadline-boottime", str(self._transport_cutoff - EXPORT_SECONDS),
                    "--boot-id", research_deadline["boot_id"]]
            with run_log.open("ab") as stream:
                self._runner = await asyncio.create_subprocess_exec(sys.executable, "-B",
                    str(Path(__file__).with_name("host_runner.py")), *deadline_argv,
                    *(["--combined-log"] if sys.platform == "darwin" else []),
                    "--receipt", str(receipt), "--", *self.scid_argv, "run", "--root", str(root),
                    stdin=asyncio.subprocess.DEVNULL, stdout=stream, stderr=stream, env=self._host_env)
                waiter = asyncio.create_task(self._runner.wait())
                while self._runner.returncode is None:
                    if deadline is not None:
                        transport_timeout(15)
                    try:
                        await self._status(root, context, timeout=transport_timeout(15))
                    except _StatusBusy:
                        pass  # Keep the previous snapshot and the original polling cadence.
                    try:
                        await asyncio.wait_for(asyncio.shield(waiter),
                            transport_timeout(self.poll_seconds))
                    except asyncio.TimeoutError:
                        pass
            terminal = json.loads(receipt.read_text())
            self._host_terminal = terminal
            if isinstance(terminal, dict) and terminal.get("reason") == "supervisor_error":
                raise RuntimeError(
                    f"foreground host supervisor_error ({terminal.get('error_type')}, errno {terminal.get('errno')}, "
                    f"child started {terminal.get('child_started')}, exit code {terminal.get('returncode')}, "
                    f"cleanup confirmed {terminal.get('cleanup_confirmed')}); "
                    f"see private host log {run_log} and terminal receipt {receipt}")
            if not isinstance(terminal, dict) or terminal.get("cleanup_confirmed") is not True:
                raise RuntimeError("foreground host work did not finish with confirmed cleanup")
            final_status_deadline = time.monotonic() + transport_timeout(15)
            for retry_delay in (.1, .3, .8, None):
                remaining = final_status_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("final Harbor status read deadline reached")
                try:
                    status = await self._status(root, context, timeout=transport_timeout(remaining))
                    break
                except _StatusBusy:
                    if retry_delay is None:
                        raise
                    await asyncio.sleep(transport_timeout(min(retry_delay,
                        max(0., final_status_deadline - time.monotonic()))))
            recovered_report=None
            if (deadline is not None and self._runner.returncode == 2
                    and technical_pause_hold(status,terminal,instance=str(root.resolve()))):
                status,recovered_report=await self._wait_technical_recovery(root,context,
                    deadline=deadline,monotonic_deadline=monotonic_deadline,initial_status=status)
            elif (self._runner.returncode != 0 or terminal.get("reason") != "exited"
                    or type(terminal.get("returncode")) is not int or terminal["returncode"] != 0):
                raise RuntimeError(
                    f"foreground host work failed (reason {terminal.get('reason')}, "
                    f"exit code {terminal.get('returncode')}); "
                    f"see private host log {run_log} and terminal receipt {receipt}")
            if status.get("closeout", {}) is None:
                # CLI run stdout is one terminal control report. Load it once;
                # no history or scientific originals are reopened for this gate.
                if recovered_report is not None:report=recovered_report
                else:
                    with run_log.open("rb") as stream:
                        original = stream.read(MAX_STATUS_BYTES + 1)
                    if len(original) > MAX_STATUS_BYTES:
                        raise ValueError("host terminal report exceeds its read bound")
                    report = json.loads(original)
                if not finished_without_delivery(status, report, instance=str(root.resolve())):
                    raise ValueError("research has neither confirmed delivery nor an ordinary sealed finish")
                artifact = None
            else:
                artifact = confirmed_artifact(status, delivery)
            if deadline is not None:
                transport_timeout(15)
            if artifact is None:
                # Retain the original task files for Harbor's own verifier.
                # A scientific finish supplies no candidate or success verdict.
                completed = True
                return
            if self.shape["bundle"]:
                files = await _bundle_delivery_files(artifact, self.task_profile,
                    self.private_root / "selected-files", timeout=transport_timeout(120, total_only=True),
                    boottime_deadline=None if started_boot is None else self._transport_cutoff)
            else:
                files = [(artifact, self.shape["artifact"])]
            if self.shape["bundle"] or self.shape.get("readable_delivery"):
                parents = sorted({str(PurePosixPath(original).parent) for _, original in files})
                await _command([*self.binding["docker_argv"], "exec", "--user", self.binding["user"],
                    self.binding["container_id"], "/bin/sh", "-c", 'mkdir -p -- "$@"',
                    "scid-delivery", *parents], timeout=transport_timeout(30))
            for selected, original in files:
                await asyncio.wait_for(environment.upload_file(selected, original),
                    transport_timeout(120, total_only=True))
                if deadline is not None:
                    transport_timeout(120)
            if self.shape.get("readable_delivery"):
                await _command([*self.binding["docker_argv"], "exec", "--user", self.binding["user"],
                    self.binding["container_id"], "/bin/sh", "-c", 'chmod a+r -- "$@"',
                    "scid-delivery", *(original for _, original in files)], timeout=transport_timeout(30))
                transport_timeout(30)
            completed = True
        try:
            if started_boot is None:
                await active()
            else:
                await _await_boottime(active(), self._transport_cutoff)
        except BaseException as original:
            if not completed:
                # Shield cleanup from the outer Harbor cancellation. Container
                # removal and subsequent verifier lifecycle remain Harbor-owned.
                try:
                    await finish_cleanup(self._cleanup(root, context))
                except Exception as cleanup_error:
                    if isinstance(original, Exception):
                        raise original from cleanup_error
                    raise
            raise

    async def _cleanup(self, root, context):
        # MONOTONIC grace survives a suspend past the active BOOTTIME cutoff.
        # Each owner gets a stop attempt even if an earlier one timed out.
        errors = []
        for owner, stop, seconds in (("host", self._stop_host, 12.),
                ("recovery", lambda: self._stop_recovery_owner(root), 15.),
                ("container", self._stop_container, 15.)):
            try:
                await asyncio.wait_for(stop(), seconds)
            except Exception as error:
                errors.append((owner, error))
        if root.exists():
            try:
                await asyncio.wait_for(self._status(root, context), 3.)
            except Exception:
                pass
        if errors:
            owners = ", ".join(owner for owner, _ in errors)
            raise RuntimeError(f"shutdown was not confirmed for {owners} (cleanup_unknown)") from errors[0][1]
