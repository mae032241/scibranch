"""Host-private SQLite submission ledger for one research-loop instance.

The ledger owns per-instance submission reservation, host-assigned monotonic
sequence numbers, call/staging bindings, and response state transitions.
Connections normally live for one operation. The bridge can retain one lazy
writer for its service lifetime; its transactions remain individually bounded
and the connection cannot be used across a process fork.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import posixpath
import sqlite3
import stat
import threading
import time
from typing import Any
import urllib.parse

from .experiments import IntegrityError

LEDGER_RELATIVE_PATH = 'host-runtime/submission-ledger.sqlite'
LEDGER_EXCLUDED_PATHS = frozenset({
    'host-runtime/submission-ledger.sqlite',
    'host-runtime/submission-ledger.sqlite-wal',
    'host-runtime/submission-ledger.sqlite-shm',
    'host-runtime/submission-ledger.sqlite-journal',
})
STAGING_RELATIVE_DIR = 'host-runtime/.submission-staging'
SCHEMA_VERSION = 1
STATES = frozenset({'pending', 'dispatched', 'unknown', 'completed', 'caller_error', 'integrity_error'})

_TERMINAL_STATES = frozenset({'completed', 'caller_error'})
_BINDABLE_STATES = frozenset({'pending', 'dispatched'})
_DISPATCH_STATES = frozenset({'dispatched', 'unknown', 'integrity_error'})
_HEX_CHARS = frozenset('0123456789abcdef')
_ROW_COLUMNS = (
    'submission_seq', 'step', 'submission_ref', 'original_attempt', 'command',
    'request_sha256', 'request_json', 'config_sha256', 'state', 'call_id',
    'result_ref', 'staged_path', 'staged_file_identity', 'expected_sha256',
    'source_path', 'destination_path', 'response_code', 'response_json',
    'created_at', 'updated_at',
)

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS submissions (
        submission_seq       INTEGER PRIMARY KEY AUTOINCREMENT,
        step                 INTEGER NOT NULL CHECK (step >= 1),
        submission_ref       TEXT    NOT NULL,
        original_attempt     INTEGER NOT NULL CHECK (original_attempt >= 0),
        command              TEXT    NOT NULL,
        request_sha256       TEXT    NOT NULL,
        request_json         TEXT    NOT NULL,
        config_sha256        TEXT    NOT NULL,
        state                TEXT    NOT NULL CHECK (
                                 state IN ('pending', 'dispatched', 'unknown', 'completed', 'caller_error', 'integrity_error')
                             ),
        call_id              TEXT,
        result_ref           TEXT,
        staged_path          TEXT,
        staged_file_identity TEXT,
        expected_sha256      TEXT,
        source_path          TEXT,
        destination_path     TEXT,
        response_code        INTEGER,
        response_json        TEXT,
        created_at           REAL    NOT NULL,
        updated_at           REAL    NOT NULL,
        UNIQUE(step, submission_ref)
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_submissions_step_attempt_seq ON submissions (step, original_attempt, submission_seq)',
    'CREATE INDEX IF NOT EXISTS idx_submissions_step_call ON submissions (step, call_id) WHERE call_id IS NOT NULL',
)


class SubmissionConflictError(IntegrityError):
    """A submission reference was reused with different original request bytes."""


class ReadOnlyUnavailable(IntegrityError):
    """The source ledger cannot be observed without writing to its directory."""

    guidance = ('The source submission ledger could not be verified without writing to it. '
        'Retry after the source writer stops. If SQLite sidecars remain, use normal writable '
        'reconciliation on the source before retrying. Never delete the sidecars.')


def is_excluded_path(relative_path: str) -> bool:
    """Return True iff normalized POSIX relative_path targets the host-private ledger or staging dir."""
    if not isinstance(relative_path, str) or not relative_path:
        return False
    normalized = posixpath.normpath(relative_path)
    return (
        normalized in LEDGER_EXCLUDED_PATHS
        or normalized == STAGING_RELATIVE_DIR
        or normalized.startswith(STAGING_RELATIVE_DIR + '/')
    )


def ledger_path(root: Path) -> Path:
    """Return the canonical host-private submission ledger path for an instance root."""
    return Path(root).absolute() / LEDGER_RELATIVE_PATH


def staging_dir(ledger_file: Path) -> Path:
    """Return the host-private staging directory adjacent to a submission ledger file."""
    return Path(ledger_file).parent / '.submission-staging'


def for_configuration(config: dict[str, Any], *, root: Path | None = None) -> Path:
    """Resolve the submission ledger path for an execution configuration or explicit root."""
    if root is not None:
        return ledger_path(root)
    from . import experiment_client
    instance_root = experiment_client.root_for_configuration(config, allow_standalone=True)
    if instance_root is not None:
        return ledger_path(instance_root)
    record_dir = config.get('record_dir') if isinstance(config, dict) else None
    if not isinstance(record_dir, str) or not record_dir:
        raise IntegrityError('Execution record namespace is malformed')
    return Path(record_dir).absolute().parent / 'submission-ledger.sqlite'


def raw_sha256(raw: bytes) -> str:
    """Return 64-hex SHA-256 of exact raw bytes."""
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError('Submission digest input must be bytes')
    return hashlib.sha256(raw).hexdigest()


def _dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def canonical_sha256(value: Any) -> str:
    """Return 64-hex SHA-256 of canonical UTF-8 JSON."""
    return raw_sha256(_dumps_json(value).encode('utf-8'))


def _valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_CHARS for ch in value)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'Unsupported JSON constant: {token}')


def _loads_json(raw: Any, *, label: str) -> Any:
    if not isinstance(raw, str):
        raise IntegrityError(f'Submission ledger {label} must be JSON text')
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise IntegrityError(f'Submission ledger {label} contains invalid JSON') from error


def _ledger_file_paths(path: Path) -> tuple[Path, Path, Path]:
    return (path, Path(str(path) + '-wal'), Path(str(path) + '-shm'))


def _check_directory_ancestors(directory: Path) -> None:
    directory = Path(directory)
    if not directory.is_absolute() or '..' in directory.parts:
        raise IntegrityError('Submission ledger path must be canonical and absolute')
    for part in (directory, *directory.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise IntegrityError('Submission ledger directory is unreadable') from error
        if stat.S_ISLNK(info.st_mode):
            raise IntegrityError('Submission ledger path cannot be a symbolic link')
        if not stat.S_ISDIR(info.st_mode):
            raise IntegrityError('Submission ledger parent must be a directory')


def _check_ledger_files(path: Path, *, must_exist: bool = False) -> bool:
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise IntegrityError('Submission ledger path must be canonical and absolute')
    _check_directory_ancestors(path.parent)
    for candidate in _ledger_file_paths(path):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise IntegrityError('Submission ledger path is unreadable') from error
        if stat.S_ISLNK(info.st_mode):
            raise IntegrityError('Submission ledger path cannot be a symbolic link')
        if not stat.S_ISREG(info.st_mode):
            raise IntegrityError('Submission ledger must be an ordinary regular file')
    return not must_exist or path.exists()


def _ensure_private_file_mode(path: Path, *, create: bool = False) -> None:
    try:
        if create:
            try:
                descriptor = os.open(path,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
        # Closing an independently opened database or SHM descriptor drops
        # this process's POSIX locks, including locks held by SQLite. Inspect
        # existing files without opening another descriptor for their inode.
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise IntegrityError('Submission ledger must be an ordinary regular file')
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.chmod(path, 0o600, follow_symlinks=False)
    except FileNotFoundError:
        if not create:
            return
        raise IntegrityError('Submission ledger file permissions could not be verified') from None
    except (OSError, NotImplementedError) as error:
        raise IntegrityError('Submission ledger file permissions could not be verified') from error


def _ensure_private_ledger_modes(path: Path) -> None:
    for candidate in _ledger_file_paths(path):
        _ensure_private_file_mode(candidate)


def _verify_schema(conn: sqlite3.Connection) -> None:
    if conn.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        raise IntegrityError('Unsupported submission ledger schema version')
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'submissions'").fetchone() is None:
        raise IntegrityError('Submission ledger schema is incomplete')


@contextmanager
def _transaction(conn: sqlite3.Connection):
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
        raise
    conn.execute('COMMIT')


def _connect_write(path: Path) -> sqlite3.Connection:
    path = Path(path)
    _check_ledger_files(path, must_exist=False)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as error:
        raise IntegrityError('Submission ledger parent directory could not be prepared') from error
    _check_ledger_files(path, must_exist=False)
    _ensure_private_file_mode(path, create=True)
    try:
        conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    except sqlite3.DatabaseError as error:
        raise IntegrityError('Submission ledger database could not be opened') from error
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout = 5000')
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA synchronous = FULL')
        conn.execute('PRAGMA foreign_keys = ON')
        _ensure_private_ledger_modes(path)
        if conn.execute('PRAGMA user_version').fetchone()[0] == 0:
            with _transaction(conn):
                version = conn.execute('PRAGMA user_version').fetchone()[0]
                if version == 0:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'submissions'").fetchone() is not None:
                        raise IntegrityError('Unsupported submission ledger schema version')
                    for statement in _SCHEMA_SQL:
                        conn.execute(statement)
                    conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
                elif version != SCHEMA_VERSION:
                    raise IntegrityError('Unsupported submission ledger schema version')
        _verify_schema(conn)
        _ensure_private_ledger_modes(path)
        return conn
    except IntegrityError:
        conn.close()
        raise
    except sqlite3.DatabaseError as error:
        conn.close()
        raise IntegrityError('Submission ledger database is malformed or unreadable') from error
    except BaseException:
        conn.close()
        raise


def _connect_readonly(path: Path, *, immutable: bool = False) -> sqlite3.Connection | None:
    path = Path(path)
    if not _check_ledger_files(path, must_exist=True):
        return None
    suffix = '?mode=ro&immutable=1' if immutable else '?mode=ro'
    ro_uri = f"file:{urllib.parse.quote(str(path), safe='/')}{suffix}"
    try:
        conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0, isolation_level=None)
    except sqlite3.DatabaseError as error:
        raise IntegrityError('Submission ledger database could not be read') from error
    try:
        conn.row_factory = sqlite3.Row
        if not immutable:
            conn.execute('PRAGMA busy_timeout = 5000')
        conn.execute('PRAGMA query_only = ON')
        _verify_schema(conn)
        return conn
    except IntegrityError:
        conn.close()
        raise
    except sqlite3.DatabaseError as error:
        conn.close()
        raise IntegrityError('Submission ledger database is malformed or unreadable') from error
    except BaseException:
        conn.close()
        raise


def _stat_signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _run_read(path: Path, *, read_only: bool, query, strict_zero_write=False):
    path = Path(path)
    if not read_only:
        with _read_connection(path, read_only=False) as conn:
            return query(conn)
    present = _check_ledger_files(path, must_exist=True)
    wal_path = Path(f'{path}-wal')
    shm_path = Path(f'{path}-shm')
    journal_path = Path(f'{path}-journal')

    def sidecars_absent():
        if not strict_zero_write:
            return not wal_path.exists() and not shm_path.exists()
        for sidecar in (wal_path, shm_path, journal_path):
            try:
                sidecar.lstat()
            except FileNotFoundError:
                continue
            return False
        return True

    if strict_zero_write and not sidecars_absent():
        raise ReadOnlyUnavailable('Submission ledger has sidecars without a verified zero-write read path')
    if not present:
        if strict_zero_write and _stat_signature(path) is not None:
            raise ReadOnlyUnavailable('Submission ledger appeared during its zero-write observation')
        return query(None)
    if sidecars_absent():
        before = _stat_signature(path)
        if before is not None:
            try:
                conn = _connect_readonly(path, immutable=True)
                if conn is None:
                    if strict_zero_write:
                        raise ReadOnlyUnavailable('Submission ledger disappeared during its zero-write observation')
                    return query(None)
                try:
                    result = query(conn)
                except sqlite3.DatabaseError as error:
                    raise IntegrityError('Submission ledger read failed') from error
                finally:
                    conn.close()
            except IntegrityError:
                if sidecars_absent() and _stat_signature(path) == before:
                    raise
            else:
                if sidecars_absent() and _stat_signature(path) == before:
                    return result
    if strict_zero_write:
        raise ReadOnlyUnavailable('Submission ledger changed during its zero-write observation')
    with _read_connection(path, read_only=True) as conn:
        return query(conn)


@contextmanager
def _write_transaction(path: Path, *, connection: sqlite3.Connection | None = None):
    conn = _connect_write(path) if connection is None else connection
    try:
        with _transaction(conn):
            yield conn
    except IntegrityError:
        raise
    except sqlite3.DatabaseError as error:
        raise IntegrityError('Submission ledger write transaction failed') from error
    finally:
        try:
            _ensure_private_ledger_modes(path)
        finally:
            if connection is None:
                conn.close()


@contextmanager
def _read_connection(path: Path, *, read_only: bool):
    conn = _connect_readonly(path) if read_only else _connect_write(path)
    if conn is None:
        yield None
        return
    try:
        yield conn
    except IntegrityError:
        raise
    except sqlite3.DatabaseError as error:
        raise IntegrityError('Submission ledger read failed') from error
    finally:
        try:
            if not read_only:
                _ensure_private_ledger_modes(path)
        finally:
            conn.close()


def _validate_step(step: Any) -> int:
    if type(step) is not int or step < 1:
        raise ValueError('Submission step must be a positive integer')
    return step


def _validate_attempt(attempt: Any) -> int:
    if type(attempt) is not int or attempt < 0:
        raise ValueError('Submission attempt must be a non-negative integer')
    return attempt


def _validate_str(value: Any, *, label: str, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f'Submission {label} must be a non-empty string{" or None" if optional else ""}')
    return value


def _validate_file_identity(value: Any) -> list[int] | None:
    if value is None:
        return None
    if type(value) is not list or len(value) != 4 or any(type(part) is not int for part in value):
        raise IntegrityError('Submission ledger staged_file_identity must be a 4-integer list')
    return list(value)


def _req_int(value: Any, label: str, *, minimum: int | None = None, optional: bool = False) -> int | None:
    if optional and value is None:
        return None
    if type(value) is not int or (minimum is not None and value < minimum):
        raise IntegrityError(f'Submission ledger {label} is malformed')
    return value


def _req_str(value: Any, label: str, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value:
        raise IntegrityError(f'Submission ledger {label} is malformed')
    return value


def _req_sha256(value: Any, label: str, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not _valid_sha256(value):
        raise IntegrityError(f'Submission ledger {label} is malformed')
    return value


def _req_json_dict(value: Any, label: str, *, optional: bool = False) -> dict[str, Any] | None:
    if optional and value is None:
        return None
    parsed = _loads_json(value, label=label)
    if not isinstance(parsed, dict):
        raise IntegrityError(f'Submission ledger {label} must decode to a JSON object')
    return parsed


def _req_timestamp(value: Any, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise IntegrityError(f'Submission ledger {label} is malformed')
    return float(value)


def _row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate one submissions row."""
    try:
        raw = {col: row[col] for col in _ROW_COLUMNS}
    except (KeyError, IndexError, TypeError) as error:
        raise IntegrityError('Submission ledger row is missing required columns') from error

    request_sha256 = _req_sha256(raw['request_sha256'], 'request_sha256')
    request_json = raw['request_json']
    if not isinstance(request_json, str):
        raise IntegrityError('Submission ledger request_json is malformed')
    request_obj = _req_json_dict(request_json, 'request_json')
    if raw_sha256(request_json.encode('utf-8')) != request_sha256:
        raise IntegrityError('Submission ledger request_sha256 does not match request_json')
    state = raw['state']
    if not isinstance(state, str) or state not in STATES:
        raise IntegrityError('Submission ledger state is malformed')
    staged_identity_raw = raw['staged_file_identity']
    staged_file_identity = (
        None if staged_identity_raw is None else
        _validate_file_identity(_loads_json(staged_identity_raw, label='staged_file_identity'))
    )
    response_code, response_json = raw['response_code'], raw['response_json']
    if (response_code is None) != (response_json is None):
        raise IntegrityError('Submission ledger response_code and response_json must both be set or both be null')
    return {
        'submission_seq': _req_int(raw['submission_seq'], 'submission_seq', minimum=1),
        'step': _req_int(raw['step'], 'step', minimum=1),
        'submission_ref': _req_str(raw['submission_ref'], 'submission_ref'),
        'original_attempt': _req_int(raw['original_attempt'], 'original_attempt', minimum=0),
        'command': _req_str(raw['command'], 'command'),
        'request_sha256': request_sha256,
        'request_json': request_json,
        'request': request_obj,
        'config_sha256': _req_sha256(raw['config_sha256'], 'config_sha256'),
        'state': state,
        'call_id': _req_str(raw['call_id'], 'call_id', optional=True),
        'result_ref': _req_json_dict(raw['result_ref'], 'result_ref', optional=True),
        'staged_path': _req_str(raw['staged_path'], 'staged_path', optional=True),
        'staged_file_identity': staged_file_identity,
        'expected_sha256': _req_sha256(raw['expected_sha256'], 'expected_sha256', optional=True),
        'source_path': _req_str(raw['source_path'], 'source_path', optional=True),
        'destination_path': _req_str(raw['destination_path'], 'destination_path', optional=True),
        'response_code': _req_int(response_code, 'response_code', optional=True),
        'response_json': response_json,
        'response': _req_json_dict(response_json, 'response_json', optional=True),
        'created_at': _req_timestamp(raw['created_at'], 'created_at'),
        'updated_at': _req_timestamp(raw['updated_at'], 'updated_at'),
    }


