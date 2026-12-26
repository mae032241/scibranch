"""Managed host receipts for experiments in one already-existing Docker container."""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import math
import os
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
import time
import tempfile

from scidiscovery.research_loop import atomic_files, host_clock
from scidiscovery.operations.execution import (AdapterCapability, ExecutionInterfaceRegistration,
    LifecycleCapabilities, LocalFileDescriptor, execution_status)
from scidiscovery.operations.runtime_plugins import RuntimePluginContribution, RuntimePluginFactory
from scidiscovery.plugin_runtime.workspace import atomic_json
from scidiscovery.plugin_runtime.diagnostics import redact
from scidiscovery.research_loop import experiments as e, storage_policy as storage
from scidiscovery.research_loop.experiment_client import frozen_code_directory_capability, same_turn_wait_capability
from scidiscovery.research_loop.local_experiments import LocalExecution, RESULT_SCHEMA, artifact_directory

from .config import configure, validate
from .docker_backend import (BackendError, DockerBackend, FileMissing, FileInvalid,
    ClockSampleFailed, LaunchDeadlineReached, LaunchTransferFailed)
from .runner import validate_review_probe_candidate

EXPERIMENT_ADMISSION_VERSION = 2


# result.json is the compact result declaration/handoff. Its original is
# always transferred in full before this separate document decoding bound.
_RESULT_DECLARATION_BYTES = e.MAX_BYTES
_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
_STATES = _TERMINAL | {"submitted", "running", "cancelling", "unknown"}
_LAUNCH_CUTOFF = "deadline_before_launch"
_CLOCK_FAILURE = "vm_clock_before_launch"
_TRANSFER_FAILURE = "transfer_before_launch"
_HOST_REFUSALS = (_LAUNCH_CUTOFF, _CLOCK_FAILURE, _TRANSFER_FAILURE)
_LAUNCH_DIAGNOSTIC = "Host dispatch deadline reached before sending the runner launch command. No experiment process started."
_VM_TIMING_NOTES = {
    "late": "The host observed this VM response at or after its execution cutoff. Response timing alone cannot establish when execution stopped.",
    "boot_changed": "The host boot changed. This VM response cannot be timed against the original host cutoff.",
    "unavailable": "The host clock was unavailable when observing this VM response. Execution timing remains unconfirmed.",
}


def _timed_note(native, note):
    observation = native.get("host_cutoff_observation")
    return note if observation is None else (note + " " + _VM_TIMING_NOTES[observation]).strip()


class CollectionBootChanged(TimeoutError):
    """The accepted collection deadline cannot be compared on this host boot."""


_BACKEND_FIELDS = ("container_id", "docker_argv", "python_argv", "container_root", "max_seconds",
    "deadline_epoch", "environment", "user", "max_log_bytes", "runner_mode", "research_deadline", "collection_deadline",
    "workspace_projection", "container_boot_id")


@dataclass(frozen=True)
class _CallFacts:
    accepted: dict
    submission: dict | None
    intent: dict | None
    terminal: dict | None


