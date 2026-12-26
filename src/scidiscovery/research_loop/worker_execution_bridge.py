"""A lifecycle-bound host execution bridge for an exact scientific task.

Ordinary submission files request existing experiment CLI operations. Host originals and
dispatch configuration never enter the scientific namespace. The launcher's
trusted process wrapper preserves the declared scientific execution namespace.
"""
from contextlib import contextmanager, nullcontext, redirect_stdout, redirect_stderr
from contextvars import ContextVar
import fcntl
import ctypes
import signal
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from types import SimpleNamespace
import sys
import threading
import traceback
import uuid

from . import host_clock
from .experiment_client import DEFAULT_RPC_TIMEOUT_SECONDS as WAIT_SECONDS

MAX_BYTES = 256_000
EXPERIMENT_ADMISSION_VERSION = 2
MAX_REQUEST_BYTES = 64_000
SUBMISSION_DIRECTORY = 'work/experiment'
SUBMISSION_REF = re.compile(r'S[0-9]{3,6}\Z')
MAX_CLIENT_WAIT_SECONDS = 300.
CLIENT_RECEIPT_SECONDS = 5.
OUTPUT_PREVIEW_BYTES = 1500
FAILED_OUTPUT_PREVIEW_BYTES = 2000
COMMANDS = frozenset({'capabilities','describe','compile','run','lineage-status',
    'query','lookup','collect','cancel','reconcile','retire','research-declare','note','resume',
    'register','fetch','memo'})
_BOUND_CALL_ALIAS_COMMANDS = frozenset({'query', 'lookup', 'collect', 'cancel', 'reconcile', 'retire', 'note'})
PATH_OPTIONS = frozenset({'--script','--payload','--experiment-dir','--code-dir','--implementation',
    '--scientific-files','--output','--research','--note-file','--to'})
VALUE_OPTIONS = PATH_OPTIONS | {'--start','--key','--parent-plan','--change-intent','--mechanism','--call-id',
    '--note-id','--supersedes','--timeout-seconds','--register','--retain','--candidate-label','--candidate-metric','--metric',
    '--declare','--revise','--merge','--from','--retire','--resume','--question','--criterion',
    '--artifact','--label','--source','--kind','--text','--ref','--applicability','--action','--candidate'}
FLAG_OPTIONS = frozenset({'--metadata','--new-plan','--exploration','--probe'})
_LOCAL_LAUNCH = ContextVar('scientific_local_launch', default=None)
_LOCAL_LAUNCH_CONTEXT = ContextVar('scientific_local_launch_context', default=None)


class _SubmissionSlotBusy(ValueError):
    """A transient refusal before this request acquired or published its slot."""
    def __init__(self,note,*,error='submission_slot_pending',blocking_submission_ref=None):
        super().__init__(note);self.error=error;self.blocking_submission_ref=blocking_submission_ref


class _FileReplaced(ValueError):
    """An ordinary regular file was atomically replaced during this read."""


def operation_context():
    """The original local call deadline, available only during host wrapping."""
    return _LOCAL_LAUNCH_CONTEXT.get()


def local_process_launch(config, accepted, command, cwd, *, operation_context=None):
    launch = _LOCAL_LAUNCH.get()
    if launch is None:
        from .experiments import UnsupportedExecution
        raise UnsupportedExecution('Shared input readonly view requires the original host launch owner; no bare local subprocess fallback')
    token=_LOCAL_LAUNCH_CONTEXT.set(operation_context)
    try:
        return launch(config, accepted, command, cwd)
    finally:
        _LOCAL_LAUNCH_CONTEXT.reset(token)


def local_process_available():
    """Reject a host's already known unsupported launcher before admission."""
    launch=_LOCAL_LAUNCH.get()
    check=getattr(launch,'check_available',None)
    if check is not None:check()


def _option_arguments(arguments):
    """Split known value options in a derived view, preserving values and script tails."""
    result=[];index=0
    while index<len(arguments):
        argument=arguments[index]
        if argument=='--':
            result.extend(arguments[index:]);break
        if isinstance(argument,str):
            option,separator,value=argument.partition('=')
            if separator and option in VALUE_OPTIONS:
                result.extend([option,value]);index+=1;continue
        result.append(argument);index+=1
        if isinstance(argument,str) and argument in VALUE_OPTIONS and index<len(arguments):
            result.append(arguments[index]);index+=1
    return result


def _control_options(arguments):
    """Observe actual options, consuming their values and excluding script argv."""
    options = {}; index = 1
    while index < len(arguments):
        argument = arguments[index]
        if argument == '--':
            break
        option, separator, value = argument.partition('=')
        index += 1
        if option in VALUE_OPTIONS:
            if not separator:
                if index >= len(arguments):
                    continue
                if arguments[index] == '--':
                    break
                value = arguments[index]; index += 1
            options[option] = value
        elif not separator and option in FLAG_OPTIONS:
            options[option] = True
    return options


def _arguments(arguments, work, config=None):
    from . import shared_input_views
    from .experiments import CallerError,research_file_argument,_research_path_error,_observe_fetch_destination
    if (not isinstance(arguments,list) or not arguments
            or any(not isinstance(arg,str) or '\x00' in arg for arg in arguments)
            or arguments[0] not in COMMANDS):
        raise CallerError('Choose an existing scientific command with exp help.')
    if config is not None and config.get('review_probe_only') is True:
        from . import experiments as e
        if arguments[0] not in {'run','capabilities','describe','lineage-status','query','lookup','collect','reconcile'}:
            raise e.UnsupportedExecution('Delivery review permits only --probe runs and original-call queries.')
    extract_probe = config is not None and config.get('extract_probe_only') is True
    if extract_probe and arguments[0] not in {'run','capabilities','lineage-status','query','lookup','collect','reconcile'}:
        from .experiments import UnsupportedExecution
        raise UnsupportedExecution('Extraction consultations permit only --probe runs and original-call queries.')
    result=[arguments[0]];index=1
    input_facts = None
    while index<len(arguments):
        tokens=_option_arguments([arguments[index]])
        option=tokens[0];inline=len(tokens)==2
        if option=='--' and arguments[0]=='run':
            result.extend(arguments[index:]);break
        if option in FLAG_OPTIONS:
            result.append(option);index+=1;continue
        if option not in VALUE_OPTIONS or not inline and index+1>=len(arguments):
            raise CallerError('Check required options with exp help <command>; separate scientific script arguments with --.')
        value=tokens[1] if inline else arguments[index+1]
        if option=='--mechanism' and arguments[0] in {'run','compile'}:
            if not value or any(character.isspace() or ord(character)<32 or ord(character)==127 for character in value):
                raise CallerError('Use an exact existing mechanism_ref or a positive decimal number from the frozen public catalog.')
        if option in PATH_OPTIONS:
            path=research_file_argument(value) if option=='--research' else Path(value)
            if not path.is_absolute():path=work/path
            logical = (sys.platform == 'darwin' and config is not None
                       and (path.is_relative_to(work / 'inputs') or
                            option != '--implementation' and shared_input_views.wake_output(work, path))
                       and option in {'--script', '--payload', '--implementation', '--scientific-files',
                                      '--research', '--note-file'})
            if sys.platform == 'darwin' and option in {'--output', '--to'} and any(
                    path.is_relative_to(work / 'work' / name) for name in shared_input_views.DYNAMIC_ROOTS):
                raise CallerError('Choose a writable output outside the retained scientific inputs.')
            try:
                if ('..' in path.parts or not path.is_relative_to(work) or path == work
                        or (not logical and path.resolve() != path)):
                    raise CallerError('Use an ordinary scientific file inside the assigned task workspace; do not use links or parent directories.')
            except OSError as error:
                if option=='--research':_research_path_error(error)
                raise
            if option=='--to':
                path=_observe_fetch_destination(work,path)
            if option not in {'--output','--to'}:
                try:
                    if option=='--code-dir':
                        if not path.is_dir():
                            raise CallerError('Select an ordinary code/<branch> directory for --code-dir.',error='scientific_input_unusable')
                    elif option=='--experiment-dir':
                        relative=path.relative_to(work)
                        local_runtime=(config is not None and config.get('scope',{}).get('role')=='W'
                            and config.get('execution_interface',{}).get('executor')=='local_execution:command'
                            and len(relative.parts)==2 and relative.parts[0]=='experiments')
                        if not path.is_dir() and not (local_runtime and not path.exists()):
                            raise CallerError('Select an ordinary --experiment-dir directory. Current-W Local execution can create an explicit experiments/<name> runtime directory.',error='scientific_input_unusable')
                    elif option=='--note-file':
                        # The note operation owns its exact input observation.
                        pass
                    elif config is not None:
                        from . import experiment_client
                        from .experiments import IntegrityError
                        if input_facts is None:
                            input_facts = experiment_client.load_client_facts(config)
                            if input_facts['work'] is not None and input_facts['work'] != work:
                                raise IntegrityError('Input view belongs to a different task workspace')
                        if logical and shared_input_views.wake_output(work, path) and 'wake' not in input_facts:
                            input_facts = experiment_client.with_wake_inputs(input_facts)
                        if (logical and input_facts['work'] is not None and option in {'--script', '--payload', '--implementation'}
                                and config.get('scope', {}).get('role') == 'W'):
                            path = experiment_client._observe_code_path(path, facts=input_facts)
                        experiment_client._observe_input_reference(config, path, facts=input_facts)
                    elif not path.is_file():raise FileNotFoundError(path)
                except FileNotFoundError:
                    raise CallerError(f'The selected {option} scientific input is missing. Write or select its task file; script paths are relative to the task workspace, independently of --experiment-dir.',error='scientific_input_not_found') from None
                except OSError as error:
                    if option=='--research':_research_path_error(error)
                    raise
            value=str(path)
        # Inline values may themselves start with an option prefix. Preserve
        # their argparse meaning after owner validation and path resolution.
        result.extend([f'{option}={value}'] if inline else [option,value])
        index+=1 if inline else 2
    if config is not None and config.get('review_probe_only') is True and arguments[0]=='run':
        control=result[:result.index('--')] if '--' in result else result
        if '--probe' not in control or not any(item.partition('=')[0]=='--script' for item in control):
            from .experiments import UnsupportedExecution
            raise UnsupportedExecution('Delivery review requires exp run --probe --script and an exact --candidate.')
    if extract_probe and arguments[0]=='run':
        control=result[:result.index('--')] if '--' in result else result
        options={item.partition('=')[0] for item in control}
        if '--probe' not in control or '--script' not in options or '--candidate' in options:
            from .experiments import UnsupportedExecution
            raise UnsupportedExecution('Extraction consultations require exp run --probe --script without --candidate.')
    return result


def _read_file(path):
    path=Path(path)
    if path.resolve()!=path:raise ValueError('Exact ordinary submission path required')
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        before=os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size>MAX_BYTES:
            raise ValueError('Bounded ordinary submission file required')
        data=stream.read(MAX_BYTES+1)
        after=os.fstat(stream.fileno())
        current=path.lstat()
    if (not stat.S_ISREG(current.st_mode) or len(data)>MAX_BYTES
            or (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns)):
        raise ValueError('Submission changed while reading')
    if (before.st_dev,before.st_ino)!=(current.st_dev,current.st_ino):
        raise _FileReplaced('Ordinary file generation changed while reading')
    return data


def _read_response(path):
    # Only a proven regular-file generation replacement is retryable. Invalid
    # JSON, special files, symlinks and wrong request identities remain errors.
    for attempt in range(5):
        try:return _read_file(path)
        except _FileReplaced:
            if attempt==4:raise
            time.sleep(.01)


class _SubmissionPublishedError(OSError):
    """The exact submission was replaced before publication cleanup failed."""


def _publish(path, data):
    if len(data)>MAX_BYTES:raise ValueError('Execution message exceeds its declared bound')
    path=Path(path)
    if path.resolve()!=path:raise ValueError('Exact ordinary response path required')
    if path.name in {'response.json','observation-request.json','observation-response.json'}:
        # A durable submission can rebuild its reply. Observation messages
        # carry no execution acknowledgement and are never replayed.
        from .atomic_files import replace_ephemeral_bytes
        replace_ephemeral_bytes(path, data)
        return
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,prefix='.submission-',delete=False) as stream:
            temporary=Path(stream.name);stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
        temporary=None
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)
    try:
        parent=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(parent)
        finally:os.close(parent)
    except OSError as error:
        if path.name=='submit.json':raise _SubmissionPublishedError from error
        raise


def _encoded(value):
    return (json.dumps(value,ensure_ascii=False,allow_nan=False,sort_keys=True)+'\n').encode()


def _submission(raw):
    if len(raw)>MAX_BYTES:raise ValueError('Scientific message exceeds its declared transport bound')
    try:value=json.loads(raw)
    except RecursionError:raise ValueError('Ordinary scientific submission required') from None
    if (not isinstance(value,dict) or set(value) not in ({'submission_ref','arguments'},{'submission_ref','arguments','client_error'})
            or 'client_error' in value and value['client_error']!='submission_frame_too_large'
            or not isinstance(value['submission_ref'],str)
            or not SUBMISSION_REF.fullmatch(value['submission_ref'])):
        raise ValueError('Ordinary submission reference and existing command required')
    return value


def _frame_refusal(size=None):
    from .experiments import CallerError
    note=(f'Scientific submission is {size} bytes; the request frame limit is {MAX_REQUEST_BYTES} bytes.'
        if size is not None else
        f'The original scientific request was rejected before publication because its request/response would exceed the {MAX_BYTES}-byte transport frame.')
    return CallerError(note+' Shorten command arguments or use a scientific input file.',error='submission_frame_too_large')


def _client_request(reference,arguments):
    """Use the existing claim channel for a proven prepublication rejection."""
    from . import experiments as e,managed_wait
    request=dict(submission_ref=reference,arguments=arguments)
    raw=_encoded(request)
    result=e.caller_feedback(_frame_refusal(len(raw)))
    result['handoff']=managed_wait.handoff(None,result,'run')
    response=dict(code=2,result=result,submission_ref=reference,request=request)
    if len(raw)<=MAX_BYTES and len(_encoded(response))<=MAX_BYTES:return request
    control=_option_arguments(arguments)
    if '--' in control:control=control[:control.index('--')]
    selected=control[:1]
    if '--mechanism' in control:
        index=control.index('--mechanism')
        if index+1<len(control):selected=[*selected,'--mechanism',control[index+1]]
    notification=dict(submission_ref=reference,arguments=selected,client_error='submission_frame_too_large')
    if len(_encoded(notification))>MAX_REQUEST_BYTES:
        notification['arguments']=selected[:1]
    if len(_encoded(notification))>MAX_REQUEST_BYTES:
        notification['arguments']=[]
    return notification


@contextmanager
def _environment(values):
    previous={key:os.environ.get(key) for key in values}
    os.environ.update(values)
    try:yield
    finally:
        for key,value in previous.items():
            if value is None:os.environ.pop(key,None)
            else:os.environ[key]=value


def _configuration(server):
    from . import contracts as c,experiments as e,experiment_client
    client=c.read(c.regular(server.config_path))
    config=experiment_client.resolve(server.config_path,client)
    if client!=server.client or config!=server.configuration:
        raise e.IntegrityError('Original task or attempt changed')
    return config


def _exception_details(error):
    """Capture the original chain without locals; source names have no host paths."""
    captured=traceback.TracebackException.from_exception(error,capture_locals=False)
    pending=[captured];seen=set()
    while pending:
        item=pending.pop()
        if id(item) in seen:continue
        seen.add(id(item));item.__suppress_context__=False
        # Python's default ExceptionGroup presentation omits wide/deep groups.
        # Diagnostics retain the complete actual group without a new quota.
        item.max_group_width=sys.maxsize;item.max_group_depth=sys.maxsize
        pending.extend(value for value in (item.__cause__,item.__context__) if value is not None)
        pending.extend(getattr(item,'exceptions',None) or ())
    original=''.join(captured.format(chain=True));frames=[];names={};pending=[error];seen=set()
    while pending:
        item=pending.pop()
        if id(item) in seen:continue
        seen.add(id(item));current=item.__traceback__
        while current is not None:
            frame=current.tb_frame;module=frame.f_globals.get('__name__','')
            if not isinstance(module,str) or re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*',module) is None:
                module='<python>'
            frames.append(dict(module=module,function=frame.f_code.co_name,line=current.tb_lineno))
            names[frame.f_code.co_filename]=module
            current=current.tb_next
        pending.extend(value for value in (item.__cause__,item.__context__) if value is not None)
        pending.extend(getattr(item,'exceptions',None) or ())
    public=original
    for filename,module in sorted(names.items(),key=lambda item:len(item[0]),reverse=True):
        public=public.replace(filename,module)
    return original,public,frames


def _publish_diagnostic(server,error,submission_ref):
    """Publish troubleshooting views; failures never change execution facts."""
    from . import contracts as c,experiments as e
    from scidiscovery.plugin_runtime.diagnostics import redact,exception_facts
    try:
        reference='D'+uuid.uuid4().hex
        original,public,frames=_exception_details(error)
        binding=dict(version=1,diagnostic_ref=reference,step=server.client['step'],
            attempt=server.client['attempt'],submission_ref=submission_ref,error=type(error).__name__)
        private=server.diagnostic.parent/(reference+'.json')
        if private.resolve()!=private or private.exists():return None
        c.write(private,dict(binding,note=str(error),traceback=original,frames=frames))
    except Exception:return None
    try:
        # Keep the historical entry while each response retains its own original.
        if server.diagnostic.resolve()!=server.diagnostic:raise ValueError('Exact private diagnostic path required')
        c.write(server.diagnostic,dict(binding,note=str(error)[:2048],traceback=original,frames=frames))
    except Exception:pass
    try:
        clean=server.diagnostic_clean
        directory=server.directory/'diagnostics'
        if directory.resolve()!=directory:return None
        directory.mkdir(mode=0o700,exist_ok=True)
        path=directory/(reference+'.json')
        if path.resolve()!=path or path.exists():return None
        source=[{key:clean(value,None) if isinstance(value,str) else value for key,value in frame.items()} for frame in frames]
        causes=exception_facts(error,layer='execution_bridge',action='submission',safe_only=True)['causes']
        if isinstance(error,e.CallerError):causes[0]['message']=e.caller_feedback(error)['note']
        causes=[dict(item,message=redact(clean(item['message'],2048))) for item in causes]
        note='\n'.join(f"{item['type']}: {item['message']}" for item in causes)
        public='\n'.join(f"{frame['module']}:{frame['line']} in {frame['function']}" for frame in source)
        c.write(path,dict(binding,note=redact(clean(note,None)),traceback=public+'\n'+redact(clean(note,None)),
            causes=causes,
            frames=source,purpose='Troubleshooting only; this diagnostic does not establish scientific evidence or execution acceptance.'))
        relative=path.relative_to(server.work).as_posix()
        return dict(reference=reference,path=relative,
            read_hint='Read this task-relative JSON file on demand for safe exception facts and source frames; private exception text remains in host originals. '
                'Use it to diagnose this response; preserve its accepted/unknown state and never replay an unknown call.',
            **(dict(source_location=source[-1]) if source else {}))
    except Exception:return None


def _with_diagnostic(server,response,error,submission_ref):
    from . import experiments as e
    from scidiscovery.plugin_runtime.diagnostics import redact,exception_facts
    facts=exception_facts(error,layer='execution_bridge',action='submission',safe_only=True)
    if isinstance(error,e.CallerError):facts['causes'][0]['message']=e.caller_feedback(error)['note']
    note='\n'.join(f"{item['type']}: {item['message']}" for item in facts['causes'])
    # The response must carry a useful cause even if diagnostic publication
    # itself fails. Use the existing instance cleaner, never raw host text.
    clean=getattr(server,'diagnostic_clean',None)
    if callable(clean):
        try:note=clean(note,2048)
        except Exception:pass
    note=redact(note)
    response=dict(response,result=dict(response['result'],
        public_error=dict(code=type(error).__name__,diagnostic=note)))
    diagnostic=_publish_diagnostic(server,error,submission_ref)
    if diagnostic is not None:
        response=dict(response,result=dict(response['result'],diagnostic=diagnostic))
    return response


_CALL_TRACKING_COMMANDS = frozenset({
    'run', 'query', 'lookup', 'collect', 'cancel', 'reconcile', 'retire', 'lineage-status',
})
_READONLY_TERMINAL_COMMANDS = frozenset({
    'capabilities', 'describe', 'lineage-status', 'query', 'lookup', 'resume', 'help', '--help', '-h',
})
_REFUSAL_STATUSES = frozenset({
    'review_required', 'unavailable', 'unresolved', 'budget_exhausted', 'budget_unavailable', 'known_not_started',
})


