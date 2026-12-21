"""Durable local execution transport; scientific routing stays in controller.

Linux process groups cover ordinary children. Launchers must retain their own
isolation and cleanup guarantees for descendants which leave that group.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

from . import host_clock
from . import budget, contracts, execution

_CAPABILITY_CHANNEL = None
_DARWIN_BIRTH = 'darwin_kinfo_proc_us'


def _capability_channel():
    """One anonymous, optional proof slot owned by this launch supervisor."""
    global _CAPABILITY_CHANNEL
    owner=os.getpid()
    if _CAPABILITY_CHANNEL is not None and _CAPABILITY_CHANNEL[0] == owner:
        return _CAPABILITY_CHANNEL[1].fileno()
    if _CAPABILITY_CHANNEL is not None:
        try:_CAPABILITY_CHANNEL[1].close()
        except OSError:pass
        _CAPABILITY_CHANNEL=None
    try:
        proof = tempfile.TemporaryFile()
    except OSError:
        return None
    _CAPABILITY_CHANNEL = (owner, proof)
    return proof.fileno()


def process_identity(pid, task_ref, *, session_child=False):
    if sys.platform == "darwin":
        from .darwin_process import snapshot
        return dict(snapshot(pid, session_child=session_child), boot_id=host_clock.boot_id(),
                    start_ticks_source=_DARWIN_BIRTH, task_ref=task_ref)
    # comm may contain spaces and parentheses; fields follow its final ')'.
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return dict(pid=pid, boot_id=host_clock.boot_id(),
                start_ticks=int(fields[19]), pgid=int(fields[2]), sid=int(fields[3]),
                ppid=int(fields[1]), state=fields[0],
                task_ref=task_ref)


def process_matches(identity, task_ref):
    try:
        current = process_identity(identity['pid'], task_ref)
        return (current['state'] != 'Z' and identity['task_ref'] == task_ref
                and all(current[key] == identity[key]
                        for key in ('pid', 'boot_id', 'start_ticks', 'pgid', 'sid')))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return False


def process_live(identity, task_ref):
    """Fresh owner liveness; saved identity/open state is not a live process."""
    if not _bound_group_identity(identity,task_ref):return False
    try:current=process_identity(identity['pid'],task_ref)
    except (OSError,ValueError,KeyError,TypeError,IndexError):return False
    if (not _bound_group_identity(current,task_ref) or not isinstance(current.get('state'),str)
            or not current['state']):return False
    return (current['state'] not in {'Z','X','x'}
        and all(current.get(key)==identity[key] for key in ('pid','boot_id','start_ticks','pgid','sid')))


def prepare_group_owner():
    """Own a detached group. Darwin proves group absence without orphan adoption."""
    if sys.platform != 'darwin':
        _subreaper()


def _subreaper():
    # Linux-only runtime: orphaned ordinary descendants remain owned by this
    # runner, so their PIDs cannot be recycled before we signal and reap them.
    if sys.platform == 'darwin':
        raise OSError(errno.ENOTSUP, 'This execution mode requires Linux child subreaper ownership')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'Cannot establish native descendant ownership')


def poll_session(child):
    if sys.platform == 'darwin':
        from .darwin_process import poll_session as poll
        return poll(child)
    return child.poll()


def signal_child_group(process, identity, number):
    """Only for the exclusive Popen owner of a fresh session, before poll/wait."""
    if identity is None or process.returncode is not None:
        return False
    if sys.platform == 'darwin':
        from .darwin_process import owns_child
        if (process.pid <= 1 or identity.get('pid') != process.pid
                or identity.get('sid') != process.pid or identity.get('pgid') != process.pid
                or not owns_child(process.pid)):
            return False
    elif not process_matches(identity, identity['task_ref']):
        return False
    try:
        os.killpg(identity['pgid'], number)
    except ProcessLookupError:
        return False
    except PermissionError:
        if sys.platform != 'darwin':
            raise
        # A lone zombie can give EPERM. This is not evidence of absence.
        return False
    return True


def stop_session(process, identity):
    """Terminate an owned session, preserving the leader until group signalling."""
    if process.returncode is not None:
        return
    if not signal_child_group(process, identity, signal.SIGTERM):
        # Popen.terminate() may reap a fast exit before signalling.
        if sys.platform == 'darwin' and poll_session(process) is not None:
            return
        process.terminate()
    if sys.platform == 'darwin':
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            # wait() alone could recycle the PGID before a TERM-ignoring
            # descendant is killed. poll_session uses WNOWAIT first.
            if poll_session(process) is not None:
                return
            time.sleep(.02)
    else:
        try:
            process.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass
    if not signal_child_group(process, identity, signal.SIGKILL):
        process.kill()
    process.wait(timeout=5)


def cleanup_owned_group(child):
    """Clean surviving children by actual ownership, never a stale PGID."""
    if sys.platform == 'darwin':
        if not isinstance(child, dict) or not child.get('task_ref'):
            return 'cleanup_unknown'
        resolved = _group_resolution(child, child['task_ref'])
        if resolved is not None:
            return resolved
    return _cleanup_current_group(child)


def _cleanup_current_group(child):
    deadline = time.monotonic() + 3
    if sys.platform == 'darwin':
        # Without orphan adoption, only observe after the leader is reaped.
        from .darwin_process import group_absent
        while time.monotonic() < deadline:
            try:
                if group_absent(child['pgid']):
                    return 'observed_group_cleaned'
            except PermissionError:
                # A dying orphan may be unobservable until reaped. Only
                # subsequent ESRCH can establish absence, never EPERM.
                pass
            except (OSError, ValueError):
                return 'cleanup_unknown'
            time.sleep(.02)
        return 'cleanup_unknown'
    while True:
        members = _observed_group_members(child)
        if not members:
            return 'observed_group_cleaned'
        for member in members:
            if member['ppid'] == os.getpid() and process_matches(member, child['task_ref']):
                try:
                    os.kill(member['pid'], signal.SIGKILL)
                except ProcessLookupError:
                    pass
        # Killed direct children may themselves have ordinary children which
        # now become owned by this subreaper. Observe again before returning.
        if time.monotonic() >= deadline:
            return 'cleanup_unknown'
        time.sleep(.02)


def _observed_group_members(child):
    """Observe the existing group contract without granting signal authority."""
    members=[]
    if sys.platform == 'darwin':
        import psutil
        pids = (pid for pid in psutil.pids() if pid > 0)
    else:
        pids = (int(entry.name) for entry in Path('/proc').iterdir() if entry.name.isdecimal())
    for pid in pids:
        try:
            member=process_identity(pid,child['task_ref'])
            if (member['pgid']==child['pgid'] and member['sid']==child['sid']
                    and member['boot_id']==child['boot_id']
                    # Darwin birth times use wall time. Callers recheck the exact
                    # live leader before signalling members of its session.
                    and (sys.platform == 'darwin' or member['start_ticks']>=child['start_ticks'])
                    and member['state'] not in {'Z', 'X', 'x'}):
                members.append(member)
        except (OSError,ValueError,IndexError):pass
    return members


def _bound_group_identity(identity, task_ref):
    return not (not isinstance(identity,dict) or identity.get('task_ref') != task_ref
            or not isinstance(identity.get('boot_id'),str) or not identity['boot_id']
            or any(type(identity.get(key)) is not int or identity[key] <= 0
                for key in ('pid','start_ticks','pgid','sid','ppid'))
            or identity['pid'] != identity['pgid'] or identity['pid'] != identity['sid'])


def _group_boot_valid(identity, current):
    """A reserved group or corrupt receipt cannot prove a reboot."""
    from uuid import UUID
    if identity['pgid'] <= 1:
        return False
    original = identity['boot_id']
    if original == current:
        return True
    try:
        return str(UUID(original)) == original and str(UUID(current)) == current
    except ValueError:
        return False


def _replacement_session(original, current):
    # A new setsid leader cannot occupy the original PGID until that group
    # is gone. Older receipts may contain observer-adjusted creation times.
    return (original.get('start_ticks_source') == _DARWIN_BIRTH
            and _bound_group_identity(current, original['task_ref'])
            and current.get('start_ticks_source') == _DARWIN_BIRTH
            and current['boot_id'] == original['boot_id'] and current['pid'] == original['pid']
            and current.get('state') in ('R', 'S', 'I', 'T')
            and current['start_ticks'] != original['start_ticks'])


def _group_resolution(identity, task_ref):
    """Resolve an invalid or past owner before touching reusable numeric IDs."""
    if not _bound_group_identity(identity, task_ref):
        return 'cleanup_unknown'
    if sys.platform == 'darwin':
        try:
            current = host_clock.boot_id()
        except (OSError, ValueError):
            return 'cleanup_unknown'
        if not _group_boot_valid(identity, current):
            return 'cleanup_unknown'
        if identity['boot_id'] != current:
            return 'observed_group_cleaned'
        if identity.get('start_ticks_source') == _DARWIN_BIRTH:
            try:
                leader = process_identity(identity['pid'], task_ref)
            except (OSError, ValueError):
                return None  # The original group may still have descendants.
            if _replacement_session(identity, leader):
                return 'observed_group_cleaned'
    return None


def bound_group_stopped(identity, task_ref):
    """Read-only positive absence of one exact owner and its original group."""
    resolved = _group_resolution(identity, task_ref)
    if resolved is not None:
        return resolved == 'observed_group_cleaned'
    if sys.platform == 'darwin':
        from .darwin_process import group_absent
        if identity.get('start_ticks_source') != _DARWIN_BIRTH and process_matches(identity,task_ref):
            return False
        try:
            return group_absent(identity['pgid'])
        except (OSError, ValueError):
            return False
    return not process_matches(identity,task_ref) and not _observed_group_members(identity)


def probe_interruption(record, binding, *, current_boot):
    """One explicit writer's positive stopped-owner probe, retaining errors."""
    receipts={}
    if not isinstance(current_boot,str) or not current_boot:
        return dict(status='unknown',reason='current_boot_unavailable')
    for name in ('runner-process.json','native-process.json','bridge-process.json','watchdog-process.json'):
        path=Path(record)/name
        if name not in {'runner-process.json','native-process.json'}:
            try:path.lstat()
            except OSError as error:
                if error.errno in {errno.ENOENT,errno.ESRCH}:continue
                return dict(status='unknown',reason='original_process_receipt_unavailable')
        try:identity=contracts.read(contracts.regular(path))
        except (OSError,ValueError,TypeError):
            return dict(status='unknown',reason='original_process_receipt_unavailable')
        if not _bound_group_identity(identity,binding):
            return dict(status='unknown',reason='original_process_identity_invalid')
        receipts[name]=identity
    return probe_owned_processes(receipts,binding,current_boot=current_boot)


