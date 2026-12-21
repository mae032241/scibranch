"""Domain-neutral retained execution admission and file descriptor schemas."""
from __future__ import annotations
from pathlib import PureWindowsPath
from typing import Annotated, Literal, Any
import unicodedata
from pydantic import AfterValidator, Field, TypeAdapter
from .artifact import MediaType
from .common import SchemaModel, Sha256


def _relative_file_name(value: str) -> str:
    """Keep an output's exact relative spelling without allowing path aliases."""
    if (value.startswith('/') or PureWindowsPath(value).drive or '\\' in value
            or any(unicodedata.category(char) in {'Cc', 'Cs'} for char in value)
            or any(part in {'', '.', '..'} for part in value.split('/'))):
        raise ValueError('Output name must be an exact relative file path')
    return value


RelativeFileName = Annotated[
    str,
    Field(min_length=1, max_length=256),
    AfterValidator(_relative_file_name),
]
validate_relative_file_name = TypeAdapter(RelativeFileName).validate_python

class ExecutionAdmission(SchemaModel):
    """Domain adapter judgment over administrator configuration and exact budget."""

    outcome: Literal["policy", "require_human_approval", "deny"]
    policy_digest: Sha256
    policy: dict[str, Any]
    budget: dict[str, int]
    allowance: dict[str, int]
    per_execution_allowance: dict[str, int] = Field(default_factory=dict)
    outside_allowance: Literal["require_human_approval", "deny"]
    budget_key: Sha256
    reason: Annotated[str, Field(min_length=1, max_length=1024)]



class LocalFileDescriptor(SchemaModel):
    name: RelativeFileName
    local_path: Annotated[str, Field(min_length=1, max_length=4096)]
    size_bytes: Annotated[int, Field(ge=0, le=2**50)]
    media_type: MediaType