def _server_ledger(server):
    from . import submission_ledger
    ledger = getattr(server, 'ledger', None)
    if ledger is not None:
        return ledger
    ledger_file = getattr(server, 'ledger_path', None)
    if ledger_file is not None:
        ledger = submission_ledger.SubmissionLedger(Path(ledger_file))
        server.ledger = ledger
        return ledger
    ledger = submission_ledger.SubmissionLedger(
        submission_ledger.for_configuration(server.configuration, root=getattr(server, 'root', None))
    )
    server.ledger = ledger
    return ledger


def _server_config_sha256(server):
    from . import submission_ledger
    digest = getattr(server, 'config_sha256', None)
    if isinstance(digest, str) and len(digest) == 64:
        return digest
    digest = submission_ledger.canonical_sha256(server.configuration)
    server.config_sha256 = digest
    return digest


def _request_command(arguments, *, default='unknown'):
    if isinstance(arguments, list) and arguments and isinstance(arguments[0], str) and arguments[0]:
        return arguments[0]
    return default


def _single_call_id(result, calls):
    from . import experiments as e
    candidate = result.get('call_id') if isinstance(result, dict) else None
    if isinstance(candidate, str) and e.ID.fullmatch(candidate) and candidate not in {'.', '..'}:
        return candidate
    if isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0].get('call_id'), str):
        return calls[0]['call_id']
    return None


def _verify_proof(item):
    from . import experiments as e
    if not isinstance(item, dict) or not isinstance(item.get('path'), str):
        raise e.IntegrityError('Cached submission original reference is invalid')
    try:
        current = e.proof(item['path'])
    except (OSError, ValueError) as error:
        raise e.IntegrityError('Cached submission original is unavailable') from error
    if current['path'] != item['path']:
        raise e.IntegrityError('Cached submission original changed')
    if 'size_bytes' in item and current['size_bytes'] != item['size_bytes']:
        raise e.IntegrityError('Cached submission original changed')
    if 'file_stat' in item:
        saved = item['file_stat']
        if (type(saved) is not list or len(saved) != 4
                or any(type(part) is not int for part in saved)
                or current['file_stat'][1:] != saved[1:]):
            raise e.IntegrityError('Cached submission original changed')
    return current


def _verify_compile_ref(result_ref, stored_result):
    from . import experiments as e
    if (not isinstance(result_ref, dict) or result_ref.get('kind') != 'compile'
            or not isinstance(result_ref.get('path'), str)
            or not isinstance(result_ref.get('proof'), dict)
            or set(result_ref['proof']) != {'path', 'size_bytes', 'file_stat'}
            or result_ref['proof']['path'] != result_ref['path']
            or not isinstance(stored_result, dict)
            or stored_result.get('status') != 'compiled'):
        raise e.IntegrityError('Cached compilation lost its immutable package')
    _verify_proof(result_ref['proof'])
    try:
        compiled = json.loads(e.read(result_ref['path']))
    except (OSError, ValueError) as error:
        raise e.IntegrityError('Cached compilation lost its immutable package') from error
    if (not isinstance(compiled, dict) or set(compiled) != {'package', 'client', 'public'}
            or any(not isinstance(value, dict)
                or not isinstance(value.get('path'), str)
                or type(value.get('size_bytes')) is not int or value['size_bytes'] < 0
                or ('file_stat' in value and (type(value['file_stat']) is not list
                    or len(value['file_stat']) != 4
                    or any(type(part) is not int for part in value['file_stat'])))
                for value in compiled.values())):
        raise e.IntegrityError('Cached compilation lost its immutable package')
    for original in compiled.values():
        _verify_proof(original)


def _verify_fetch_ref(config, row, result_ref, stored_result):
    from . import experiments as e
    if (not isinstance(result_ref, dict) or result_ref.get('kind') != 'fetch'
            or not isinstance(result_ref.get('receipt_path'), str)
            or not isinstance(result_ref.get('proof'), dict)
            or set(result_ref['proof']) != {'path', 'size_bytes', 'file_stat'}
            or result_ref['proof']['path'] != result_ref['receipt_path']):
        raise e.IntegrityError('Cached container import lost its immutable receipt')
    receipt_path = Path(result_ref['receipt_path'])
    if (not receipt_path.is_absolute() or '..' in receipt_path.parts
            or receipt_path.parent != Path(config['record_dir']) / 'fetches'
            or re.fullmatch(r'[0-9]{4}\.json', receipt_path.name) is None):
        raise e.IntegrityError('Cached container import receipt escaped its record namespace')
    _verify_proof(result_ref['proof'])
    try:
        receipt = json.loads(e.read(receipt_path, e.MAX_BYTES))
    except (OSError, ValueError) as error:
        raise e.IntegrityError('Cached container import receipt is unreadable') from error
    expected_submission = dict(step=row['step'], submission_ref=row['submission_ref'])
    if (not isinstance(receipt, dict) or receipt.get('version') != 3
            or receipt.get('scope') != config['scope']
            or receipt.get('submission') != expected_submission
            or receipt.get('source') != result_ref.get('source')
            or receipt.get('path') != result_ref.get('path')
            or receipt.get('relative_path') != result_ref.get('relative_path')
            or receipt.get('size_bytes') != result_ref.get('size_bytes')
            or receipt.get('sha256') != result_ref.get('sha256')):
        raise e.IntegrityError('Cached container import receipt changed its original binding')
    expected_public = dict(
        status='fetched',
        source=receipt['source'],
        path=receipt['relative_path'],
        size_bytes=receipt['size_bytes'],
        sha256=receipt['sha256'],
    )
    if stored_result != expected_public:
        raise e.IntegrityError('Cached container import response differs from its immutable receipt')


def _execute(server, arguments, *, submission_ref=None, ledger_context=None, note_ack=None):
    from . import experiments as e
    config = _configuration(server)
    arguments = _arguments(arguments, server.work, config)
    from . import contracts as c, experiment_client, budget, budget_limits, atomic_files
    shared_deadline = _bridge_deadline(experiment_client.root_for_configuration(config), config)
    operation_seconds = (e.collection_operation_seconds(config)
        if arguments[:1] in (['collect'], ['reconcile']) else config['max_seconds'])
    deadline = budget_limits.minimum(shared_deadline,
        host_clock.boottime() + operation_seconds + 8)
    marker = dict(boot_id=budget.clock_stamp()['boot_id'], deadline_boottime=deadline)
    if config.get('holdout_pool') and arguments[:1] == ['run']:
        marker['pool_cutoff'] = shared_deadline
    # This atomic deadline marker is consumed only while the bridge is alive;
    # it is not an execution acknowledgement that needs crash durability.
    atomic_files.replace_ephemeral_bytes(server.record / 'bridge-operation.json', c.json_bytes(marker))
    if server.stop.is_set():
        return _unknown(note='The original task submission lifetime ended before command dispatch. '
            'No command response was acquired; inspect the original submission and reconcile any original call without replay.')
    out = io.StringIO(); err = io.StringIO()
    def trusted_launch(body, accepted, command, cwd):
        expected = {key: value for key, value in config.items() if key != 'execution_interface'}
        if (body != expected or accepted.get('scope') != config['scope']
                or accepted.get('native_attempt') != config.get('native_attempt')
                or accepted.get('interface') != config['execution_interface']
                or accepted.get('config_record') != config['execution_interface']['config_record']
                or e.Records(config).accepted(accepted['call_id']) != accepted):
            raise e.IntegrityError('Scientific process differs from its accepted frozen configuration')
        _configuration(server)
        if server.stop.is_set():
            raise e.IntegrityError('Original task submission lifetime ended')
        if not accepted.get('execution_authority'):
            # Retain the local call's finite max_seconds and existing wait(5)
            # plus group-cleanup(3) grace within the frozen shared permission.
            atomic_files.replace_ephemeral_bytes(server.record / 'bridge-operation.json', c.json_bytes(dict(boot_id=budget.clock_stamp()['boot_id'],
                deadline_boottime=budget_limits.minimum(shared_deadline,
                    host_clock.boottime() + config['max_seconds'] + 8))))
        return server.launch(config, accepted, command, cwd)
    trusted_launch.check_available = getattr(server.launch, 'check_available', lambda: None)
    token = _LOCAL_LAUNCH.set(trusted_launch)
    diagnostics = []; reported = {}
    def report(error):
        if id(error) in reported:
            return
        # Retain only this operation's actual objects, preventing ID reuse from
        # merging two distinct exceptions before the invocation completes.
        reported[id(error)] = error
        if submission_ref is None:
            return
        diagnostic = _publish_diagnostic(server, error, submission_ref)
        if diagnostic is not None:
            diagnostics.append(diagnostic)
    try:
        reporting = (e.diagnostic_reporter(report, clean=server.diagnostic_clean)
            if submission_ref is not None else nullcontext())
        from . import research_notes
        if submission_ref is not None and arguments[:1] == ['note'] and note_ack is not None:
            note_binding = dict(
                step=server.client['step'],
                attempt=server.client['attempt'],
                submission_ref=submission_ref,
            )
            note_publication = research_notes.publication_request(
                note_binding,
                lambda ack_result: note_ack(arguments, ack_result),
            )
        else:
            note_publication = nullcontext()
        ledger_scope = (e.submission_ledger_context(ledger_context)
            if ledger_context is not None else nullcontext())
        queue_scope = (e.admission_window(cancelled=server.stop.is_set, cutoff=shared_deadline)
                       if config.get('holdout_pool') else nullcontext())
        with _environment(server.environment), redirect_stdout(out), redirect_stderr(err), reporting, note_publication, ledger_scope, queue_scope:
            try:
                code = e.main(['--config', str(server.config_path), *arguments])
            except SystemExit:
                raise ValueError('Scientific execution command options are invalid') from None
    finally:
        _LOCAL_LAUNCH.reset(token)
    result = json.loads(out.getvalue())
    if diagnostics:
        result = dict(result, diagnostic=diagnostics[-1],
            **(dict(related_diagnostics=diagnostics[:-1]) if len(diagnostics) > 1 else {}))
    return dict(code=code, result=result)


def _unknown(*, note=None, reason='original_submission_unconfirmed'):
    return dict(code=2,result=dict(status='unknown',
        note=note or 'The original submission has no verified response and terminal acknowledgement. '
            'Preserve the submission and reconcile its original call; no automatic replay.',
        handoff=dict(action='reconcile_or_stop',reason=reason,
            instruction='Preserve this original submission and reconcile its exact response or call; never replay the operation.')))


def _call_evidence(config, call_id):
    from . import experiments as e
    directory=e.Records(config).directory(call_id)
    value=dict(call_id=call_id,accepted=e.proof(directory/'accepted.json'))
    for key,name in (('completed','completed.json'),('observation','execution-observation.json'),
            ('retirement','submission-retirement.json')):
        path=directory/name;value[key]=e.proof(path) if path.exists() else None
    return value


def _note_evidence(config,arguments,response):
    from . import contracts as c, experiments as e, experiment_client, research_notes
    result=response.get('result',{})
    if not isinstance(arguments,list) or arguments[:1]!=['note'] or result.get('status')!='research_note_recorded':return []
    purpose=_request_consumption(arguments)
    directory=research_notes._paths(config,purpose.note_id)
    root=experiment_client._configuration_root(config,allow_standalone=False)
    public=c.workspace(root,config['scope']['step'])/'work/execution-results/research-notes'/purpose.note_id
    return [dict(note_id=purpose.note_id,call_id=result['call_id'],
        record=e.proof(directory/'note.json'),original=e.proof(directory/'original.raw'),
        public_record=e.proof(public/'note.json'),public_original=e.proof(public/'original.raw'))]


def _verify_note_evidence(config,notes,*,purpose,result):
    from . import contracts as c, experiments as e, experiment_client, research_notes
    if not isinstance(notes,list) or len(notes)!=1:
        raise e.IntegrityError('Cached authored note lost its original acknowledgement')
    value=notes[0];directory=research_notes._paths(config,purpose.note_id)
    # The sealed original response freezes the alias's canonical call binding.
    # Later calls must not reinterpret the original request's ordinal handle.
    call_id=result.get('call_id')
    requested=purpose.call_id.strip()
    if (not isinstance(call_id,str) or not e.ID.fullmatch(call_id) or call_id in {'.','..'}
            or requested!=call_id and re.fullmatch(r'C\d{1,6}',requested) is None):
        raise e.IntegrityError('Cached authored note original call binding changed')
    root=experiment_client._configuration_root(config,allow_standalone=False)
    public=c.workspace(root,config['scope']['step'])/'work/execution-results/research-notes'/purpose.note_id
    expected=dict(record=directory/'note.json',original=directory/'original.raw',
        public_record=public/'note.json',public_original=public/'original.raw')
    if (set(value)!={'note_id','call_id',*expected} or value['note_id']!=purpose.note_id
            or value['call_id']!=call_id or result.get('note_id')!=purpose.note_id
            or result.get('note')!=dict(record=f'work/execution-results/research-notes/{purpose.note_id}/note.json',
                original=f'work/execution-results/research-notes/{purpose.note_id}/original.raw')):
        raise e.IntegrityError('Cached authored note acknowledgement changed')
    for key,path in expected.items():
        if value[key]!=e.proof(path):raise e.IntegrityError('Cached authored note original changed')


def _verify_calls(config, calls, *, arguments=None, response=None, external_bindings=None, bound_rows=None,
        failure_proofs_only=False):
    """Pure original-byte verification; no factory, backend query or replay."""
    from . import experiments as e
    result=response.get('result',{}) if isinstance(response,dict) else {}
    purpose=(_request_consumption(arguments)
        if (calls or result.get('status') in {'collected','research_note_recorded'})
        and arguments is not None and arguments[:1]!=['resume'] else None)
    note_request=(purpose is not None and purpose.command=='note')
    if note_request and result.get('status')=='research_note_recorded':
        if not any(call.get('call_id')==result.get('call_id') for call in calls):
            raise e.IntegrityError('Cached authored note lost its exact original call acknowledgement')
    consume=(purpose is not None and purpose.command=='collect' and result.get('status')=='collected')
    if consume:
        from . import experiment_client, contracts as c
        root=experiment_client.root_for_configuration(config,allow_standalone=True)
        work=c.workspace(root,config['scope']['step']) if root is not None else None
        requested=purpose.call_id.strip()
        recorded=result.get('call_id')
        short_handle = re.fullmatch(r'[CP](\d{1,6})', requested)
        valid_short_handle = short_handle is not None and int(short_handle[1]) >= 1
        if (isinstance(recorded,str) and e.ID.fullmatch(recorded) and recorded not in {'.','..'}
                and (requested==recorded or valid_short_handle)):
            purpose.call_id=recorded
        elif valid_short_handle and len(calls)==1 and isinstance(calls[0].get('call_id'),str):
            purpose.call_id=calls[0]['call_id']
        else:
            purpose.call_id=e.resolve_call_id(e.Records(config),purpose.call_id)
        if not any(call.get('call_id')==purpose.call_id for call in calls):
            raise e.IntegrityError('Cached collection lost its exact original call acknowledgement')
    fields=('path','size_bytes','file_stat')
    complete=True
    for call in calls:
        if call.get('kind') == 'bound_call':
            bound = (bound_rows or {}).get(call.get('call_id'))
            if bound is None or call != _bound_call_ref(bound):
                raise e.IntegrityError('Cached submission lost its original ledger call binding')
            complete = False
            continue
        records=e.Records(config);directory=records.directory(call['call_id'])
        current=_call_evidence(config,call['call_id'])
        if set(call)!=set(current) or any(value is not None and (
                not isinstance(value,dict) and current[key]!=value or isinstance(value,dict)
                and (not isinstance(current[key],dict)
                    or any(current[key].get(field)!=saved for field,saved in value.items())))
                for key,value in call.items()):
            raise e.IntegrityError('Cached submission original call changed')
        try:
            accepted = records.accepted(call['call_id'])
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise e.IntegrityError('Published acceptance receipt is unreadable') from error
        selected=[];source_controls=()
        if arguments is not None and arguments[:1] == ['run']:
            _verify_bound_acceptance(config, call['call_id'], accepted=accepted)
            # The receipt just validated must be the same generation retained
            # in this call proof, including when acceptance appeared in recovery.
            _verify_proof(call['accepted'])
        if failure_proofs_only:
            # The saved original proofs still bind a hard failure. The live process
            # or provider receipt may itself have caused that failure.
            continue
        if external_bindings is not None:
            external_bindings[call['call_id']]=e.external_for_accepted(directory,accepted)
        if current['observation'] is None and accepted.get('execution_authority') is not None:
            body=accepted.get('interface',{}).get('config_record')
            if isinstance(body,dict) and body.get('record_dir') is not None:
                from . import experiment_client
                frozen=dict(body,execution_interface=accepted['interface'])
                if experiment_client.root_for_configuration(frozen,allow_standalone=True) is not None:
                    source_controls=e._source_control_metadata(frozen,accepted)['control_paths']
        if current['observation'] is not None:
            observed=json.loads(e.read(directory/'execution-observation.json'))
            e.verify_observation(observed,lambda item:Path(item['path']),
                interface=accepted['interface'],verify_files=False)
            if consume and call['call_id']==purpose.call_id:
                selected=(observed.get('scientific_outputs',observed['outputs'])
                    if work is not None else observed['outputs'])
        elif current['retirement'] is not None:
            value=json.loads(e.read(directory/'submission-retirement.json'))
            science,controls=e._observation_file_roles(None,accepted,{},
                directory=directory,source_controls=source_controls)
            script={key:accepted['script'][key] for key in fields if key in accepted['script']}
            e.verify_retirement(value,lambda item:Path(item['path']),
                interface=accepted['interface'],verify_files=script['path'] in controls or script not in science)
        else:
            completed=(json.loads(e.read(directory/'completed.json'))
                if current['completed'] is not None else {})
            if completed and any(completed.get(key)!=accepted.get(key)
                    for key in ('call_id','scope','mechanism_binding')):
                raise e.IntegrityError('Cached submission terminal binding changed')
            science,controls=e._observation_file_roles(None,accepted,completed,
                directory=directory,source_controls=source_controls)
            for item in accepted.get('snapshot_files',[]):
                relative=Path(item['name'])
                if relative.is_absolute() or '..' in relative.parts or relative.as_posix()!=item['name']:
                    raise e.IntegrityError('Cached submission snapshot namespace changed')
            for item in [accepted['script'],*completed.get('proofs',[])]:
                reference={key:item[key] for key in fields if key in item}
                if item['path'] in controls or reference not in science:_verify_proof(item)
            if accepted.get('execution_authority') is not None:_verify_proof(accepted['execution_authority'])
            if isinstance(accepted.get('tcad'),dict):
                for key in ('prepared_ref','authority'):
                    item=accepted['tcad'].get(key)
                    if isinstance(item,dict) and 'path' in item:_verify_proof(item)
            if external_bindings is None:e.external_for_accepted(directory,accepted)
            process=directory/'process.json'
            if accepted.get('interface',{}).get('terminal_evidence')=='local_process' and process.exists():
                identity=json.loads(e.read(process))
                if (not isinstance(identity,dict) or identity.get('task_ref')!=dict(path=str(directory/'accepted.json'))
                        or any(type(identity.get(key)) is not int or identity[key]<=0
                            for key in ('pid','start_ticks','pgid','sid'))):
                    raise e.IntegrityError('Cached submission process binding changed')
            if consume and call['call_id']==purpose.call_id:
                selected=[*completed.get('outputs',[])]
                if isinstance(completed.get('model'),dict):selected.append(completed['model'])
                selected.extend(item for item in completed.get('proofs',[])
                    if Path(item['path']).parent==directory and Path(item['path']).name in {'stdout.raw','stderr.raw'})
        if consume and call['call_id']==purpose.call_id:
            outputs=result.get('outputs')
            if not isinstance(outputs,list):raise e.IntegrityError('Cached collection outputs changed')
            for output in outputs:
                if not isinstance(output,dict):raise e.IntegrityError('Cached collection output is malformed')
                path=output.get('path',output.get('local_path'))
                matches=[]
                for item in selected:
                    target=(str(work/'work/retained-experiments'/call['call_id']/'outputs'/item['name'])
                        if work is not None and 'name' in item else item.get('path'))
                    if (path not in {item.get('path'),target} or item.get('size_bytes')!=output.get('size_bytes')
                            or 'name' in item and item['name']!=output.get('name')):continue
                    matches.append(dict({key:item[key] for key in fields if key in item},path=path))
                if not matches or any(item!=matches[0] for item in matches):
                    raise e.IntegrityError('Cached collection lost its declared original output')
                _verify_proof(matches[0])
        if call['observation'] is None and call['retirement'] is None:complete=False
    if note_request:
        # A note-only response never inherits the referenced call's wait state.
        return True
    return complete