def probe_owned_processes(receipts, binding, *, current_boot):
    """Probe already acquired owner identities with the same tri-state rules."""
    if not isinstance(current_boot,str) or not current_boot:
        return dict(status='unknown',reason='current_boot_unavailable')
    if not isinstance(receipts,dict) or not receipts:
        return dict(status='unknown',reason='original_process_receipt_unavailable')
    observed={}
    replaced = set()
    for name,identity in receipts.items():
        if (not _bound_group_identity(identity,binding)
                or sys.platform == 'darwin' and not _group_boot_valid(identity, current_boot)):
            return dict(status='unknown',reason='original_process_identity_invalid')
        if identity['boot_id'] != current_boot:
            observed[name]='previous_boot';continue
        try:current=process_identity(identity['pid'],binding)
        except OSError as error:
            if error.errno not in {errno.ENOENT,errno.ESRCH}:
                return dict(status='unknown',reason='original_process_probe_unavailable')
            observed[name]='absent';continue
        except (ValueError,KeyError,TypeError,IndexError):
            return dict(status='unknown',reason='original_process_probe_invalid')
        if not isinstance(current,dict) or not isinstance(current.get('state'),str):
            return dict(status='unknown',reason='original_process_probe_invalid')
        same=all(current.get(key)==identity[key] for key in ('pid','boot_id','start_ticks','pgid','sid'))
        if same and current['state'] not in {'Z','X','x'}:
            return dict(status='running',reason='original_owner_running')
        if current.get('boot_id') != current_boot or any(type(current.get(key)) is not int or current[key]<=0
                for key in ('pid','start_ticks','pgid','sid','ppid')):
            return dict(status='unknown',reason='original_process_probe_invalid')
        observed[name]=('zombie' if current['state']=='Z' else 'dead') if same else 'reused'
        if sys.platform == 'darwin' and _replacement_session(identity, current):
            replaced.add(name)
    if len({identity['boot_id'] for identity in receipts.values()}) != 1:
        return dict(status='unknown',reason='original_process_boots_disagree')
    # A reboot positively excludes all processes from that boot. Same-boot
    # leader absence is insufficient while original descendants may survive.
    same_boot = any(identity['boot_id']==current_boot for identity in receipts.values())
    if same_boot and sys.platform == 'darwin':
        from .darwin_process import group_absent
        try:
            if not all(group_absent(identity['pgid']) for name, identity in receipts.items() if name not in replaced):
                return dict(status='unknown',reason='original_group_members_remain')
        except (OSError, ValueError):
            return dict(status='unknown',reason='original_group_probe_unavailable')
    elif same_boot:
        try:entries=list(Path('/proc').iterdir())
        except OSError:return dict(status='unknown',reason='original_group_probe_unavailable')
        for entry in entries:
            if not entry.name.isdecimal():continue
            try:member=process_identity(int(entry.name),binding)
            except OSError as error:
                if error.errno in {errno.ENOENT,errno.ESRCH}:continue
                return dict(status='unknown',reason='original_group_probe_unavailable')
            except (ValueError,KeyError,TypeError,IndexError):
                return dict(status='unknown',reason='original_group_probe_invalid')
            if (not isinstance(member,dict) or not isinstance(member.get('boot_id'),str) or not member['boot_id']
                    or not isinstance(member.get('state'),str) or not member['state']
                    or any(type(member.get(key)) is not int or member[key]<0 for key in
                        ('pid','start_ticks','pgid','sid','ppid')) or member['pid']<=0):
                return dict(status='unknown',reason='original_group_probe_invalid')
            for identity in receipts.values():
                if (member.get('boot_id')==identity['boot_id'] and member.get('pgid')==identity['pgid']
                        and member.get('sid')==identity['sid'] and member.get('state') not in {'Z','X','x'}
                        and type(member.get('start_ticks')) is int and member['start_ticks']>=identity['start_ticks']):
                    return dict(status='unknown',reason='original_group_members_remain')
    return dict(status='stopped',kind='boot_changed' if all(value=='previous_boot' for value in observed.values())
        else 'same_boot_stopped',boot_id=current_boot,processes=receipts,observed=observed,groups_absent=True)