def _load_mutable_row(
    conn: sqlite3.Connection,
    step: int,
    submission_ref: str,
    *,
    call_id: str | None = None,
    allowed_states: frozenset[str] | None = None,
    terminal_message: str = 'Terminal submission record cannot be modified',
) -> tuple[sqlite3.Row, dict[str, Any]]:
    row = conn.execute(
        'SELECT * FROM submissions WHERE step = ? AND submission_ref = ?', (step, submission_ref),
    ).fetchone()
    if row is None:
        raise IntegrityError('Submission record does not exist')
    parsed = _row_to_dict(row)
    if parsed['state'] in _TERMINAL_STATES:
        raise IntegrityError(terminal_message)
    if allowed_states is not None and parsed['state'] not in allowed_states:
        raise IntegrityError(f"Submission record in state {parsed['state']} cannot be modified")
    if call_id is not None and parsed['call_id'] is not None and parsed['call_id'] != call_id:
        raise IntegrityError('Submission record is already bound to a different call_id')
    return row, parsed


def _serialize_result_ref(result_ref: Any) -> tuple[str | None, dict[str, Any] | None]:
    if result_ref is None:
        return None, None
    if not isinstance(result_ref, dict):
        raise IntegrityError('Submission result_ref must be a dict or None')
    encoded = _dumps_json(result_ref)
    return encoded, _loads_json(encoded, label='result_ref')


