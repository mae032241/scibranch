"""Compatibility validation for original Harbor task-container bindings."""
from pathlib import PurePosixPath

from docker_execution.config import validate as _validate


def validate(configuration, *, host=False):
    try:
        value = _validate(configuration, host=host)
    except ValueError as error:
        message = str(error).replace("Docker execution", "Harbor execution")
        if "container_root" in message:
            message = "container_root must be an exact trial scratch directory outside /app"
        elif "only the original root effective user" in message:
            message = "Harbor Docker execution currently supports only the original root effective user"
        raise ValueError(message) from error
    if PurePosixPath(value["container_root"]).parts[1] == "app":
        raise ValueError("container_root must be an exact trial scratch directory outside /app")
    return value


def configure(configuration, source, *, binding, initial_research_seconds=...):
    if binding != "experiment":
        raise ValueError("Harbor execution supports the experiment binding")
    if initial_research_seconds is not Ellipsis:
        from scidiscovery.research_loop.execution_timeouts import prepare_configuration
        configuration = prepare_configuration(configuration, initial_research_seconds=initial_research_seconds)
    return validate(configuration)