def stop_bound_group(identity, task_ref):
    """Explicitly stop one exact detached owner, retaining uncertainty.

    Like the watchdog, capture identities while the original leader is live.
    Never signal a numeric PGID after that leader disappears or is reused.
    """
    resolved = _group_resolution(identity, task_ref)
    if resolved is not None:
        return resolved
    try:
        members=_observed_group_members(identity)
    except OSError:
        return 'cleanup_unknown'
    if not process_matches(identity,task_ref):
        if members:
            return 'cleanup_unknown'
        if sys.platform == 'darwin':
            return _cleanup_current_group(identity)
        return 'observed_group_cleaned'
    if not members or not process_matches(identity,task_ref):return 'cleanup_unknown'
    for member in members:
        if process_matches(member,task_ref):
            try:os.kill(member['pid'],signal.SIGTERM)
            except ProcessLookupError:pass
    until=time.monotonic()+.5
    while any(process_matches(member,task_ref) for member in members) and time.monotonic()<until:
        time.sleep(.02)
    for member in members:
        if process_matches(member,task_ref):
            try:os.kill(member['pid'],signal.SIGKILL)
            except ProcessLookupError:pass
    return _cleanup_current_group(identity)


def signal_observed_group(child):
    """Watchdog fallback: signal exact members while their original leader is live."""
    key=child['task_ref']
    if not process_matches(child,key):return 'cleanup_unknown'
    try:
        members = _observed_group_members(child)
    except OSError:
        return 'cleanup_unknown'
    if not process_matches(child,key):return 'cleanup_unknown'
    for member in members:
        if process_matches(member,key):
            try:os.kill(member['pid'],signal.SIGKILL)
            except ProcessLookupError:pass
    return 'observed_group_signalled'  # Signalling alone never asserts cleanup or execution outcome.