def _submission_configuration(config, row):
    """Load the exact original attempt once and verify the ledger's frozen digest."""
    from . import experiments as e, experiment_client, submission_ledger
    number = row['original_attempt']
    if type(number) is not int or number < 0:
        raise e.IntegrityError('Submission original attempt is malformed')
    root = experiment_client.root_for_configuration(config, allow_standalone=True)
    if root is None:
        original = config
    else:
        path = root / 'host-runtime/experiment-control' / f'{row["step"]:03d}' / 'interfaces' / f'{number:03d}.json'
        try:
            original = json.loads(e.read(path))
        except (OSError, ValueError) as error:
            raise e.IntegrityError('Submission original configuration is unavailable') from error
    native_attempt = original.get('native_attempt') if isinstance(original, dict) else None
    if (not isinstance(native_attempt, dict) or original.get('scope') != config['scope']
            or original.get('record_dir') != config['record_dir']
            or native_attempt.get('number') != number
            or submission_ledger.canonical_sha256(original) != row['config_sha256']):
        raise e.IntegrityError('Submission original configuration binding changed')
    return original


def _submission_request(row, step):
    """Validate the frozen ledger request before interpreting its purpose."""
    from . import experiments as e
    if not isinstance(row, dict):
        raise e.IntegrityError('Submission ledger row is malformed')
    ref = row.get('submission_ref')
    if row.get('step') != step or not isinstance(ref, str) or not SUBMISSION_REF.fullmatch(ref):
        raise e.IntegrityError('Recovered submission differs from its original task')
    try:
        request = _submission(row['request_json'].encode('utf-8'))
    except (KeyError, AttributeError, ValueError) as error:
        raise e.IntegrityError('Submission ledger request is malformed') from error
    if (request != row.get('request') or request['submission_ref'] != ref
            or _request_command(request.get('arguments')) != row.get('command')):
        raise e.IntegrityError('Submission ledger request binding differs')
    return request


def _scan_submission_configuration(config, row, configurations):
    if configurations is None:
        return _submission_configuration(config, row)
    identity = (row['original_attempt'], row['config_sha256'])
    if identity not in configurations:
        configurations[identity] = _submission_configuration(config, row)
    return configurations[identity]


def _bound_run_rows(ledger, step):
    """Address only host IDs already bound by this exact task's run submissions."""
    return {row['call_id']: row for row in ledger.list_for_step(step, read_only=True)
        if row['command'] == 'run' and isinstance(row['call_id'], str)}


def _bound_call_ref(row):
    return dict(kind='bound_call', call_id=row['call_id'],
        submission_ref=row['submission_ref'], origin_attempt=row['original_attempt'])


def _has_accepted_call_evidence(row):
    reference = row.get('result_ref')
    calls = reference.get('calls') if isinstance(reference, dict) and reference.get('kind') == 'calls' else None
    return isinstance(calls, list) and any(isinstance(call, dict)
        and call.get('call_id') == row.get('call_id') and 'accepted' in call for call in calls)


def _verify_bound_acceptance(config, call_id, *, accepted):
    """Verify a published receipt before promoting a bound call to accepted."""
    from . import experiments as e
    if (accepted.get('call_id') != call_id
            or accepted.get('native_attempt') != config.get('native_attempt')
            or accepted.get('interface') != config['execution_interface']):
        raise e.IntegrityError('Bound original acceptance changed its frozen configuration')


def _bound_call_response(ledger, row, config, *, read_only=False, for_recovery=False):
    """Reconcile an original ledger binding without requiring accepted.json.

    Recovery consumes the verified cached acceptance and any newly sealed row.
    Explicit lookup instead falls through to observe a published process/call.
    """
    from . import experiments as e, managed_wait, submission_ledger
    original = config
    reference = _bound_call_ref(row)
    if row['state'] == 'integrity_error':
        result = row.get('response')
        result_ref = row.get('result_ref')
        if (row.get('response_code') != 3 or not isinstance(result, dict)
                or result.get('status') != 'integrity_error' or result.get('call_id') != row['call_id']
                or not isinstance(result_ref, dict) or result_ref.get('kind') != 'calls'
                or not isinstance(result_ref.get('calls'), list)
                or sum(isinstance(call, dict) and call.get('call_id') == row['call_id']
                    for call in result_ref['calls']) != 1):
            raise e.IntegrityError('Bound original integrity failure receipt is malformed')
        _verify_calls(original, result_ref['calls'], failure_proofs_only=True, arguments=row['request']['arguments'],
            bound_rows={row['call_id']: row})
        return dict(code=3, result=dict(result))
    if row['state'] == 'completed' and row.get('result_ref') == reference:
        result = row.get('response')
        if (row.get('response_code') != 2 or not isinstance(result, dict)
                or result.get('call_id') != row['call_id']
                or result.get('status') != 'known_not_started' or result.get('accepted') is not False):
            raise e.IntegrityError('Confirmed unaccepted submission receipt is malformed')
        return dict(code=2, result=dict(result))
    has_accepted = _has_accepted_call_evidence(row)
    if has_accepted:
        # A published proof must be verified before an explicit provider lookup.
        # Its later absence or corruption cannot become binding-only uncertainty.
        _verify_calls(original, row['result_ref']['calls'], arguments=row['request']['arguments'],
            response=dict(code=row['response_code'], result=row['response']),
            bound_rows={row['call_id']: row})
    result = e.bound_call_outcome(original, row['call_id'], read_only=read_only)
    if has_accepted and (result is None or result.get('accepted') is not True):
        return None

    # A published call with process/terminal evidence is addressable through
    # normal lookup. Preserve its acceptance before the first writable recovery returns.
    observe_current = result is None
    external_bindings = {} if for_recovery else None
    if result is None or result.get('accepted') is not True:
        accepted_path = e.Records(original).root / 'calls' / row['call_id'] / 'accepted.json'
        if accepted_path.is_file():
            result = dict(_unknown()['result'], call_id=row['call_id'], accepted=True)
        elif result is None:
            observe_current = False
            result = dict(_unknown()['result'], call_id=row['call_id'])
    if not isinstance(result, dict) or result.get('call_id') != row['call_id']:
        raise e.IntegrityError('Bound original call outcome lost its identity')
    result = dict(result)
    if isinstance(row.get('response'), dict):
        for key in ('public_error', 'diagnostic', 'related_diagnostics'):
            if key in row['response']:
                result.setdefault(key, row['response'][key])
    result['handoff'] = managed_wait.handoff(None, result, 'run', row['call_id'])
    if not has_accepted and result.get('accepted') is True:
        calls = [_call_evidence(original, row['call_id'])]
        try:
            _verify_calls(original, calls, arguments=row['request']['arguments'], external_bindings=external_bindings)
        except (OSError, ValueError):
            if original['execution_interface'].get('terminal_evidence') != 'local_process':
                raise
            # First recovery can encounter the same malformed live process as
            # the original timeout. Verify acceptance before retaining the failure.
            _verify_calls(original, calls, arguments=row['request']['arguments'], failure_proofs_only=True)
            result = dict(result, status='integrity_error',
                note='The accepted original call could not be verified; preserve its exact identity.')
            result['handoff'] = managed_wait.handoff(None, result, 'run', row['call_id'])
            if not read_only:
                ledger.record_response(row['step'], row['submission_ref'], state='integrity_error', response_code=3,
                    response_json=submission_ledger._dumps_json(result), call_id=row['call_id'],
                    result_ref=dict(kind='calls', calls=calls), allow_recovery_transition=True)
            return dict(code=3, result=result)
        if not read_only:
            ledger.record_response(row['step'], row['submission_ref'], state='unknown', response_code=2,
                response_json=submission_ledger._dumps_json(result), call_id=row['call_id'],
                result_ref=dict(kind='calls', calls=calls), allow_recovery_transition=True)
        if for_recovery:
            pending = _pending_cache(dict(code=2, result=result), calls)
            return dict(pending, external_bindings=external_bindings)
    elif not read_only and result.get('status') == 'known_not_started' and result.get('accepted') is False:
        ledger.record_response(row['step'], row['submission_ref'], state='completed', response_code=2,
            response_json=submission_ledger._dumps_json(result), call_id=row['call_id'],
            result_ref=reference, allow_recovery_transition=True)
    return None if observe_current else dict(code=2, result=result)


def _resolve_submission_internal(
    ledger,
    row,
    *,
    config,
    work,
    attempt,
    config_sha256,
    read_only=False,
    _seen=None,
    for_resume=False,
    _scan_rows=None,
    _scan_targets=None,
    _scan_configurations=None,
):
    """Single-track verification and recovery for one ledger row across retry, resume, and read-only inspection."""
    from . import experiments as e, experiment_client, research_notes, submission_ledger
    seen = set() if _seen is None else set(_seen)
    resume_bindings = set()
    path = []
    target_identities = None
    resumed = False

    def target_row(reference):
        key = (step, reference)
        if _scan_rows is None:
            return ledger.get(step, reference, read_only=True)
        if key not in _scan_rows:
            _scan_rows[key] = ledger.get(step, reference, read_only=True)
        return _scan_rows[key]

    # Follow frozen requests iteratively: a valid chain has no fixed depth bound
    # and must not consume Python stack frames. Validate every hop before the
    # final original can perform recovery writes.
    while True:
        request = _submission_request(row, config['scope']['step'])
        step = row['step']
        ref = row['submission_ref']
        key = (step, ref)
        if key in seen:
            raise e.IntegrityError('Submission recovery cycle detected')
        seen.add(key)
        if _scan_targets is not None and key in _scan_targets:
            # Only this read-only closeout scan reuses previously verified paths.
            # Their identity set retains an observation alias as well as its run.
            row, config, target_identities, resumed = _scan_targets[key]
            if any(binding not in target_identities for binding in resume_bindings):
                raise e.IntegrityError('Resumed submission lost its originating target binding')
            read_only = True
            for_resume = for_resume or resumed
            ref = row['submission_ref']
            request = row['request']
            arguments = request.get('arguments')
            command, state = row['command'], row['state']
            origin_attempt = row['original_attempt']
            same_attempt = origin_attempt == attempt and row['config_sha256'] == config_sha256
            result_ref = row.get('result_ref')
            break

        arguments = request.get('arguments')
        command = row['command']
        state = row['state']
        origin_attempt = row['original_attempt']
        same_attempt = (origin_attempt == attempt and row['config_sha256'] == config_sha256)
        config = _scan_submission_configuration(config, row, _scan_configurations)
        if _scan_targets is not None:
            path.append((key, row))
        result_ref = row.get('result_ref')
        is_alias = (isinstance(result_ref, dict) and result_ref.get('kind') == 'bound_call'
            and result_ref.get('submission_ref') != ref)
        is_resume = (state == 'completed' and isinstance(result_ref, dict)
            and result_ref.get('kind') == 'resume')
        if is_alias:
            target = target_row(result_ref.get('submission_ref'))
            if (target is None or target['command'] != 'run' or result_ref != _bound_call_ref(target)
                    or row.get('call_id') != target['call_id']):
                raise e.IntegrityError('Bound call receipt changed its original submission')
            if command not in _BOUND_CALL_ALIAS_COMMANDS or not arguments or arguments[0] != command:
                raise e.IntegrityError('Bound call alias lost its original request')
            try:
                purpose = _request_consumption(arguments)
            except e.CallerError as error:
                raise e.IntegrityError('Bound call alias lost its original request') from error
            requested_call = purpose.call_id.strip() if isinstance(purpose.call_id, str) else ''
            ordinal = re.fullmatch(r'[CP](\d{1,6})', requested_call)
            if requested_call != target['call_id'] and not (ordinal and int(ordinal[1]) >= 1):
                raise e.IntegrityError('Bound call alias changed its original request target')
            identities = {(ref, origin_attempt), (target['submission_ref'], target['original_attempt'])}
            if any(binding not in identities for binding in resume_bindings):
                raise e.IntegrityError('Resumed submission lost its originating target binding')
            row = target
            read_only = True
            resume_bindings.clear()
            continue
        if is_resume:
            if not isinstance(row.get('response'), dict):
                raise e.IntegrityError('Completed submission record lost its result reference')
            if (command != 'resume' or not isinstance(arguments, list) or len(arguments) != 3
                    or arguments[:2] != ['resume', '--submission-ref']
                    or not isinstance(arguments[2], str) or not SUBMISSION_REF.fullmatch(arguments[2])):
                raise e.IntegrityError('Resume result reference does not match its command')
            target_ref = result_ref.get('target_ref')
            recorded_origin = result_ref.get('origin_attempt')
            if (not isinstance(target_ref, str) or not SUBMISSION_REF.fullmatch(target_ref)
                    or type(recorded_origin) is not int or not 0 <= recorded_origin <= origin_attempt):
                raise e.IntegrityError('Resumed submission lost its originating target binding')
            # The saved target may be flattened. Follow the frozen request so
            # an observation alias still makes all subsequent recovery read only.
            target = target_row(arguments[2])
            if target is None:
                raise e.IntegrityError('Resumed submission lost its target submission record')
            resume_bindings.add((target_ref, recorded_origin))
            row = target
            for_resume = True
            continue
        # Older producers named the exact call alias; current producers name
        # its canonical run. Both must resolve to the original attempt.
        if any(binding != (ref, origin_attempt) for binding in resume_bindings):
            raise e.IntegrityError('Resumed submission lost its originating attempt or target binding')
        break

    if _scan_targets is not None:
        identities = set(target_identities or {(ref, origin_attempt)})
        for key, source in reversed(path):
            source_ref = source.get('result_ref')
            if isinstance(source_ref, dict) and source_ref.get('kind') == 'bound_call':
                identities.add((source['submission_ref'], source['original_attempt']))
            resumed = resumed or (source['state'] == 'completed'
                and isinstance(source_ref, dict) and source_ref.get('kind') == 'resume')
            _scan_targets[key] = (row, config, frozenset(identities), resumed)

    stored_code = row.get('response_code')
    stored_result = dict(row['response']) if isinstance(row.get('response'), dict) else None
    stored_response = dict(code=stored_code, result=stored_result) if stored_result is not None else None
    recorded_calls = result_ref.get('calls') if isinstance(result_ref, dict) else None
    bound_rows = (_bound_run_rows(ledger, step) if isinstance(recorded_calls, list)
        and any(isinstance(call, dict) and call.get('kind') == 'bound_call' for call in recorded_calls) else {})

    def _attach_resume_envelope(
        code,
        result,
        *,
        is_metadata,
        complete,
        external_bindings,
        origin_att,
        same_att,
        is_caller_error=False,
    ):
        if not for_resume:
            return code, result
        call_id = result.get('call_id') if isinstance(result.get('call_id'), str) else None
        original_bound = (
            not is_metadata
            and not is_caller_error
            and isinstance(call_id, str)
            and external_bindings.get(call_id) is not None
        )
        same_turn = (
            same_att
            and original_bound
            and experiment_client.supports_same_turn_wait(config['execution_interface'])
        )
        out = dict(
            result,
            submission_ref=ref,
            recovery=dict(
                submission_ref=ref,
                attempt=origin_att,
                current_attempt_match=same_att,
                original_call_bound=original_bound,
                same_turn_wait=same_turn,
            ),
        )
        if is_metadata:
            out.pop('handoff', None)
        elif is_caller_error:
            from . import managed_wait
            out['handoff'] = managed_wait.handoff(None, result, 'run')
        elif result.get('status') == 'known_not_started' and result.get('accepted') is False:
            pass
        else:
            queryable = (
                same_att
                and original_bound
                and config['execution_interface'].get('capabilities', {}).get('query') is True
            )
            if queryable and not complete:
                out['handoff'] = dict(
                    action='poll_original',
                    reason='same_attempt_original_bound',
                    call_id=call_id,
                    **(dict(same_turn_wait=True) if same_turn else {}),
                    instruction='This cached receipt does not establish the current execution state. '
                        'Query only this verified same-attempt original call to obtain a current observation; never resubmit.',
                )
            if not same_att:
                out['handoff'] = dict(
                    action='reconcile_or_stop',
                    reason='original_attempt_reconciliation_required',
                    instruction='This receipt belongs to another original native attempt. Use explicit reconcile for its exact call_id under the current task permissions before further operations; this receipt grants no current execution authority. Never repeat the submission.',
                    **(dict(call_id=call_id) if isinstance(call_id, str) else {}),
                )
        return code, out

    def _finish(
        code,
        result,
        effective_state,
        *,
        is_metadata=True,
        complete=True,
        external_bindings=None,
        is_caller_error=False,
    ):
        bindings = {} if external_bindings is None else external_bindings
        out_code, out_result = _attach_resume_envelope(
            code, result,
            is_metadata=is_metadata, complete=complete, external_bindings=bindings,
            origin_att=origin_attempt, same_att=same_attempt, is_caller_error=is_caller_error,
        )
        return out_code, out_result, effective_state, dict(
            origin_attempt=origin_attempt, same_attempt=same_attempt, root_ref=ref,
            is_metadata=is_metadata, complete=complete, external_bindings=bindings,
        )

    if isinstance(result_ref, dict) and result_ref.get('kind') == 'bound_call':
        target = ledger.get(step, result_ref.get('submission_ref'), read_only=True)
        if (target is None or target['command'] != 'run' or result_ref != _bound_call_ref(target)
                or row.get('call_id') != target['call_id']):
            raise e.IntegrityError('Bound call receipt changed its original submission')
        bound = _bound_call_response(ledger, target, config,
            read_only=read_only or command != 'run', for_recovery=True)
        if bound is not None:
            terminal = bound['result'].get('status') == 'known_not_started'
            effective_state = 'integrity_error' if bound['result'].get('status') == 'integrity_error' else 'completed' if terminal else 'unknown'
            return _finish(bound['code'], bound['result'], effective_state,
                is_metadata=False, complete=terminal, external_bindings=bound.get('external_bindings'))

    if state == 'caller_error':
        if (stored_code != 2 or stored_result is None
                or stored_result.get('status') != 'caller_error'
                or stored_result.get('accepted') is not False):
            raise e.IntegrityError('Caller-error submission record is malformed')
        return _finish(2, stored_result, 'caller_error', is_metadata=False, is_caller_error=True)

    if state == 'completed':
        if stored_result is None or not isinstance(result_ref, dict) or not isinstance(result_ref.get('kind'), str):
            raise e.IntegrityError('Completed submission record lost its result reference')
        kind = result_ref['kind']
        if kind in {'register', 'memo', 'research-declare'}:
            if command != kind or stored_code != 0:
                raise e.IntegrityError('Committed publication record differs from its command')
            verified = e.recover_staged_publication(config, row, read_only=read_only)
            if verified is None or verified != stored_result:
                raise e.IntegrityError('Committed publication original changed')
            return _finish(0, stored_result, 'completed')
        if kind == 'fetch':
            if command != 'fetch' or stored_code != 0:
                raise e.IntegrityError('Committed container import record differs from its command')
            _verify_fetch_ref(config, row, result_ref, stored_result)
            return _finish(0, stored_result, 'completed')
        if kind == 'note':
            if command != 'note' or stored_code != 0 or stored_result.get('status') != 'research_note_recorded':
                raise e.IntegrityError('Committed authored note record differs from its command')
            purpose = _request_consumption(arguments)
            calls = result_ref.get('calls')
            if not isinstance(calls, list):
                raise e.IntegrityError('Cached authored note lost its call reference')
            _verify_note_evidence(config, result_ref.get('notes'), purpose=purpose, result=stored_result)
            _verify_calls(config, calls, arguments=arguments, response=stored_response, bound_rows=bound_rows)
            if not read_only:
                research_notes.refresh_navigation(config, note_id=purpose.note_id)
            return _finish(0, stored_result, 'completed')
        if kind == 'compile':
            if command != 'compile' or stored_code != 0:
                raise e.IntegrityError('Committed compilation record differs from its command')
            if row.get('staged_file_identity') is None:
                _verify_compile_ref(result_ref, stored_result)
            else:
                compiled = {key: value for key, value in stored_result.items() if key != 'feedback'}
                if e.recover_staged_publication(config, row, read_only=True) != compiled:
                    raise e.IntegrityError('Committed compilation original changed')
            return _finish(0, stored_result, 'completed')
        if kind == 'readonly':
            if command not in {'capabilities', 'describe', 'compile'}:
                raise e.IntegrityError('Readonly result reference does not match its command')
            return _finish(stored_code, stored_result, 'completed')
        if kind == 'bound_call':
            raise e.IntegrityError('Confirmed unaccepted original gained inconsistent execution evidence')
        if kind == 'refusal':
            if stored_code != 2 or stored_result.get('status') not in _REFUSAL_STATUSES:
                raise e.IntegrityError('Refusal submission record is malformed')
            if not same_attempt and not (stored_result.get('status') == 'known_not_started'
                    and stored_result.get('accepted') is False):
                pending = _pending_cache(stored_response, [])
                out_code, out_result = pending['code'], pending['result']
            else:
                out_code, out_result = stored_code, stored_result
            return _finish(out_code, out_result, 'completed', is_metadata=False)
        if kind == 'calls':
            if command not in _CALL_TRACKING_COMMANDS or not isinstance(result_ref.get('calls'), list):
                raise e.IntegrityError('Submission call reference is malformed')
            calls = result_ref['calls']
            external_bindings = {}
            complete = _verify_calls(
                config, calls, arguments=arguments, response=stored_response,
                external_bindings=external_bindings, bound_rows=bound_rows,
            )
            unaccepted = (stored_result.get('status') == 'known_not_started'
                and stored_result.get('accepted') is False and not calls)
            if not complete or not same_attempt and not unaccepted:
                pending = _pending_cache(stored_response, calls)
                out_code, out_result = pending['code'], pending['result']
            else:
                out_code, out_result = stored_code, stored_result
            return _finish(
                out_code, out_result, 'completed' if complete else 'dispatched',
                is_metadata=False, complete=complete, external_bindings=external_bindings,
            )
        raise e.IntegrityError('Unsupported submission result_ref kind')

    # Non-terminal / unsealed / recoverable states: pending, dispatched, unknown, integrity_error.
    if (command == 'run' and isinstance(row.get('call_id'), str)
            and (state == 'integrity_error' or not _has_accepted_call_evidence(row))):
        bound = _bound_call_response(ledger, row, config, read_only=read_only, for_recovery=True)
        if bound is not None:
            terminal = bound['result'].get('status') == 'known_not_started'
            effective_state = 'integrity_error' if bound['result'].get('status') == 'integrity_error' else 'completed' if terminal else 'unknown'
            return _finish(bound['code'], bound['result'], effective_state,
                is_metadata=False, complete=terminal, external_bindings=bound.get('external_bindings'))
    if command in {'register', 'memo', 'research-declare'} or (
            command == 'compile' and config.get('worker_view_version') == 1 and config['scope']['role'] == 'W'):
        recovered = e.recover_staged_publication(config, row, read_only=read_only)
        if recovered is not None:
            if not read_only:
                ledger.record_response(
                    step, ref, state='completed', response_code=0,
                    response_json=submission_ledger._dumps_json(recovered),
                    call_id=row['call_id'], result_ref=row['result_ref'], allow_recovery_transition=True,
                )
            return _finish(0, recovered, 'completed')
    elif command == 'fetch':
        recovered = e.recover_container_fetch(config, row, same_attempt=same_attempt, read_only=read_only)
        if recovered is not None:
            public_result, receipt_path = recovered
            if not read_only:
                if receipt_path is None:
                    raise e.IntegrityError('Recovered container import lost its immutable receipt')
                try:
                    receipt = json.loads(e.read(receipt_path, e.MAX_BYTES))
                except (OSError, ValueError) as error:
                    raise e.IntegrityError('Recovered container import receipt is unreadable') from error
                dest_path = (receipt.get('path') if isinstance(receipt, dict) else None) or row['destination_path']
                if not isinstance(dest_path, str) or not dest_path:
                    raise e.IntegrityError('Recovered container import lost its destination path')
                new_result_ref = dict(
                    kind='fetch', receipt_path=str(receipt_path), proof=e.proof(receipt_path),
                    source=public_result['source'], path=dest_path, relative_path=public_result['path'],
                    size_bytes=public_result['size_bytes'], sha256=public_result['sha256'],
                    response=public_result,
                )
                ledger.record_response(
                    step, ref, state='completed', response_code=0,
                    response_json=submission_ledger._dumps_json(public_result),
                    result_ref=new_result_ref, allow_recovery_transition=True,
                )
            return _finish(0, public_result, 'completed')
    elif command == 'note':
        try:
            purpose = _request_consumption(arguments)
        except e.CallerError:
            purpose = None
        if purpose is not None:
            note_binding = dict(step=step, attempt=origin_attempt, submission_ref=ref)
            recovered = research_notes.recover(
                config, note_id=purpose.note_id, call_id=purpose.call_id,
                binding=note_binding, read_only=read_only,
            )
            if recovered is not None:
                if not read_only:
                    notes_evidence = _note_evidence(config, arguments, dict(code=0, result=recovered))
                    calls = [_call_evidence(config, recovered['call_id'])]
                    _verify_note_evidence(config, notes_evidence, purpose=purpose, result=recovered)
                    ledger.record_response(
                        step, ref, state='completed', response_code=0,
                        response_json=submission_ledger._dumps_json(recovered),
                        call_id=recovered['call_id'],
                        result_ref=dict(kind='note', notes=notes_evidence, calls=calls),
                        allow_recovery_transition=True,
                    )
                return _finish(0, recovered, 'completed')

    if stored_response is not None:
        external_bindings = {}
        if isinstance(result_ref, dict) and result_ref.get('kind') == 'calls':
            calls = result_ref.get('calls')
            if not isinstance(calls, list):
                raise e.IntegrityError('Submission call reference is malformed')
            if state == 'integrity_error' and stored_result.get('status') == 'integrity_error':
                _verify_calls(config, calls, failure_proofs_only=True, arguments=arguments, bound_rows=bound_rows)
                out_code, out_result = stored_code, dict(stored_result)
            else:
                _verify_calls(
                    config, calls, arguments=arguments, response=stored_response,
                    external_bindings=external_bindings, bound_rows=bound_rows,
                )
                pending = _pending_cache(stored_response, calls)
                out_code, out_result = pending['code'], pending['result']
            if row['call_id'] is not None and 'call_id' not in out_result:
                out_result['call_id'] = row['call_id']
            return _finish(out_code, out_result, state, is_metadata=False, complete=False, external_bindings=external_bindings)
        out_result = dict(stored_result)
        if row['call_id'] is not None and 'call_id' not in out_result:
            out_result['call_id'] = row['call_id']
        if isinstance(out_result.get('call_id'), str):
            try:
                call_dir = e.Records(config).root / 'calls' / out_result['call_id']
                if (call_dir / 'submission.json').exists():
                    external_bindings[out_result['call_id']] = e.Records(config).external(out_result['call_id'])
            except (OSError, ValueError):
                pass
        if not for_resume:
            out_result.setdefault('original_attempt', origin_attempt)
        return _finish(stored_code, out_result, state, is_metadata=False, complete=False, external_bindings=external_bindings)

    # Unsealed pending/dispatched row without any response yet.
    if for_resume:
        resp = _unknown(
            reason='original_submission_incomplete',
            note='This exact submission claim has no sealed original response yet. '
                 'Wait for or reconcile this same submission; never repeat its operation.',
        )
        resp['result']['submission_ref'] = ref
    else:
        resp = _unknown(
            note='The submission reference was already claimed, but its original response and '
                 'verified outcome acknowledgement are incomplete. Inspect the original claim and reconcile the same call; do not replay.',
        )
    if row['call_id'] is not None:
        resp['result']['call_id'] = row['call_id']
    resp['result']['original_attempt'] = origin_attempt
    return resp['code'], resp['result'], state, dict(
        origin_attempt=origin_attempt, same_attempt=same_attempt, root_ref=ref,
        is_metadata=False, complete=False, external_bindings={},
    )


