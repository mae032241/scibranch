"""Exact local cached-image binding; installed Harbor and task bytes stay intact."""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import subprocess
from types import FunctionType, MethodType, SimpleNamespace
from uuid import uuid4

from harbor.environments.base import BaseEnvironment
from harbor.environments.docker.docker import DockerEnvironment

from harbor.environments.definition import (
    should_upload_environment_dir,
    should_use_prebuilt_docker_image,
)

CACHED_COMPOSE = Path(__file__).absolute().parent / "docker-compose-cached.yaml"
CACHED_COMPOSE_TEXT = (
    "services:\n  main:\n    image: ${PREBUILT_IMAGE_NAME}\n"
    "    pull_policy: never\n    command: [ \"sh\", \"-c\", \"sleep infinity\" ]\n"
)


def bounded_score_resources(config):
    """Return the complete score reservation only with auxiliary headroom.

    The main keeps its effective declared resources. The sidecar receives the
    remainder; the synchronous, cleaned-before-start probe uses this same total.
    """
    cpus, memory = config.get("cpus"), config.get("memory_mb")
    # Docker's CPU quota period and minimum memory limit also apply to the
    # sidecar. Leave a usable minimum for both services rather than only a
    # mathematically positive remainder.
    if (type(cpus) not in (int, float) or not math.isfinite(cpus) or not 0.01 <= cpus <= 3.99):
        return None
    if (not float(cpus * 10**9).is_integer()
        or type(memory) is not int or not 6 <= memory <= 4090
        or config.get("os") != "linux" or config.get("gpus") not in (None, 0)
        or config.get("tpu") is not None):
        return None
    return dict(cpus=4, memory_mb=4096)


def bounded_score_service_limits(config):
    if bounded_score_resources(config) is None:
        raise RuntimeError("effective verifier resources have no bounded-score auxiliary headroom")
    main_cpu = round(config["cpus"] * 10**9)
    return {"main": (main_cpu, config["memory_mb"] * 2**20),
        DockerEnvironment._EGRESS_CONTROL_SERVICE_NAME:
            (4 * 10**9 - main_cpu, (4096 - config["memory_mb"]) * 2**20)}


def bind_bounded_score_limits(environment, config):
    """Use Harbor's final generated overlay, preserving the main declaration."""
    limits = bounded_score_service_limits(config)
    original = environment._write_egress_control_services_compose_file
    def write(instance):
        path = original()
        if path is None:
            raise RuntimeError("bounded scoring requires the exact egress sidecar overlay")
        document = json.loads(path.read_text())
        for service, (nanocpus, memory) in limits.items():
            document["services"].setdefault(service, {}).update(
                cpus=f"{nanocpus / 10**9:.9f}", mem_limit=memory, memswap_limit=memory)
        path.write_text(json.dumps(document, indent=2))
        return path
    environment._write_egress_control_services_compose_file = MethodType(write, environment)
    return limits


async def confirm_bounded_score_limits(environment, limits):
    from .native_agent import command
    ids = (await command(DockerEnvironment._engine_cmd("container", "ls", "--all", "--quiet", "--no-trunc",
        "--filter", "label=com.docker.compose.project=" + environment.session_id), timeout=15)).decode().split()
    if not ids:
        raise RuntimeError("bounded score has no inspectable containers")
    observed = json.loads(await command(DockerEnvironment._engine_cmd("container", "inspect", *ids), timeout=15))
    services = {}
    for item in observed:
        service = item.get("Config", {}).get("Labels", {}).get("com.docker.compose.service")
        host = item.get("HostConfig", {})
        if (service not in limits or service in services
            or (host.get("NanoCpus"), host.get("Memory"), host.get("MemorySwap"))
                != (limits[service][0], limits[service][1], limits[service][1])):
            raise RuntimeError("actual bounded score container CPU/memory limits differ")
        services[service] = dict(container_id=item["Id"], nanocpus=host["NanoCpus"],
            memory_bytes=host["Memory"], memory_swap_bytes=host["MemorySwap"])
    if services.keys() != limits.keys():
        raise RuntimeError("bounded score container service set differs")
    return services