def node_state(root, step):
    """Read original facts, retaining a reboot interruption as the same work."""
    record = execution.record(root, step)
    if (execution.origin(root, step) / 'result-identity.json').exists():
        return 'sealed'
    if (record / 'native-outcome.json').exists():
        from . import managed_wait
        if (record/managed_wait.NAME).exists():
            managed_wait.validate(root,contracts.read(root/'jobs'/f'{step:03d}.json'),record)
            return 'waiting'
        return 'terminal'
    if not (record / 'native-intent.json').exists():
        return 'unstarted'
    try:
        contracts.settings(root)
        binding = execution.identity(root, step)
        intent = contracts.read(record / 'native-intent.json')
        if intent['task_ref'] != contracts.record_ref(root / 'jobs' / f'{step:03d}.json'):
            return 'unknown'
        if intent.get('continuation_kind') in {'reentry','automatic_recovery'} and not any(
                (record / name).exists() for name in ('runner-process.json','native-process.json')):
            return 'unstarted'  # Reuse this accepted identity and its exact recovery scope.
        current_boot = host_clock.boot_id()
        prior_boots = []
        for name in ('runner-process.json','native-process.json'):
            try:receipt=contracts.read(contracts.regular(record/name))
            except (OSError,ValueError,TypeError):continue
            if not _bound_group_identity(receipt, binding):
                continue
            if sys.platform == 'darwin' and not _group_boot_valid(receipt, current_boot):
                continue
            if receipt['boot_id'] != current_boot:
                prior_boots.append(receipt['boot_id'])
            elif process_live(receipt,binding):
                return 'running'
        # Only matching prior owners prove interruption. An outcome may
        # have been published while we acquired the two original receipts.
        if (len(prior_boots) == 2 and prior_boots[0] == prior_boots[1]
                and not (record / 'native-outcome.json').exists()):
            return 'interrupted'
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 'unknown'


