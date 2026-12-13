"""Legacy Harbor execution identity over the shared Docker adapter."""
import json
import time

from scidiscovery.operations.execution import AdapterCapability, ExecutionInterfaceRegistration
from scidiscovery.operations.runtime_plugins import RuntimePluginContribution, RuntimePluginFactory
from scidiscovery.research_loop import experiments as e
from scidiscovery.research_loop.experiment_client import frozen_code_directory_capability, same_turn_wait_capability
from scidiscovery.research_loop.local_experiments import LocalExecution, RESULT_SCHEMA
from docker_execution.experiments import DockerExecution

from .config import configure, validate
from .docker_backend import BackendError, DockerBackend, FileMissing, FileInvalid


class HarborExecution(DockerExecution):
    observational_status = True
    supports_execution_timeout = True
    _record_prefix = "harbor"
    _validate_config = staticmethod(validate)
    _acceptance_options_error = 'Harbor experiments use the frozen code directory and a container scratch working directory. Use --script code/<entry> and optional arguments after --; omit --experiment-dir.'

    def _make_backend(self, config):
        # Preserve the legacy public module's injectable backend factory.
        return DockerBackend(config)

    def capabilities(self):
        contract = dict(kind="original_task_container", cwd="per_call_scratch_outside_app",
            code="complete_host_frozen_code_directory", native_permissions="original_task_container",
            optional_result=dict(protocol=e.LOCAL_RESULT_PROTOCOL, path="artifacts/result.json",
                schema=RESULT_SCHEMA),
            limitations="Transport completion does not qualify scientific results. Read task data by its original absolute public path. Do not modify /app during experiments; final delivery owns the selected task artifact.")
        if "workspace_projection" in self.config:
            contract["limitations"] = ("Transport completion does not qualify scientific results. "
                "Follow task navigation to use ./project and treat shared symlinks as read-only. "
                "Do not modify /app during experiments; final delivery owns the selected task artifact.")
        items = (AdapterCapability("task_container", "execution", "scidiscovery.task-container.v1", 1,
            "application/json", e.encoded(contract), contract), frozen_code_directory_capability())
        # Omission preserves the exact public contracts of loaded legacy calls.
        return items + ((same_turn_wait_capability(),) if self.config.get("same_turn_wait") is True else ())

    # Frozen interface discovery inspects methods on the concrete adapter type.
    scientific_source = staticmethod(LocalExecution.scientific_source)
    public_result = staticmethod(LocalExecution.public_result)


def build(context):
    if context.execution_host_services is not None:
        raise e.UnsupportedExecution("Harbor experiments support ordinary managed W admission; formal reviewed-subject execution-resource policy is unsupported")
    return RuntimePluginContribution(execution_adapters={"experiment": HarborExecution(
        json.loads(context.config_bytes), frozen_interface=context.frozen_execution_interface)})


REGISTRATION = ExecutionInterfaceRegistration("harbor_execution", "1", RuntimePluginFactory(build, configure=configure),
    scientific_source=HarborExecution.scientific_source, projection_contract="scidiscovery.local-projections.v1")