def _recover_submission(server, arguments, *, ledger=None, current_ref=None):
    """Recover only one exact claimed response; never repeat its operation."""
    from . import experiments as e
    if (len(arguments) != 3 or arguments[1] != '--submission-ref'
            or not SUBMISSION_REF.fullmatch(arguments[2])):
        raise e.CallerError('Use exp resume --submission-ref Snnn to recover that exact original submission.')
    target_ref = arguments[2]
    config = _configuration(server)
    ledger = _server_ledger(server) if ledger is None else ledger
    step = server.client['step']
    attempt = server.client['attempt']
    config_sha256 = _server_config_sha256(server)
    target_row = ledger.get(step, target_ref, read_only=True)
    if target_row is None:
        raise e.CallerError('The requested submission reference has no original claim.',
            error='submission_claim_missing')
    seen = {(step, current_ref)} if current_ref is not None else None
    code, result, _, meta = _resolve_submission_internal(
        ledger,
        target_row,
        config=config,
        work=server.work,
        attempt=attempt,
        config_sha256=config_sha256,
        read_only=False,
        _seen=seen,
        for_resume=True,
    )
    return dict(
        code=code,
        result=result,
        target_ref=meta['root_ref'],
        origin_attempt=meta['origin_attempt'],
    )


def _pending_cache(response,calls):
    result=_unknown(reason='original_receipt_requires_reconciliation',note='The retained response does not establish a terminal observation or submission retirement '
        'for every original call. Reconcile those same calls; do not replay the submission.')
    original=response.get('result',{})
    # These are already public response fields. Keep the original cause even
    # when its historical pending state cannot be asserted as current. Never
    # reread diagnostics or turn a retained process returncode into acceptance.
    result['result'].update({key:original[key] for key in ('error','public_error','diagnostic','related_diagnostics',
        'terminal_reason','returncode','timed_out','cleanup','registration','execution_status') if key in original})
    if original.get('accepted') is True:result['result']['accepted']=True
    if isinstance(original.get('note'),str):
        result['result']['note']=original['note']+' '+result['result']['note']
    reference=original.get('call_id')
    if reference is None and len(calls)==1:reference=calls[0]['call_id']
    if reference is not None:result['result']['call_id']=reference
    if 'state' in original:result['result']['state']='unknown'
    if isinstance(original.get('calls'),list):
        result['result']['calls']=[dict(
            {key:row[key] for key in ('call_id','mechanism_ref','error','public_error','note','diagnostic',
                'related_diagnostics','terminal_reason','returncode','timed_out','cleanup') if key in row},status='unknown')
            for row in original['calls']]
    return result


def _response_calls(server, request, response, before, *, bound_rows=None):
    from . import experiments as e
    records=e.Records(server.configuration)
    current={path.name for path in records.calls()}
    references=current-before
    result=response.get('result',{})
    if bound_rows is None:
        bound_rows = _bound_run_rows(_server_ledger(server), server.client['step'])
    own = next((row for row in bound_rows.values() if row['submission_ref'] == request['submission_ref']), None)
    if own is not None:
        references.add(own['call_id'])
    if result.get('accepted') is False and not references:return []
    if isinstance(result.get('call_id'),str):references.add(result['call_id'])
    for row in result.get('calls',[]):
        if isinstance(row,dict) and isinstance(row.get('call_id'),str):references.add(row['call_id'])
    arguments=request['arguments']
    if not isinstance(arguments,list) or any(not isinstance(item,str) for item in arguments):
        arguments=[]
    options=_control_options(arguments)
    if ('--call-id' in options
            and not (arguments[:1]==['note'] and result.get('status')=='research_note_recorded')):
        raw_call_id = options['--call-id']
        if raw_call_id:
            # Ordinals belong to the published inventory; unpublished ledger
            # bindings remain addressable by exact ID without taking a slot.
            try:
                reference = e.resolve_call_reference(raw_call_id, current)
            except e.CallerError:
                # Request addressing is only an optional source of existing
                # calls here. Its rejection cannot replace the operation's
                # acquired unknown response or prevent sealing that response.
                pass
            else:
                if reference in current or reference in bound_rows:references.add(reference)
    calls=[]
    for reference in sorted(references):
        directory=records.root/'calls'/reference
        unavailable = directory.is_symlink() or directory.resolve()!=directory or not directory.is_dir()
        if reference in bound_rows and (unavailable
                or not (directory/'accepted.json').is_file()):
            calls.append(_bound_call_ref(bound_rows[reference]))
            continue
        if unavailable and reference.startswith('probe-') and result.get('status') == 'integrity_error':
            # A direct-CLI probe has no bridge run binding to retain. Its own
            # integrity failure still seals without reading a replaced target.
            continue
        calls.append(_call_evidence(server.configuration,reference))
    return calls


def _observation_arguments(arguments):
    """Recognize only complete, ordinary observation commands."""
    from . import experiments as e
    if (not isinstance(arguments,list) or not arguments
            or any(not isinstance(argument,str) or '\x00' in argument for argument in arguments)):
        return False
    if arguments==['lineage-status'] or arguments==['capabilities']:
        return True
    if arguments[0]=='capabilities':
        options=_option_arguments(arguments)
        return (len(options)==3 and options[:2]==['capabilities','--start']
            and re.fullmatch(r'[0-9]+',options[2]) is not None)
    if arguments[0]=='query':
        options=_option_arguments(arguments)
        return (len(options)==3 and options[:2]==['query','--call-id']
            and '--call-id' in _control_options(arguments)
            and e.ID.fullmatch(options[2]) is not None and options[2] not in {'.','..'})
    return False


def _observe(server, arguments):
    """Observe an existing original without claiming another submission.

    None is a predispatch transport fallback, never permission to replay an
    operation whose response or evidence could not be verified.
    """
    from . import experiments as e, managed_wait
    if not _observation_arguments(arguments):
        return None
    command=arguments[0]
    if command in {'query','lineage-status'} and getattr(server,'observational_status',False) is not True:
        return None
    config=None;call_id=None
    try:
        config=server.configuration
        before=set()
        if command!='capabilities':
            records=e.Records(config)
            scientific,probes=e.partition_calls(records)
            before={path.name for path in [*scientific,*probes]}
            if command=='query':
                requested=_control_options(arguments)['--call-id']
                try:
                    call_id=e.resolve_call_reference(requested,before)
                except e.CallerError:
                    return None
                if call_id not in before:
                    return None
                subjects=[call_id]
                # Freeze this inventory's ordinal before the CLI resolves it.
                arguments=(['query',f'--call-id={call_id}'] if arguments[1].startswith('--call-id=')
                    else ['query','--call-id',call_id])
            else:
                subjects=[path.name for path in scientific]
            for subject in subjects:
                if not (records.root/'calls'/subject/'accepted.json').is_file():
                    return None
                accepted=records.accepted(subject)
                # Status runs on the original adapter, which may differ after recovery.
                if (accepted.get('interface')!=config['execution_interface']
                        or accepted.get('native_attempt')!=config.get('native_attempt')):
                    return None
        response=_execute(server,arguments)
        if (not isinstance(response,dict) or type(response.get('code')) is not int
                or not isinstance(response.get('result'),dict)):
            raise e.IntegrityError('Observation response is malformed')
        if command=='query' and response['result'].get('call_id') not in {None,call_id}:
            raise e.IntegrityError('Observation response changed its original call')
        if command!='capabilities':
            calls=_response_calls(server,dict(arguments=arguments),response,before,bound_rows={})
            result=response['result']
            failure=(response['code']==3 or result.get('status') in {'integrity_error','unknown'})
            # Damaged terminal bytes may be this failure's cause. A retained
            # terminal claim still requires their full original verification.
            retained_terminal=managed_wait._handoff_state(result.get('state')) in {'known_success','known_failed'}
            _verify_calls(config,calls,arguments=arguments,response=response,bound_rows={},
                failure_proofs_only=failure and not retained_terminal)
        if command=='query':
            response=dict(response,result=dict(response['result'],handoff=managed_wait.handoff(
                config,response['result'],command,call_id)))
        return response
    except Exception as error:
        result=dict(status='integrity_error',
            note='The original observation could not be verified; preserve original calls and reconcile without replay.')
        _observation_diagnostic(server,error)
        result['public_error']=dict(code=type(error).__name__,diagnostic=result['note'])
        if call_id is not None:
            result['call_id']=call_id
        result['handoff']=managed_wait.handoff(config,result,command,call_id)
        return dict(code=3,result=result)