from .instance_owner import effect as owner_effect


@owner_effect
def _spawn(root, step, mode, attempt=0):
    from .protocol import require_current
    require_current(root)
    from . import contracts as _contracts
    require_current(root,_contracts.read(_contracts.regular(Path(root)/'jobs'/f'{step:03d}.json')))
    record = execution.record(root, step, attempt)
    bootstrap = ('import runpy,sys;sys.path.insert(0,sys.argv.pop(1));'
                 'runpy.run_module("scidiscovery.research_loop.runtime",run_name="__main__")')
    descriptor = _capability_channel() if mode == 'runner' else None
    tail = [str(descriptor)] if descriptor is not None else []
    with (record / f'{mode}.stderr').open('ab') as err:
        return subprocess.Popen([sys.executable, '-c', bootstrap,
            str(Path(__file__).resolve().parents[2]), mode, str(root), str(step), str(attempt), *tail],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
            start_new_session=True, close_fds=True,
            pass_fds=(descriptor,) if descriptor is not None else ())


def start(root, step, attempt=0):
    from .protocol import require_current
    require_current(root)
    from . import contracts as _contracts
    job=_contracts.read(_contracts.regular(Path(root)/'jobs'/f'{step:03d}.json'))
    require_current(root,job)
    _contracts.require_task_view_version(job)
    runner = _spawn(root, step, 'runner', attempt)
    if sys.platform == 'darwin':
        # Callers follow durable receipts and may never launch another child.
        # An unreaped runner alone can keep killpg(pgid, 0) at EPERM indefinitely.
        # Wait only on our own handle, without tying the runner to controller exit.
        threading.Thread(target=runner.wait, daemon=True).start()
    return runner