class DockerExecution:
    observational_status = True
    _record_prefix = "docker"
    _validate_config = staticmethod(validate)
    _acceptance_options_error = "Docker experiments use the frozen code directory and a container scratch working directory. Use --script code/<entry> and optional arguments after --; omit --experiment-dir."

    def _record_name(self, suffix):
        return self._record_prefix + "-" + suffix

    def _make_backend(self, config):
        return DockerBackend(config)

    terminal_evidence_kind = "adapter_result"
    result_protocol = e.LOCAL_RESULT_PROTOCOL
    supports_execution_timeout = True
    supports_debug_probe = True
    prepare_has_external_effects = False

    @property
    def supports_extract_probe(self):
        return self.config.get("runner_mode", "python") in {"python", "shell"}

    @property
    def supports_review_probe(self):
        return self.config.get("runner_mode", "python") in {"python", "shell"}

    def __init__(self, config, *, frozen_interface=None, backend=None):
        self.config = self._validate_config(config, host=True)
        self.frozen_interface = frozen_interface
        self.records = e.Records(dict(self.config, execution_interface=frozen_interface)
            if frozen_interface is not None else self.config)
        # Preserve the existing exact symbolic-call target bytes: the optional
        # new mode is bound only when it was explicitly configured.
        self._target = {key: self.config.get(key) for key in _BACKEND_FIELDS
                        if key not in {"runner_mode", "research_deadline", "collection_deadline",
                                       "workspace_projection", "container_boot_id"}
                        or key in self.config}
        self.backend = backend if backend is not None else self._make_backend(
            {key: self.config[key] for key in (*_BACKEND_FIELDS, "record_dir") if key in self.config})
        self._lease = None
        self._pool = None
        if self.config.get("holdout_pool"):
            from .pool_client import Admission
            self._pool = Admission(self.config)
            self.reserve_execution = self._pool.reserve

    @staticmethod
    def lifecycle_capabilities():
        return LifecycleCapabilities(lookup_submission=True, query=True, cancel=True,
            collect=True, atomic_admission=True)

    def capabilities(self):
        contract = dict(kind="existing_docker_container", cwd="per_call_scratch",
            code="complete_host_frozen_code_directory", native_permissions="bound_existing_container",
            optional_result=dict(protocol=e.LOCAL_RESULT_PROTOCOL, path="artifacts/result.json",
                schema=RESULT_SCHEMA),
            limitations="Transport completion does not qualify scientific results. The host binds the existing container, interpreter, scratch root, user and environment. No container lifecycle management is provided.")
        if "workspace_projection" in self.config:
            contract["limitations"] += " Use ./project for declared workspace inputs and treat shared symlinks as read-only."
        items = (AdapterCapability("docker_container", "execution", "scidiscovery.docker-container.v1", 1,
            "application/json", e.encoded(contract), contract), frozen_code_directory_capability())
        # Omission preserves the exact public contracts of loaded legacy calls.
        return items + ((same_turn_wait_capability(),) if self.config.get("same_turn_wait") is True else ())

    @e.record_effect
    def prepare(self, payload, *, preparation_profile, exchange_directory,
                debug_probe=False, review_probe_candidate=None, extract_probe=False):
        if preparation_profile != "research_loop.v1" or Path(exchange_directory) != self.records.root:
            raise ValueError("Exact managed preparation context required")
        if type(extract_probe) is not bool or (extract_probe
                and (debug_probe is not True or review_probe_candidate is not None)):
            raise ValueError("Extraction requires a diagnostic probe without a review candidate")
        if extract_probe and not self.supports_extract_probe:
            raise ValueError("Extraction probe requires a supported runner mode")
        if e.proof(payload.local_path)["size_bytes"] != payload.size_bytes:
            raise e.IntegrityError("Prepared code export changed")
        return payload

    def validate_request(self, *, parent=None, new=False, change=None, command_options=None, frozen_code=False, project=None):
        options = {} if command_options is None else command_options
        if not isinstance(options, dict) or set(options) - {"arguments", "timeout_seconds", "result_declaration"}:
            raise e.CallerError(self._acceptance_options_error)
        arguments = options.get("arguments", [])
        if not isinstance(arguments, list) or any(not isinstance(item, str) or "\0" in item for item in arguments):
            raise e.CallerError("Script arguments must be strings without NUL bytes; pass them after --.")
        if "timeout_seconds" in options and (type(options["timeout_seconds"]) is not int
                or options["timeout_seconds"] <= 0):
            raise e.CallerError("--timeout-seconds must be a positive integer.")
        if "result_declaration" in options:
            try:
                e.validate_result_declaration(options["result_declaration"])
            except ValueError as error:
                raise e.CallerError(str(error)) from error
        return options

    def acceptance_metadata(self, payload, *, parent=None, new=False, change=None, command_options=None, preflight=None):
        options = preflight if preflight is not None else self.validate_request(
            parent=parent, new=new, change=change, command_options=command_options)
        arguments = options.get("arguments", [])
        metadata = dict(parent=dict(status="unknown", candidate_id=None, source="none"),
            change_intent=None, arguments=list(arguments), config_record=self.config,
            local_observation_version=1)
        if "timeout_seconds" in options:
            metadata["timeout_seconds"] = options["timeout_seconds"]
        elif "default_timeout_seconds" in self.config:
            metadata["timeout_seconds"] = self.config["default_timeout_seconds"]
        if "result_declaration" in options:
            metadata["result_declaration"] = copy.deepcopy(options["result_declaration"])
        if parent is not None or change is not None:
            metadata["note"] = "This executor records ordinary experiments; parent and change-intent flags do not declare candidate lineage."
        return metadata

    def _check_accepted(self, accepted, submission):
        if (accepted.get("scope") != self.config["scope"]
                or accepted.get("config_record") != self.config
                or self.frozen_interface is not None and accepted.get("interface") != self.frozen_interface):
            raise e.IntegrityError("Original container execution binding changed")
        if "debug_probe" in accepted and type(accepted["debug_probe"]) is not bool:
            raise e.IntegrityError("Original debug probe marker changed")
        scope = accepted.get("scope")
        review = "review_probe_candidate" in accepted
        extract = ("extract_probe" in accepted or self.config.get("extract_probe_only") is True
                or accepted.get("debug_probe") is True and isinstance(scope, dict) and scope.get("role") == "E")
        if extract:
            if (accepted.get("extract_probe") is not True or accepted.get("debug_probe") is not True
                    or not isinstance(scope, dict) or scope.get("role") not in {"E", "A"}
                    or self.config.get("extract_probe_only") is not True
                    or not self.supports_extract_probe
                    or review):
                raise e.IntegrityError("Original extraction probe execution binding changed")
        if review or (accepted.get("debug_probe") is True and isinstance(scope, dict) and scope.get("role") == "A" and not extract):
            if (not review or accepted.get("debug_probe") is not True
                    or not isinstance(scope, dict) or scope.get("role") != "A"
                    or not self.supports_review_probe):
                raise e.IntegrityError("Original review probe execution binding changed")
            try:
                validate_review_probe_candidate(accepted["review_probe_candidate"], host=True)
            except ValueError as error:
                raise e.IntegrityError("Original review probe candidate binding changed") from error
        if "timeout_seconds" in accepted and (type(accepted["timeout_seconds"]) is not int
                or accepted["timeout_seconds"] <= 0):
            raise e.IntegrityError("Original requested execution timeout changed")
        if "result_declaration" in accepted:
            try:
                e.validate_result_declaration(accepted["result_declaration"], retained=True)
            except ValueError as error:
                raise e.IntegrityError("Original requested result declaration changed") from error
        bound = accepted.get("execution_research_deadline")
        if bound is not None and (not isinstance(bound, dict) or set(bound) != {"boot_id", "at_boottime"}
                or not isinstance(bound["boot_id"], str) or not bound["boot_id"]
                or type(bound["at_boottime"]) not in (int, float)
                or not 0 < bound["at_boottime"] < float("inf")):
            raise e.IntegrityError("Original accepted research cutoff changed")
        if submission is not None:
            if (not isinstance(submission, dict) or submission.get("call_id") != accepted["call_id"]
                    or submission.get("scope") != accepted["scope"]
                    or submission.get("mechanism_binding") != accepted.get("mechanism_binding")
                    or submission.get("external_run_id") != accepted["call_id"]):
                raise e.IntegrityError("Original external execution identity changed")
        return accepted

    def fetch_file(self, source_path, destination, *, timeout_seconds=None):
        """Import a new writable file only after its bounded transfer and hash complete."""
        requested = 60.0 if timeout_seconds is None else timeout_seconds
        if type(requested) not in (int, float) or not math.isfinite(requested) or requested <= 0:
            raise ValueError("file timeout must be finite and positive")
        context = storage.Deadline(min(float(self.config.get("collection_seconds", 120)), requested))
        destination = Path(destination)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(str(destination))
        destination.parent.mkdir(parents=True, exist_ok=True)
        inventory = storage.Inventory(self.config.get("storage_policy"), context=context)
        inventory.entry()
        records = getattr(self, "records", None)
        stage_root = records.root if records is not None else destination.parent
        with tempfile.TemporaryDirectory(prefix=".scid-fetch-", dir=stage_root) as temporary:
            staged = Path(temporary) / "file"
            self.backend.read_container_file(source_path, staged, timeout_seconds=context.remaining_seconds())
            digest = hashlib.sha256()
            size = 0
            with staged.open("rb") as stream:
                while True:
                    context.remaining_seconds()
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
            inventory.file(size)
            context.remaining_seconds()
            receipt = dict(source=source_path, path=str(destination), size_bytes=size, sha256=digest.hexdigest())
            if records is not None:
                with storage.mutation(records.storage_root(), size, policy=self.config.get("storage_policy"),
                        context=context, target=destination):
                    os.link(staged, destination, follow_symlinks=False)
            else:
                os.link(staged, destination, follow_symlinks=False)
            directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return receipt

    def _load_call(self, call_id):
        accepted = self.records.accepted(call_id)
        directory = self.records.directory(call_id)
        submission = self._load_receipt(directory / "submission.json")
        intent = self._load_receipt(directory / self._record_name("dispatch.json"))
        terminal = self._load_receipt(directory / "terminal.json")
        self._check_accepted(accepted, submission)
        self._check_intent(accepted, intent)
        self._check_terminal(accepted, intent, terminal)
        return _CallFacts(accepted, submission, intent, terminal)

    @staticmethod
    def _load_receipt(path):
        return json.loads(e.read(path, e.MAX_BYTES)) if path.exists() else None

    def dispatch_lease(self, accepted):
        facts = self._load_call(accepted["call_id"])
        if accepted != facts.accepted:
            raise e.IntegrityError("Dispatch lease differs from durable accepted control")
        self._lease = (accepted["call_id"], accepted["prepared"], facts)

    def _check_intent(self, accepted, value):
        if value is None:
            return
        if (not isinstance(value, dict) or value.get("call_id") != accepted["call_id"] or value.get("scope") != accepted["scope"]
                or value.get("prepared") != accepted["prepared"]
                or value.get("target") != self._target
                or type(value.get("deadline_epoch")) not in (int, float)
                or not 0 < value["deadline_epoch"] < float("inf")):
            raise e.IntegrityError("Original dispatch intent changed")
        bound = value.get("execution_deadline")
        if bound is not None and (not isinstance(bound, dict) or set(bound) != {"boot_id", "at_boottime"}
                or not isinstance(bound["boot_id"], str) or not bound["boot_id"]
                or type(bound["at_boottime"]) not in (int, float)
                or not 0 < bound["at_boottime"] < float("inf")):
            raise e.IntegrityError("Original dispatch execution deadline changed")
        if "host_refused_at_boottime" in value:
            refused = value["host_refused_at_boottime"]
            if (bound is None or bound["boot_id"] != self.config.get("research_deadline", {}).get("boot_id")
                    or type(refused) not in (int, float) or not bound["at_boottime"] <= refused < float("inf")):
                raise e.IntegrityError("Original host dispatch refusal lacks an expired cutoff")

    def _check_terminal(self, accepted, intent, value):
        if value is None:
            return
        if intent is None:
            raise e.IntegrityError("Native terminal has no original dispatch intent")
        self._validate_native(value, accepted["call_id"])
        if (value.get("scope") != accepted["scope"]
                or value.get("mechanism_binding") != accepted.get("mechanism_binding")
                or value["state"] not in _TERMINAL or value.get("cleanup_confirmed") is not True):
            raise e.IntegrityError("Original native terminal binding changed")
        if "host_refused_at_boottime" in intent and value.get("reason") != _LAUNCH_CUTOFF:
            raise e.IntegrityError("Native terminal contradicts the original host dispatch refusal")
        if "host_cutoff_observation" in value and ("container_boot_id" not in self.config
                or "execution_deadline" not in intent or "launch_sent" in value
                or not isinstance(value["host_cutoff_observation"], str)
                or value["host_cutoff_observation"] not in _VM_TIMING_NOTES):
            raise e.IntegrityError("Invalid original VM cutoff observation")

    def _refresh_native(self, facts):
        """Refresh only at a state/submission writer boundary, never acceptance."""
        directory = self.records.directory(facts.accepted["call_id"])
        intent = self._load_receipt(directory / self._record_name("dispatch.json"))
        terminal = self._load_receipt(directory / "terminal.json")
        self._check_intent(facts.accepted, intent)
        self._check_terminal(facts.accepted, intent, terminal)
        return replace(facts, intent=intent, terminal=terminal)

    def _validate_native(self, value, call_id):
        if (not isinstance(value, dict) or value.get("call_id") != call_id
                or value.get("state") not in _STATES
                or value.get("returncode") is not None and type(value["returncode"]) is not int
                or value.get("state") == "succeeded" and value.get("returncode") != 0):
            raise e.IntegrityError("Original native state is malformed")
        identity = value.get("native_identity")
        if identity is not None and (not isinstance(identity, dict)
                or identity.get("container_id") != self.config["container_id"]):
            raise e.IntegrityError("Original native container identity changed")
        if value["state"] in _TERMINAL and (value.get("cleanup_confirmed") is not True or not identity):
            raise e.IntegrityError("Native terminal lacks confirmed original writer shutdown")
        if "science_started" in value and (
                value["science_started"] is not False or value["state"] != "failed"
                or value.get("reason") != "runner_error" or value.get("returncode") is not None
                or "science" in identity or "log_bytes" in value and value["log_bytes"] != dict(stdout=0, stderr=0)
                or value.get("log_truncated", False) not in (False, dict(stdout=False, stderr=False))):
            raise e.IntegrityError("Original runner setup refusal contradicts native execution facts")
        if value.get("reason") == "subreaper_unavailable" and (
                value["state"] != "failed" or value.get("returncode") is not None or "science" in identity
                or value.get("log_bytes") != dict(stdout=0, stderr=0)
                or value.get("log_truncated") != dict(stdout=False, stderr=False)
                or type(value.get("subreaper_errno")) is not int or value["subreaper_errno"] <= 0):
            raise e.IntegrityError("Invalid original subreaper refusal")
        if value.get("reason") in _HOST_REFUSALS and (
                value["state"] != "failed" or value.get("launch_sent") is not False
                or value.get("returncode") is not None or value.get("started_at") is not None
                or identity != dict(container_id=self.config["container_id"])):
            raise e.IntegrityError("Original host launch refusal contradicts native execution facts")
        if value.get("reason") == _CLOCK_FAILURE and ("container_boot_id" not in self.config
                or not isinstance(value.get("clock_diagnostic"), str) or not value["clock_diagnostic"]):
            raise e.IntegrityError("Invalid original host clock refusal")
        if value.get("reason") == _TRANSFER_FAILURE and (
                not isinstance(value.get("transfer_diagnostic"), str) or not value["transfer_diagnostic"]):
            raise e.IntegrityError("Invalid original host transfer refusal")

    def _retain_native(self, facts, value):
        self._validate_native(value, facts.accepted["call_id"])
        if value.get("reason") in _HOST_REFUSALS or "launch_sent" in value:
            raise e.IntegrityError("Container response cannot assert a host launch refusal")
        if "host_cutoff_observation" in value:
            raise e.IntegrityError("Container response cannot assert a host clock observation")
        bound = facts.intent.get("execution_deadline")
        if "container_boot_id" in self.config and bound is not None:
            # Observe receipt time, never infer exit time from transport delay
            # or compare UTC timestamps from two different kernels.
            try:
                if host_clock.boot_id() != bound["boot_id"]:
                    value = dict(value, host_cutoff_observation="boot_changed")
                elif host_clock.boottime() >= bound["at_boottime"]:
                    value = dict(value, host_cutoff_observation="late")
            except OSError:
                value = dict(value, host_cutoff_observation="unavailable")
        if value["state"] not in _TERMINAL:
            return value
        return self._publish_terminal(facts, value)

    def _refuse_launch(self, facts, error=None):
        terminal = dict(call_id=facts.accepted["call_id"], state="failed",
            reason=_LAUNCH_CUTOFF, launch_sent=False, returncode=None, cleanup_confirmed=True,
            native_identity=dict(container_id=self.config["container_id"]))
        if isinstance(error, LaunchTransferFailed):
            terminal.update(reason=_TRANSFER_FAILURE, transfer_diagnostic=e._diagnostic(error,
                "Docker transfer failed before launch. No experiment process started.", config=self.config))
        elif error is not None:
            terminal.update(reason=_CLOCK_FAILURE, clock_diagnostic=e._diagnostic(error,
                "VM clock check failed before launch. No experiment process started.",
                config=self.config, detail=True))
        return self._publish_terminal(facts, terminal)

    def _publish_terminal(self, facts, value):
        accepted = facts.accepted
        with self.records.lease(self._record_name("state-") + accepted["call_id"] + ".lock"):
            saved = self._load_receipt(self.records.directory(accepted["call_id"]) / "terminal.json")
            self._check_terminal(accepted, facts.intent, saved)
            if saved is not None:
                # The first terminal fact is immutable, including a success that
                # raced cancellation. Later transport observations cannot replace it.
                published = saved
            else:
                published = dict(value, call_id=accepted["call_id"], scope=accepted["scope"])
                if "mechanism_binding" in accepted:
                    published["mechanism_binding"] = accepted["mechanism_binding"]
                self._check_terminal(accepted, facts.intent, published)
                self.records.publish(accepted["call_id"], "terminal.json", published)
        if self._pool is not None:
            self._pool.finished(accepted["call_id"])
        return published

    def _native(self, facts):
        accepted = facts.accepted
        if facts.terminal is not None:
            if self._pool is not None:
                self._pool.finished(accepted["call_id"])
            return facts.terminal
        if facts.intent is None:
            return dict(call_id=accepted["call_id"], state="accepted", returncode=None)
        if "host_refused_at_boottime" in facts.intent:
            return self._refuse_launch(facts)
        # The common operation owner publishes a cleaned exception diagnosis.
        # A transport exception must not become a bare native unknown state.
        value = self.backend.state(accepted["call_id"])
        return self._retain_native(facts, value)

    @staticmethod
    def _terminal_feedback(native):
        reason = native.get("reason")
        if reason == "probe_sigsys":
            code = "probe_sigsys"
            diagnostic = ("The protected probe process received SIGSYS. This signal alone does not establish "
                "the cause or whether the entry script ran. Check the Linux syscall ABI and seccomp support "
                "on the original runtime, especially for emulated amd64. No unprotected retry was attempted.")
        elif reason == "subreaper_unavailable":
            code = reason
            diagnostic = ("The Linux runner could not enable PR_SET_CHILD_SUBREAPER to track descendants. "
                f"Linux errno {native['subreaper_errno']}. "
                "The entry script did not start. Check support in the original runtime, especially "
                "for translated images. No retry was attempted.")
        elif reason == "runner_error" and native.get("science_started") is False:
            code = reason
            diagnostic = "The container supervisor failed during setup. The entry script did not start. No runner logs were collected."
        elif reason == "runner_error" and native.get("log_errors"):
            code = reason
            diagnostic = "The container supervisor failed to save the original logs. Available streams may be incomplete."
        elif reason == _LAUNCH_CUTOFF:
            code = "execution_time_limit"
            diagnostic = _LAUNCH_DIAGNOSTIC
        elif reason == _CLOCK_FAILURE:
            code = _CLOCK_FAILURE
            diagnostic = native["clock_diagnostic"]
        elif reason == _TRANSFER_FAILURE:
            code = _TRANSFER_FAILURE
            diagnostic = native["transfer_diagnostic"]
        elif reason == "timeout":
            code = "execution_time_limit"
            diagnostic = "The original experiment reached its execution deadline. Available outputs remain retained; query or collect this same call without relaunching it."
        else:
            return {}
        return dict(public_error=dict(code=code, diagnostic=diagnostic,
            terminal_observed=True, terminal_reason=reason, returncode=native.get("returncode"),
            cleanup_confirmed=native.get("cleanup_confirmed") is True,
            elapsed_seconds=native.get("elapsed_seconds")))

    @e.record_effect
    def lookup_submission(self, submission):
        facts = self._load_call(submission.name)
        accepted = facts.accepted
        if accepted["prepared"] != submission.model_dump(mode="json"):
            raise e.IntegrityError("Lookup differs from the original prepared descriptor")
        if facts.intent is None:
            return None
        state = self._native(facts)["state"]
        return self.records.bind_external(submission.name, submission.name, state)

    def _code(self, accepted):
        source = Path(accepted["script"]["path"])
        if "code_version" in accepted:
            entry = PurePosixPath(accepted["code_version"]["entry"])
            root = source
            for _ in entry.parts:
                root = root.parent
            if root / entry != source:
                raise e.IntegrityError("Accepted export entry changed")
            return root, entry.as_posix()
        # Standalone single-file calls get an isolated launch view. Never upload
        # the call directory containing private acceptance and native receipts.
        root = self.records.directory(accepted["call_id"]) / self._record_name("code")
        root.mkdir(mode=0o700, exist_ok=True)
        destination = root / ("source" + source.suffix)
        if not destination.exists():
            os.link(source, destination, follow_symlinks=False)
        if e.proof(destination) != dict(e.proof(source), path=str(destination)):
            raise e.IntegrityError("Standalone code launch view changed")
        return root, destination.name

    @e.record_effect
    def submit(self, submission):
        lease = self._lease
        self._lease = None
        facts = (lease[2] if lease is not None and lease[:2] ==
            (submission.name, submission.model_dump(mode="json")) else self._load_call(submission.name))
        accepted = facts.accepted
        if accepted["prepared"] != submission.model_dump(mode="json"):
            raise e.IntegrityError("Submission differs from its accepted original")
        with self.records.lease(self._record_name("submit-") + submission.name + ".lock"):
            facts = self._refresh_native(facts)
            if facts.intent is not None:
                state = self._native(facts)["state"]
                return self.records.bind_external(submission.name, submission.name, state)
            if lease is None or lease[:2] != (submission.name, accepted["prepared"]):
                raise e.UnsupportedExecution("No exact accepted dispatch lease; submission is not permitted")
            code_root, entry = self._code(accepted)
            seconds = min(self.config["max_seconds"], accepted.get("timeout_seconds", float("inf")))
            bound_dispatch = "timeout_seconds" in accepted or "container_boot_id" in self.config
            host_cutoff = accepted.get("execution_research_deadline") if bound_dispatch else None
            if host_cutoff is not None:
                if host_clock.boot_id() != host_cutoff["boot_id"]:
                    raise e.UnsupportedExecution("Original research cutoff belongs to another host boot")
                # Legacy epoch-only profiles still need the remaining duration.
                seconds = min(seconds, max(0., host_cutoff["at_boottime"] - host_clock.boottime()))
            deadline = min(time.time() + seconds, self.config.get("deadline_epoch") or float("inf"))
            # This durable original precedes the first possibly uncertain Docker
            # effect. Neither lookup nor a repeated submit can issue launch again.
            intent = dict(call_id=submission.name, scope=accepted["scope"], prepared=accepted["prepared"],
                target=self._target, deadline_epoch=deadline)
            research = self.config.get("research_deadline")
            if research is not None and bound_dispatch:
                if host_clock.boot_id() != research["boot_id"]:
                    raise e.UnsupportedExecution("Original research cutoff belongs to another host boot")
                cutoff = min(host_clock.boottime() + seconds, research["at_boottime"])
                if host_cutoff is not None:
                    cutoff = min(cutoff, host_cutoff["at_boottime"])
                total = self.config.get("collection_deadline")
                if total is not None:
                    if total["boot_id"] != research["boot_id"]:
                        raise e.UnsupportedExecution("Original total cutoff belongs to another host boot")
                    cutoff = min(cutoff, total["at_boottime"])
                else:
                    cutoff = min(cutoff, host_clock.boottime() + max(0., deadline - time.time()))
                intent["execution_deadline"] = dict(boot_id=research["boot_id"], at_boottime=cutoff)
                # Persist any already-known refusal in the same atomic write.
                # A later clock reading cannot disambiguate an old dispatch.
                now = host_clock.boottime()
                if now >= cutoff:
                    intent["host_refused_at_boottime"] = now
            if self._pool is not None and self._pool.grant != submission.name:
                raise e.UnsupportedExecution("Missing exact experiment admission grant")
            e.write(self.records.directory(submission.name) / self._record_name("dispatch.json"), intent)
            if self._pool is not None:
                # From this point only a confirmed terminal can release capacity.
                self._pool.grant = None
            facts = replace(facts, intent=intent)
            launch_options = dict(deadline_epoch=deadline)
            if "execution_deadline" in intent:
                launch_options["execution_deadline"] = intent["execution_deadline"]
            logical_root = accepted.get("code_version", {}).get("logical_root", "")
            if accepted.get("extract_probe") is True:
                launch_options["extract_probe"] = True
            elif (accepted.get("debug_probe") is True
                    or isinstance(logical_root, str) and logical_root.startswith("code/")):
                launch_options["scoped_selection"] = True
            if "review_probe_candidate" in accepted:
                launch_options["review_probe_candidate"] = accepted["review_probe_candidate"]
            try:
                if "host_refused_at_boottime" in intent or (
                        "execution_deadline" in intent and host_clock.boottime() >= intent["execution_deadline"]["at_boottime"]):
                    raise LaunchDeadlineReached(_LAUNCH_DIAGNOSTIC)
                value = self.backend.launch(submission.name, code_root, entry, accepted["arguments"], **launch_options)
            except LaunchDeadlineReached:
                # Only the first dispatch owner can attest that launch was
                # never sent. A missing response or runner cannot prove this.
                state = self._refuse_launch(facts)["state"]
            except (ClockSampleFailed, LaunchTransferFailed) as error:
                state = self._refuse_launch(facts, error)["state"]
            else:
                state = self._retain_native(facts, value)["state"]
            return self.records.bind_external(submission.name, submission.name, state)

    @e.record_effect
    def status_details(self, call_id):
        facts = self._load_call(call_id)
        accepted = facts.accepted
        native = self._native(facts)
        result = dict(call_id=call_id, state=native["state"], candidate_id=None,
            evaluation_key=None, metric=None, direction=None, parent_candidate=None,
            returncode=native.get("returncode"))
        if "timeout_seconds" in accepted:
            result["timeout_seconds"] = accepted["timeout_seconds"]
        if native["state"] in _TERMINAL:
            result["terminal_reason"] = native.get("reason")
            if "elapsed_seconds" in native:
                result["elapsed_seconds"] = native["elapsed_seconds"]
            result.update(self._terminal_feedback(native))
        if native["state"] == "unknown":
            result["public_error"] = dict(code="native_terminal_missing",
                diagnostic="The original container call has no confirmed native terminal returncode and descendant-cleanup receipt. "
                    "Reconcile this same call; do not launch it again.",
                terminal_observed=False,
                cleanup="observed_group_cleaned" if native.get("cleanup_confirmed") is True else "cleanup_unknown")
            if isinstance(native.get("reason"),str):
                result["public_error"]["diagnostic"] += " Native observation: " + redact(native["reason"])[:240]
        if native.get("state") in _TERMINAL:
            result["cleanup_confirmed"] = True
            diagnostic = self._collection_feedback(accepted)
            if diagnostic is not None and not (self.records.directory(call_id) / "completed.json").exists():
                result["note"] = diagnostic["note"]
        if "host_cutoff_observation" in native:
            result["note"] = _timed_note(native, result.get("note", ""))
        return result

    @e.record_effect
    def status(self, external_run_id):
        return self._native(self._load_call(external_run_id))["state"]

    @e.record_effect
    def cancel(self, external_run_id):
        return self._cancel(self._load_call(external_run_id))

    def _cancel(self, facts):
        external_run_id = facts.accepted["call_id"]
        with self.records.lease(self._record_name("submit-") + external_run_id + ".lock"):
            facts = self._refresh_native(facts)
            native = self._native(facts)
            if native["state"] in _TERMINAL:
                return native["state"]
            if facts.intent is None:
                raise e.UnsupportedExecution("This accepted call has no dispatched original to cancel")
            return self._retain_native(facts, self.backend.cancel(external_run_id))["state"]

    @e.record_effect
    def cancel_original(self, call_id):
        facts = self._load_call(call_id)
        if facts.submission is None:
            raise e.UnsupportedExecution("Original external execution is unknown; use same-call lookup")
        return self._cancel(facts)

    def _collection_clock(self):
        """Observe the original total clock once at the collection writer boundary."""
        deadline = self.config.get("collection_deadline")
        if deadline is None:
            return time.time, self.config.get("deadline_epoch")
        try:
            boot = host_clock.boot_id()
        except OSError as error:
            raise BackendError("Original collection boot identity unavailable (" + type(error).__name__ + ")") from error
        if boot != deadline["boot_id"]:
            raise CollectionBootChanged("Original trial collection clock belongs to another boot")
        return host_clock.boottime, deadline["at_boottime"]

    @staticmethod
    def _collection_remaining(context, total_deadline):
        timeout = context.remaining_seconds()
        clock, deadline = total_deadline
        if deadline is not None:
            timeout = min(timeout, deadline - clock())
        if timeout <= 0:
            raise TimeoutError("Original trial collection deadline reached")
        return timeout

    def _transfer(self, accepted, relative, destination, retained, context, inventory, total_deadline):
        self._collection_remaining(context, total_deadline)
        inventory.entry()
        inventory.limit("max_files", inventory.files + 1)
        call_id = accepted["call_id"]
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if destination.resolve() != destination:
            raise e.IntegrityError("Retained transfer destination changed")
        # Only atomic, sealed final names are completed transfer facts. A retry
        # reuses that original; incomplete parts never become scientific files.
        if destination.exists():
            if destination.name not in os.listdir(destination.parent) or destination.is_dir():
                raise FileInvalid("Retained output does not match its original name")
        else:
            with storage.mutation(self.records.storage_root(), 0, policy=self.config.get("storage_policy"),
                    context=context, target=destination):
                timeout = self._collection_remaining(context, total_deadline)
                self.backend.read_file(call_id, relative, destination, max_bytes=None,
                    timeout_seconds=timeout)
        self._collection_remaining(context, total_deadline)
        item = e.proof(destination, context=context)
        if destination.stat().st_mode & 0o777 != 0o400:
            raise e.IntegrityError("Backend transfer did not seal its original")
        retained[relative] = item
        inventory.file(item["size_bytes"])
        return item

    def _declared_outputs(self, rows, output_root, author_diagnostics, context):
        # Reserve names on the destination volume before any download. Even
        # missing files (including CLI-only result.json) must keep their slot
        # on retry. Exclusive creation applies the volume's actual case and
        # Unicode rules without treating a placeholder as a retained original.
        selected = []
        with tempfile.TemporaryDirectory(dir=output_root.parent, prefix="") as temporary:
            root = Path(temporary)
            (root / "result.json").touch(exist_ok=False)
            directories = set()
            attempted = {"result.json"}
            for index, row in enumerate(rows if isinstance(rows, list) else []):
                context.remaining_seconds()
                field = "outputs[" + str(index) + "]"
                if index >= self.config["max_output_files"]:
                    author_diagnostics.append(dict(field=field, code="declared_output_count_limit"))
                    continue
                name = row.get("path") if isinstance(row, dict) else None
                if not isinstance(name, str):
                    continue
                path = PurePosixPath(name)
                try:
                    safe = ("\0" not in name and "\\" not in name and not path.is_absolute()
                        and ".." not in path.parts and path.as_posix() == name and len(path.parts) >= 2
                        and path.parts[0] == "artifacts" and len(name.encode("utf-8")) <= 4096
                        and all(len(part.encode("utf-8")) <= 255 for part in path.parts))
                    if safe:
                        e.validate_relative_file_name(name.removeprefix("artifacts/"))
                except ValueError:
                    safe = False
                if not safe:
                    author_diagnostics.append(dict(field=field, code="declared_output_path_invalid"))
                    continue
                relative = PurePosixPath(*path.parts[1:]).as_posix()
                if relative in attempted:
                    continue
                attempted.add(relative)
                created = []
                try:
                    parent = root
                    for part in path.parts[1:-1]:
                        parent /= part
                        if parent not in directories:
                            parent.mkdir()
                            created.append(parent)
                    (parent / path.name).touch(exist_ok=False)
                except OSError as error:
                    if error.errno not in (errno.EEXIST, errno.ENAMETOOLONG):
                        raise
                    for directory in reversed(created):
                        directory.rmdir()
                    code = "declared_output_path_conflict" if error.errno == errno.EEXIST else "declared_output_path_invalid"
                    author_diagnostics.append(dict(field=field, code=code))
                    continue
                directories.update(created)
                selected.append((field, name, relative))
        return selected

    def _completion(self, accepted, native):
        call_id = accepted["call_id"]
        directory = self.records.directory(call_id)
        # One owned slot per call, under the collection writer lease. Never
        # search the author's output directory for temporary-looking names.
        (directory / ".docker-transfer.pending").unlink(missing_ok=True)
        total_deadline = self._collection_clock()
        clock, deadline = total_deadline
        seconds = e.collection_operation_seconds(self.config)
        if deadline is not None:
            seconds = min(seconds, deadline - clock())
        if seconds <= 0:
            raise TimeoutError("Original trial collection deadline reached")
        context = storage.Deadline(seconds)
        inventory = storage.Inventory(self.config.get("storage_policy"), context=context)
        retained = {}
        refused = native.get("reason") in _HOST_REFUSALS
        setup_failed = native.get("science_started") is False
        if refused or setup_failed:
            diagnostic = self._terminal_feedback(native)["public_error"]["diagnostic"]
            # Project the diagnostic locally. A setup failure may leave
            # pre-existing files that never belonged to this attempt.
            logs = []
            for name, data in (("stdout", b""), ("stderr", (diagnostic + "\n").encode())):
                self._collection_remaining(context, total_deadline)
                inventory.entry()
                inventory.file(len(data))
                path = directory / (name + ".raw")
                with storage.mutation(self.records.storage_root(), len(data), policy=self.config.get("storage_policy"),
                        context=context, target=path):
                    atomic_files.publish_bytes(path, data, existing_ok=True)
                logs.append(e.proof(path, context=context))
        else:
            logs = [self._transfer(accepted, "control/" + name + ".raw", directory / (name + ".raw"),
                retained, context, inventory, total_deadline) for name in ("stdout", "stderr")]
        outputs = []
        author_diagnostics = []
        cli_declaration = accepted.get("result_declaration")
        value = None
        result = None
        debug_probe = accepted.get("debug_probe") is True
        subreaper_failed = native.get("reason") == "subreaper_unavailable"
        if subreaper_failed and any(item["size_bytes"] for item in logs):
            raise e.IntegrityError("Original streams contradict subreaper refusal")
        if refused or setup_failed or subreaper_failed:
            result = dict(status="not_started", metrics=[], outputs=[])
        elif debug_probe:
            result = dict(status="debug_probe", metrics=[], outputs=[])
        else:
            output_root = artifact_directory(self.records.config, call_id)
            result_path = output_root / "result.json"
            try:
                original = self._transfer(accepted, "work/artifacts/result.json", result_path,
                    retained, context, inventory, total_deadline)
            except FileMissing:
                if cli_declaration is not None:
                    value, merge_diagnostics = LocalExecution.merge_result_declarations(
                        dict(version=1, metrics=[], outputs=[]), cli_declaration)
                    author_diagnostics.extend(merge_diagnostics)
                else:
                    result = dict(status="missing", metrics=[], outputs=[],
                        detail="Pass --register/--retain on exp run or write artifacts/result.json with version=1, metrics and outputs to declare scientific results.")
            except FileInvalid:
                result = dict(status="invalid", metrics=[], outputs=[],
                    diagnostic="result_file_invalid",
                    detail="Write artifacts/result.json as an ordinary regular JSON file.")
            else:
                outputs.append(dict(original, name="result.json"))
                try:
                    def nonfinite(_):
                        raise ValueError("Nonfinite JSON value")
                    file_value = json.loads(e.read(result_path, _RESULT_DECLARATION_BYTES), parse_constant=nonfinite)
                except (ValueError, OverflowError, RecursionError):
                    bounded = original["size_bytes"] > _RESULT_DECLARATION_BYTES
                    result = dict(status="unavailable" if bounded else "invalid", metrics=[], outputs=[],
                        diagnostic="result_declaration_document_bound" if bounded else "result_json_invalid",
                        detail=("The complete result.json original is retained; its compact declaration exceeds the document decoding bound."
                                if bounded else "result.json must contain strict JSON"), details_ref="result.json")
                else:
                    value, merge_diagnostics = LocalExecution.merge_result_declarations(file_value, cli_declaration)
                    author_diagnostics.extend(merge_diagnostics)
            if result is None:
                rows = value.get("outputs", []) if isinstance(value, dict) else []
                for field, name, relative in self._declared_outputs(rows, output_root, author_diagnostics, context):
                    try:
                        item = self._transfer(accepted, "work/" + name, output_root / relative,
                            retained, context, inventory, total_deadline)
                    except FileMissing:
                        author_diagnostics.append(dict(field=field, code="declared_output_missing"))
                        continue
                    except FileInvalid:
                        author_diagnostics.append(dict(field=field, code="declared_output_file_invalid"))
                        continue
                    except OSError as error:
                        if error.errno != errno.ENAMETOOLONG:
                            raise
                        author_diagnostics.append(dict(field=field, code="declared_output_path_invalid"))
                        continue
                    outputs.append(dict(item, name=relative))
                result = LocalExecution.parse_result(value, outputs)
                if author_diagnostics:
                    result.setdefault("diagnostics", []).extend(author_diagnostics)
        proofs = [e.proof(directory / "accepted.json"), e.proof(directory / self._record_name("dispatch.json")),
            e.proof(directory / "terminal.json"), *logs]
        completed = dict(call_id=call_id, scope=accepted["scope"], mechanism_binding=accepted.get("mechanism_binding"),
            status=execution_status(native["state"]), native_state=native["state"],
            candidate_id=None, run_id=None, model=None, parent=accepted["parent"], change_intent=None,
            returncode=native.get("returncode"), outputs=outputs, result=result, proofs=proofs,
            note="Observed original task-container execution and declared results; scientific validity remains unqualified.")
        if refused or setup_failed:
            completed["note"] = diagnostic + " The retained streams are from the host dispatcher."
        elif subreaper_failed:
            completed["note"] = "The container supervisor stopped before starting the entry script."
        elif debug_probe:
            completed["note"] = "Observed original debug-probe execution; only stdout and stderr are retained."
        completed["note"] = _timed_note(native, completed["note"])
        if "timeout_seconds" in accepted:
            completed["timeout_seconds"] = accepted["timeout_seconds"]
        if "reason" in native:
            completed["terminal_reason"] = native["reason"]
        if "elapsed_seconds" in native:
            completed["elapsed_seconds"] = native["elapsed_seconds"]
        completed.update(self._terminal_feedback(native))
        if result.get("status") in {"missing", "invalid", "unavailable"} or result.get("diagnostics"):
            completed["note"] += " Correct the result declaration or unavailable artifacts in a new experiment; retained result diagnostics identify the affected fields. Available observations remain retained."
        truncated = native.get("log_truncated")
        if truncated is True or isinstance(truncated, dict) and any(truncated.values()):
            completed["note"] += " Raw log capture reached its configured byte limit; the retained logs are incomplete."
        collected = tuple(LocalFileDescriptor(name="output-" + str(index), local_path=item["path"],
            size_bytes=item["size_bytes"], media_type="application/octet-stream")
            for index, item in enumerate([*logs, *outputs]))
        collection = dict(call_id=call_id, scope=accepted["scope"],
            outputs=[item.model_dump(mode="json") for item in collected])
        if "mechanism_binding" in accepted:
            collection["mechanism_binding"] = accepted["mechanism_binding"]
        collection_path = directory / "collected.json"
        self._collection_remaining(context, total_deadline)
        if collection_path.exists():
            if json.loads(e.read(collection_path)) != collection:
                raise e.IntegrityError("Interrupted collection descriptor binding changed")
        else:
            self.records.publish(call_id, "collected.json", collection)
        self._collection_remaining(context, total_deadline)
        self.records.publish(call_id, "completed.json", completed)
        return completed

    def _saved_completion(self, facts):
        accepted = facts.accepted
        directory = self.records.directory(accepted["call_id"])
        path = directory / "completed.json"
        if not path.exists():
            return None
        value = json.loads(e.read(path))
        native = facts.terminal
        if (native is None or any(value.get(key) != accepted.get(key) for key in ("call_id", "scope", "mechanism_binding"))
                or value.get("native_state") != native["state"] or value.get("status") != execution_status(native["state"])):
            raise e.IntegrityError("Completed execution binding changed")
        for item in [*value["proofs"], *value.get("outputs", [])]:
            actual = e.proof(item["path"])
            if any(actual.get(key) != item[key] for key in ("path", "size_bytes", "file_stat") if key in item):
                raise e.IntegrityError("Completed execution original changed")
        return value

    def _collection_feedback(self, accepted):
        path = self.records.directory(accepted["call_id"]) / self._record_name("collection-diagnostic.json")
        if not path.exists():
            return None
        value = json.loads(e.read(path, e.MAX_BYTES))
        if (value.get("call_id") != accepted["call_id"] or value.get("scope") != accepted["scope"]
                or value.get("code") not in {"collection_transport_unavailable", "collection_storage_limit"}
                or not isinstance(value.get("note"), str)):
            raise e.IntegrityError("Collection diagnostic binding changed")
        return value

    def _result(self, facts, *, retry_collection=False):
        accepted = facts.accepted
        call_id = accepted["call_id"]
        saved = self._saved_completion(facts)
        if saved is not None:
            return saved
        native = self._native(facts)
        if native["state"] not in _TERMINAL:
            return dict(call_id=call_id, status="unknown", native_state=native["state"],
                note=_timed_note(native,
                    "Original execution has no confirmed terminal returncode and descendant-cleanup receipt; reconcile this same call without relaunch."
                    + (" Native observation: " + redact(native["reason"])[:240] if isinstance(native.get("reason"),str) else "")))
        facts = replace(facts, terminal=native)
        diagnostic = self._collection_feedback(accepted)
        if diagnostic is not None and not retry_collection:
            return dict(call_id=call_id, status="unknown", native_state=native["state"],
                returncode=native.get("returncode"), note=_timed_note(native, diagnostic["note"]),
                **(dict(public_error=diagnostic["public_error"]) if "public_error" in diagnostic else {}))
        # A native terminal marker alone cannot finish collection while another
        # host writer owns file transfer and publication.
        try:
            with self.records.lease(self._record_name("writer-") + call_id + ".lock"):
                try:
                    return self._saved_completion(facts) or self._completion(accepted, native)
                except (BackendError, TimeoutError, storage.StorageQuotaExceeded) as error:
                    if isinstance(error, storage.StorageQuotaExceeded):
                        code, note = "collection_storage_limit", "Output collection reached the frozen storage limit; preserve the known native outcome and request an explicit retention limit change before retrying this call's collection."
                    else:
                        code, note = "collection_transport_unavailable", "Output transfer is unavailable; preserve the known native outcome and retry collection for this exact call when transport is available."
                    if isinstance(error, CollectionBootChanged):
                        note = "Keep the original terminal receipt. The host clock changed before collection."
                        cause = e._diagnostic(error, "Original trial collection clock belongs to another boot",
                                              config=self.config, detail=False)
                    else:
                        cause = e._diagnostic(error, "Task-container output collection failed", config=self.config, detail=True)
                    public_error = dict(code=type(error).__name__, diagnostic=cause,
                        returncode=native.get("returncode"), terminal_observed=True,
                        cleanup="observed_group_cleaned")
                    note += " " + cause
                    note += " Use query for the known native state; collect retries only this original call's outputs."
                    atomic_json(self.records.directory(call_id) / self._record_name("collection-diagnostic.json"),
                        dict(call_id=call_id, scope=accepted["scope"], code=code, note=note, public_error=public_error))
                    return dict(call_id=call_id, status="unknown", native_state=native["state"],
                        returncode=native.get("returncode"), note=_timed_note(native, note), public_error=public_error)
        except BlockingIOError as error:
            note = e._diagnostic(error, "Original output collection still owns its writer lease; retry this exact call",
                config=self.config, detail=True)
            return dict(call_id=call_id, status="unknown", native_state=native["state"],
                returncode=native.get("returncode"), note=_timed_note(native, note),
                public_error=dict(code=type(error).__name__, diagnostic=note, terminal_observed=True))

    @e.record_effect
    def result(self, call_id):
        return self._result(self._load_call(call_id))

    @e.record_effect
    def collect(self, external_run_id):
        return self._collect(self._load_call(external_run_id))

    def _collect(self, facts):
        external_run_id = facts.accepted["call_id"]
        result = self._result(facts, retry_collection=True)
        if result.get("status") not in {"known_success", "known_failed"}:
            raise e.UnsupportedExecution(result.get("note", "Original output collection is unresolved; preserve this call"))
        value = json.loads(e.read(self.records.directory(external_run_id) / "collected.json"))
        directory = self.records.directory(external_run_id)
        logs = [item for name in ("stdout", "stderr") for item in result["proofs"]
            if item["path"] == str(directory / (name + ".raw"))]
        if len(logs) != 2:
            raise e.IntegrityError("Collected execution lost its genuine raw logs")
        expected = [LocalFileDescriptor(name="output-" + str(index), local_path=item["path"],
            size_bytes=item["size_bytes"], media_type="application/octet-stream").model_dump(mode="json")
            for index, item in enumerate([*logs, *result.get("outputs", [])])]
        if (value.get("call_id") != external_run_id or value.get("scope") != self.config["scope"]
                or value.get("mechanism_binding") != result.get("mechanism_binding") or value.get("outputs") != expected):
            raise e.IntegrityError("Collected execution descriptor binding changed")
        return tuple(LocalFileDescriptor.model_validate(item) for item in expected)

    @e.record_effect
    def collect_original(self, call_id):
        facts = self._load_call(call_id)
        if facts.submission is None:
            raise e.UnsupportedExecution("Original external execution is unknown; use same-call lookup")
        return self._collect(facts)

    scientific_source = staticmethod(LocalExecution.scientific_source)
    public_result = staticmethod(LocalExecution.public_result)


def build(context):
    if context.execution_host_services is not None:
        raise e.UnsupportedExecution("Docker experiments support ordinary managed W admission; formal reviewed-subject execution-resource policy is unsupported")
    return RuntimePluginContribution(execution_adapters={"experiment": DockerExecution(
        json.loads(context.config_bytes), frozen_interface=context.frozen_execution_interface)})


REGISTRATION = ExecutionInterfaceRegistration("docker_execution", "1", RuntimePluginFactory(build, configure=configure),
    scientific_source=DockerExecution.scientific_source, projection_contract="scidiscovery.local-projections.v1")