def _handle(server, raw, *, retained=False):
    from . import experiments as e, submission_ledger
    request = _submission(raw); reference = request['submission_ref']
    try:
        config = _configuration(server)
        ledger = _server_ledger(server)
        step = server.client['step']
        attempt = server.client['attempt']
        config_sha256 = _server_config_sha256(server)
        command = _request_command(request.get('arguments'))
        created, row = ledger.reserve(
            step, reference, attempt=attempt, command=command,
            request_bytes=raw, config_sha256=config_sha256,
        )
        if not created:
            code, res, _, _ = _resolve_submission_internal(
                ledger, row, config=config, work=server.work, attempt=attempt,
                config_sha256=config_sha256, read_only=False, for_resume=False,
            )
            response = dict(code=code, result=res, submission_ref=reference, request=request)
        else:
            before = {path.name for path in e.Records(config).calls()}
            ctx = e.SubmissionLedgerContext(ledger=ledger, step=step, submission_ref=reference, attempt=attempt)
            note_sealed = {'done': False, 'response': None}

            def _ack_note(resolved_args, ack_result):
                notes_evidence = _note_evidence(config, resolved_args, dict(code=0, result=ack_result))
                calls = [_call_evidence(config, ack_result['call_id'])]
                purpose = _request_consumption(resolved_args)
                _verify_note_evidence(config, notes_evidence, purpose=purpose, result=ack_result)
                ledger.record_response(
                    step, reference, state='completed', response_code=0,
                    response_json=submission_ledger._dumps_json(ack_result),
                    call_id=ack_result['call_id'],
                    result_ref=dict(kind='note', notes=notes_evidence, calls=calls),
                )
                note_sealed['done'] = True
                note_sealed['response'] = dict(code=0, result=ack_result)

            resume_meta = None
            bound_meta = None
            try:
                if request.get('client_error') == 'submission_frame_too_large':
                    raise _frame_refusal()
                if len(raw) > MAX_REQUEST_BYTES:
                    raise _frame_refusal(len(raw))
                if retained:
                    response = _unknown(note='This submission was present when the bridge started, without a verified '
                        'original response acknowledgement. Preserve its exact reference and reconcile the original call; do not replay.')
                elif command == 'resume':
                    recovered = _recover_submission(server, request['arguments'], ledger=ledger, current_ref=reference)
                    resume_meta = dict(
                        kind='resume', target_ref=recovered['target_ref'], origin_attempt=recovered['origin_attempt'],
                    )
                    response = dict(code=recovered['code'], result=recovered['result'])
                else:
                    raw_args = request['arguments']
                    bound_response = False
                    if (isinstance(raw_args, list) and raw_args and isinstance(raw_args[0], str)
                            and raw_args[0] in {'query', 'lookup', 'collect', 'cancel', 'reconcile', 'retire', 'note'}):
                        purpose = _request_consumption(raw_args)
                        bound_rows = _bound_run_rows(ledger, step)
                        addressed = e.resolve_call_reference(purpose.call_id, before)
                        if addressed in bound_rows and (addressed not in before or purpose.command == 'lookup'):
                            bound_row = bound_rows[addressed]
                            bound_config = _submission_configuration(config, bound_row)
                            # A fresh explicit lookup may seal the proven outcome
                            # on its original run before sealing its own receipt.
                            # Retained submissions never enter this dispatch path.
                            response = _bound_call_response(
                                ledger, bound_row, bound_config, read_only=purpose.command != 'lookup')
                            if response is not None:
                                bound_response = True
                                # This receipt observes the original run; it
                                # never acquires that run's attempt identity.
                                bound_meta = _bound_call_ref(bound_row)
                        if addressed not in before and not bound_response:
                            raise e.CallerError(f'{purpose.command} requires an original call record addressable by the current W task. '
                                'This refusal concerns this operation request only. '
                                'Read earlier retained files from the assigned inputs/history node index and its material IDs. '
                                'Preserve any existing unknown submission and reconcile it with its original owner. '
                                'Do not resubmit the earlier experiment.', error='call_outside_current_task')
                    if not bound_response:
                        response = _execute(
                            server, request['arguments'], submission_ref=reference,
                            ledger_context=ctx, note_ack=_ack_note if command == 'note' else None,
                        )
            except e.CallerError as error:
                response = _with_diagnostic(server, dict(code=2, result=e.caller_feedback(error)), error, reference)
            except e.UnsupportedExecution as error:
                response = _with_diagnostic(server, dict(code=2, result=dict(status='caller_error', accepted=False, note=str(error))), error, reference)

            verified_run_calls = None
            if command == 'run' and resume_meta is None:
                bound_row = ledger.get(step, reference, read_only=True)
                if (isinstance(bound_row.get('call_id'), str)
                        and (response['result'].get('status') in {'unknown', 'unresolved', 'caller_error',
                            'unavailable', 'known_not_started', 'integrity_error'}
                            or response['result'].get('accepted') is False)):
                    call_id = bound_row['call_id']
                    if (response['result'].get('accepted') is True
                            or (e.Records(config).root / 'calls' / call_id / 'accepted.json').is_file()):
                        verified_run_calls = [_call_evidence(config, call_id)]
                        result = response['result']
                        contradiction = (result.get('status') in {'caller_error', 'known_not_started'}
                            or result.get('accepted') is False
                            or result.get('call_id') not in (None, call_id))
                        failure_proofs_only = contradiction or result.get('status') == 'integrity_error'
                        try:
                            _verify_calls(config, verified_run_calls, arguments=request['arguments'],
                                failure_proofs_only=failure_proofs_only)
                        except (OSError, ValueError) as error:
                            if (failure_proofs_only
                                    or config['execution_interface'].get('terminal_evidence') != 'local_process'):
                                raise
                            # A timeout can coexist with malformed live process evidence.
                            # Retain acceptance only if its exact original proof verifies;
                            # an unreadable or invalid acceptance must never be promoted.
                            _verify_calls(config, verified_run_calls, arguments=request['arguments'],
                                failure_proofs_only=True)
                            response = _with_diagnostic(server, dict(code=3, result=dict(result,
                                status='integrity_error',
                                note='The accepted original call could not be verified; preserve its exact identity.')),
                                error, reference)
                            result = response['result']
                        if contradiction:
                            response = dict(code=3, result=dict(result, status='integrity_error',
                                note='The original response contradicted its published acceptance; preserve this exact call.'))
                        elif result.get('status') == 'integrity_error':
                            response['code'] = 3
                        response['result'].update(accepted=True, call_id=call_id)
                    elif response['result'].get('status') != 'integrity_error':
                        bound = _bound_call_response(ledger, bound_row, config, read_only=True)
                        if bound is not None:
                            original_response = response['result']
                            response = bound
                            for key in ('public_error', 'diagnostic', 'related_diagnostics'):
                                if key in original_response:
                                    response['result'].setdefault(key, original_response[key])
                            if response['result'].get('accepted') is not True:
                                bound_meta = _bound_call_ref(bound_row)

            if note_sealed['done']:
                sealed_res = note_sealed['response']['result']
                if (response.get('code') != 0
                        or response.get('result', {}).get('status') != 'research_note_recorded'
                        or response.get('result', {}).get('note_id') != sealed_res['note_id']
                        or response.get('result', {}).get('call_id') != sealed_res['call_id']):
                    raise e.IntegrityError('Authored note response differed from its sealed ledger acknowledgement')
            else:
                res = response['result']
                code = response['code']
                status = res.get('status') if isinstance(res, dict) else None
                seal_call_id = None
                seal_result_ref = None
                if resume_meta is not None:
                    seal_state, seal_result_ref = 'completed', resume_meta
                elif bound_meta is not None:
                    seal_state = ('integrity_error' if status == 'integrity_error' else
                        'completed' if status == 'known_not_started' and res.get('accepted') is False else 'unknown')
                    seal_call_id, seal_result_ref = bound_meta['call_id'], bound_meta
                elif code == 2 and status == 'caller_error' and res.get('accepted') is False:
                    if {path.name for path in e.Records(config).calls()} - before:
                        raise e.IntegrityError('Rejected submission unexpectedly created an accepted call')
                    seal_state = 'caller_error'
                elif retained:
                    seal_state = 'unknown'
                elif status in {'integrity_error', 'unknown'} or code == 3:
                    seal_state = 'integrity_error' if status == 'integrity_error' else 'unknown'
                    if command in _CALL_TRACKING_COMMANDS:
                        calls = verified_run_calls
                        if calls is None:
                            calls = _response_calls(server, request, response, before,
                                bound_rows=_bound_run_rows(ledger, step))
                        seal_call_id = _single_call_id(res, calls)
                        seal_result_ref = dict(kind='calls', calls=calls) if calls else None
                elif (command in {'register', 'memo', 'research-declare', 'fetch', 'compile', 'note', 'capabilities', 'describe'}
                        and code == 2 and not ctx.receipts and status in _REFUSAL_STATUSES):
                    seal_state, seal_result_ref = 'completed', dict(kind='refusal')
                elif command in {'register', 'memo', 'research-declare'}:
                    if code != 0 or len(ctx.receipts) != 1 or ctx.receipts[0][0] != command:
                        raise e.IntegrityError('Published metadata operation lost its ledger receipt')
                    pub_ref = ctx.receipts[0][1]
                    if pub_ref.get('response') != res:
                        raise e.IntegrityError('Published metadata response differs from its staged original')
                    seal_state, seal_call_id, seal_result_ref = 'completed', pub_ref.get('call_id'), pub_ref
                elif command == 'fetch':
                    if code != 0 or len(ctx.receipts) != 1 or ctx.receipts[0][0] != 'fetch':
                        raise e.IntegrityError('Container fetch operation lost its ledger receipt')
                    fetch_ref = ctx.receipts[0][1]
                    _verify_proof(fetch_ref['proof'])
                    if fetch_ref.get('response') != res:
                        raise e.IntegrityError('Container fetch response differs from its immutable receipt')
                    seal_state, seal_result_ref = 'completed', fetch_ref
                elif command == 'compile':
                    if code != 0:
                        raise e.IntegrityError('Compilation operation lost its ledger receipt')
                    if config.get('worker_view_version') == 1 and status == 'compiled':
                        if len(ctx.receipts) != 1 or ctx.receipts[0][0] != 'compile':
                            raise e.IntegrityError('Compilation operation lost its ledger receipt')
                        compile_ref = ctx.receipts[0][1]
                        if config['scope']['role'] == 'W':
                            staged = ledger.get(step, reference, read_only=True)
                            # Live budget feedback is also present on the CLI response.
                            compiled = {key: value for key, value in res.items() if key != 'feedback'}
                            if (staged.get('result_ref') != compile_ref
                                    or e.recover_staged_publication(config, staged, read_only=True) != compiled):
                                raise e.IntegrityError('Compilation response differs from its staged original')
                        else:
                            _verify_compile_ref(compile_ref, res)
                    else:
                        compile_ref = dict(kind='readonly')
                    seal_state, seal_result_ref = 'completed', compile_ref
                elif command == 'note':
                    raise e.IntegrityError('Authored note operation lost its ledger acknowledgement')
                elif command in {'capabilities', 'describe'}:
                    if code != 0:
                        raise e.IntegrityError('Readonly command returned an unexpected non-terminal response')
                    seal_state, seal_result_ref = 'completed', dict(kind='readonly')
                else:
                    bound_rows = _bound_run_rows(ledger, step)
                    calls = _response_calls(server, request, response, before, bound_rows=bound_rows)
                    complete = _verify_calls(config, calls, arguments=request['arguments'], response=response, bound_rows=bound_rows)
                    seal_state = 'dispatched' if (calls and not complete) else 'completed'
                    seal_call_id = _single_call_id(res, calls)
                    seal_result_ref = dict(kind='calls', calls=calls)
                ledger.record_response(
                    step, reference, state=seal_state, response_code=code,
                    response_json=submission_ledger._dumps_json(res),
                    call_id=seal_call_id, result_ref=seal_result_ref,
                )
            response = dict(response, submission_ref=reference, request=request)
    except e.CallerError as error:
        response = _with_diagnostic(server, dict(code=2, result=e.caller_feedback(error), submission_ref=reference, request=request), error, reference)
    except Exception as error:
        response = dict(code=3, result=dict(status='integrity_error',
            note='Scientific submission could not be verified; preserve original calls'), submission_ref=reference, request=request)
        response = _with_diagnostic(server, response, error, reference)
    arguments = request['arguments']
    if (isinstance(arguments, list) and arguments and isinstance(arguments[0], str)
            and (arguments[0] in {'run', 'query', 'lookup', 'collect', 'cancel', 'reconcile'}
                or arguments[0] in {'compile', 'retire', 'research-declare'} and response['result'].get('status') == 'caller_error'
                and response['result'].get('accepted') is False)):
        # Recompute only the public projection, never cached ledger originals.
        # A retained unknown remains unknown even if its old hint said to wait.
        from . import managed_wait
        options = _control_options(arguments)
        call_id = response['result'].get('call_id')
        if '--call-id' in options:
            if call_id is None:
                try:
                    call_id = e.resolve_call_id(e.Records(server.configuration), options['--call-id'])
                except (e.CallerError, e.IntegrityError, ValueError, OSError):
                    pass
        response['result'] = dict(response['result'], handoff=managed_wait.handoff(
            server.configuration, response['result'], arguments[0], call_id))
    if len(_encoded(response)) > MAX_BYTES:
        from . import managed_wait
        original = response['result']
        result = dict(status='integrity_error', note='Execution response exceeds its declared bound')
        if isinstance(original.get('call_id'), str):
            result['call_id'] = original['call_id']
        if type(original.get('accepted')) is bool:
            result['accepted'] = original['accepted']
        result['handoff'] = managed_wait.handoff(None, result, 'run', result.get('call_id'))
        response = dict(code=3, result=result, submission_ref=reference, request=request)
    _publish(server.directory / 'response.json', _encoded(response))


def terminal_caller_error(root, job, record):
    """Read a final rejected work command from its host SQLite ledger, never public files."""
    from . import contracts as c, execution, experiments as e, public_output, submission_ledger
    root = Path(root); record = Path(record)
    config_path = record / 'experiment-config.json'
    if not config_path.exists():
        return None
    config = c.read(c.regular(config_path))
    attempt = config.get('native_attempt')
    if (not isinstance(attempt, dict) or config.get('scope', {}).get('step') != job['step']
            or execution.record(root, job['step'], attempt['number']) != record):
        raise e.IntegrityError('Caller-error evidence differs from its original native attempt')
    step = job['step']
    attempt_number = attempt['number']
    config_sha256 = submission_ledger.canonical_sha256(config)
    work = c.workspace(root, step)
    ledger = submission_ledger.SubmissionLedger(submission_ledger.ledger_path(root))
    rows = ledger.list_for_attempt(step, attempt_number, read_only=True)
    if not rows:
        return None
    seen_seqs = set()
    accepted_run_seqs = {}
    winning_row = None
    winning_response = None
    scan_rows = {(row['step'], row['submission_ref']): row for row in rows}
    scan_targets = {}
    scan_configurations = {}
    diagnostic_refs = {}

    def diagnostic_submission(row):
        """Select scientific correction evidence without opening probe originals."""
        seen_refs = set()
        path = []
        resume_bindings = set()
        alias_identities = set()
        identities = None
        while row is not None:
            request = _submission_request(row, step)
            _scan_submission_configuration(config, row, scan_configurations)
            key = (row['step'], row['submission_ref'])
            if key in seen_refs:
                raise e.IntegrityError('Submission recovery cycle detected')
            seen_refs.add(key)
            if key in diagnostic_refs:
                identities = diagnostic_refs[key]
                break
            path.append((key, row))
            response = row.get('response')
            result_ref = row.get('result_ref')
            call_ids = [row.get('call_id')]
            for source in (result_ref, response):
                if not isinstance(source, dict):
                    continue
                call_ids.append(source.get('call_id'))
                if 'calls' not in source:
                    continue
                calls = source['calls']
                if not isinstance(calls, list) or any(not isinstance(call, dict) for call in calls):
                    return False
                call_ids.extend(call.get('call_id') for call in calls)
            # Diagnostic hints cannot hide any scientific binding or override
            # the frozen purpose of an ordinary run or call query.
            if any(call_id is not None and (not isinstance(call_id, str)
                    or not call_id.startswith('probe-')) for call_id in call_ids):
                return False
            arguments = request.get('arguments')
            if not isinstance(arguments, list) or any(not isinstance(argument, str) for argument in arguments):
                return False
            options = _control_options(arguments)
            if arguments[:1] == ['resume']:
                if (len(arguments) != 3 or arguments[:2] != ['resume', '--submission-ref']
                        or not SUBMISSION_REF.fullmatch(arguments[2])):
                    return False
                if result_ref is not None:
                    if not isinstance(result_ref, dict) or result_ref.get('kind') != 'resume':
                        return False
                    target_ref = result_ref.get('target_ref')
                    origin = result_ref.get('origin_attempt')
                    if (row['state'] != 'completed' or not isinstance(target_ref, str)
                            or not SUBMISSION_REF.fullmatch(target_ref) or type(origin) is not int
                            or not 0 <= origin <= row['original_attempt']):
                        raise e.IntegrityError('Resumed submission lost its originating target binding')
                    resume_bindings.add((target_ref, origin))
                # Follow immediate frozen argv even when a saved receipt names
                # the canonical target of a nested resume.
                target_ref = arguments[2]
            else:
                requested = options.get('--call-id', '').strip()
                probe_request = (arguments[:1] == ['run'] and options.get('--probe') is True
                    or row['command'] in _BOUND_CALL_ALIAS_COMMANDS | {'register'} and '--call-id' in options
                    and (requested.startswith('probe-')
                        or re.fullmatch(r'P[0-9]{1,6}', requested) and int(requested[1:]) > 0))
                if not probe_request:
                    return False
                if (isinstance(result_ref, dict) and result_ref.get('kind') == 'bound_call'
                        and result_ref.get('submission_ref') != row['submission_ref']):
                    target_ref = result_ref.get('submission_ref')
                    if not isinstance(target_ref, str) or not SUBMISSION_REF.fullmatch(target_ref):
                        return False
                    alias_identities.add((row['submission_ref'], row['original_attempt']))
                else:
                    identities = {(row['submission_ref'], row['original_attempt'])}
                    break
            key = (row['step'], target_ref)
            if key not in scan_rows:
                scan_rows[key] = ledger.get(row['step'], target_ref, read_only=True)
            target = scan_rows[key]
            if (isinstance(result_ref, dict) and result_ref.get('kind') == 'bound_call'
                    and (target is None or target['command'] != 'run'
                        or result_ref != _bound_call_ref(target) or row.get('call_id') != target['call_id'])):
                raise e.IntegrityError('Bound call receipt changed its original submission')
            row = target
        if identities is None:
            return False
        identities = set(identities)
        if not resume_bindings <= identities | alias_identities:
            raise e.IntegrityError('Resumed submission lost its originating attempt or target binding')
        # Cache only validated diagnostic paths; aliases retain their own
        # identities, while a run cannot inherit an upstream alias identity.
        for key, source in reversed(path):
            source_ref = source.get('result_ref')
            if isinstance(source_ref, dict) and source_ref.get('kind') == 'bound_call':
                identities.add((source['submission_ref'], source['original_attempt']))
            diagnostic_refs[key] = frozenset(identities)
        return True

    for row in rows:
        seq = row['submission_seq']
        if seq in seen_seqs:
            raise e.IntegrityError('Submission sequence identity collided')
        seen_seqs.add(seq)
        if row['config_sha256'] != config_sha256:
            raise e.IntegrityError('Caller-error submission binding changed')
        if diagnostic_submission(row):
            continue
        request = row['request']
        arguments = request.get('arguments')
        arg_command = _request_command(arguments, default=None)
        effect = arg_command not in _READONLY_TERMINAL_COMMANDS
        code, result, effective_state, _ = _resolve_submission_internal(
            ledger, row, config=config, work=work, attempt=attempt_number,
            config_sha256=config_sha256, read_only=True,
            _scan_rows=scan_rows, _scan_targets=scan_targets,
            _scan_configurations=scan_configurations,
        )
        if effective_state in {'completed', 'caller_error'}:
            terminal = True
        elif effective_state != 'integrity_error' and row['response'] is not None:
            result_ref = row.get('result_ref')
            ref_calls = (
                result_ref.get('calls')
                if isinstance(result_ref, dict) and result_ref.get('kind') == 'calls'
                and isinstance(result_ref.get('calls'), list)
                else []
            )
            terminal = bool(ref_calls) and all(
                (current := _call_evidence(config, call['call_id']))['observation'] is not None
                or current['retirement'] is not None
                for call in ref_calls
            )
        else:
            terminal = False

        if not terminal:
            if not effect and row['response'] is None and row['state'] == 'pending' and row['call_id'] is None:
                continue
            return None

        if arg_command == 'run':
            run_call_ids = set()
            if isinstance(row.get('call_id'), str):
                run_call_ids.add(row['call_id'])
            result_ref = row.get('result_ref')
            if isinstance(result_ref, dict) and isinstance(result_ref.get('calls'), list):
                for call in result_ref['calls']:
                    if isinstance(call, dict) and isinstance(call.get('call_id'), str):
                        run_call_ids.add(call['call_id'])
            for cid in run_call_ids:
                accepted_run_seqs[cid] = min(seq, accepted_run_seqs.get(cid, seq))

        if effect:
            winning_row = row
            winning_response = (code, result, effective_state)

    if winning_row is None:
        return None
    code, result, effective_state = winning_response
    request = winning_row['request']
    arguments = request.get('arguments')
    arg_command = _request_command(arguments, default=None)
    correctable = (
        arg_command in {'run', 'compile'}
        or (arg_command not in COMMANDS and arg_command not in _READONLY_TERMINAL_COMMANDS)
    )
    if (effective_state != 'caller_error'
            or not isinstance(arguments, list) or not correctable or code != 2
            or result.get('status') != 'caller_error' or result.get('accepted') is not False
            or winning_row.get('call_id') is not None
            or not isinstance(result.get('note'), str)):
        return None
    winning_seq = winning_row['submission_seq']
    known_calls = {item['call_id']: item['submission_seq'] for item in rows if item['call_id'] is not None}
    records = e.Records(config)
    for call in records.scientific_calls():
        accepted = records.accepted(call.name)
        if accepted.get('native_attempt') != attempt:
            continue
        if call.name not in known_calls or call.name not in accepted_run_seqs:
            return None
        if accepted_run_seqs[call.name] >= winning_seq:
            return None
        current = _call_evidence(config, call.name)
        _verify_calls(config, [current])
        if current['observation'] is None and current['retirement'] is None:
            return None
    clean = public_output.cleaner(root, c.settings(root, job))
    note = clean(result['note'], 2048).encode('utf-8')[:240].decode('utf-8', errors='ignore')
    return dict(diagnostic=note, arguments=request['arguments'])


def _read_slot_response(path):
    response=json.loads(_read_response(path))
    if (not isinstance(response,dict) or set(response)!={'submission_ref','request','code','result'}
            or not isinstance(response['request'],dict)
            or not isinstance(response['submission_ref'],str)
            or not SUBMISSION_REF.fullmatch(response['submission_ref'])
            or response['submission_ref']!=response['request'].get('submission_ref')
            or type(response['code']) is not int or response['code'] not in {0,1,2,3}
            or not isinstance(response['result'],dict)):
        raise ValueError('Ordinary scientific response required')
    return response


def _submission_response_unavailable(reference=None, *, blocking=None):
    response=_unknown(reason='original_submission_response_unavailable',
        note='The original submission slot or response is damaged. Preserve the slot and receipt. '
            'Recover the same submission or reconcile its exact original call without replay.')
    if reference is not None:response['result']['submission_ref']=reference
    if blocking is not None and blocking!=reference:response['result']['blocking_submission_ref']=blocking
    return response


def _observation_slot_pending(directory):
    """An observation must not pass an unacknowledged durable request."""
    try:request=_submission(_read_file(directory/'submit.json'))
    except FileNotFoundError:return None
    try:response=_read_slot_response(directory/'response.json')
    except (OSError,ValueError,RecursionError):return request['submission_ref']
    return None if response['request']==request else request['submission_ref']


def _handle_observation(server, raw):
    if len(raw)>MAX_REQUEST_BYTES:
        raise ValueError('Observation request exceeds its declared bound')
    request=json.loads(raw)
    if (not isinstance(request,dict) or not isinstance(request.get('nonce'),str)
            or re.fullmatch(r'[0-9a-f]{32}',request['nonce']) is None):
        raise ValueError('Exact observation nonce required')
    path=server.directory/'observation-response.json'
    validated=None
    try:
        if set(request)!={'nonce','arguments'} or not _observation_arguments(request['arguments']):
            raise ValueError('Exact non-submitting observation request required')
        # Only the validated ordinary command can be echoed. Malformed JSON
        # values (including nonfinite numbers or unencodable strings) must not
        # be reserialized by the failure path.
        validated=request
        _publish(path,_observation_reply(server,request))
    except Exception as error:
        # The request was consumed. Only the reply may be retried.
        _observation_diagnostic(server,error)
        reply=dict(_observation_failure(validated['arguments'] if validated is not None else None),
            nonce=request['nonce'],request=validated)
        try:_publish(path,_encoded(reply))
        except Exception as publication_error:
            _observation_diagnostic(server,publication_error)


