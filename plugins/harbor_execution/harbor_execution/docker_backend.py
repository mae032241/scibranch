"""Compatibility transport for original Harbor task-container bindings."""
from pathlib import PurePosixPath

from docker_execution.docker_backend import (
    BackendError, FileMissing, FileChanged, FileTooLarge, FileInvalid, UnsupportedUser,
    MAX_RESPONSE_BYTES, TRANSPORT_SECONDS, CALL_ID, SHELL_RUNNER,
    DockerBackend as _DockerBackend, run_bounded, time,
)
# Keep the legacy transport and clock monkeypatch targets bound to the shared implementation.


class DockerBackend(_DockerBackend):
    _forbidden_scratch_roots = frozenset({PurePosixPath("/app")})
    _scratch_error = "execution scratch must be absolute and outside /app"
    _user_error = "Harbor Docker execution currently supports only the original root effective user"
    _transfer_suffix = ".harbor-part"
    _temporary_prefix = "scid-harbor-runner-"

    @staticmethod
    def _transport(*args, **kwargs):
        return run_bounded(*args, **kwargs)