class SubmissionLedger:
    """SQLite accessor with an optional bridge-owned, lazily opened writer.

    Retention does not change read-only access or transaction durability. The
    owner must close a retained writer before its service lifetime ends.
    """

    def __init__(self, path: Path, *, retain_writer: bool = False) -> None:
        self.path = Path(path)
        self._retain_writer = retain_writer
        self._writer_pid = os.getpid()
        self._writer_thread = threading.get_ident()
        self._writer: sqlite3.Connection | None = None
        self._writer_identity: tuple[int, int] | None = None
        self._closed = False

    def _check_writer_owner(self) -> None:
        # Inherited SQLite connections must never be used or closed after fork.
        if os.getpid() != self._writer_pid:
            raise IntegrityError('Retained submission ledger cannot be used across a process fork')
        if threading.get_ident() != self._writer_thread:
            raise IntegrityError('Retained submission ledger requires its owning thread')

    def _check_writer_identity(self) -> None:
        if not _check_ledger_files(self.path, must_exist=True):
            raise IntegrityError('Retained submission ledger disappeared')
        try:
            info = self.path.lstat()
        except OSError as error:
            raise IntegrityError('Retained submission ledger is unreadable') from error
        identity = (info.st_dev, info.st_ino)
        if self._writer_identity is None:
            self._writer_identity = identity
        elif identity != self._writer_identity:
            raise IntegrityError('Retained submission ledger file identity changed')

    def close(self) -> None:
        """Release this service's writer, including its final WAL checkpoint."""
        self._check_writer_owner()
        self._closed = True
        if self._writer is not None:
            writer, self._writer = self._writer, None
            writer.close()

    @contextmanager
    def _write_transaction(self):
        if not self._retain_writer:
            with _write_transaction(self.path) as conn:
                yield conn
            return
        self._check_writer_owner()
        if self._closed:
            raise IntegrityError('Retained submission ledger is closed')
        try:
            if self._writer is None and self._writer_identity is not None:
                self._check_writer_identity()
            if self._writer is None:
                self._writer = _connect_write(self.path)
            self._check_writer_identity()
            _ensure_private_ledger_modes(self.path)
            _verify_schema(self._writer)
            with _write_transaction(self.path, connection=self._writer) as conn:
                yield conn
        except BaseException as error:
            # In particular, a failed COMMIT must not leave a transaction
            # alive for a later operation. Keep the inode binding on retry.
            if self._writer is not None:
                writer, self._writer = self._writer, None
                try:
                    writer.close()
                except Exception as cleanup:
                    if hasattr(error, 'add_note'):
                        error.add_note(f'Closing the failed ledger writer also raised {type(cleanup).__name__}')
            if isinstance(error, sqlite3.DatabaseError):
                raise IntegrityError('Submission ledger database is malformed or unreadable') from error
            raise

    def reserve(
        self,
        step: int,
        submission_ref: str,
        *,
        attempt: int,
        command: str,
        request_bytes: bytes,
        config_sha256: str,
        source_path: str | None = None,
        destination_path: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        step = _validate_step(step)
        submission_ref = _validate_str(submission_ref, label='submission_ref')
        attempt = _validate_attempt(attempt)
        command = _validate_str(command, label='command')
        if not isinstance(request_bytes, (bytes, bytearray)):
            raise ValueError('Submission request_bytes must be bytes')
        raw = bytes(request_bytes)
        try:
            req_text = raw.decode('utf-8')
        except UnicodeDecodeError as error:
            raise ValueError('Submission request_bytes must be valid UTF-8') from error
        req_obj = _req_json_dict(req_text, 'request_json')
        req_hash = raw_sha256(raw)
        if not _valid_sha256(config_sha256):
            raise ValueError('Submission config_sha256 must be a 64-hex SHA-256 digest')
        source_path = _validate_str(source_path, label='source_path', optional=True)
        destination_path = _validate_str(destination_path, label='destination_path', optional=True)

        with self._write_transaction() as conn:
            existing = conn.execute(
                'SELECT * FROM submissions WHERE step = ? AND submission_ref = ?', (step, submission_ref),
            ).fetchone()
            if existing is not None:
                parsed = _row_to_dict(existing)
                if parsed['request_sha256'] != req_hash or parsed['request_json'] != req_text:
                    raise SubmissionConflictError('Submission reference reused with a different request')
                return False, parsed

            now = time.time()
            cursor = conn.execute(
                """
                INSERT INTO submissions (
                    step, submission_ref, original_attempt, command, request_sha256, request_json,
                    config_sha256, state, source_path, destination_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (step, submission_ref, attempt, command, req_hash, req_text, config_sha256, source_path, destination_path, now, now),
            )
            submission_seq = cursor.lastrowid
            if type(submission_seq) is not int or submission_seq < 1:
                raise IntegrityError('Submission reservation could not be read back')
            return True, dict(
                submission_seq=submission_seq, step=step, submission_ref=submission_ref,
                original_attempt=attempt, command=command, request_sha256=req_hash,
                request_json=req_text, request=req_obj, config_sha256=config_sha256,
                state='pending', call_id=None, result_ref=None, staged_path=None,
                staged_file_identity=None, expected_sha256=None, source_path=source_path,
                destination_path=destination_path, response_code=None, response_json=None,
                response=None, created_at=float(now), updated_at=float(now),
            )

    def bind_call(self, step: int, submission_ref: str, call_id: str, *, state: str = 'dispatched') -> dict[str, Any]:
        step = _validate_step(step)
        submission_ref = _validate_str(submission_ref, label='submission_ref')
        call_id = _validate_str(call_id, label='call_id')
        if not isinstance(state, str) or state not in _DISPATCH_STATES:
            raise IntegrityError('Submission bind_call requires a non-terminal active state')
        with self._write_transaction() as conn:
            _, parsed = _load_mutable_row(conn, step, submission_ref, call_id=call_id, allowed_states=_BINDABLE_STATES)
            now = time.time()
            conn.execute(
                'UPDATE submissions SET call_id = ?, state = ?, updated_at = ? WHERE step = ? AND submission_ref = ?',
                (call_id, state, now, step, submission_ref),
            )
            parsed.update(call_id=call_id, state=state, updated_at=float(now))
            return parsed

    def record_staged_publication(
        self,
        step: int,
        submission_ref: str,
        *,
        call_id: str | None = None,
        destination_path: str | None,
        staged_path: str | None,
        staged_file_identity: list[int] | None,
        expected_sha256: str | None,
        result_ref: dict[str, Any] | None = None,
        source_path: str | None = None,
    ) -> dict[str, Any]:
        step = _validate_step(step)
        submission_ref = _validate_str(submission_ref, label='submission_ref')
        call_id = _validate_str(call_id, label='call_id', optional=True)
        destination_path = _validate_str(destination_path, label='destination_path', optional=True)
        staged_path = _validate_str(staged_path, label='staged_path', optional=True)
        validated_identity = _validate_file_identity(staged_file_identity)
        if expected_sha256 is not None and not _valid_sha256(expected_sha256):
            raise IntegrityError('Submission expected_sha256 must be a 64-hex SHA-256 digest')
        result_ref_json, result_ref_obj = _serialize_result_ref(result_ref)
        source_path = _validate_str(source_path, label='source_path', optional=True)
        staged_identity_json = _dumps_json(validated_identity) if validated_identity is not None else None

        with self._write_transaction() as conn:
            row, parsed = _load_mutable_row(conn, step, submission_ref, call_id=call_id, allowed_states=_BINDABLE_STATES)
            if parsed['staged_file_identity'] is not None and parsed['staged_file_identity'] != validated_identity:
                raise IntegrityError('Submission record is already bound to a different staged_file_identity')
            if parsed['destination_path'] is not None and parsed['destination_path'] != destination_path:
                raise IntegrityError('Submission record is already bound to a different destination_path')
            next_call_id = call_id if call_id is not None else parsed['call_id']
            next_source_path = source_path if source_path is not None else parsed['source_path']
            next_result_ref_json = result_ref_json if result_ref_json is not None else row['result_ref']
            next_result_ref = result_ref_obj if result_ref_json is not None else parsed['result_ref']
            now = time.time()
            conn.execute(
                """
                UPDATE submissions
                SET state = 'dispatched', call_id = ?, source_path = ?, destination_path = ?,
                    staged_path = ?, staged_file_identity = ?, expected_sha256 = ?,
                    result_ref = ?, updated_at = ?
                WHERE step = ? AND submission_ref = ?
                """,
                (
                    next_call_id, next_source_path, destination_path, staged_path,
                    staged_identity_json, expected_sha256, next_result_ref_json, now, step, submission_ref,
                ),
            )
            parsed.update(
                state='dispatched', call_id=next_call_id, source_path=next_source_path,
                destination_path=destination_path, staged_path=staged_path,
                staged_file_identity=validated_identity, expected_sha256=expected_sha256,
                result_ref=next_result_ref, updated_at=float(now),
            )
            return parsed

    def record_response(
        self,
        step: int,
        submission_ref: str,
        *,
        state: str,
        response_code: int,
        response_json: str | dict[str, Any],
        call_id: str | None = None,
        result_ref: dict[str, Any] | None = None,
        allow_recovery_transition: bool = False,
    ) -> dict[str, Any]:
        step = _validate_step(step)
        submission_ref = _validate_str(submission_ref, label='submission_ref')
        if not isinstance(state, str) or state not in STATES or state == 'pending':
            raise IntegrityError('Submission response state must be a valid non-pending state')
        if type(response_code) is not int:
            raise ValueError('Submission response_code must be an integer')
        if isinstance(response_json, dict):
            try:
                response_json_str = _dumps_json(response_json)
            except (TypeError, ValueError, RecursionError) as error:
                raise IntegrityError('Submission ledger response_json contains invalid JSON') from error
            parsed_response = _loads_json(response_json_str, label='response_json')
        else:
            response_json_str = response_json
            parsed_response = _req_json_dict(response_json_str, 'response_json')
        call_id = _validate_str(call_id, label='call_id', optional=True)
        result_ref_json, result_ref_obj = _serialize_result_ref(result_ref)
        if type(allow_recovery_transition) is not bool:
            raise ValueError('allow_recovery_transition must be a boolean')

        with self._write_transaction() as conn:
            row, parsed = _load_mutable_row(
                conn, step, submission_ref, call_id=call_id,
                terminal_message='Terminal submission record cannot be overwritten',
            )
            existing_state = parsed['state']
            if existing_state in {'unknown', 'integrity_error'}:
                if state == 'dispatched':
                    raise IntegrityError('Submission record cannot regress to dispatched')
                if not allow_recovery_transition and state != existing_state:
                    raise IntegrityError(f'Submission record cannot transition from {existing_state} to {state}')
            next_call_id = call_id if call_id is not None else parsed['call_id']
            next_result_ref_json = result_ref_json if result_ref_json is not None else row['result_ref']
            next_result_ref = result_ref_obj if result_ref_json is not None else parsed['result_ref']
            now = time.time()
            conn.execute(
                """
                UPDATE submissions
                SET state = ?, response_code = ?, response_json = ?, call_id = ?, result_ref = ?, updated_at = ?
                WHERE step = ? AND submission_ref = ?
                """,
                (state, response_code, response_json_str, next_call_id, next_result_ref_json, now, step, submission_ref),
            )
            parsed.update(
                state=state, response_code=response_code, response_json=response_json_str,
                response=parsed_response, call_id=next_call_id, result_ref=next_result_ref,
                updated_at=float(now),
            )
            return parsed

    def get(self, step: int, submission_ref: str, *, read_only: bool = True) -> dict[str, Any] | None:
        step = _validate_step(step)
        submission_ref = _validate_str(submission_ref, label='submission_ref')
        def query(conn):
            if conn is None:
                return None
            row = conn.execute(
                'SELECT * FROM submissions WHERE step = ? AND submission_ref = ?', (step, submission_ref),
            ).fetchone()
            return _row_to_dict(row) if row is not None else None
        return _run_read(self.path, read_only=read_only, query=query)

    def list_for_attempt(self, step: int, attempt: int, *, read_only: bool = True) -> list[dict[str, Any]]:
        step = _validate_step(step)
        attempt = _validate_attempt(attempt)
        def query(conn):
            if conn is None:
                return []
            rows = conn.execute(
                'SELECT * FROM submissions WHERE step = ? AND original_attempt = ? ORDER BY submission_seq ASC',
                (step, attempt),
            ).fetchall()
            return [_row_to_dict(row) for row in rows]
        return _run_read(self.path, read_only=read_only, query=query)

    def list_for_step(self, step: int, *, read_only: bool = True) -> list[dict[str, Any]]:
        step = _validate_step(step)
        def query(conn):
            if conn is None:
                return []
            rows = conn.execute(
                'SELECT * FROM submissions WHERE step = ? ORDER BY submission_seq ASC', (step,),
            ).fetchall()
            return [_row_to_dict(row) for row in rows]
        return _run_read(self.path, read_only=read_only, query=query)

    def unresolved_fork_runs(self, steps=None) -> list[tuple[int, str]]:
        """Observe bound unresolved runs under the caller's existing owner guard."""
        selected = None if steps is None else {_validate_step(step) for step in steps}
        if selected == set():
            return []

        def query(conn):
            if conn is None:
                return []
            statement = (
                "SELECT step, call_id FROM submissions WHERE command = 'run' "
                "AND state NOT IN ('completed', 'caller_error') AND call_id IS NOT NULL "
            )
            parameters = ()
            if selected is not None:
                statement += 'AND step BETWEEN ? AND ? '
                parameters = (min(selected), max(selected))
            rows = conn.execute(statement + 'ORDER BY submission_seq', parameters)
            return [(_validate_step(row['step']), _validate_str(row['call_id'], label='call_id'))
                for row in rows if selected is None or row['step'] in selected]

        return _run_read(self.path, read_only=True, strict_zero_write=True, query=query)

    def call_ids_for_attempt(self, step: int, attempt: int, *, read_only: bool = True) -> dict[str, int]:
        step = _validate_step(step)
        attempt = _validate_attempt(attempt)
        def query(conn):
            if conn is None:
                return {}
            rows = conn.execute(
                'SELECT call_id, MAX(submission_seq) AS max_seq FROM submissions '
                'WHERE step = ? AND original_attempt = ? AND call_id IS NOT NULL GROUP BY call_id',
                (step, attempt),
            ).fetchall()
            result: dict[str, int] = {}
            for row in rows:
                call_id, max_seq = row['call_id'], row['max_seq']
                if not isinstance(call_id, str) or not call_id or type(max_seq) is not int or max_seq < 1:
                    raise IntegrityError('Submission ledger call index is malformed')
                result[call_id] = max_seq
            return result
        return _run_read(self.path, read_only=read_only, query=query)

    def ensure_staging_dir(self) -> Path:
        _check_ledger_files(self.path, must_exist=False)
        target = staging_dir(self.path)
        _check_directory_ancestors(target)
        try:
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as error:
            raise IntegrityError('Submission staging directory could not be prepared') from error
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                raise IntegrityError('Submission staging path must be a directory')
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.fchmod(fd, 0o700)
        except OSError as error:
            raise IntegrityError('Submission staging directory permissions could not be verified') from error
        finally:
            os.close(fd)
        return target