def _observation_diagnostic(server, error):
    """Keep observation failures private without disrupting the watcher."""
    try:
        from . import experiments as e
        e._diagnostic(error,'Scientific observation response unavailable',
            config=getattr(server,'configuration',None),detail=False)
    except Exception:pass


def _observation_reply(server, request):
    blocking=_observation_slot_pending(server.directory)
    if blocking is not None:
        response=_unknown(reason='submission_not_published',note='An original durable submission still owns its request slot. '
            'Preserve the original receipt and recover that submission before requesting another observation.')
        response['result']['blocking_submission_ref']=blocking
    else:
        response=_observe(server,request['arguments'])
    if response is None:
        reply=dict(nonce=request['nonce'],request=request,fallback=True)
    else:
        if (not isinstance(response,dict) or set(response)!={'code','result'}
                or type(response['code']) is not int or response['code'] not in {0,1,2,3}
                or not isinstance(response['result'],dict)):
            raise ValueError('Ordinary observation response required')
        reply=dict(response,nonce=request['nonce'],request=request)
    encoded=_encoded(reply)
    if len(encoded)>MAX_BYTES:
        result=dict(status='integrity_error',note='Observation response exceeds its declared bound',
            handoff=dict(action='reconcile_or_stop',reason='original_response_unavailable',
                instruction='Preserve the original calls and reconcile without replay.'))
        call_id=reply.get('result',{}).get('call_id')
        if isinstance(call_id,str):
            result['call_id']=call_id
        encoded=_encoded(dict(code=3,result=result,nonce=request['nonce'],request=request))
    return encoded


def _observation_failure(arguments):
    response=_unknown(reason='original_observation_response_unavailable',
        note='The observation reply is damaged or unavailable. Preserve the exact original calls '
            'and reconcile without replay.')
    if _observation_arguments(arguments):
        call_id=_control_options(arguments).get('--call-id')
        if isinstance(call_id,str):response['result']['call_id']=call_id
    return response


def _watch(server, stop, initial, *, on_ready=None):
    # A prior process's observation has no durable claim and must never replay.
    try:previous_observation=_read_file(server.directory/'observation-request.json')
    except (OSError,ValueError):previous_observation=None
    # No prior process's transient reply can answer a new nonce. Startup is
    # exclusive, so discard it once rather than touching every normal request.
    try:(server.directory/'observation-response.json').unlink(missing_ok=True)
    except OSError:pass
    previous=None
    if initial is not None:
        try:_handle(server,initial,retained=True)
        except (OSError,ValueError):
            if on_ready is not None:raise
        previous=initial
    if on_ready is not None:
        if stop.is_set():return
        on_ready()
    while not stop.wait(.1):
        try:
            raw=_read_file(server.directory/'submit.json')
            if raw!=previous:
                _handle(server,raw)
                previous=raw
        except (OSError,ValueError):
            # An unfinished manual edit is not a submission and has no effect.
            pass
        if stop.is_set():break
        try:raw=_read_file(server.directory/'observation-request.json')
        except (OSError,ValueError,RuntimeError):
            # An unreadable slot has no consumable identity. Logging it on
            # every poll would turn a single bad file into unbounded writes.
            continue
        if raw==previous_observation:continue
        previous_observation=raw
        try:_handle_observation(server,raw)
        except Exception as error:_observation_diagnostic(server,error)


class _BridgeStopped(BaseException):
    pass


def _descendants(owner):
    """Snapshot actual parentage, including children with their own session."""
    from . import runtime
    if sys.platform == 'darwin':
        import psutil
        try:
            children=psutil.Process(owner['pid']).children(recursive=True)
        except psutil.NoSuchProcess:
            return []
        except (psutil.Error, OSError, ValueError):
            return None
        rows=[]
        for child in children:
            try:
                identity=runtime.process_identity(child.pid,owner['task_ref'])
                if child.is_running():rows.append(identity)
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
            except (psutil.Error, OSError, ValueError):
                return None
        return rows
    children=[];parents={owner['pid']}
    rows=[]
    for path in Path('/proc').iterdir():
        if not path.name.isdecimal():continue
        try:rows.append(runtime.process_identity(int(path.name),owner['task_ref']))
        except (OSError,ValueError,IndexError):continue
    while True:
        found=[row for row in rows if row['ppid'] in parents and row['pid'] not in parents]
        if not found:return children
        children.extend(found);parents.update(row['pid'] for row in found)


def _cleanup_bridge_children(identity):
    from . import runtime
    deadline=time.monotonic()+3  # Existing owned-process cleanup grace.
    while True:
        children=_descendants(identity)
        if children is None:return 'cleanup_unknown'
        if not children:return 'observed_group_cleaned'
        for child in reversed(children):
            if runtime.process_matches(child,identity['task_ref']):
                try:os.kill(child['pid'],signal.SIGKILL)
                except ProcessLookupError:pass
            try:os.waitpid(child['pid'],os.WNOHANG)
            except ChildProcessError:pass
        if time.monotonic()>=deadline:return 'cleanup_unknown'
        time.sleep(.02)


def _bridge_process(server,initial,parent_pid,ready):
    from . import contracts as c,instance_owner,runtime,submission_ledger
    def interrupted(*_):raise _BridgeStopped()
    try:
        signal.signal(signal.SIGUSR1,lambda *_:server.stop.set())
        signal.signal(signal.SIGTERM,interrupted)
        if sys.platform == 'darwin':
            # The runner owns the only write end. EOF also covers an abrupt exit.
            def watch_parent():
                os.read(0,1)
                os.kill(os.getpid(),signal.SIGTERM)
            threading.Thread(target=watch_parent,daemon=True).start()
        else:
            os.setsid();runtime._subreaper()
            libc=ctypes.CDLL(None,use_errno=True)
            if libc.prctl(1,signal.SIGTERM,0,0,0)!=0:
                raise OSError(ctypes.get_errno(),'Cannot bind execution bridge to its runner')
            # Fork transfers only the immutable launch closure. Never retain the
            # parent's owner/controller/record locks or their logical held tokens.
            c._record_writers.set({})
            instance_owner._held.set({});instance_owner._gates.set({})
            for path in Path('/proc/self/fd').iterdir():
                descriptor=int(path.name)
                if descriptor>=3 and descriptor!=ready:
                    try:os.close(descriptor)
                    except OSError:pass
        if os.getppid()!=parent_pid:raise _BridgeStopped()
        # Do not open/create a ledger for idle tasks.
        server.ledger=submission_ledger.SubmissionLedger(server.ledger_path, retain_writer=True)
        identity=runtime.process_identity(os.getpid(),server.identity)
        c.write(server.record/'bridge-process.json',identity)
        (server.record/'bridge-outcome.json').unlink(missing_ok=True)
        (server.record/'bridge-operation.json').unlink(missing_ok=True)
        def reconciled():
            nonlocal ready
            # Namespace inventory must not race a retained response replacement.
            os.write(ready,b'1');os.close(ready);ready=None
        _watch(server,server.stop,initial,on_ready=reconciled)
    except _BridgeStopped:
        pass
    except BaseException as error:
        try:c.write(server.diagnostic,dict(error=type(error).__name__,note=str(error)))
        except (OSError,ValueError):pass
    finally:
        signal.signal(signal.SIGTERM,signal.SIG_IGN)
        signal.signal(signal.SIGUSR1,signal.SIG_IGN)
        if ready is not None:
            try:os.close(ready)
            except OSError:pass
        try:
            identity=runtime.process_identity(os.getpid(),server.identity)
            cleanup=_cleanup_bridge_children(identity)
            ledger=getattr(server,'ledger',None)
            if ledger is not None:ledger.close()
            c.write(server.record/'bridge-outcome.json',dict(process=identity,cleanup=cleanup))
        finally:os._exit(0)


def _bridge_deadline(root,configuration):
    """Freeze the original task's remaining wall permission, never extend it."""
    from . import budget,execution,native,contracts as c
    job=c.read(c.regular(root/'jobs'/f'{configuration["scope"]["step"]:03d}.json'))
    record=execution.record(root,job['step'],configuration['native_attempt']['number'])
    c.read(c.regular(record/'native-intent.json'))
    stamp=budget.clock_stamp();limits=budget.snapshot(root,sample_stamp=stamp)
    seconds=budget.execution_available(root,job,limits,native.usage(root))['seconds']
    budget.node_mode(root)  # Historical hard settings remain read-only.
    return None if seconds is None else host_clock.boottime()+max(0.,seconds)


def _server(directory, config_path, work, launch, environment, diagnostic_clean):
    from . import contracts as c,experiment_client,experiments as e,execution,submission_ledger
    directory=Path(directory).absolute();work=Path(work).absolute();config_path=Path(config_path).absolute()
    if (directory!=work/SUBMISSION_DIRECTORY or directory.resolve()!=directory
            or work.resolve()!=work or not callable(launch)):
        raise ValueError('Exact ordinary scientific submission directory required')
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    client=c.read(c.regular(config_path));configuration=experiment_client.resolve(config_path,client)
    root=experiment_client.root_for_configuration(configuration)
    if c.workspace(root,client['step'])!=work:
        raise ValueError('Submission workspace differs from its accepted task')
    adapter=e.load(configuration,path=config_path)
    private=Path(configuration['record_dir']).parent
    diagnostic=private/'bridge-diagnostics';diagnostic.mkdir(mode=0o700,parents=True,exist_ok=True)
    ledger_file=submission_ledger.for_configuration(configuration,root=root)
    config_sha256=submission_ledger.canonical_sha256(configuration)
    record=execution.record(root,client['step'],client['attempt'])
    identity=execution.identity(root,client['step'],client['attempt'])
    server=SimpleNamespace(directory=directory,work=work,config_path=config_path,client=client,
        configuration=configuration,root=root,ledger_path=ledger_file,config_sha256=config_sha256,
        launch=launch,environment=dict(environment or {}),
        observational_status=vars(type(adapter)).get('observational_status') is True,
        diagnostic_clean=diagnostic_clean,
        diagnostic=diagnostic/'latest-error.json',record=record,identity=identity,stop=threading.Event())
    try:initial=_read_file(directory/'submit.json')
    except FileNotFoundError:initial=None
    return server,initial


def remote_only(*args, **kwargs):
    from .experiments import UnsupportedExecution
    raise UnsupportedExecution('Remote dispatch cannot launch a local scientific process')


def mac_launcher(executor, configuration=None):
    from .mac_input_view import remote_executor
    if remote_executor(executor, configuration):
        return remote_only
    if executor == 'local_execution:command':
        from .mac_command import local_python
        return local_python
    raise ValueError('Unknown macOS bridge executor')


def _mac_bridge(work, digest, parent, ready):
    from . import public_output
    work=Path(work)
    server,initial=_server(work/SUBMISSION_DIRECTORY, work/'work/experiment-config.json',
                           work, remote_only, None, None)
    if server.config_sha256 != digest:
        raise ValueError('Original macOS bridge configuration changed')
    executor = server.configuration['execution_interface']['executor']
    server.launch = mac_launcher(executor, server.configuration)
    if executor == 'local_execution:command':
        from .mac_command import bind_local_python
        server.launch = bind_local_python(server.record, server.work, server.configuration['native_attempt'])
    server.diagnostic_clean=public_output.cleaner(server.root)
    _bridge_process(server,initial,int(parent),int(ready))


@contextmanager
def serve(directory, config_path, work, *, launch, environment=None, diagnostic_clean=None, cancelled=None):
    """One isolated host bridge, stopped and reaped before the task can seal."""
    from . import contracts as c,runtime
    if cancelled is not None and not callable(cancelled):
        raise ValueError('Expected cancellation callback')
    server,initial=_server(directory,config_path,work,launch,environment,diagnostic_clean)
    directory,record,identity=server.directory,server.record,server.identity
    darwin=sys.platform=='darwin'
    if darwin and (environment or launch is not mac_launcher(
            server.configuration['execution_interface']['executor'], server.configuration)):
        raise ValueError('macOS bridge requires the selected managed executor')
    read_ready,write_ready=os.pipe()
    parent_pid=os.getpid()
    child=None
    try:
        if darwin:
            # Start a fresh interpreter. No inherited locks, callbacks or local launch closure.
            from .shared_input_views import isolated_host_python
            bootstrap = ''
            if server.configuration.get('holdout_pool'):
                # The host already loaded the frozen adapter. Preserve its
                # package origins under -I, without admitting cwd or PYTHONPATH.
                roots = [str(Path(sys.modules[name].__file__).resolve().parents[1])
                         for name in ('docker_execution', 'harbor_execution') if name in sys.modules]
                bootstrap = f'sys.path[1:1] = {roots!r}\n'
            command = isolated_host_python(bootstrap +
                'from scidiscovery.research_loop.worker_execution_bridge import _mac_bridge; _mac_bridge(*sys.argv[1:])')
            child=subprocess.Popen([*command,
                str(server.work),server.config_sha256,str(parent_pid),str(write_ready)],
                stdin=subprocess.PIPE,pass_fds=(write_ready,),start_new_session=True)
            pid=child.pid
        else:
            pid=os.fork()
            if pid==0:
                os.close(read_ready)
                _bridge_process(server,initial,parent_pid,write_ready)
    except BaseException:
        os.close(read_ready)
        raise
    finally:os.close(write_ready)
    receipt=None
    original=None
    try:
        import select
        if not select.select([read_ready],[],[],5)[0] or os.read(read_ready,1)!=b'1':
            raise ValueError('Original execution bridge did not start')
        observed=c.read(c.regular(record/'bridge-process.json'))
        if observed.get('pid')!=pid or not runtime.process_matches(observed,identity):
            raise ValueError('Original execution bridge identity changed')
        receipt=observed
        yield directory
    except BaseException as error:
        original = error
        raise
    finally:
        try:
            _stop_bridge(record, identity, receipt, pid, child, read_ready, cancelled)
        except BaseException as cleanup:
            if original is None:
                raise
            raise original from cleanup


def _signal_bridge(pid, number):
    try:
        os.kill(pid, number)
    except ProcessLookupError:
        pass


def _reap_bridge(pid):
    # Only the fork owner waits here. WNOHANG establishes that the exact
    # direct child is still ours even if its readiness receipt was unusable.
    if os.waitpid(pid, os.WNOHANG)[0]:
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        time.sleep(.02)
        if os.waitpid(pid, os.WNOHANG)[0]:
            return
    _signal_bridge(pid, signal.SIGKILL)
    os.waitpid(pid, 0)


def _stop_bridge(record, identity, receipt, pid, child, read_ready, cancelled):
    from . import contracts as c, runtime
    os.close(read_ready)
    try:
        if receipt is None:
            try:receipt=runtime.process_identity(pid,identity)
            except (OSError,ValueError,IndexError):pass
        if receipt is not None and runtime.process_matches(receipt,identity):
            _signal_bridge(pid, signal.SIGUSR1)
        idle_deadline=host_clock.boottime()+5
        while (receipt is not None and runtime.process_matches(receipt,identity)
                and not (cancelled is not None and cancelled())):
            # Read the operation's original permission, not today's balance.
            # New effects publish this marker before checking the stop signal.
            path=record/'bridge-operation.json'
            deadline=idle_deadline
            if path.exists():
                from . import budget
                operation=c.read(c.regular(path))
                if operation.get('boot_id')==budget.clock_stamp()['boot_id']:
                    deadline=operation['deadline_boottime']
                    if 'pool_cutoff' in operation:
                        # A queue can outlast the initial operation marker.
                        # Allow normal stop cleanup, bounded by research time.
                        deadline=max(deadline,idle_deadline)
                        if operation['pool_cutoff'] is not None:
                            deadline=min(deadline,operation['pool_cutoff'])
            if deadline is not None and host_clock.boottime()>=deadline:break
            time.sleep(.05)
        if receipt is not None and runtime.process_matches(receipt,identity):
            descendants=_descendants(receipt)
            _signal_bridge(pid, signal.SIGTERM)
            cleanup_deadline=time.monotonic()+5
            while runtime.process_matches(receipt,identity) and time.monotonic()<cleanup_deadline:time.sleep(.02)
            for descendant in reversed(descendants or ()):
                if runtime.process_matches(descendant,identity):
                    try:os.kill(descendant['pid'],signal.SIGKILL)
                    except ProcessLookupError:pass
            if runtime.process_matches(receipt,identity):_signal_bridge(pid, signal.SIGKILL)
    finally:
        if child is None:
            _reap_bridge(pid)
        else:
            child.stdin.close()
            try:child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill();child.wait()
    # A killed bridge has stopped writing, but has no positive cleanup
    # receipt. Sealing must defer; accepted external calls stay unknown.
    stopped(record,identity)


def stopped(record, identity):
    from . import contracts as c,runtime
    process=record/'bridge-process.json'
    if not process.exists():return  # Attempts without a bridge retain their contract.
    receipt=c.read(c.regular(process))
    if receipt.get('task_ref')!=identity or runtime.process_matches(receipt,identity):
        raise BlockingIOError('Original execution bridge still owns this attempt')
    if sys.platform == 'darwin' and receipt.get('start_ticks_source'):
        # Only after reaping the session leader can absence prove that no
        # reparented descendant still belongs to its original group.
        from .darwin_process import group_absent
        if receipt['pgid'] != receipt['pid'] or not group_absent(receipt['pgid']):
            raise ValueError('Original execution bridge cleanup is unconfirmed')
    path=record/'bridge-outcome.json'
    if not path.exists():raise ValueError('Original execution bridge cleanup is unconfirmed')
    outcome=c.read(c.regular(path))
    if (outcome.get('cleanup')!='observed_group_cleaned' or any(outcome.get('process',{}).get(key)!=receipt.get(key)
            for key in ('pid','boot_id','start_ticks','pgid','sid','task_ref'))):
        raise ValueError('Original execution bridge cleanup is unconfirmed')


def _await_response(directory,request,original,deadline):
    """Await one slot response without extending this helper's segment."""
    path=directory/'submit.json';reply=directory/'response.json'
    while time.monotonic()<deadline:
        try:
            response=_read_slot_response(reply)
            if response['submission_ref']!=request['submission_ref']:
                time.sleep(.05);continue
            if response['request']!=request or _read_file(path)!=original:
                raise ValueError('Scientific submission response is unavailable')
            return dict(code=response['code'],result=dict(response['result'],
                submission_ref=request['submission_ref']))
        except FileNotFoundError:time.sleep(.05)
    response=_unknown(reason='original_submission_response_pending',note='This helper segment ended before the exact submission response was available. '
        'Use exp resume --submission-ref '+request['submission_ref']+'; never repeat the original operation.')
    response['result']['submission_ref']=request['submission_ref']
    return response


def _client_observation(directory, arguments, deadline):
    """Await this nonce only; timeout never falls through to durable dispatch."""
    path=directory/'observation-request.json';reply=directory/'observation-response.json'
    request=dict(nonce=uuid.uuid4().hex,arguments=arguments)
    original=_encoded(request)
    if len(original)>MAX_REQUEST_BYTES or time.monotonic()>=deadline:return None
    _publish(path,original)
    while time.monotonic()<deadline:
        raw=None;matched=False
        try:
            raw=_read_response(reply)
            response=json.loads(raw)
            if not isinstance(response,dict):raise ValueError('Ordinary observation response required')
            if (not isinstance(response.get('nonce'),str)
                    or re.fullmatch(r'[0-9a-f]{32}',response['nonce']) is None):
                raise ValueError('Ordinary observation response nonce required')
            if response.get('nonce')!=request['nonce']:
                time.sleep(.05);continue
            matched=True
            if response.get('request')!=request or _read_file(path)!=original:
                raise ValueError('Scientific observation request was replaced')
            if set(response)=={'nonce','request','fallback'} and response['fallback'] is True:
                return None
            if (set(response)!={'nonce','request','code','result'}
                    or type(response['code']) is not int or response['code'] not in {0,1,2,3}
                    or not isinstance(response['result'],dict)):
                raise ValueError('Scientific observation response is unavailable')
            return dict(code=response['code'],result=response['result'])
        except FileNotFoundError:
            if matched:return _observation_failure(arguments)
            time.sleep(.05)
        except (OSError,ValueError,RecursionError):
            if raw is not None:
                # Only a proven ordinary transient reply is discarded, and
                # only on damage. A racing replacement belongs to this same
                # abandoned nonce; the next query supplies a fresh request.
                try:reply.unlink(missing_ok=True)
                except OSError:pass
            return _observation_failure(arguments)
    response=_unknown(reason='submission_not_published',note='This helper segment ended before its exact non-submitting observation reply was available. '
        'Preserve the prior original-call receipt; this observation created no recoverable submission reference.')
    call_id=_control_options(arguments).get('--call-id')
    if isinstance(call_id,str):response['result']['call_id']=call_id
    return response