@owner_effect
def _watch(root, step, attempt=0):
    from .protocol import require_current
    require_current(root)
    from . import contracts as _contracts
    require_current(root,_contracts.read(_contracts.regular(Path(root)/'jobs'/f'{step:03d}.json')))
    record = execution.record(root, step, attempt)
    binding = execution.identity(root, step, attempt)
    runner = contracts.read(record / 'runner-process.json')
    contracts.write(record / 'watchdog-process.json', process_identity(os.getpid(), binding))
    while process_matches(runner, binding):
        if (record / 'native-outcome.json').exists():
            return
        time.sleep(.1)
    if (record / 'native-outcome.json').exists():
        return
    cleanup = 'cleanup_unknown'
    try:
        child = contracts.read(record / 'native-process.json')
        if process_matches(child, binding) and child['pgid'] == child['pid']:
            # Capture exact current members before TERM. If the leader exits,
            # never send KILL to its now unverifiable/reusable numeric PGID.
            members = _observed_group_members(child)
            if process_matches(child, binding):
                denied = False
                try:
                    os.killpg(child['pgid'], signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    denied = True
                time.sleep(.5)
                for member in members:
                    if process_matches(member, binding):
                        try:
                            os.kill(member['pid'], signal.SIGKILL)
                        except ProcessLookupError:
                            continue
                        except PermissionError:
                            denied = True
                if not denied:
                    cleanup = 'observed_group_signalled'
    except (OSError, ValueError, KeyError, TypeError):
        pass
    managed=None
    try:
        job=contracts.read(root/'jobs'/f'{step:03d}.json')
        if job.get('experiment_mode')=='local' and job['role']=='W':
            from . import local_experiments
            managed=local_experiments.cleanup(root,job,watchdog=True)
    except (OSError,ValueError,KeyError,TypeError):managed='cleanup_unknown'
    contracts.write(record / 'runner-cleanup.json', dict(status=cleanup,
        **(dict(managed_experiments=managed) if managed is not None else {}),
        limitation='Only exactly observed original process-group members; detached descendants are not covered.'))


@contextmanager
def _runner_lease(record):
    fd = os.open(record / 'runner.lock', os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _complete_clock(root):
    # Hold the same host writer lock through the append. An unlocked append
    # after probing the lock could stop a newly accepted controller interval.
    from .controller import _writer
    try:
        with _writer(root):
            budget.inactive(root, 'runner_completion_without_controller')
    except RuntimeError:
        pass  # A live controller owns accepted work and the clock transition.


def _prelaunch_outcome(root, job, record, intent, *, reason, error, settings,
        diagnostic_code):
    """The owner positively stopped before submission, not an absent meter."""
    from .native_usage import stream_binding, transport_diagnostic
    from . import native
    from . import public_output
    from scidiscovery.plugin_runtime.diagnostics import redact
    # Exclusive creation preserves any unexpected original instead of erasing
    # evidence to manufacture an empty stream.
    (record/'native.jsonl').open('xb').close()
    meter=dict(input_tokens=0,cached_input_tokens=0,output_tokens=0)
    outcome=dict(native_started=False,
        returncode=None,terminal_observed=False,native_activity_observed=False,
        thread_id=None,native_thread_event=None,native_failure=None,cleanup=None,
        stop_reason=reason,native_stream=stream_binding(record/'native.jsonl'),
        native_identity=dict(path=None,session=None),
        shared_inputs=dict(enforcement='not_started'),
        metering=dict(coverage='unknown',has_observation=False,tokens=meter),
        usage=native.usage(root),
        technical_diagnostic=transport_diagnostic(dict(phase='launch_or_declaration',
            code=diagnostic_code,
            original_call_state='not_submitted',thread_bound=False,turn_bound=False,
            public_error=dict(code=type(error).__name__,diagnostic=redact(
                public_output.cleaner(root,settings)(str(error),2048))))))
    if intent.get('budget_slice') is not None:
        report=budget.node_report(root,job,intent,meter)
        report['usage_observed']=False
        outcome['budget_slice']=report
    contracts.write(record/'native-outcome.json',outcome)


@owner_effect
def _run(root, step, attempt=0):
    from .protocol import require_current
    require_current(root)
    from . import contracts as _contracts
    job=_contracts.read(_contracts.regular(Path(root)/'jobs'/f'{step:03d}.json'))
    require_current(root,job)
    _contracts.require_task_view_version(job)
    record = execution.record(root, step, attempt)
    with _runner_lease(record):
        settings=contracts.settings(root)
        binding = execution.identity(root, step, attempt)
        intent=contracts.read(record / 'native-intent.json')
        if intent.get('task_ref') != contracts.record_ref(root / 'jobs' / f'{step:03d}.json'):
            raise ValueError('Runner task binding changed')
        if any((record / name).exists() for name in
               ('runner-process.json', 'native-process.json', 'native-outcome.json')):
            raise RuntimeError('Original runner identity is retained; refusing duplicate execution')
        prepare_group_owner()
        contracts.write(record / 'runner-process.json', process_identity(os.getpid(), binding))
        from .native import run_native
        from . import handoff_state
        try:
            reason='watchdog_launch_failed'
            try:
                _spawn(root, step, 'watchdog', attempt)
                reason='watchdog_attach_failed'
                ready_until = time.monotonic() + 5
                while not (record / 'watchdog-process.json').exists():
                    if time.monotonic() >= ready_until:
                        raise RuntimeError('Local cleanup watchdog did not attach; no native launch')
                    time.sleep(.02)
                watchdog=contracts.read(contracts.regular(record / 'watchdog-process.json'))
                if not _bound_group_identity(watchdog,binding) or not process_matches(watchdog,binding):
                    raise RuntimeError('Local cleanup watchdog identity is unavailable; no native launch')
            except (OSError,ValueError,RuntimeError,KeyError,TypeError) as error:
                _prelaunch_outcome(root,job,record,intent,
                    reason=reason,error=error,settings=settings,
                    diagnostic_code=('native_io_error' if reason=='watchdog_launch_failed'
                        else 'launch_binding_mismatch'))
                return
            with handoff_state.scope(root):
                run_native(root, step, attempt)
        finally:
            _complete_clock(root)


def _main():
    mode, root, step, *tail = sys.argv[1:]
    root, step = Path(root), int(step)
    if mode == 'watchdog':
        _watch(root, step, int(tail[0]) if tail else 0)
    elif mode == 'runner':
        from . import shared_input_views
        with shared_input_views.capability_scope(int(tail[1]) if len(tail) > 1 else None):
            _run(root, step, int(tail[0]) if tail else 0)
    else:
        raise ValueError('Unknown local runtime mode')


if __name__ == '__main__':
    _main()