def effective_constructor_config(task_config, runtime_config):
    """Freeze the independent expected value using Harbor's own override logic.

    BaseEnvironment mutates the supplied task config during construction. Never
    retain that same object as the expected value: doing so hid the old smoke bug.
    This probe invokes no constructor, filesystem hashing, Docker, or model.
    """
    probe = SimpleNamespace(task_env_config=task_config.model_copy(deep=True))
    for name in ("cpus", "memory_mb", "storage_mb", "gpus", "tpu"):
        setattr(probe, "_override_" + name, getattr(runtime_config, "override_" + name))
    BaseEnvironment._maybe_override_task_env_config(probe)
    return probe.task_env_config.model_dump(mode="json")


def kernel_probe_name(session):
    return "loopx-kernel-" + hashlib.sha256(session.encode()).hexdigest()[:24]


def exact_probe_ids(runner, cls, name):
    result = runner(cls._engine_cmd("container", "ls", "--all", "--quiet", "--no-trunc",
                                   "--filter", "name=^/" + name + "$"),
                    capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise RuntimeError("could not observe exact kernel probe container identity")
    return result.stdout.split()


def cleanup_kernel_probe(runner, cls, record):
    """Remove only this dispatched probe, after matching its private attempt label."""
    record["cleanup_confirmed"] = False
    try:
        ids = exact_probe_ids(runner, cls, record["name"])
        if ids:
            if len(ids) != 1:
                raise RuntimeError("exact kernel probe name has multiple container identities")
            inspected = runner(cls._engine_cmd("container", "inspect", ids[0]),
                               capture_output=True, text=True, timeout=5)
            values = json.loads(inspected.stdout) if inspected.returncode == 0 else []
            if (len(values) != 1 or values[0].get("Id") != ids[0]
                or values[0].get("Config", {}).get("Image") != record["image"]
                or any(values[0].get("Config", {}).get("Labels", {}).get(key) != value
                       for key, value in record["labels"].items())):
                raise RuntimeError("kernel probe container ownership differs; reconcile without removal")
            record["container_id"] = ids[0]
            try:
                removed = runner(cls._engine_cmd("container", "rm", "--force", ids[0]),
                                 capture_output=True, text=True, timeout=5)
                record["remove_returncode"] = removed.returncode
            except Exception as exc:
                record["remove_exception"] = type(exc).__name__
        record["remaining"] = exact_probe_ids(runner, cls, record["name"])
        record["cleanup_confirmed"] = not record["remaining"]
    except Exception as exc:
        record["cleanup_exception"] = type(exc).__name__
    return record["cleanup_confirmed"]


def confirm_kernel_probe_cleanup(records, *, runner=None):
    """Independently observe exact probe names after the shared project cleanup."""
    runner = subprocess.run if runner is None else runner
    for record in records:
        try:
            record["final_remaining"] = exact_probe_ids(runner, DockerEnvironment, record["name"])
            record["final_cleanup_confirmed"] = not record["final_remaining"]
        except Exception as exc:
            record["final_cleanup_exception"] = type(exc).__name__
            record["final_cleanup_confirmed"] = False
    return all(record.get("final_cleanup_confirmed") is True for record in records)


@contextmanager
def cached_constructor_identity(role_bindings, *, probe_records=None, publish_probe=None, probe_runner=None,
                                forbid_probe=False):
    """Avoid reading bundled hidden payload merely to name an unused build tag.

    Only the exact admitted sessions/directories/configs receive a label derived
    from their already pinned cached digest. start_cached_environment still owns
    strict prebuilt admission and prohibits all build/pull paths. No installed
    source is edited; restore the descriptor even when construction fails.
    """
    missing = object()
    previous = DockerEnvironment.__dict__.get("environment_id", missing)
    previous_probe = DockerEnvironment.__dict__["_egress_control_kernel_support"]
    previous_init = DockerEnvironment.__dict__["__init__"]
    records = [] if probe_records is None else probe_records
    publish = (lambda value: None) if publish_probe is None else publish_probe
    runner = subprocess.run if probe_runner is None else probe_runner
    restricted = [(session, role) for session, role in role_bindings.items() if role.get("sidecar_image")]
    if len(restricted) > 1:
        raise RuntimeError("cached constructor context requires one exact verifier probe role")
    def guarded_init(environment, environment_dir, environment_name, session_id, trial_paths,
                     task_env_config, *args, **kwargs):
        role = role_bindings.get(session_id)
        if role is None or environment_dir != role["environment_dir"]:
            raise RuntimeError("cached constructor refuses unbound identity or directory before kernel probe")
        if role.get("declared_config") is not None and task_env_config.model_dump(mode="json") != role["declared_config"]:
            raise RuntimeError("cached constructor raw task declaration differs before kernel probe")
        return previous_init(environment, environment_dir, environment_name, session_id, trial_paths,
                             task_env_config, *args, **kwargs)
    def identity(environment):
        role = role_bindings.get(environment.session_id)
        if (role is None or environment.environment_dir != role["environment_dir"]
            or environment.task_env_config.model_dump(mode="json") != role["original_config"]):
            raise RuntimeError("cached constructor refuses unbound identity, directory, or effective configuration")
        image = role["image"]
        if not image.startswith("sha256:") or len(image) != 71:
            raise RuntimeError("cached constructor requires an exact image digest")
        return "cached-only-" + image[7:]
    if restricted:
        session, role = restricted[0]
        native = previous_probe.__func__
        native = getattr(native, "__wrapped__", native)
        attempted = False
        def probe(cls):
            nonlocal attempted
            if forbid_probe:
                raise RuntimeError("deferred work refuses an auxiliary kernel probe before dispatch")
            if attempted:
                raise RuntimeError("kernel probe already attempted; reconcile without resubmission")
            attempted = True
            token = uuid4().hex
            record = dict(name=kernel_probe_name(session), project=session,
                          image=cls._EGRESS_CONTROL_KERNEL_PROBE_IMAGE,
                          labels={"io.scidiscovery.loopx.kernel-probe-project": session,
                                  "io.scidiscovery.loopx.kernel-probe-role": "kernel-probe",
                                  "io.scidiscovery.loopx.kernel-probe-attempt": token},
                          script_sha256=hashlib.sha256(cls._EGRESS_CONTROL_KERNEL_PROBE_SCRIPT.encode()).hexdigest(),
                          status="claimed_before_probe", dispatched=False, cleanup_confirmed=False)
            records.append(record)
            publish(records)
            if exact_probe_ids(runner, cls, record["name"]):
                record["status"] = "preexisting_identity_requires_reconciliation"
                publish(records)
                raise RuntimeError("kernel probe exact name exists; reconcile without dispatch or removal")
            prefix = cls._engine_cmd("container", "run", "--rm")
            expected = [*prefix, record["image"], "sh", "-c", cls._EGRESS_CONTROL_KERNEL_PROBE_SCRIPT]
            def protected_run(command, **kwargs):
                if list(command) != expected or kwargs != dict(capture_output=True, text=True, timeout=30):
                    raise RuntimeError("installed Harbor kernel probe invocation differs")
                protected = [*prefix, "--pull=never", "--name", record["name"]]
                if role.get("bounded_score_resources") is not None:
                    if bounded_score_resources(role["original_config"]) != role["bounded_score_resources"]:
                        raise RuntimeError("bounded probe reservation differs from the effective verifier")
                    protected.extend(("--cpus", "4", "--memory", str(4096 * 2**20),
                        "--memory-swap", str(4096 * 2**20)))
                    record["bounded_score_resources"] = role["bounded_score_resources"]
                for key, value in record["labels"].items():
                    protected.extend(("--label", key + "=" + value))
                protected.extend(expected[len(prefix):])
                record.update(status="probe_dispatched", dispatched=True, pull_policy="never")
                publish(records)
                try:
                    result = runner(protected, **kwargs)
                    record["returncode"] = result.returncode
                    return result
                except Exception as exc:
                    record["run_exception"] = type(exc).__name__
                    raise
                finally:
                    cleanup_kernel_probe(runner, cls, record)
                    record["status"] = "probe_returned_and_cleaned" if record["cleanup_confirmed"] else "probe_cleanup_unconfirmed"
                    publish(records)
            # Execute the installed method's exact code and returncode decision,
            # with only its subprocess transport replaced. Bypass its process-wide
            # functools cache so this claimed attempt cannot inherit an old bool.
            original = FunctionType(native.__code__, {**native.__globals__, "subprocess": SimpleNamespace(run=protected_run)},
                                    native.__name__, native.__defaults__, native.__closure__)
            supported = original(cls)
            record["native_kernel_support"] = supported
            publish(records)
            if not record["dispatched"] or not record["cleanup_confirmed"] or record.get("run_exception"):
                raise RuntimeError("exact kernel probe failed or cleanup is uncertain; reconcile without retry")
            return supported
    DockerEnvironment.environment_id = property(identity)
    DockerEnvironment.__init__ = guarded_init
    if restricted:
        DockerEnvironment._egress_control_kernel_support = classmethod(probe)
    try:
        yield
    finally:
        DockerEnvironment.__init__ = previous_init
        DockerEnvironment._egress_control_kernel_support = previous_probe
        if previous is missing:
            del DockerEnvironment.environment_id
        else:
            DockerEnvironment.environment_id = previous


@dataclass(frozen=True)
class StartObservation:
    session_id: str
    environment_dir: Path
    original_config: dict
    compose_image: str | None
    user_compose_paths: tuple[Path, ...]
    dockerfile_exists: bool
    cached_compose_text: str
    stream_enabled: bool
    egress_control_enabled: bool


def observe_start(environment, cached_compose_text):
    """The admission boundary owns metadata observations; validators receive them."""
    return StartObservation(
        session_id=environment.session_id,
        environment_dir=environment.environment_dir,
        original_config=environment.task_env_config.model_dump(mode="json"),
        compose_image=environment._env_vars.prebuilt_image_name,
        user_compose_paths=tuple(environment._user_compose_paths()),
        dockerfile_exists=environment._dockerfile_path.is_file(),
        cached_compose_text=cached_compose_text,
        stream_enabled=environment.stream_enabled,
        egress_control_enabled=environment._enable_egress_control,
    )


def validate_start(observation, *, force_build, expected_sessions, environment_dir, original_config):
    """Pure checks: no reads, probes, lazy loads, or environment mutation."""
    if force_build is not False:
        raise RuntimeError("cached-image launch refuses force_build before external start")
    if observation.session_id not in expected_sessions:
        raise RuntimeError("cached-image launch refuses unexpected session: " + observation.session_id)
    if observation.environment_dir != environment_dir:
        raise RuntimeError("cached-image launch refuses unexpected environment directory")
    if observation.original_config != original_config or observation.compose_image != original_config["docker_image"]:
        raise RuntimeError("original task environment configuration or constructor image differs")
    if original_config["docker_image"] is not None:
        raise RuntimeError("expected original task must have no prebuilt image binding")
    if observation.user_compose_paths:
        raise RuntimeError("cached-image launch refuses task/run user Compose overrides")
    if not observation.dockerfile_exists:
        raise RuntimeError("original task Dockerfile must remain present")
    if observation.cached_compose_text != CACHED_COMPOSE_TEXT:
        raise RuntimeError("cached-image Compose template differs from the exact no-pull template")
    if observation.stream_enabled:
        raise RuntimeError("cached-image launch refuses an additional stream image path")


def forbid_build_and_pull(environment, sidecar_image):
    """Per-instance transport guard: a disappearing cached image must fail closed."""
    if environment._enable_egress_control and not sidecar_image:
        raise RuntimeError("cached egress sidecar binding is required before external start")
    original_compose = environment._run_docker_compose_command
    async def cached_compose(instance, command, **kwargs):
        if command and command[0] in ("build", "pull"):
            raise RuntimeError("cached-only environment forbids Docker Compose " + command[0])
        if command and command[0] == "up":
            command = [command[0], "--no-build", "--pull", "never", *command[1:]]
        if command and command[0] == "down":
            # Shared original cached images outlive this trial's containers/volumes.
            command = list(command)
            if "--rmi" in command:
                index = command.index("--rmi")
                if command[index:index + 2] != ["--rmi", "local"]:
                    raise RuntimeError("cached-only cleanup refuses unexpected image removal policy")
                del command[index:index + 2]
        return await original_compose(command, **kwargs)
    environment._run_docker_compose_command = MethodType(cached_compose, environment)
    if environment._enable_egress_control:
        async def bind_sidecar(instance):
            instance._env_vars.egress_control_sidecar_image_name = sidecar_image
        environment._ensure_egress_control_sidecar_image_built = MethodType(bind_sidecar, environment)


def bind_cached_image(environment, image):
    """Apply the sole intentional change to this instance, preserving other fields."""
    environment.task_env_config = environment.task_env_config.model_copy(update={"docker_image": image})
    environment._env_vars = environment._env_vars.model_copy(update={"prebuilt_image_name": image})
    environment._DOCKER_COMPOSE_PREBUILT_PATH = CACHED_COMPOSE
    # Use Harbor's real selectors, including its upload rule with the retained Dockerfile.
    use_prebuilt = should_use_prebuilt_docker_image(
        environment.environment_dir, docker_image=environment.task_env_config.docker_image, force_build=False)
    upload = should_upload_environment_dir(
        environment.environment_dir, docker_image=environment.task_env_config.docker_image)
    if not use_prebuilt or upload:
        raise RuntimeError("installed Harbor cached-image selection/upload contract differs")
    return dict(
        bound_docker_image=environment.task_env_config.docker_image,
        bound_compose_image=environment._env_vars.prebuilt_image_name,
        prebuilt_template=str(CACHED_COMPOSE), pull_policy="never", force_build=False,
        harbor_selected_prebuilt=use_prebuilt, should_upload_environment_dir=upload,
        task_source_bytes_modified=False, installed_harbor_modified=False,
    )


async def start_cached_environment(environment, force_build, *, original_start, expected_sessions,
                                   environment_dir, original_config, image, sidecar_image, cached_compose_text,
                                   bindings, publish_binding, declared_config=None, bounded_score_resources=None):
    observed = observe_start(environment, cached_compose_text)
    validate_start(observed, force_build=force_build, expected_sessions=expected_sessions,
                   environment_dir=environment_dir, original_config=original_config)
    if observed.egress_control_enabled != bool(sidecar_image):
        raise RuntimeError("cached exact role egress sidecar configuration differs before external start")
    if observed.session_id in bindings:
        raise RuntimeError("exact environment already started/bound; reconcile without resubmission")
    forbid_build_and_pull(environment, sidecar_image)
    limits = bind_bounded_score_limits(environment, original_config) if bounded_score_resources is not None else None
    receipt = dict(session_id=observed.session_id, environment_dir=str(observed.environment_dir),
                   original_task_environment=observed.original_config, original_compose_image=observed.compose_image,
                   declared_task_environment=declared_config,
                   expected_effective_constructor_environment=original_config,
                   egress_control_enabled=observed.egress_control_enabled, cached_sidecar_image=sidecar_image,
                   compose_up_no_build=True, compose_up_pull_policy="never", cleanup_preserves_shared_cached_images=True,
                   **bind_cached_image(environment, image), status="bound_before_external_start")
    bindings[observed.session_id] = receipt
    publish_binding(bindings)
    value = await original_start(environment, force_build=False)
    if limits is not None:
        receipt["bounded_score_resources"] = bounded_score_resources
        receipt["actual_container_limits"] = await confirm_bounded_score_limits(environment, limits)
    if (environment._use_prebuilt is not True
        or environment.task_env_config.docker_image != image
        or environment._env_vars.prebuilt_image_name != image
        or CACHED_COMPOSE not in environment._docker_compose_paths
        or environment._DOCKER_COMPOSE_BUILD_PATH in environment._docker_compose_paths):
        raise RuntimeError("actual Harbor start did not retain the exact prebuilt branch")
    receipt.update(status="started_with_effective_prebuilt_branch", effective_use_prebuilt=True,
                   effective_compose_paths=[str(path) for path in environment._docker_compose_paths])
    publish_binding(bindings)
    return value
