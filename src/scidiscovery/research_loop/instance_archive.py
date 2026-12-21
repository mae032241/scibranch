"""Shared lifecycle owner and original-file helpers for recovery, fork and deletion."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys

from scidiscovery import archive_io as files
from . import atomic_files

ROOT_FILES = {'settings.json', 'settings-identity.json', 'host-started.json', 'pause.request', 'instance-owner.json'}

ROOT_DIRS = {'jobs', 'project', 'control-ledger', 'correction-ledger', 'native-evidence',
             'host-runtime', 'host-history', 'host-delivery', 'source-provenance',
             'qualification', 'execution-authority', 'host-control', 'host-recovery'}

AUTHORITY_EXCLUDED = {'host-key-source.json', 'ui-endpoint.json', 'ui.lock', 'writer.lock'}

CALL_LOCKS = ('node.lock', 'accept.lock')


def _read(path):
    files.check_path(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, 'r', encoding='utf-8') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise files.ArchiveError('Archive metadata must be a regular file')
        return json.load(stream)


def _path(value):
    if (not isinstance(value, str) or not value or '\\' in value or '\x00' in value
            or PurePosixPath(value).is_absolute() or '..' in PurePosixPath(value).parts
            or PurePosixPath(value).as_posix() != value or value == '.'):
        raise files.ArchiveError('Archive logical path is not canonical')
    return PurePosixPath(value)


def _excluded(root, parts, *, head):
    if parts == ('.scid-ui',):
        return 'private_ui_cache_configuration_and_diagnostics'
    if (len(parts) == 5 and parts[:2] == ('project', 'nodes')
            and parts[2].isascii() and parts[2].isdecimal() and int(parts[2]) > 0
            and parts[2] == f'{int(parts[2]):03d}' and parts[3:] == ('.agents', 'skills')):
        from . import skill_supply
        skill_supply.archive_projection(root, int(parts[2]))
        return 'verified_derived_skill_projection'
    if parts[0] == 'native-homes':
        return 'native_environment_sessions_caches_and_credentials'
    if len(parts) == 1 and parts[0] in {'host-run.lock', 'control-ledger.lock', 'configuration.lock'}:
        return 'controller_or_budget_lock'
    if parts == ('host-runtime', 'storage.lock'):
        return 'managed_storage_lease'
    if parts == ('host-runtime', 'shared-input-views'):
        return 'derived_host_shared_input_directory_pins'
    if parts in {
        ('host-runtime', 'submission-ledger.sqlite'),
        ('host-runtime', 'submission-ledger.sqlite-wal'),
        ('host-runtime', 'submission-ledger.sqlite-shm'),
        ('host-runtime', 'submission-ledger.sqlite-journal'),
    }:
        return 'host_private_submission_ledger'
    if len(parts) >= 2 and parts[:2] == ('host-runtime', '.submission-staging'):
        return 'host_private_submission_staging'
    if len(parts) >= 5 and parts[:2] == ('project', 'nodes') and parts[3] == 'artifacts':
        from .contracts import COMPILE_STAGING_DIRECTORY
        if (parts[-1] == COMPILE_STAGING_DIRECTORY and canonical_native_attempt(Path(parts[2]))
                and stat.S_ISDIR(root.joinpath(*parts).lstat().st_mode)):
            owner = head.row(f'job/{int(parts[2]):03d}')
            if owner is not None and owner['role'] == 'W':
                return 'host_private_compile_staging'
    if len(parts) == 2 and parts[0] == 'execution-authority' and parts[1] in AUTHORITY_EXCLUDED:
        return 'private_key_locator_or_transient_ui_or_authority_lock'
    if (parts[0] == 'native-evidence' and parts[-1] == 'runner.lock'
            and (len(parts) == 3 and parts[1].isdecimal() or len(parts) == 5
                 and parts[1].isdecimal() and parts[2] == 'continuations' and parts[3].isdecimal())):
        return 'native_runner_lease'
    if (len(parts) == 4 and parts[:2] == ('host-runtime', 'experiment-control')
            and parts[2].isdecimal() and parts[3] == 'accept.lock'):
        return 'managed_admission_lease'
    legacy_records = (len(parts) >= 6 and parts[0:2] == ('project', 'nodes')
        and parts[2].isdecimal() and parts[3:5] == ('work', 'lineage'))
    host_records = (len(parts) >= 5 and parts[:2] == ('host-runtime', 'experiment-control')
        and parts[2].isdecimal() and parts[3] == 'records')
    if legacy_records or host_records:
        relative = parts[5:] if legacy_records else parts[4:]
        if len(relative) == 1 and relative[0].endswith('.lock'):
            return 'managed_records_lease'
        if len(relative) == 3 and relative[0] == 'calls':
            from . import mac_command
            if relative[-1] == mac_command.SHM_PENDING:
                return 'host_private_local_shared_memory'
    return None


def _private_originals(root):
    """Exclude credentials from the exact current host source declaration."""
    locator = root / 'execution-authority/host-key-source.json'
    if not locator.exists():
        return frozenset()
    value = _read(locator)
    source = value.get('source')
    if source is None:
        return frozenset()
    if not isinstance(source, dict) or not isinstance(source.get('path'), str):
        raise files.ArchiveError('Private credential locator is malformed')
    path = Path(source['path'])
    if not path.is_absolute() or path.resolve() != path:
        raise files.ArchiveError('Private credential locator is not canonical')
    if sys.platform == 'darwin':
        from .mac_paths import collision_key
        path, root = collision_key(path), collision_key(root)
    return frozenset({path.relative_to(root).as_posix()}) if path.is_relative_to(root) else frozenset()


def _inventory(root, *, head, context=None, inventory=None):
    """Walk only explicit owning namespaces; unknown roots are gaps, not trees."""
    from . import mac_input_view
    private = _private_originals(root)
    def walk(path, parts, *, work=None, record=None, pending=None):
        from . import storage_policy as storage
        storage.check(context)
        if inventory is not None:
            inventory.entry()
        name = '/'.join(parts)
        _path(name)
        key = name
        if private and sys.platform == 'darwin':
            from .mac_paths import folded
            key = str(folded(name))
        reason = 'declared_private_credential' if key in private else _excluded(root, parts, head=head)
        if reason:
            yield dict(path=name, kind='excluded', reason=reason)
            return
        info = path.lstat()
        if path.parent == work and stat.S_ISDIR(info.st_mode) and re.fullmatch(r'project-scratch-[0-9]{3,}', path.name):
            from . import accepted_budget, mac_project
            attempt = int(path.name.rsplit('-', 1)[1])
            if path == mac_project.scratch_root(work, attempt):
                native = root / 'native-evidence' / work.name
                if attempt:
                    native = native / 'continuations' / f'{attempt:03d}'
                accepted = accepted_budget.native_attempt(root, int(work.name), native, head=head)
                if accepted is not None and accepted['intent'].get('attempt', 0) == attempt:
                    try:
                        if mac_project.registered_scratch(root, work, path):
                            yield dict(path=name, kind='excluded', reason='verified_project_attempt_scratch')
                            return
                    except (ValueError, OSError) as error:
                        raise files.ArchiveError('Invalid project scratch registration: ' + name) from error
        if pending and str(path) in pending:
            if not stat.S_ISLNK(info.st_mode) or not mac_input_view._logical_input(work, path):
                raise files.ArchiveError('Registered input link replaced or misplaced: ' + name)
            try:
                # Establish only that this is the original derived link. Its
                # target is neither a scientific selection nor an archive path.
                source = Path(record['sources'][str(path)][0])
                if source == path:
                    raise ValueError('A workspace original cannot be a derived link')
                mac_input_view._check_registered_material(record, work, path, source, allow_missing=False)
            except (KeyError, IndexError, TypeError, ValueError, OSError) as error:
                raise files.ArchiveError('Registered input link changed: ' + name) from error
            pending.remove(str(path))
            yield dict(path=name, kind='excluded', reason='verified_derived_input_link')
            return
        if stat.S_ISLNK(info.st_mode):
            raise files.ArchiveError('Symbolic link in declared archive scope: ' + name)
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise files.ArchiveError('Special file in archive scope: ' + name)
        identity = dict(mode=stat.S_IMODE(info.st_mode),
            source_stat=[info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns])
        unknown = (parts[0] not in ROOT_FILES | ROOT_DIRS
            or len(parts) == 2 and parts[0] == 'project' and parts[1] not in {'global', 'nodes'}
            or len(parts) == 2 and parts[0] == 'host-control' and parts[1] not in {'configuration', 'guidance', 'guidance-revocations', 'operations', 'wait-continuations', 'skills'}
            or len(parts) == 2 and parts[0] == 'host-runtime' and parts[1] not in {'experiment-control', 'restore', 'fork'})
        if unknown:
            yield dict(path=name, kind='gap', reason='unrecognized_framework_ownership_not_traversed', **identity)
            return
        if len(parts) == 1 and (parts[0] in ROOT_FILES) != stat.S_ISREG(info.st_mode):
            raise files.ArchiveError('Framework archive root has the wrong file type: ' + name)
        if stat.S_ISREG(info.st_mode):
            if inventory is not None:
                inventory.file(info.st_size)
            yield dict(path=name, kind='file', **files.stat_file(path, context=context))
        else:
            yield dict(path=name, kind='directory', **identity)
            if (sys.platform == 'darwin' and len(parts) == 3 and parts[:2] == ('project', 'nodes')
                    and canonical_native_attempt(Path(parts[2])) and head.row('job/' + parts[2]) is not None):
                try:
                    work = path
                    record = mac_input_view.active_registration(root, path)
                    if record is not None:
                        pending = set(record['links'])
                except (KeyError, TypeError, ValueError, OSError) as error:
                    raise files.ArchiveError('Invalid workspace input registration: ' + name) from error
            for child in sorted(path.iterdir(), key=lambda item: item.name):
                yield from walk(child, (*parts, child.name), work=work, record=record, pending=pending)
            if path == work and pending:
                raise files.ArchiveError('Registered input link missing: ' + name)
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        yield from walk(child, (child.name,))


def _lock(stack, path):
    files.check_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    stack.callback(os.close, descriptor)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        raise files.ArchiveError('Archive owner lock is not a regular file')
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise files.ArchiveError('Original owner is active; archive was not created') from error


def _managed_roots(root, *, head):
    steps = head.job_steps()
    accepted_nodes = {f'{step:03d}' for step in steps}
    for node in sorted((root / 'project/nodes').glob('*')):
        path = node / 'work/lineage'
        if path.exists():
            files.check_path(path)
            if not path.is_dir() or node.name not in accepted_nodes:
                raise files.ArchiveError('Unknown managed records namespace')
            yield path
    from . import experiment_client
    expected = {experiment_client._record_directory_from_facts(root, step, None)
        for step in steps}
    for path in sorted((root / 'host-runtime/experiment-control').glob('*/records')):
        files.check_path(path)
        if not path.is_dir() or path not in expected:
            raise files.ArchiveError('Unknown managed records namespace')
        yield path


def record_leases(records):
    """Current protocol plus explicit conservative compatibility for old stores.

    Existing record owners keep their locks; no installed plugin is consulted.
    Taking all direct lock files also fences older writers during migration.
    """
    records = files.check_path(records)
    paths = sorted(path for path in records.glob('*.lock') if path.name not in CALL_LOCKS)
    for path in paths:
        files.check_path(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise files.ArchiveError('Managed record lease is not a regular file')
    return paths


def _owner_locks(stack, root, *, disposing=False, context=None):
    # Production nested order: records node→accept→record-writer,
    # then authority→ledger. Runner completion probes controller nonblocking.
    # All lifecycle acquisitions are nonblocking; no high-level owner reentry.
    from . import controller, instance_owner
    source_gate = instance_owner._gates.get().get(str(Path(root).absolute()))
    if disposing:
        from . import instance_owner
        if str(Path(root).absolute()) not in instance_owner._disposing.get():
            raise files.ArchiveError('Delete locks require the exact disposal owner')
        stack.enter_context(controller._local_writer(root))
    elif source_gate is not None and source_gate['exclusive'] and not source_gate['cold']:
        # The source owner holds its gate exclusively; reentering it as
        # an effect would be forbidden. Existing cold owners retain their guards.
        instance_owner.require_owner(root)
        stack.enter_context(controller._local_writer(root))
    else:
        stack.enter_context(controller._writer(root))
    if (root / 'configuration.lock').exists():
        _lock(stack, root / 'configuration.lock')
    from . import accepted_budget
    head = accepted_budget.read(root)
    _lock(stack, root / 'execution-authority/ui.lock')
    for path in sorted((root / 'native-evidence').glob('*/**/native-intent.json')):
        _lock(stack, path.parent / 'runner.lock')
    for records in _managed_roots(root, head=head):
        for name in CALL_LOCKS:
            _lock(stack, records / name)
        for call in sorted((records / 'calls').glob('*')):
            if not call.is_dir() or not re.fullmatch('[A-Za-z0-9._-]{1,128}', call.name):
                raise files.ArchiveError('Unknown managed call identity')
        for path in record_leases(records):
            _lock(stack, path)
    for path in sorted((root / 'host-runtime/experiment-control').glob('*/accept.lock')):
        _lock(stack, path)
    _lock(stack, root / 'execution-authority/writer.lock')
    _lock(stack, root / 'control-ledger.lock')
    from . import storage_policy as storage
    stack.enter_context(storage.writer_lock(root, context=context))
    return head


def _dead(identity, binding):
    from . import runtime
    if (not isinstance(binding, dict) or set(binding) != {'path'} or not Path(binding['path']).is_absolute()
            or not isinstance(identity, dict) or identity.get('task_ref') != binding
            or any(type(identity.get(key)) is not int or identity[key] <= 0
                   for key in ('pid', 'start_ticks', 'pgid', 'sid')) or not identity.get('boot_id')):
        raise files.ArchiveError('Original process identity is incomplete')
    if runtime.process_matches(identity, binding):
        raise files.ArchiveError('An original process is still active')


def _dead_operation(identity, operation):
    """Delivery leaves launch in a new session bound to the original operation."""
    from . import budget
    if (not isinstance(operation, str) or not operation
            or not isinstance(identity, dict) or identity.get('task_ref') != operation):
        raise files.ArchiveError('Original operation process identity is incomplete')
    if budget._delivery_group_live(identity):
        raise files.ArchiveError('Original process group is active or unobserved')


def canonical_native_attempt(relative):
    parts = relative.parts
    if len(parts) != 1 and not (len(parts) == 3 and parts[1] == 'continuations'):
        return False
    return all(name.isascii() and name.isdecimal() and int(name) > 0 and name == f'{int(name):03d}'
        for name in parts[::2])


def _quiescent(root, *, head):
    """Only retained original facts; no plugin factory, query, snapshot or grant."""
    from . import accepted_budget, budget, contracts as c, experiments as e, experiment_client, submission_ledger
    for name in ('runner-process.json', 'native-process.json', 'watchdog-process.json'):
        for path in (root / 'native-evidence').glob('*/**/' + name):
            if not path.with_name('native-intent.json').exists():
                raise files.ArchiveError('Native writer has no accepted intent original')
    for path in sorted((root / 'native-evidence').glob('*/**/native-intent.json')):
        record = path.parent; relative = record.relative_to(root / 'native-evidence')
        if not canonical_native_attempt(relative):
            raise files.ArchiveError('Unrecognized native attempt owner')
        job = root / 'jobs' / (relative.parts[0] + '.json')
        accepted_job = head.row(f'job/{int(relative.parts[0]):03d}')
        intent = _read(path)
        if (accepted_job is None or accepted_job['job_ref'] != c.record_ref(c.regular(job))
                or intent.get('task_ref') != accepted_job['job_ref']):
            raise files.ArchiveError('Native intent lost its exact task')
        outcome_path = record / 'native-outcome.json'
        if not outcome_path.exists():
            raise files.ArchiveError('Native outcome is absent; writer state is unknown')
        outcome = _read(outcome_path)
        if (outcome.get('native_started') is not False
                and (type(outcome.get('returncode')) is not int or outcome.get('cleanup') != 'observed_group_cleaned')):
            raise files.ArchiveError('Native cleanup is unconfirmed')
        binding = c.record_ref(job) if len(relative.parts) == 1 else c.record_ref(path)
        for name in ('runner-process.json', 'native-process.json', 'watchdog-process.json'):
            process = record / name
            if process.exists():
                _dead(_read(process), binding)
        cleanup = record / 'runner-cleanup.json'
        if cleanup.exists() and _read(cleanup).get('status') != 'observed_group_cleaned':
            raise files.ArchiveError('Native watchdog retained unknown cleanup')
    managed_roots = tuple(_managed_roots(root, head=head))
    terminal_calls = set()
    for records in managed_roots:
        snapshot = next(records.glob('.prepared-*'), None)
        if snapshot is not None:
            step = int(records.parent.name if records.name == 'records' else records.parent.parent.name)
            token = snapshot.name.removeprefix('.prepared-')
            raise files.ArchiveError(
                'Original preparation has not completed acceptance: '
                f'{snapshot.relative_to(root).as_posix()}; --step {step} --snapshot-token {token}. '
                'See scid-research execution-preparation-maintain --help. '
                'Only for a proven built-in local unbound partial, use --unbound-local --action inspect; '
                'bound or unknown preparations require the exact original call.')
        from . import preparation_recovery
        if any(not row['resolved'] for row in preparation_recovery.retained_preparations(root, records)):
            raise files.ArchiveError('Retained original host preparation is unresolved')
        for call in sorted((records / 'calls').glob('*')):
            accepted = _read(call / 'accepted.json'); interface = accepted['interface']
            if (call / 'submission-retirement.json').exists():
                verified = e.verify_retirement(_read(call / 'submission-retirement.json'),
                    lambda item: Path(item['path']), interface=interface, verify_files=False)
            elif (call / 'execution-observation.json').exists():
                verified = _read(call / 'execution-observation.json')
                e.verify_observation(verified, lambda item: Path(item['path']), interface=interface, verify_files=False)
            else:
                raise files.ArchiveError('Managed execution has no verified terminal or permanent retirement original')
            if (verified.get('call_id') != call.name or verified.get('scope') != accepted.get('scope')
                    or verified.get('accepted') != e.proof(call / 'accepted.json')):
                raise files.ArchiveError('Terminal original belongs to another managed call')
            if interface.get('terminal_evidence') == 'local_process':
                from . import mac_command
                if os.path.lexists(call / mac_command.SHM_PENDING):
                    raise files.ArchiveError('Local shared memory cleanup pending for original call ' + call.name)
                if (call / 'process.json').exists():
                    _dead(_read(call / 'process.json'), c.record_ref(call / 'accepted.json'))
            replay = call / 'engineering-check.intent.json'
            process = call / 'engineering-check.process.json'
            if replay.exists():
                result = _read(call / 'engineering-check.outcome.json')
                proof = e.proof(replay)
                if (result.get('intent_ref') not in (proof, dict(path=proof['path']))
                        or result.get('result', {}).get('cleanup_confirmed') is not True):
                    raise files.ArchiveError('Engineering replay has unconfirmed cleanup')
                if process.exists():
                    receipt = _read(process)
                    if (accepted.get('call_id') != call.name or receipt.get('phase') != 'replay'
                            or _read(replay).get('accepted_ref') != verified['accepted']):
                        raise files.ArchiveError('Engineering replay lost its original call or phase')
                    _dead_operation(receipt.get('identity'), call.name)
            elif process.exists():
                raise files.ArchiveError('Engineering replay process has no original intent')
            scope = accepted.get('scope')
            if isinstance(scope, dict) and type(scope.get('step')) is int:
                terminal_calls.add((scope['step'], call / 'accepted.json'))
    # A provider effect may precede accepted.json. Native transport cleanup
    # cannot prove that this separately bound original external call stopped.
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    try:
        pending = ledger.unresolved_fork_runs()
    except submission_ledger.ReadOnlyUnavailable as error:
        raise files.ArchiveError(submission_ledger.ReadOnlyUnavailable.guidance) from error
    for step, call_id in pending:
        if not e.ID.fullmatch(call_id) or call_id in {'.', '..'}:
            raise files.ArchiveError('Invalid original submission binding')
        accepted = experiment_client._record_directory_from_facts(root, step, None) / 'calls' / call_id / 'accepted.json'
        if (step, accepted) not in terminal_calls:
            raise files.ArchiveError('Bound original submission has no verified terminal or permanent retirement original')
    for path in (root / 'execution-authority/calls').glob('*/prepare-intent.json'):
        allocation = _read(path.with_name('allocation.json'))
        step = allocation['binding']['scope']['step']
        if (head.row(f'job/{step:03d}') is None or not
                (experiment_client._record_directory_from_facts(root, step, None)
                 / 'calls' / allocation['call_id'] / 'accepted.json').exists()):
            raise files.ArchiveError('Pre-accept preparation cannot be proved inactive')
    # The final ledger lock fences the fresh mutable disposition observation.
    events, _ = budget._events(root)
    state = budget.closeout_state(root, events=events)
    if (state['unresolved_operation_count'] or state['begin'] is not None
            and state['begin']['stop_reason'] == 'delivery_cleanup_unknown'):
        raise files.ArchiveError('Delivery owner is unresolved')
    actions = {row['intent']['action_id']: row for row in state['actions']}
    stopped = set()
    for path in (root / 'host-delivery/action-processes').glob('*.json'):
        action_id = path.stem.rpartition('-')[0]
        if not re.fullmatch(r'action-[0-9]{6,}', action_id):
            raise files.ArchiveError('Invalid delivery action process name')
        # Closeout exposes only the current first and last actions. Older
        # receipts still belong to their own accepted action and outcome.
        if action_id not in actions:
            actions[action_id] = accepted_budget.action(root, action_id, head=events.state)
        action = actions[action_id]
        record = _read(path)
        if not action or not budget.action_process_matches(action['intent'], path.name, record):
            raise files.ArchiveError('Delivery process lost its exact accepted action or phase')
        _dead_operation(record['identity'], action['intent']['operation_id'])
        stopped.add(path.name)
    # A later confirmation can settle a lost reply, but cannot establish
    # that the original launch reached its final phase or its group stopped.
    confirmed = set()
    for row in sorted(actions.values(), key=lambda item: item['intent']['seq'], reverse=True):
        intent, outcome = row['intent'], row['outcome']
        operation = intent['operation_id']
        if outcome is None:
            if operation not in confirmed or budget.final_process_name(intent) not in stopped:
                raise files.ArchiveError('Delivery process lacks a settled original launch')
            continue
        result = outcome['result']
        if (outcome['action_id'] != intent['action_id'] or result['operation_id'] != operation
                or result.get('cleanup_confirmed') is not True):
            raise files.ArchiveError('Delivery owner is unresolved')
        if intent['action_kind'] == 'confirm' and result['status'] == 'confirmed':
            confirmed.add(operation)
    pairs = [(path, path.with_name(path.name.replace('.intent.json', '.outcome.json')), 'selection')
             for path in (root / 'host-delivery/selection').rglob('*.intent.json')]
    for kind, directories in (
            ('retry', (root / 'host-delivery/audit-recovery').glob('*')),
            ('candidate', (root / 'native-evidence').glob('*/candidate-audit'))):
        for directory in directories:
            intent = directory / 'intent.json'
            if intent.exists():
                pairs.append((intent, directory / 'outcome.json', kind))
            elif (directory / 'process.json').exists():
                raise files.ArchiveError('Audit process has no original intent')
    for intent, outcome, kind in pairs:
        if not outcome.exists():
            raise files.ArchiveError('Accepted delivery/audit intent has no outcome')
        value = _read(outcome)
        reference = c.record_ref(intent)
        if value.get('intent_ref', reference) != reference or value.get('result', value).get('cleanup_confirmed') is not True:
            raise files.ArchiveError('Delivery/audit cleanup is unconfirmed')
        if kind == 'selection':
            continue
        process = intent.with_name('process.json')
        process_ref = c.record_ref(process) if process.exists() else None
        if value.get('process_ref') != process_ref:
            raise files.ArchiveError('Audit outcome lost its original process')
        if process_ref is None:
            continue
        original = _read(intent)
        operation = original.get('operation_id')
        record = _read(process)
        if (record.get('phase') != 'audit'
                or kind == 'candidate' and (original.get('action_kind') != 'audit'
                    or original.get('action_id') != operation or record.get('operation_id') != operation)
                or kind == 'retry' and process.parent.name != operation):
            raise files.ArchiveError('Audit process lost its original operation or phase')
        _dead_operation(record.get('identity'), operation)
    for path in (root / 'host-delivery/preparation').glob('*.json'):
        if _read(path).get('cleanup_confirmed') is not True:
            raise files.ArchiveError('Delivery source preparation cleanup is unknown')


def _publish(stage, output):
    try:
        atomic_files.rename_exclusive(stage, output)
    except NotImplementedError as error:
        raise files.ArchiveError('Atomic no-replacement directory publication is unavailable') from error
    except FileExistsError as error:
        raise files.ArchiveError('Archive destination already exists') from error
    files.fsync_directory(output.parent)
    if stage.parent != output.parent:
        files.fsync_directory(stage.parent)