def _client(directory, arguments, *, deadline=None):
    """Issue one slot RPC. Its caller owns only the short request/reply lock."""
    directory=Path(directory).absolute()
    if directory.resolve()!=directory or not directory.is_dir():
        raise ValueError('Ordinary scientific submission directory unavailable')
    if deadline is None:deadline=time.monotonic()+WAIT_SECONDS
    path=directory/'submit.json';reply=directory/'response.json'
    recovery_ref=None
    if arguments[:1]==['resume'] and len(arguments)>1:
        if len(arguments)!=3 or arguments[1]!='--submission-ref' or not SUBMISSION_REF.fullmatch(arguments[2]):
            from .experiments import CallerError
            raise CallerError('Use exp resume --submission-ref Snnn to recover that exact original submission')
        recovery_ref=arguments[2]
    try:previous=_submission(_read_file(path))
    except FileNotFoundError:previous=None
    except (OSError,ValueError,RecursionError):return _submission_response_unavailable(recovery_ref)
    if arguments==['resume']:
        if previous is None:
            from .experiments import CallerError
            raise CallerError('There is no exact submission slot to resume',error='submission_claim_missing')
        recovery_ref=previous['submission_ref']
        arguments=['resume','--submission-ref',recovery_ref]
    try:
        try:prior_response=_read_slot_response(reply)
        except FileNotFoundError:prior_response=None
        if prior_response is not None and (previous is None or
                prior_response['submission_ref']==previous['submission_ref'] and prior_response['request']!=previous):
            raise ValueError('Scientific submission slot has no matching original')
        pending=previous is not None and (prior_response is None or prior_response['request']!=previous)
        if recovery_ref is not None and pending:
            # A recovery cannot advance past another unacknowledged original.
            response=_await_response(directory,previous,_read_file(path),deadline)
            if recovery_ref==previous['submission_ref']:return response
            if time.monotonic()>=deadline:
                response=_unknown(reason='original_submission_slot_blocked',note='The current slot still blocks recovery of this requested original submission. '
                    'Resume the requested reference again; never repeat either original operation.')
                response['result'].update(submission_ref=recovery_ref,
                    blocking_submission_ref=previous['submission_ref'])
                return response
            pending=False
    except (OSError,ValueError,RecursionError):
        return _submission_response_unavailable(recovery_ref,blocking=previous and previous['submission_ref'])
    if pending:
        if previous!=_client_request(previous['submission_ref'],arguments):
            raise _SubmissionSlotBusy('An original submission still awaits its result; use exp resume --submission-ref '+previous['submission_ref'],
                blocking_submission_ref=previous['submission_ref'])
        request=previous
    else:
        if _observation_arguments(arguments) is True:
            response=_client_observation(directory,arguments,deadline)
            if response is not None:return response
        if time.monotonic()>=deadline:
            response=_unknown(reason='submission_not_published',note='The helper segment ended before a new slot request was published. '
                'Preserve existing original calls; continue by query or exact submission recovery, never by repeating a run.')
            if recovery_ref is not None:response['result']['submission_ref']=recovery_ref
            return response
        number=1 if previous is None else int(previous['submission_ref'][1:])+1
        if number>999999:raise ValueError('Submission reference bound exhausted')
        request=_client_request(f'S{number:03d}',arguments)
        original=_encoded(request)
        _submission(original)
        # The recoverable reference is public before any accepted effect, even
        # if this helper dies before the host publishes its first response.
        try:_publish(path,original)
        except (OSError,ValueError,RecursionError) as error:
            published=isinstance(error,_SubmissionPublishedError)
            if not published:
                # A wrapper can fail after the publisher returned. Confirm
                # this exact request only on that error path, never replay it.
                try:published=_read_file(path)==original
                except (OSError,ValueError,RecursionError):pass
            if not published:raise
            return _submission_response_unavailable(request['submission_ref'])
    try:
        original=_read_file(path)
        if _submission(original)!=request:raise ValueError('Scientific submission slot was replaced')
        return _await_response(directory,request,original,deadline)
    except (OSError,ValueError,RecursionError):return _submission_response_unavailable(request['submission_ref'])


def _client_rpc(directory,arguments,*,deadline=None):
    """Serialize one bounded RPC; no experiment polling owns this lock."""
    directory=Path(directory).absolute()
    if directory.resolve()!=directory or not directory.is_dir():
        raise ValueError('Ordinary scientific submission directory unavailable')
    fd=os.open(directory/'.client.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):raise ValueError('Ordinary client lock file required')
        if deadline is None:deadline=time.monotonic()+WAIT_SECONDS
        while True:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
            except BlockingIOError:
                if time.monotonic()>=deadline:raise _SubmissionSlotBusy('Original scientific submission still owns its slot',error='submission_lock_busy')
                time.sleep(.05)
        return _client(directory,arguments,deadline=deadline)
    finally:os.close(fd)


def _client_options(arguments):
    """Strip helper wait controls without interpreting the script's argv tail."""
    from . import experiments as e
    result=[];wait=None;index=0
    while index<len(arguments):
        value=arguments[index]
        if value=='--':result.extend(arguments[index:]);break
        option,separator,inline=value.partition('=')
        if option!='--wait-seconds':result.append(value);index+=1;continue
        if wait is not None:raise e.CallerError('Choose --wait-seconds only once.')
        if not separator:
            index+=1
            if index>=len(arguments):raise e.CallerError('--wait-seconds requires a finite number of seconds.')
            inline=arguments[index]
        try:wait=float(inline)
        except ValueError:raise e.CallerError('--wait-seconds requires a finite number of seconds.') from None
        if not 0<=wait<=MAX_CLIENT_WAIT_SECONDS:
            raise e.CallerError('Choose --wait-seconds from 0 through '+str(int(MAX_CLIENT_WAIT_SECONDS))+'.')
        index+=1
    return result,wait


def _research_wall_deadline(result):
    """Accept only the optional exact wall fact, never reserve or budget advice."""
    from . import budget
    try:
        return budget.wall_deadline_policy(result.get('feedback',{}).get('review',{}).get('research_wall_deadline'))
    except (ValueError,TypeError,AttributeError,OverflowError):return None


def _research_wall_remaining(deadline):
    if deadline is None:return None
    from . import budget
    try:
        stamp=budget.clock_stamp()
        current=stamp['at_boottime']
        if (stamp['boot_id']!=deadline['boot_id'] or type(current) not in (int,float)
                or not 0<=current<float('inf')):return None
        return deadline['at_boottime']-current
    except (OSError,ValueError,KeyError,TypeError,OverflowError):return None


def _wall_closeout(response,call_id):
    return dict(response,result=dict(response['result'],handoff=dict(
        action='finalize_response',reason='research_wall_deadline_reached',call_id=call_id,
        instruction='Return normal scientific JSON now. The original research wall deadline leaves no safe polling receipt window. '
            'Preserve this exact original call, its last observed state, evidence and unresolved limitations; never rerun or resubmit.')))


def _client_polling_handoff(handoff,*,same_turn_wait):
    # A new task helper may consume the host's already verified queryable
    # original before falling back to its authorized host-wake handoff.
    return (handoff.get('action')=='poll_original'
        or same_turn_wait and handoff.get('action')=='return_control'
            and handoff.get('reason')=='host_wait_authorized')


def client(directory, arguments, *, wait_seconds=None, same_turn_wait=False,
        allow_early_receipt=False, rpc_timeout=WAIT_SECONDS, wait_facts=None):
    """Consume safe original-call polling until terminal or an actual boundary."""
    from scidiscovery.operations.execution import PENDING_EXECUTION_STATES
    from .managed_wait import _handoff_state
    if type(rpc_timeout) is not int or rpc_timeout<=0:
        from . import experiments as e
        raise e.CallerError('The fixed helper transport timeout requires a positive integer.')
    if wait_seconds is not None:
        from . import experiments as e
        if not allow_early_receipt:
            raise e.CallerError('--wait-seconds requires an explicitly enabled early-receipt trial.')
        if type(wait_seconds) not in (int,float) or not 0<=wait_seconds<=MAX_CLIENT_WAIT_SECONDS:
            raise e.CallerError('Choose --wait-seconds from 0 through '+str(int(MAX_CLIENT_WAIT_SECONDS))+'.')
    if wait_facts is not None:wait_facts.clear()
    started=time.monotonic()
    # Normal first receipts retain the existing transport bound. A short
    # receipt window is permitted only by the frozen trial opt-in plus the
    # Worker's explicit request; no 180/300-second default may split a run.
    first_wait=(rpc_timeout if wait_seconds is None else
        min(rpc_timeout,CLIENT_RECEIPT_SECONDS if wait_seconds==0 else wait_seconds))
    first_deadline=started+first_wait
    response=_client_rpc(directory,arguments,deadline=first_deadline)
    result=response['result'];handoff=result.get('handoff',{})
    recovery=result.get('recovery',{})
    opted=(same_turn_wait or handoff.get('same_turn_wait') is True or recovery.get('same_turn_wait') is True)
    if arguments[:1] not in (['run'],['query'],['lookup'],['reconcile'],['resume']):return response
    if not opted or wait_seconds==0:return response
    original_ref=recovery.get('submission_ref',result.get('submission_ref'))
    call_id=result.get('call_id',handoff.get('call_id'))
    if not isinstance(call_id,str):return response
    deadline=float('inf') if wait_seconds is None else started+wait_seconds
    interval=1.;recovering=(arguments[:1]==['resume']
        and recovery.get('current_attempt_match') is True
        and recovery.get('original_call_bound') is True
        and (same_turn_wait or recovery.get('same_turn_wait') is True)
        and _client_polling_handoff(handoff,same_turn_wait=same_turn_wait))
    if arguments[:1]==['resume'] and recovery and not recovering:return response
    operation=arguments[0];wall_deadline=_research_wall_deadline(result)
    def applied_wall(remaining):
        # Carry only an actually applied same-boot observation to stdout. The
        # renderer must not resample clocks or infer consumption from markers.
        if wait_facts is not None and remaining is not None and remaining>0:
            wait_facts['wall']=dict(call_id=call_id,research_wall_deadline=dict(wall_deadline))
    while time.monotonic()<deadline:
        result=response['result'];handoff=result.get('handoff',{})
        if handoff.get('action')=='consume_terminal':break
        review=result.get('feedback',{}).get('review',{})
        if review.get('requested') is True and review.get('enforced') is True:break
        if (result.get('accepted') is False
                or result.get('status') in {'unavailable','unresolved','integrity_error','caller_error',
                    'known_not_started','review_required','budget_exhausted','budget_unavailable'}
                or result.get('status')=='unknown' and not recovering
                or operation=='query' and response['code']!=0
                or result.get('call_id',call_id)!=call_id or handoff.get('call_id',call_id)!=call_id):break
        state=_handoff_state(result.get('state',result.get('status')))
        if (operation in {'run','query'} and response['code'] in (0,1)
                and state in {'known_success','known_failed'}
                and _handoff_state(result.get('status',state))==state
                and handoff.get('action')=='reconcile_or_stop'
                and handoff.get('reason')=='original_terminal_unverified'):
            operation='collect'
        elif ((state in PENDING_EXECUTION_STATES or recovering)
                and _client_polling_handoff(handoff,same_turn_wait=same_turn_wait)):
            operation='query'
            if not recovering:
                wall_remaining=_research_wall_remaining(wall_deadline)
                if wall_remaining is not None and wall_remaining<=interval+CLIENT_RECEIPT_SECONDS:
                    return _wall_closeout(response,call_id)
                remaining=deadline-time.monotonic()
                if remaining<=interval+CLIENT_RECEIPT_SECONDS:break
                applied_wall(wall_remaining)
                # No client, record-writer or Harbor dispatch lease survives
                # this sleep, allowing another admitted call to use the slot.
                time.sleep(interval)
                interval=min(10.,interval*1.5)
        else:break
        # Keep a usable receipt window for the next operation. The current
        # response remains authoritative if this segment cannot acquire more.
        wall_remaining=_research_wall_remaining(wall_deadline)
        if wall_remaining is not None and wall_remaining<=CLIENT_RECEIPT_SECONDS:
            return _wall_closeout(response,call_id)
        now=time.monotonic()
        if deadline-now<CLIENT_RECEIPT_SECONDS:break
        rpc_deadline=min(deadline,now+rpc_timeout)
        if wall_remaining is not None:
            rpc_deadline=min(rpc_deadline,now+wall_remaining-CLIENT_RECEIPT_SECONDS)
        applied_wall(wall_remaining)
        terminal=response if operation=='collect' else None
        try:next_response=_client_rpc(directory,[operation,'--call-id',call_id],deadline=rpc_deadline)
        except _SubmissionSlotBusy as error:
            response=dict(response,result=dict(response['result'],polling_blocked=dict(reason=error.error)))
            if error.blocking_submission_ref is not None:
                response=dict(response,result=dict(response['result'],
                    blocking_submission_ref=error.blocking_submission_ref))
            wall_remaining=_research_wall_remaining(wall_deadline)
            return (_wall_closeout(response,call_id)
                if wall_remaining is not None and wall_remaining<=CLIENT_RECEIPT_SECONDS else response)
        unpublished=(next_response['result'].get('handoff',{}).get('reason')=='submission_not_published'
            and 'submission_ref' not in next_response['result'])
        if unpublished:
            blocking=next_response['result'].get('blocking_submission_ref')
            if isinstance(blocking,str):
                response=dict(response,result=dict(response['result'],blocking_submission_ref=blocking,
                    polling_blocked=dict(reason='submission_slot_pending')))
        wall_remaining=_research_wall_remaining(wall_deadline)
        if (wall_remaining is not None and wall_remaining<=CLIENT_RECEIPT_SECONDS
                and (unpublished or next_response['result'].get('handoff',{}).get('reason')=='original_submission_response_pending')):
            blocking=next_response['result'].get('submission_ref')
            if isinstance(blocking,str):
                response=dict(response,result=dict(response['result'],blocking_submission_ref=blocking))
            return _wall_closeout(response,call_id)
        if unpublished:return response
        response=next_response
        if wall_deadline is None:
            wall_deadline=_research_wall_deadline(response['result'])
        response['result']=dict(response['result'],
            **({} if 'call_id' in response['result'] else dict(call_id=call_id)),
            **(dict(original_submission_ref=original_ref) if isinstance(original_ref,str) else {}))
        recovering=False
        final=response['result']
        if (arguments[0]=='run' and response['code']==0
                and final.get('handoff',{}).get('action')=='consume_terminal'):
            execution_state=_handoff_state(final.get('execution_status') or final.get('state') or final.get('status'))
            if (execution_state=='known_failed' or operation=='collect' and state=='known_failed'
                    or (final.get('registration') or {}).get('status')=='incomplete'):
                response=dict(response,code=1)
        if operation=='collect':
            if response['result'].get('handoff',{}).get('action')!='consume_terminal':
                response['result']['last_observed_terminal']=dict(call_id=call_id,state=state,
                    **(dict(submission_ref=terminal['result']['submission_ref'])
                        if isinstance(terminal['result'].get('submission_ref'),str) else {}))
            return response
    return response


def _stdout_workspace(directory):
    """The helper's exact task workspace; never infer it from result paths."""
    try:
        directory=Path(directory).absolute();work=directory.parent.parent
        if directory!=work/SUBMISSION_DIRECTORY or work.resolve()!=work or directory.resolve()!=directory:
            return None
        return work
    except (OSError,ValueError,TypeError):return None


def _stdout_outputs(result,work):
    """Compact only host-published outputs in this exact task's retained slot."""
    call_id=result.get('call_id');outputs=result.get('outputs')
    if (work is None or not isinstance(call_id,str)
            or re.fullmatch(r'[A-Za-z0-9._-]{1,200}',call_id) is None
            or call_id in {'.','..'} or not isinstance(outputs,list) or not outputs):return None
    prefix=Path('work/retained-experiments')/call_id/'outputs';names=set();compact=[]
    for item in outputs:
        if (not isinstance(item,dict) or set(item)-{'name','path','media_type','size_bytes','retention'}
                or not isinstance(item.get('name'),str) or type(item.get('size_bytes')) is not int
                or item['size_bytes']<0 or item.get('retention')!='retained_original'):return None
        name=item['name'];relative=Path(name)
        if (not name or relative.is_absolute() or relative.as_posix()!=name
                or any(part in {'.','..'} for part in name.split('/')) or '\\' in name
                or any(ord(char)<32 or ord(char)==127 for char in name)
                or name in names or item.get('path')!=str(work/prefix/relative)):return None
        names.add(name);compact.append(dict(name=name,size_bytes=item['size_bytes']))
    result['output_dir']=prefix.as_posix();result['outputs']=compact
    return outputs


def _read_preview(work,relative,size_bytes,max_bytes,*,tail=False,read_limit=2200):
    """Optionally read one bounded ordinary public file, without following links."""
    fd=None
    try:
        raw_relative=os.fspath(relative);relative=Path(raw_relative)
        if (relative.is_absolute() or not relative.parts or len(relative.parts)>20
                or len(relative.as_posix().encode('utf-8'))>1024
                or relative.as_posix()!=raw_relative or '\\' in raw_relative
                or any(part in {'','.','..'} for part in relative.parts)
                or type(size_bytes) is not int or size_bytes<0
                or type(max_bytes) is not int or not 0<max_bytes<=read_limit):return None
        fd=os.open(work,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_NONBLOCK)
        for part in relative.parts[:-1]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
            os.close(fd);fd=child
        child=os.open(relative.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        os.close(fd);fd=child
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size!=size_bytes:return None
        if tail:os.lseek(fd,max(0,before.st_size-max_bytes),os.SEEK_SET)
        raw=os.read(fd,max_bytes+1);after=os.fstat(fd)
        if ((before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)
                !=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns)):return None
        raw=raw[:max_bytes]
        # A bounded slice may cut one UTF-8 character, but malformed bytes
        # within that slice must never become an apparently textual original.
        if tail and before.st_size>max_bytes:
            offset=0
            while offset<min(3,len(raw)) and raw[offset]&0xc0==0x80:offset+=1
            raw=raw[offset:]
        if tail or before.st_size<=max_bytes:text=raw.decode('utf-8')
        else:
            import codecs
            text=codecs.getincrementaldecoder('utf-8')().decode(raw,final=False)
        if not text or any((ord(char)<32 and char not in '\n\r\t') or 127<=ord(char)<160 for char in text):return None
        return text,before.st_size>len(text.encode('utf-8'))
    except (OSError,ValueError,TypeError,UnicodeError):return None
    finally:
        if fd is not None:os.close(fd)


def _preview_kind(name):
    """Use exact public filenames, never a provider's generic media label."""
    basename=Path(name).name
    if basename=='result.json':return 'result'
    if basename in {'stderr','stderr.txt','stderr.log'}:return 'stderr'
    if basename in {'stdout','stdout.txt','stdout.log'}:return 'stdout'
    return 'text'


def _compact_result_preview(work,path,size_bytes,limit):
    """Compact redundant outputs path arrays in result.json previews without touching disk."""
    full=_read_preview(work,path,size_bytes,size_bytes,read_limit=65536)
    if full is None or full[1]:
        return None
    try:
        parsed=json.loads(full[0])
        if not isinstance(parsed,dict) or not isinstance(parsed.get('outputs'),list):
            return None
        outputs_list=parsed['outputs']
        if len(outputs_list)<=3 and len(_encoded(outputs_list))<=200:
            return None
        compacted={key:val for key,val in parsed.items() if key!='outputs'}
        compacted['outputs_count']=len(outputs_list)
        text=json.dumps(compacted,ensure_ascii=False,allow_nan=False,separators=(',',':'))
        encoded=text.encode('utf-8')
    except (ValueError,RecursionError):
        return None
    if len(encoded)<=limit:
        return text,True
    cut=encoded[:limit]
    while cut:
        try:
            return cut.decode('utf-8'),True
        except UnicodeDecodeError:
            cut=cut[:-1]
    return None


def _output_previews(outputs,read,render,*,failed=False,max_bytes=OUTPUT_PREVIEW_BYTES):
    """Shared, serialized-byte-bounded handoff of verified public text slices."""
    candidates=[];previews=[];remaining=min(2200,max(0,max_bytes))-2;attempts=0
    has_result=any(_preview_kind(item['name'])=='result' for item in outputs)
    order=({'stderr':0,'result':1,'stdout':2,'text':3} if failed else
        {'result':0,'stderr':1,'stdout':2,'text':3})
    for item in sorted(outputs,key=lambda item:order[_preview_kind(item['name'])]):
        name=item['name'];kind=_preview_kind(name)
        if len(candidates)>=3 or attempts>=6 or remaining<100:break
        if (len(name.encode('utf-8'))>512 or len(Path(name).parts)>16
                or kind=='text' and (not name.endswith(('.txt','.log'))
                    or item.get('media_type') not in {None,'text/plain','application/json'})):continue
        attempts+=1;tail=kind!='result'
        limit=min(1400 if kind=='stdout' and not has_result else
            1100 if kind=='result' or failed and kind=='stderr' else
            1200 if kind=='stdout' else 400,remaining)
        observed=read(item,limit,tail)
        if observed is None:continue
        text,truncated=observed;preview=render(item,text,truncated)
        size=len(_encoded(preview))+1
        candidates.append((item,text,truncated,tail,size))
    for index,(item,text,truncated,tail,size) in enumerate(candidates):
        # Reserve serialized space for each other useful result/log. Short
        # logs consume only their actual size; a large result cannot starve
        # the final error or stdout summary of its own bounded excerpt.
        share=min(320,remaining//(len(candidates)-index))
        reserved=sum(min(candidate[4],share) for candidate in candidates[index+1:])
        available=max(0,remaining-reserved)
        preview=render(item,text,truncated)
        while size>available and text:
            length=len(text)*3//4
            text=text[-length:] if tail and length else text[:length]
            preview=render(item,text,True);size=len(_encoded(preview))+1
        if not text or size>available:continue
        previews.append(preview);remaining-=size
    return previews


def _stdout_preview(work,output_dir,outputs,*,failed=False,max_bytes=OUTPUT_PREVIEW_BYTES):
    """Result prefixes and log tails, using the shared legal-text rule."""
    def _read_item(item,limit,tail):
        rel=Path(output_dir)/item['name']
        if _preview_kind(item['name'])=='result' and not tail:
            compacted=_compact_result_preview(work,rel,item['size_bytes'],limit)
            if compacted is not None:
                return compacted
        return _read_preview(work,rel,item['size_bytes'],limit,tail=tail)
    return _output_previews(outputs,_read_item,
        lambda item,text,truncated:dict(name=item['name'],text=text,truncated=truncated),
        failed=failed,max_bytes=max_bytes)


def _failed_import_hint(previews):
    """Offer a local check from the existing log tail, without re-reading code or logs."""
    for item in previews:
        if _preview_kind(item['name']) != 'stderr':
            continue
        text = item['text']
        if not re.search(r'^(?:Import|Attribute)Error:', text, re.MULTILINE):
            continue
        frames = re.findall(r'File "([^"\n]+\.py)"', text)
        modules = [path.stem for path in map(Path, frames) if 'code' in path.parts[:-1]]
        # A long import chain can push the originating frame out of the preview.
        if re.search(r"module 'inspect' has no attribute '(?:cleandoc|signature)'", text):
            modules.append('inspect')
        for name in reversed(modules):
            if name in sys.stdlib_module_names:
                return (f'Check whether {name}.py in the script directory shadows the Python '
                        'standard library. Rename the local file if so, including unused siblings.')


def _stdout_output_space(result,*,max_bytes=2500):
    """Trim optional listing entries against the complete serialized receipt."""
    outputs=result['outputs']
    if len(_encoded(result))<=max_bytes:return
    preview_names={item['name'] for item in result.get('output_preview',[])}
    important=[item for item in outputs
        if _preview_kind(item['name'])!='text' or item['name'] in preview_names]
    ordinary=[item for item in outputs
        if _preview_kind(item['name'])=='text' and item['name'] not in preview_names]
    if not ordinary:return
    result['outputs']=important
    result['outputs_omitted_count']=len(ordinary)
    for item in ordinary:
        important.append(item)
        result['outputs_omitted_count']-=1
        if result['outputs_omitted_count']==0:result.pop('outputs_omitted_count')
        if len(_encoded(result))>max_bytes:
            important.pop()
            result['outputs_omitted_count']=result.get('outputs_omitted_count',0)+1


def _stdout_execution_facts(result):
    """Remove only a complete single-call view whose remaining facts are kept."""
    facts=result.get('execution_facts')
    if (not isinstance(facts,dict) or not isinstance(facts.get('scope'),dict)
            or facts['scope'].get('kind')!='single_call'
            or facts.get('coverage')!='accepted_scope' or facts.get('observed_calls')!=1
            or facts.get('additional_calls')!=0 or facts.get('omitted_rows')!=0
            or not isinstance(facts.get('calls'),list) or len(facts['calls'])!=1):return
    if set(facts)-{'version','scope','coverage','counts_are','observed_calls','status_counts',
            'unresolved_calls','additional_calls','omitted_rows','calls','unresolved_shown',
            'unresolved_omitted','unresolved_id_access'}:return
    if facts.get('counts_are','exact_within_accepted_scope')!='exact_within_accepted_scope':return
    row=facts['calls'][0]
    if not isinstance(row,dict) or row.get('call_id')!=result.get('call_id'):return
    if ('diagnostic' in facts or set(row)-{'call_id','status','observation_basis','scientific_result',
            'native_attempt','native_state','selected_code','public_error','returncode','navigation',
            'navigation_availability','result_access','navigation_omitted_count'}):return
    counts=facts.get('status_counts')
    if counts is not None and (not isinstance(counts,dict)
            or any(type(count) is not int or count!=(1 if key==row.get('status') else 0)
                for key,count in counts.items())
            or counts.get(row.get('status'))!=1):return
    omitted=row.get('navigation_omitted_count',0)
    if type(omitted) is not int or omitted<0:return
    code=row.get('selected_code')
    if isinstance(code,dict) and (set(code)-{'commit','entry','scope'}
            or code.get('scope','accepted selected code only')!='accepted selected code only'):return
    for key in ('native_state','returncode','native_attempt','observation_basis'):
        if key in row and key in result and row[key]!=result[key]:return
    if (isinstance(row.get('selected_code'),dict) and 'code_commit' in result
            and row['selected_code'].get('commit')!=result['code_commit']):return
    if (isinstance(code,dict) and 'code_entry' in result and code.get('entry')!=result['code_entry']
            or omitted and 'output_navigation_omitted_count' in result
                and result['output_navigation_omitted_count']!=omitted
            or row.get('scientific_result') in {'missing','invalid','unavailable'}
                and 'scientific_result_status' in result
                and result['scientific_result_status']!=row['scientific_result']):return
    from .managed_wait import _handoff_state
    status=row.get('status')
    handoff=result.get('handoff');handoff=handoff if isinstance(handoff,dict) else {}
    terminal=(handoff.get('action')=='consume_terminal'
        and handoff.get('reason')=='original_terminal_verified'
        and handoff.get('call_id',result.get('call_id'))==result.get('call_id')
        and status in {'known_success','known_failed'}
        and result.get('status') in {None,'collected',status}
        and (result.get('status')=='collected'
            or _handoff_state(result.get('state',result.get('status')))==status))
    if status in {'known_success','known_failed'} and not terminal:return
    if terminal and (facts.get('unresolved_calls',0)!=0
            or facts.get('unresolved_shown',0)!=0 or facts.get('unresolved_omitted',0)!=0):return
    if (status=='unknown' or not terminal
            and _handoff_state(result.get('state',result.get('status')))!=status):return
    navigation=row.get('navigation',{})
    if not isinstance(navigation,dict) or set(navigation)-{'result'}:return
    aliases=navigation.get('result',[])
    if not isinstance(aliases,list):return
    if aliases:
        output_dir=result.get('output_dir');outputs=result.get('outputs')
        if not isinstance(output_dir,str) or not isinstance(outputs,list):return
        paths={output_dir+'/'+item['name'] for item in outputs}
        if any(alias not in paths for alias in aliases):return
    if isinstance(row.get('public_error'),dict):
        if 'public_error' in result and result['public_error']!=row['public_error']:return
        result.setdefault('public_error',row['public_error'])
        if 'returncode' in row['public_error']:result.setdefault('returncode',row['public_error']['returncode'])
    if terminal:result.setdefault('state',status)
    for key in ('native_state','returncode','native_attempt','observation_basis'):
        if key in row:result.setdefault(key,row[key])
    if omitted:result.setdefault('output_navigation_omitted_count',omitted)
    if isinstance(row.get('selected_code'),dict):
        commit=row['selected_code'].get('commit')
        if isinstance(commit,str):result.setdefault('code_commit',commit)
        if isinstance(row['selected_code'].get('entry'),str):result.setdefault('code_entry',row['selected_code']['entry'])
    if row.get('scientific_result') in {'missing','invalid','unavailable'}:
        result.setdefault('scientific_result_status',row['scientific_result'])
    result.pop('execution_facts')


def _stdout_routine_feedback(feedback, *, consumed_soft_target=False):
    """Unknown advice, requested reviews and extra notice fields stay visible."""
    if set(feedback)-{'version','review','budget'}:return False
    review=feedback.get('review');budget=feedback.get('budget')
    if (not isinstance(review,dict) or set(review)-{'requested','enforced','reason','inflight_usage_unknown'}
            or review.get('requested') is not False or review.get('reason') is not None
            or review.get('enforced') is not False):return False
    fields={'status','observed_at','inflight_usage_unknown','shared_observed_tokens_remaining_upper_bound',
        'shared_active_seconds_remaining','current_work_observed_tokens_remaining_upper_bound',
        'current_work_active_seconds_available','target_state','reserve_state','review_request',
        'scope','notification_channel','soft_target_notice_consumed','node_soft_target'}
    soft=(consumed_soft_target and isinstance(budget,dict)
        and budget.get('soft_target_notice_consumed') is True and budget.get('target_state') in {'near','reached'})
    target=budget.get('target_state') if isinstance(budget,dict) else None
    request=(dict(requested=True,reason='target_'+target,enforced=False) if soft else
        dict(requested=False,reason=None,enforced=False))
    if (not isinstance(budget,dict) or set(budget)-fields or budget.get('status')!='observed_advice'
            or (not soft and (target!='within' or 'soft_target_notice_consumed' in budget))
            or budget.get('reserve_state')!='within' or budget.get('review_request')!=request):return False
    if 'node_soft_target' in budget:
        from .feedback import valid_node_soft_target
        if not valid_node_soft_target(budget['node_soft_target']):return False
    channel=budget.get('notification_channel')
    return (isinstance(channel,dict) and not set(channel)-{'status','mechanism','reason','limitation'}
        and (channel.get('status')=='available' and channel.get('mechanism') in {'codex_post_tool_use','pi_tool_result'}
            or channel.get('status')=='unavailable' and channel.get('reason')=='not_preflighted'))


def _stdout_result(response,directory,*,wait_facts=None,command=None):
    """A disposable Worker display, after the exact client receipt is accepted."""
    result=json.loads(json.dumps(response['result'],ensure_ascii=False,allow_nan=False))
    if command in {'query','lookup'} and 'state' in result:
        for key in ('candidate_id','evaluation_key','metric','direction','parent_candidate'):
            if result.get(key) is None:result.pop(key,None)
    result.pop('adapter_report_interpretation',None);result.pop('research_note_hint',None)
    if result.get('status')=='research_note_recorded':result.pop('interpretation',None)
    if result.get('engineering_check') in (
            dict(status='not_run',note='original_call_has_no_bound_engineering_check'),
            dict(status='unsupported',note='optional_isolated_replay_not_declared')):
        result.pop('engineering_check')
    work=_stdout_workspace(directory);outputs=_stdout_outputs(result,work)
    _stdout_execution_facts(result)
    feedback=result.get('feedback')
    if isinstance(feedback,dict):
        # Pending calls retain any wall cutoff the helper has not consumed.
        # Successful auxiliary commands have no original-call wait to bound.
        handoff=result.get('handoff');handoff=handoff if isinstance(handoff,dict) else {}
        cutoff=_research_wall_deadline(result)
        call_id=result.get('call_id')
        wall_consumed=(isinstance(call_id,str) and cutoff is not None
            and isinstance(wait_facts,dict) and wait_facts.get('wall')==dict(
                call_id=call_id,research_wall_deadline=cutoff))
        from .managed_wait import _handoff_state
        state=_handoff_state(result.get('state',result.get('status')))
        terminal=(isinstance(call_id,str) and handoff.get('call_id',call_id)==call_id
            and result.get('status') in {None,'collected',state}
            and state in {'known_success','known_failed'}
            and handoff.get('action')=='consume_terminal' and handoff.get('reason')=='original_terminal_verified')
        auxiliary=(response.get('code')==0 and cutoff is not None
            and command in {'capabilities','describe','lineage-status'}
            and not {'status','state','call_id','handoff'} & result.keys())
        candidate=dict(feedback)
        candidate.pop('qualification',None)
        if isinstance(candidate.get('review'),dict):
            candidate['review']=dict(candidate['review'])
            if terminal or wall_consumed or auxiliary:candidate['review'].pop('research_wall_deadline',None)
        feedback.pop('qualification',None)
        if isinstance(feedback.get('review'),dict):feedback['review'].pop('research_wall_deadline',None)
        if _stdout_routine_feedback(candidate,consumed_soft_target=True):result.pop('feedback')
    handoff=result.get('handoff')
    if isinstance(handoff,dict):
        routine={
            ('poll_original','same_turn_wait'):
                'Query the original call with exp query --call-id '+str(result.get('call_id',''))+'. Never rerun.',
            ('return_control','host_wait_authorized'):
                'Return scientific JSON with the pending call and limitations; the host waits.',
        }
        instruction=routine.get((handoff.get('action'),handoff.get('reason')))
        if instruction is not None:handoff['instruction']=instruction
        if outputs is not None and handoff.get('action')=='consume_terminal':
            from .managed_wait import _handoff_state
            returncode=result.get('returncode')
            failed=(_handoff_state(result.get('state',result.get('status')))=='known_failed'
                or type(returncode) is int and returncode!=0)
            preview_bytes=FAILED_OUTPUT_PREVIEW_BYTES if failed else OUTPUT_PREVIEW_BYTES
            previews=_stdout_preview(work,result['output_dir'],outputs,
                failed=failed,max_bytes=preview_bytes)
            if previews:result['output_preview']=previews
            if failed:
                hint = _failed_import_hint(previews)
                if hint:
                    result['import_hint'] = hint
        if (handoff.get('action'),handoff.get('reason'))==('consume_terminal','original_terminal_verified'):
            navigation=('See output_preview and output_dir.'
                if result.get('output_preview') and result.get('output_dir') else
                'See the listed files under output_dir.'
                if result.get('output_dir') else
                'See the listed output paths.'
                if result.get('outputs') else 'Original call complete.')
            handoff['instruction']=navigation
        if outputs is not None and handoff.get('action')=='consume_terminal':
            _stdout_output_space(result,max_bytes=2500+preview_bytes-OUTPUT_PREVIEW_BYTES)
    return result


def main(argv=None):
    arguments=list(sys.argv[1:] if argv is None else argv)
    scientific=[];wait_facts={}
    from . import experiments as e
    try:
        if len(arguments)<2 or arguments[0]!='--submission-directory':
            raise e.CallerError('Use exp help from the assigned task; the tool selects its own submission directory.')
        # New launchers delimit the fixed private prefix. Never consume an
        # opt-in flag from the Worker's scientific argv. Historical launchers
        # retain only their existing --same-turn-wait marker.
        prefix_end=2
        while arguments[prefix_end:prefix_end+1] and (arguments[prefix_end] in {
                '--same-turn-wait','--allow-early-receipt'}
                or arguments[prefix_end].startswith('--rpc-timeout-seconds=')):
            prefix_end+=1
        delimited=arguments[prefix_end:prefix_end+1]==['--']
        if delimited:
            prefix=arguments[2:prefix_end]
            keys=[item.partition('=')[0] for item in prefix]
            if len(keys)!=len(set(keys)):
                raise e.CallerError('Ordinary fixed helper prefix required.')
            same_turn_wait='--same-turn-wait' in prefix
            allow_early_receipt='--allow-early-receipt' in prefix
            rpc_timeout=WAIT_SECONDS
            for item in prefix:
                if item.startswith('--rpc-timeout-seconds='):
                    value=item.partition('=')[2]
                    if re.fullmatch(r'[1-9][0-9]*',value) is None:
                        raise e.CallerError('The fixed helper transport timeout requires a positive integer.')
                    rpc_timeout=int(value)
            scientific_start=prefix_end+1
        else:
            same_turn_wait=arguments[2:3]==['--same-turn-wait']
            allow_early_receipt=False
            rpc_timeout=WAIT_SECONDS
            scientific_start=3 if same_turn_wait else 2
        scientific,wait_seconds=_client_options(arguments[scientific_start:])
        if wait_seconds is not None and not allow_early_receipt:
            raise e.CallerError('--wait-seconds requires an explicitly enabled early-receipt trial.')
        control=scientific[:scientific.index('--')] if '--' in scientific else scientific
        if not scientific or scientific[0] in {'help','--help','-h'} or '--help' in control or '-h' in control:
            command=(scientific[1] if scientific and scientific[0]=='help' and len(scientific)==2 else
                scientific[0] if scientific and scientific[0] in COMMANDS else None)
            if command=='resume':
                response=dict(code=0,result=dict(status='help',usage='exp resume [--submission-ref Snnn]'+(
                    ' [--wait-seconds 0..300]' if allow_early_receipt else ''),
                    note='Recover the exact original submission response without replay. Without a reference, use the exact current submit.json slot; it is published before execution even if the helper dies before a reply.'))
            else:response=dict(code=0,result=e.cli_help(command))
            response['result']['helper_wait']=(
                'The helper waits for the exact original call to reach a terminal state on safely queryable paths. '
                'It returns when reconciliation, cancellation, an enforced review, the research wall deadline, '
                'or another real execution boundary requires control. Never repeat exp run.')
            if allow_early_receipt:
                response['result']['helper_wait']+=(
                    f' This trial permits an explicit --wait-seconds limit from 0 through {int(MAX_CLIENT_WAIT_SECONDS)}; '
                    f'0 skips polling with a {int(CLIENT_RECEIPT_SECONDS)}-second early-receipt window. '
                    'Without that explicit option the helper still waits for terminal. '
                    'Follow an early receipt by original call ID or exact submission reference.')
            if command is None:response['result']['helper_recovery']='exp resume [--submission-ref Snnn]'
        else:
            response=client(arguments[1],scientific,wait_seconds=wait_seconds,same_turn_wait=same_turn_wait,
                allow_early_receipt=allow_early_receipt,rpc_timeout=rpc_timeout,wait_facts=wait_facts)
    except e.CallerError as error:response=dict(code=2,result=e.caller_feedback(error))
    except _SubmissionSlotBusy as error:
        response=_unknown(reason='original_submission_slot_blocked',note=str(error))
        if error.blocking_submission_ref is not None:
            response['result']['blocking_submission_ref']=error.blocking_submission_ref
    except (OSError,ValueError) as error:
        from scidiscovery.plugin_runtime.diagnostics import redact,exception_facts
        # The thin client has no host configuration. Reuse the existing pure
        # path/credential redaction without resolving private task bindings.
        cause=(exception_facts(error,layer='execution_bridge',action='client',safe_only=True)['causes'][0]['message']
            if isinstance(error,OSError) else str(error))
        note=redact(f'{type(error).__name__}: {cause}')[:2048]
        response=dict(code=3,result=dict(status='unknown',
            note=note+'. Preserve the original submission reference; reconcile its response and original call without replay.',
            public_error=dict(code=type(error).__name__,diagnostic=note)))
    if (scientific[:1]!=['note'] and response['result'].get('status') in {'unknown','integrity_error','caller_error'}
            and not isinstance(response['result'].get('handoff'),dict)):
        from . import managed_wait
        response['result']['handoff']=managed_wait.handoff(None,response['result'],'run')
    result=_stdout_result(response,arguments[1] if len(arguments)>1 else None,wait_facts=wait_facts,
        command=scientific[0] if scientific else None)
    print(json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')))
    return response['code']


def _request_consumption(arguments):
    """Interpret the current request without resolving any scientific paths."""
    from . import experiments as e
    if (not isinstance(arguments,list) or not arguments
            or any(not isinstance(arg,str) or '\x00' in arg for arg in arguments)
            or arguments[0] not in COMMANDS):
        raise e.CallerError('Choose an existing scientific command with exp help.')
    parser,_=e._cli_parser(configuration=False)
    try:return parser.parse_args(arguments)
    except SystemExit:raise e.CallerError('Check required options with exp help <command>.') from None


if __name__=='__main__':raise SystemExit(main())
