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
import tempfile
import time
from types import SimpleNamespace
import sys
import threading
import traceback
import uuid

from .experiment_client import DEFAULT_RPC_TIMEOUT_SECONDS as WAIT_SECONDS

MAX_BYTES = 256_000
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
PATH_OPTIONS = frozenset({'--script','--payload','--experiment-dir','--implementation',
    '--scientific-files','--output','--research','--note-file','--to'})
VALUE_OPTIONS = PATH_OPTIONS | {'--start','--key','--parent-plan','--change-intent','--mechanism','--call-id',
    '--note-id','--supersedes','--timeout-seconds','--register','--retain','--candidate-label','--candidate-metric','--metric',
    '--declare','--revise','--merge','--from','--retire','--resume','--question','--criterion',
    '--artifact','--label','--source','--kind','--text','--ref','--applicability','--action'}
FLAG_OPTIONS = frozenset({'--metadata','--new-plan','--exploration'})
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


def _arguments(arguments, work, config=None):
    from .experiments import CallerError,research_file_argument,_research_path_error,_observe_fetch_destination
    if (not isinstance(arguments,list) or not arguments
            or any(not isinstance(arg,str) or '\x00' in arg for arg in arguments)
            or arguments[0] not in COMMANDS):
        raise CallerError('Choose an existing scientific command with exp help.')
    result=[arguments[0]];index=1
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
            try:resolved=path.resolve()
            except OSError as error:
                if option=='--research':_research_path_error(error)
                raise
            if (resolved!=path or not path.is_relative_to(work)
                    or path==work):
                raise CallerError('Use an ordinary scientific file inside the assigned task workspace; do not use links or parent directories.')
            if option=='--to':
                path=_observe_fetch_destination(work,path)
            if option not in {'--output','--to'}:
                try:
                    if option=='--experiment-dir':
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
                        experiment_client.input_reference(config,path)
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


def _publish(path, data):
    if len(data)>MAX_BYTES:raise ValueError('Execution message exceeds its declared bound')
    path=Path(path)
    if path.resolve()!=path:raise ValueError('Exact ordinary response path required')
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,prefix='.submission-',delete=False) as stream:
            temporary=Path(stream.name);stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
        parent=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(parent)
        finally:os.close(parent)
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)


def _encoded(value):
    return (json.dumps(value,ensure_ascii=False,allow_nan=False)+'\n').encode()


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


def _operation_claim_binding(binding,original,submission_ref):
    """Bind the owner-loaded original claim, independently of today's attempt."""
    return dict(step=binding['step'],attempt=binding['attempt'],
        submission_ref=submission_ref,original=original)


def _save_note_ack(server,submission_ref,arguments,result,*,binding):
    from . import contracts as c
    response=dict(code=0,result=result)
    value=dict(binding=binding,response=response,
        notes=_note_evidence(server.configuration,arguments,response))
    path=server.claims/submission_ref/'note-publication.json'
    if path.exists():
        if c.read(c.regular(path))!=value:raise ValueError('Original authored note acknowledgement changed')
    else:c.write(path,value)
    path.chmod(0o400)


def _recover_note_ack(server,submission_ref,arguments,*,binding):
    from . import contracts as c, research_notes
    purpose=_request_consumption(arguments)
    path=server.claims/submission_ref/'note-publication.json'
    if path.exists():
        value=c.read(c.regular(path))
        if set(value)!={'binding','response','notes'} or value['binding']!=binding:
            raise ValueError('Original authored note publication changed')
        _verify_note_evidence(server.configuration,value['notes'],purpose=purpose,result=value['response']['result'])
        research_notes.refresh_navigation(server.configuration,note_id=purpose.note_id)
        return value['response']
    result=research_notes.recover(server.configuration,note_id=purpose.note_id,
        call_id=purpose.call_id,binding=binding)
    if result is None:return None
    _save_note_ack(server,submission_ref,arguments,result,binding=binding)
    return dict(code=0,result=result)


def _execute(server, arguments, *, submission_ref=None, claim_binding=None):
    from . import experiments as e
    config=_configuration(server)
    if arguments[:1]==['resume']:
        return _recover_submission(server,arguments)
    arguments=_arguments(arguments,server.work,config)
    if submission_ref is not None and arguments[:1]==['note'] and not isinstance(claim_binding,dict):
        raise e.IntegrityError('Claimed authored note requires its explicit original claim binding')
    from . import contracts as c,experiment_client,budget,budget_limits
    shared_deadline=_bridge_deadline(experiment_client.root_for_configuration(config),config)
    operation_seconds=(e.collection_operation_seconds(config)
        if arguments[:1] in (['collect'],['reconcile']) else config['max_seconds'])
    deadline=budget_limits.minimum(shared_deadline,
        time.clock_gettime(time.CLOCK_BOOTTIME)+operation_seconds+8)
    c.write(server.record/'bridge-operation.json',dict(boot_id=budget.clock_stamp()['boot_id'],deadline_boottime=deadline))
    if server.stop.is_set():return _unknown(note='The original task submission lifetime ended before command dispatch. '
        'No command response was acquired; inspect the original submission and reconcile any original call without replay.')
    out=io.StringIO();err=io.StringIO()
    def trusted_launch(body,accepted,command,cwd):
        expected={key:value for key,value in config.items() if key!='execution_interface'}
        if (body!=expected or accepted.get('scope')!=config['scope']
                or accepted.get('native_attempt')!=config.get('native_attempt')
                or accepted.get('interface')!=config['execution_interface']
                or accepted.get('config_record')!=config['execution_interface']['config_record']
                or e.Records(config).accepted(accepted['call_id'])!=accepted):
            raise e.IntegrityError('Scientific process differs from its accepted frozen configuration')
        _configuration(server)
        if server.stop.is_set():raise e.IntegrityError('Original task submission lifetime ended')
        if not accepted.get('execution_authority'):
            # Retain the local call's finite max_seconds and existing wait(5)
            # plus group-cleanup(3) grace within the frozen shared permission.
            c.write(server.record/'bridge-operation.json',dict(boot_id=budget.clock_stamp()['boot_id'],
                deadline_boottime=budget_limits.minimum(shared_deadline,
                    time.clock_gettime(time.CLOCK_BOOTTIME)+config['max_seconds']+8)))
        return server.launch(config,accepted,command,cwd)
    trusted_launch.check_available=getattr(server.launch,'check_available',lambda:None)
    token=_LOCAL_LAUNCH.set(trusted_launch)
    diagnostics=[];reported={};receipts=[]
    def retain_receipt(command,path):
        receipts.append(dict(command=command,original=e.proof(path)))
    def report(error):
        if id(error) in reported:return
        # Retain only this operation's actual objects, preventing ID reuse from
        # merging two distinct exceptions before the invocation completes.
        reported[id(error)]=error
        if submission_ref is None:return
        diagnostic=_publish_diagnostic(server,error,submission_ref)
        if diagnostic is not None:diagnostics.append(diagnostic)
    try:
        reporting=(e.diagnostic_reporter(report,clean=server.diagnostic_clean)
            if submission_ref is not None else nullcontext())
        from . import research_notes
        note_publication=(research_notes.publication_request(
            claim_binding,
            lambda result:_save_note_ack(server,submission_ref,arguments,result,binding=claim_binding))
            if submission_ref is not None and arguments[:1]==['note'] else nullcontext())
        fetch_request=(e.fetch_claim(claim_binding)
            if claim_binding is not None and arguments[:1]==['fetch'] else nullcontext())
        metadata_request=(e.metadata_claim(claim_binding)
            if claim_binding is not None and arguments[0] in {'memo','register','research-declare'} else nullcontext())
        with _environment(server.environment),redirect_stdout(out),redirect_stderr(err),reporting,note_publication,fetch_request,metadata_request,e.operation_receipt_reporter(retain_receipt):
            try:code=e.main(['--config',str(server.config_path),*arguments])
            except SystemExit:raise ValueError('Scientific execution command options are invalid') from None
    finally:_LOCAL_LAUNCH.reset(token)
    result=json.loads(out.getvalue())
    if diagnostics:
        result=dict(result,diagnostic=diagnostics[-1],
            **(dict(related_diagnostics=diagnostics[:-1]) if len(diagnostics)>1 else {}))
    return dict(code=code,result=result,**(dict(operation_receipts=receipts) if receipts else {}))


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


def _verify_calls(config, calls, *, arguments=None, response=None, notes=(), receipts=None, external_bindings=None, receipt_version=2):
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
        if (isinstance(recorded,str) and e.ID.fullmatch(recorded) and recorded not in {'.','..'}
                and (requested==recorded or re.fullmatch(r'C\d{1,6}',requested) is not None)):
            purpose.call_id=recorded
        elif re.fullmatch(r'C\d{1,6}',requested) is not None and len(calls)==1 and isinstance(calls[0].get('call_id'),str):
            purpose.call_id=calls[0]['call_id']
        else:
            purpose.call_id=e.resolve_call_id(e.Records(config),purpose.call_id)
        if not any(call.get('call_id')==purpose.call_id for call in calls):
            raise e.IntegrityError('Cached collection lost its exact original call acknowledgement')
    fields=('path','size_bytes','file_stat')
    def bound(item):
        if not isinstance(item,dict) or not isinstance(item.get('path'),str):
            raise e.IntegrityError('Cached submission original reference is invalid')
        reference={key:item[key] for key in fields if key in item}
        try:
            current=e.proof(reference['path'])
        except (OSError,ValueError) as error:
            raise e.IntegrityError('Cached submission original is unavailable') from error
        if any(current.get(key)!=saved for key,saved in reference.items()):
            raise e.IntegrityError('Cached submission original changed')
    metadata_receipt=False
    if receipts is not None:
        command=arguments[0] if isinstance(arguments,list) and arguments else None
        succeeded={'register':'registered','memo':'memo_recorded','fetch':'fetched'}
        if receipt_version>=2:
            succeeded['research-declare']='research_declared'
            if config.get('worker_view_version')==1:succeeded['compile']='compiled'
        if command=='resume':
            command=next((key for key,value in succeeded.items() if result.get('status')==value),None)
        expected=command in succeeded and result.get('status')==succeeded[command]
        if not isinstance(receipts,list) or len(receipts)!=(1 if expected else 0):
            raise e.IntegrityError('Cached submission lost its operation receipt')
        for receipt in receipts:
            if (not isinstance(receipt,dict) or set(receipt)!={'command','original'}
                    or receipt['command']!=command or not isinstance(receipt['original'],dict)
                    or set(receipt['original'])!={'path','size_bytes','file_stat'}):
                raise e.IntegrityError('Cached submission operation receipt binding changed')
            bound(receipt['original'])
            if command=='compile':
                try:
                    compiled=json.loads(e.read(receipt['original']['path']))
                except (OSError,ValueError) as error:
                    raise e.IntegrityError('Cached compilation lost its immutable package') from error
                if (not isinstance(compiled,dict) or set(compiled)!={'package','client','public'}
                        or any(not isinstance(value,dict)
                            or not isinstance(value.get('path'),str)
                            or type(value.get('size_bytes')) is not int or value['size_bytes']<0
                            or ('file_stat' in value and (type(value['file_stat']) is not list
                                or len(value['file_stat'])!=4
                                or any(type(part) is not int for part in value['file_stat'])))
                            for value in compiled.values())):
                    raise e.IntegrityError('Cached compilation lost its immutable package')
                for original in compiled.values():bound(original)
        metadata_receipt=expected
    complete=True
    for call in calls:
        records=e.Records(config);directory=records.directory(call['call_id'])
        current=_call_evidence(config,call['call_id'])
        if set(call)!=set(current) or any(value is not None and (
                not isinstance(value,dict) and current[key]!=value or isinstance(value,dict)
                and (not isinstance(current[key],dict)
                    or any(current[key].get(field)!=saved for field,saved in value.items())))
                for key,value in call.items()):
            raise e.IntegrityError('Cached submission original call changed')
        accepted=records.accepted(call['call_id']);selected=[];source_controls=()
        if external_bindings is not None:
            external_bindings[call['call_id']]=records.external(call['call_id'])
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
                # Bind only outputs returned in this bounded cached response.
                # Reading a cache never reruns the frozen public projection.
                # Standalone collect returns the adapter's original descriptors;
                # mounted task views return the scientific projection instead.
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
                if item['path'] in controls or reference not in science:bound(item)
            if accepted.get('execution_authority') is not None:bound(accepted['execution_authority'])
            if isinstance(accepted.get('tcad'),dict):
                for key in ('prepared_ref','authority'):
                    item=accepted['tcad'].get(key)
                    if isinstance(item,dict) and 'path' in item:bound(item)
            if external_bindings is None and (directory/'submission.json').exists():records.external(call['call_id'])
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
                bound(matches[0])
        if call['observation'] is None and call['retirement'] is None:complete=False
    if note_request:
        if result.get('status')=='research_note_recorded':
            _verify_note_evidence(config,notes,purpose=purpose,result=result)
        # A note-only response never inherits the referenced call's wait state.
        return True
    # A proven metadata publication is complete independently of the state of
    # any experiment it references. It conveys no execution observation.
    return complete or metadata_receipt


def _claim_receipts(binding,outcome):
    """Old frozen claims keep their shape; versioned claims cannot drop proofs."""
    from . import experiments as e
    if 'proof_version' not in binding:return None
    if type(binding['proof_version']) is not int or binding['proof_version'] not in {1,2} or not isinstance(outcome.get('receipts'),list):
        raise e.IntegrityError('Submission original operation receipts are missing')
    return outcome['receipts']


def _claim_receipt_version(binding,outcome):
    """A resumed legacy result retains its original proof requirements."""
    from . import experiments as e
    version=outcome.get('receipt_version',binding.get('proof_version',1))
    if type(version) is not int or version not in {1,2} or version>binding.get('proof_version',1):
        raise e.IntegrityError('Submission original receipt version changed')
    return version


def _validate_binding(binding, claim, *, step, attempt=None, configuration=None, exact_config=False,
        require_native_attempt=False, message='Submission original binding differs'):
    from . import experiments as e
    if (not isinstance(binding,dict)
            or set(binding)-{'proof_version','submission_seq'}!={'step','attempt','configuration','retained_at_start','submission'}
            or type(binding.get('step')) is not int or binding['step']!=step
            or type(binding['attempt']) is not int or binding['attempt']<0
            or (attempt is not None and binding['attempt']!=attempt)
            or not isinstance(binding['configuration'],dict)
            or not isinstance(binding['submission'],dict) or not binding['submission']):
        raise e.IntegrityError(message)
    if 'submission_seq' in binding and (type(binding['submission_seq']) is not int or binding['submission_seq']<1):
        raise e.IntegrityError(message)
    if configuration is not None:
        if exact_config:
            if binding['configuration']!=configuration:
                raise e.IntegrityError(message)
        elif (binding['configuration'].get('scope')!=configuration['scope']
                or binding['configuration'].get('record_dir')!=configuration.get('record_dir')):
            raise e.IntegrityError(message)
    if require_native_attempt:
        native=binding['configuration'].get('native_attempt')
        if not isinstance(native,dict) or native.get('number')!=binding['attempt']:
            raise e.IntegrityError(message)
    submit_proof=e.proof(claim/'submit.json')
    if any(submit_proof.get(key)!=value for key,value in binding['submission'].items()):
        raise e.IntegrityError(message)
    return binding


def _next_submission_seq(server):
    from . import contracts as c
    claims=server.claims;attempt=server.client['attempt']
    state=getattr(server,'_submission_seq_state',None)
    if state is None or state[0]!=claims or state[1]!=attempt:
        highest=0
        try:entries=list(claims.iterdir())
        except OSError:entries=[]
        for entry in entries:
            if not SUBMISSION_REF.fullmatch(entry.name):continue
            try:
                if entry.is_symlink() or not entry.is_dir():continue
                binding_path=entry/'binding.json'
                if binding_path.is_symlink() or not binding_path.is_file():continue
                binding=c.read(c.regular(binding_path))
            except (OSError,ValueError):continue
            if (isinstance(binding,dict)
                    and type(binding.get('attempt')) is int and binding['attempt']==attempt
                    and type(binding.get('submission_seq')) is int and binding['submission_seq']>=1):
                highest=max(highest,binding['submission_seq'])
        seq=highest
    else:
        seq=state[2]
    seq+=1
    server._submission_seq_state=(claims,attempt,seq)
    return seq


def _recover_operation_proof(configuration, claim, binding, binding_path, reference, arguments, *, same_attempt, read_only):
    """Recover a committed fetch or metadata publication for one exact bridge claim."""
    from . import contracts as c, experiments as e
    if (not isinstance(arguments,list) or not arguments or not isinstance(arguments[0],str)
            or binding.get('proof_version') not in {1,2}):
        return None
    command=arguments[0]
    if command not in {'fetch','memo','register','research-declare'}:
        return None
    original_claim=_operation_claim_binding(binding,e.proof(binding_path),reference)
    if command=='fetch':
        try:purpose=_request_consumption(arguments)
        except e.CallerError:return None
        recovered=e.recover_container_fetch(configuration,purpose.source,purpose.to,
            binding=original_claim,allow_publish=(same_attempt and not read_only),read_only=read_only)
        if recovered is None:return None
        result,path=recovered
        ready_path=e._fetch_ready_path(e.Records(configuration),original_claim)
        try:regular_ready=c.regular(ready_path)
        except (OSError,ValueError) as error:
            raise e.IntegrityError('Fetch ready original must be an ordinary original') from error
        orig_stamp=max(binding_path.stat().st_mtime_ns,regular_ready.stat().st_mtime_ns)
        return dict(command='fetch',result=result,path=path,
            receipts=[dict(command='fetch',original=e.proof(path))] if not read_only else [],
            receipt_version=binding['proof_version'],orig_stamp=orig_stamp)
    pub_path=claim/'metadata-publication.json'
    try:pub_path.lstat()
    except FileNotFoundError:return None
    try:regular_pub=c.regular(pub_path)
    except (OSError,ValueError) as error:
        raise e.IntegrityError('Metadata publication must be an ordinary original') from error
    recovered=e.recover_metadata_publication(configuration,binding=original_claim,command=command,
        allow_repair=(same_attempt and not read_only),read_only=read_only)
    if recovered is None:return None
    result,original=recovered
    orig_stamp=max(original.stat().st_mtime_ns,regular_pub.stat().st_mtime_ns)
    emit_receipt=not (command=='research-declare' and binding['proof_version']<2)
    return dict(command=command,result=result,path=original,
        receipts=[dict(command=command,original=e.proof(original))] if (emit_receipt and not read_only) else [],
        receipt_version=binding['proof_version'],orig_stamp=orig_stamp)


def _verify_recovered_outcome(configuration, claim, binding, request, saved, *,
        expected_code, expected_result, expected_receipts, expected_receipt_version,
        expected_call_ids=None, message='Submission recovery outcome changed'):
    """Validate a retained recovered-outcome.json monotonically against live originals."""
    from . import experiments as e
    if (not isinstance(saved,dict)
            or set(saved)-{'receipt_version'}!={'submission','original_response','code','result','calls','receipts'}
            or not isinstance(saved.get('submission'),dict)
            or not isinstance(saved.get('original_response'),dict)
            or saved['submission']!=e.proof(claim/'binding.json')
            or saved['original_response']!=e.proof(claim/'response.json')
            or type(saved.get('code')) is not int or saved['code']!=expected_code
            or not isinstance(saved.get('result'),dict) or saved['result']!=expected_result
            or not isinstance(saved.get('receipts'),list)
            or not isinstance(saved.get('calls'),list)
            or any(not isinstance(item,dict) or not isinstance(item.get('call_id'),str)
                or not e.ID.fullmatch(item['call_id']) or item['call_id'] in {'.','..'}
                for item in saved['calls'])):
        raise e.IntegrityError(message)
    rec_version=_claim_receipt_version(binding,saved)
    if expected_receipt_version is not None:
        if (rec_version!=expected_receipt_version
                or ('receipt_version' in saved)!=(expected_receipt_version!=binding.get('proof_version',1))):
            raise e.IntegrityError(message)
    if expected_receipts is not None and saved['receipts']!=expected_receipts:
        raise e.IntegrityError(message)
    if expected_call_ids is not None and [item['call_id'] for item in saved['calls']]!=expected_call_ids:
        raise e.IntegrityError(message)
    try:
        complete=_verify_calls(configuration,saved['calls'],arguments=request['arguments'],
            response=dict(code=saved['code'],result=saved['result']),notes=(),
            receipts=saved['receipts'],receipt_version=rec_version)
    except OSError as error:
        raise e.IntegrityError(message) from error
    if not complete:
        raise e.IntegrityError(message)
    return saved


def _verify_sealed_v1_research_declare(configuration, claim, binding, binding_path, reference,
        arguments, response, expected, *, verified_receipts, receipt_version, complete,
        same_attempt, read_only):
    """Verify a sealed proof_version=1 research-declare against its committed original when tracked."""
    from . import experiments as e
    if not (not verified_receipts and not expected['calls'] and complete and receipt_version<2
            and isinstance(arguments,list) and arguments[:1]==['research-declare']
            and isinstance(response,dict) and isinstance(response.get('result'),dict)
            and response['result'].get('status')=='research_declared'):
        return None
    pub_path=claim/'metadata-publication.json'
    try:pub_path.lstat()
    except FileNotFoundError:return None
    recovered=_recover_operation_proof(configuration,claim,binding,binding_path,
        reference,arguments,same_attempt=same_attempt,read_only=read_only)
    if recovered is None or recovered['result']!=response['result']:
        raise e.IntegrityError('Sealed v1 research declaration lost its original')
    return recovered


def _record_recovery_outcome(server, claim, binding, request, recovered, *, same_attempt):
    """Verify and retain a recovered outcome without mutating the original error response."""
    from . import contracts as c, experiments as e
    recovered_path=claim/'recovered-outcome.json'
    if recovered_path.is_symlink():
        raise e.IntegrityError('Submission recovery outcome must be an ordinary original')
    receipts=list(recovered.get('operation_receipts',[]))
    receipt_version=recovered.get('operation_receipt_version',binding.get('proof_version',1))
    sealed_result=dict(recovered['result'])
    sealed_result.pop('recovery',None)
    sealed_result.pop('submission_ref',None)
    sealed=dict(code=recovered['code'],result=sealed_result)
    calls=_response_calls(server,request,sealed,{path.name for path in e.Records(server.configuration).calls()})
    if recovered_path.exists():
        try:saved=c.read(c.regular(recovered_path))
        except (OSError,ValueError) as error:
            raise e.IntegrityError('Submission recovery outcome changed') from error
        _verify_recovered_outcome(server.configuration,claim,binding,request,saved,
            expected_code=recovered['code'],expected_result=sealed_result,
            expected_receipts=receipts,expected_receipt_version=receipt_version,
            expected_call_ids=[item['call_id'] for item in calls])
        return
    complete=_verify_calls(server.configuration,calls,arguments=request['arguments'],response=sealed,notes=(),
        receipts=receipts,receipt_version=receipt_version)
    if not complete:
        raise e.IntegrityError('Submission recovery outcome is incomplete')
    if same_attempt:
        record=dict(submission=e.proof(claim/'binding.json'),original_response=e.proof(claim/'response.json'),
            code=recovered['code'],result=sealed_result,calls=calls,receipts=receipts,
            **(dict(receipt_version=receipt_version) if receipt_version!=binding.get('proof_version',1) else {}))
        c.write(recovered_path,record)


def _recover_submission(server,arguments):
    """Recover only one exact claimed response; never repeat its operation."""
    from . import contracts as c,experiments as e,experiment_client
    if (len(arguments)!=3 or arguments[1]!='--submission-ref'
            or not SUBMISSION_REF.fullmatch(arguments[2])):
        raise e.CallerError('Use exp resume --submission-ref Snnn to recover that exact original submission.')
    reference=arguments[2];claim=server.claims/reference
    try:mode=claim.lstat().st_mode
    except FileNotFoundError:
        raise e.CallerError('The requested submission reference has no original claim.',
            error='submission_claim_missing') from None
    if not stat.S_ISDIR(mode):raise e.IntegrityError('Recovered submission claim namespace changed')
    def incomplete():
        response=_unknown(reason='original_submission_incomplete',note='This exact submission claim has no sealed original response yet. '
            'Wait for or reconcile this same submission; never repeat its operation.')
        response['result']['submission_ref']=reference
        return response
    try:
        request=_submission(_read_file(claim/'submit.json'))
        binding_path=claim/'binding.json'
        binding_path.lstat()  # Clean absence is partial; existing aliases still fail regular validation.
        binding=c.read(c.regular(binding_path))
    except FileNotFoundError:return incomplete()
    if request['submission_ref']!=reference:
        raise e.IntegrityError('Recovered submission differs from its original task and attempt')
    _validate_binding(binding,claim,step=server.client['step'],configuration=server.configuration,
        require_native_attempt=True,message='Recovered submission differs from its original task and attempt')
    same_attempt=(binding['attempt']==server.client['attempt']
        and binding['configuration']==server.configuration)
    def recover_operation():
        recovered=_recover_operation_proof(server.configuration,claim,binding,binding_path,
            reference,request['arguments'],same_attempt=same_attempt,read_only=False)
        if recovered is None:return None
        return dict(code=0,result=dict(recovered['result'],submission_ref=reference,recovery=dict(
            submission_ref=reference,attempt=binding['attempt'],current_attempt_match=same_attempt,
            original_call_bound=False,same_turn_wait=False)),
            operation_receipts=recovered['receipts'],
            operation_receipt_version=recovered['receipt_version'])

    response_path=claim/'response.json';outcome=claim/'outcome.json'
    if outcome.is_symlink() or response_path.is_symlink():
        raise e.IntegrityError('Recovered submission original must be an ordinary original')
    if not outcome.exists():
        return recover_operation() or incomplete()
    if not response_path.exists():
        if isinstance(request['arguments'],list) and request['arguments'][:1]==['fetch']:
            raise e.IntegrityError('Sealed fetch outcome lost its original response')
        return incomplete()
    expected=c.read(c.regular(outcome));response=json.loads(_read_file(response_path))
    if (not isinstance(expected,dict) or set(expected)-{'notes','receipts','receipt_version'}!={'submission','response','calls'}
            or any(e.proof(claim/'binding.json').get(key)!=value for key,value in expected['submission'].items())
            or any(e.proof(response_path).get(key)!=value for key,value in expected['response'].items())
            or not isinstance(expected['calls'],list)
            or set(response)!={'submission_ref','request','code','result'}
            or response['submission_ref']!=reference or response['request']!=request):
        raise e.IntegrityError('Recovered submission original acknowledgement changed')
    external_bindings={}
    verified_receipts=_claim_receipts(binding,expected)
    receipt_version=_claim_receipt_version(binding,expected)
    complete=_verify_calls(server.configuration,expected['calls'],arguments=request['arguments'],
        response=response,notes=expected.get('notes',()),receipts=verified_receipts,external_bindings=external_bindings,
        receipt_version=receipt_version)
    if response['result'].get('status') in {'unknown','integrity_error'}:
        recovered=recover_operation()
        if recovered is not None:
            _record_recovery_outcome(server,claim,binding,request,recovered,same_attempt=same_attempt)
            return recovered
    v1_research=_verify_sealed_v1_research_declare(server.configuration,claim,binding,binding_path,
        reference,request['arguments'],response,expected,verified_receipts=verified_receipts,
        receipt_version=receipt_version,complete=complete,same_attempt=same_attempt,
        read_only=not same_attempt)
    v1_research_receipt=([dict(command='research-declare',original=e.proof(v1_research['path']))]
        if v1_research is not None else None)
    # A sealed memo or file import is a historical fact without a pending
    # experiment. Across attempts keep the result and the originating attempt.
    metadata_receipt=(bool(v1_research_receipt) or bool(verified_receipts) and complete
        and verified_receipts[0]['command'] in {'memo','fetch','register','research-declare','compile'})
    original_attempt=binding['attempt']
    if request['arguments'][:1]==['resume']:
        prior=response['result'].get('recovery')
        if prior is None and not metadata_receipt:
            # An unanswered or rejected lookup has no original attempt to lend.
            same_attempt=False
        else:
            if (not isinstance(prior,dict) or type(prior.get('attempt')) is not int
                    or not 0<=prior['attempt']<=original_attempt or type(prior.get('current_attempt_match')) is not bool):
                raise e.IntegrityError('Resumed submission lost its originating attempt')
            original_attempt=prior['attempt']
            same_attempt=same_attempt and prior['current_attempt_match'] and original_attempt==server.client['attempt']
    if not complete or (not same_attempt and not metadata_receipt):
        response=_pending_cache(response,expected['calls'])
    call_id=response['result'].get('call_id')
    original_bound=(not metadata_receipt and isinstance(call_id,str)
        and external_bindings.get(call_id) is not None)
    same_turn=(same_attempt and original_bound
        and experiment_client.supports_same_turn_wait(binding['configuration']['execution_interface']))
    result=dict(response['result'],submission_ref=reference,
        recovery=dict(submission_ref=reference,attempt=original_attempt,
            current_attempt_match=same_attempt,
            original_call_bound=original_bound,same_turn_wait=same_turn))
    if metadata_receipt:result.pop('handoff',None)
    queryable=(same_attempt and original_bound
        and binding['configuration']['execution_interface'].get('capabilities',{}).get('query') is True)
    if queryable and not complete:
        result['handoff']=dict(action='poll_original',reason='same_attempt_original_bound',
            call_id=call_id,**(dict(same_turn_wait=True) if same_turn else {}),
            instruction='This cached receipt does not establish the current execution state. '
                'Query only this verified same-attempt original call to obtain a current observation; never resubmit.')
    if not same_attempt and not metadata_receipt:
        result['handoff']=dict(action='reconcile_or_stop',reason='original_attempt_reconciliation_required',
            instruction='This receipt belongs to another original native attempt. Use explicit reconcile for its exact call_id under the current task permissions before further operations; this receipt grants no current execution authority. Never repeat the submission.',
            **(dict(call_id=result['call_id']) if isinstance(result.get('call_id'),str) else {}))
    if v1_research_receipt:
        receipts=v1_research_receipt;returned_receipt_version=2
    else:
        receipts=expected.get('receipts',[]) if result.get('status') in {'registered','memo_recorded','fetched','research_declared','compiled'} else []
        returned_receipt_version=receipt_version
    return dict(code=response['code'],result=result,operation_receipt_version=returned_receipt_version,
        **(dict(operation_receipts=receipts) if receipts else {}))


def _pending_cache(response,calls):
    result=_unknown(reason='original_receipt_requires_reconciliation',note='The retained response does not establish a terminal observation or submission retirement '
        'for every original call. Reconcile those same calls; do not replay the submission.')
    original=response.get('result',{})
    # These are already public response fields. Keep the original cause even
    # when its historical pending state cannot be asserted as current. Never
    # reread diagnostics or turn a retained process returncode into acceptance.
    result['result'].update({key:original[key] for key in ('error','public_error','diagnostic','related_diagnostics',
        'terminal_reason','returncode','timed_out','cleanup') if key in original})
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


def _response_calls(server, request, response, before):
    from . import experiments as e
    records=e.Records(server.configuration)
    current={path.name for path in records.calls()}
    references=current-before
    result=response.get('result',{})
    if result.get('accepted') is False and not references:return []
    if isinstance(result.get('call_id'),str):references.add(result['call_id'])
    for row in result.get('calls',[]):
        if isinstance(row,dict) and isinstance(row.get('call_id'),str):references.add(row['call_id'])
    arguments=request['arguments']
    if not isinstance(arguments,list) or any(not isinstance(item,str) for item in arguments):
        arguments=[]
    arguments=_option_arguments(arguments)
    if '--' in arguments:arguments=arguments[:arguments.index('--')]
    if ('--call-id' in arguments
            and not (arguments[:1]==['note'] and result.get('status')=='research_note_recorded')):
        index=arguments.index('--call-id')
        if index+1<len(arguments):
            try:reference=e.resolve_call_reference(arguments[index+1],current)
            except e.CallerError:
                # Request addressing is only an optional source of existing
                # calls here. Its rejection cannot replace the operation's
                # acquired unknown response or prevent sealing that response.
                pass
            else:
                if reference in current:references.add(reference)
    calls=[];preparations=None
    for reference in sorted(references):
        directory=records.root/'calls'/reference
        if (arguments[:1]==['run'] and result.get('status')=='unknown'
                and result.get('call_id')==reference
                and e.ID.fullmatch(reference) and reference not in {'.','..'}
                and not directory.exists() and not directory.is_symlink()):
            from . import experiment_client,preparation_recovery,storage_policy as storage
            if preparations is None:
                root=experiment_client.root_for_configuration(server.configuration)
                preparations=preparation_recovery.retained_preparations(root,records.root,
                    context=storage.Deadline(65))
            if any(row['call_id']==reference and not row['resolved'] for row in preparations):
                # This existing original is preparation-unknown, with no accepted
                # call facts to cache. Retain the unknown response and exact ID.
                continue
        calls.append(_call_evidence(server.configuration,reference))
    return calls


def _handle(server, raw, *, retained=False):
    from . import contracts as c,experiments as e
    request=_submission(raw);reference=request['submission_ref']
    claim=server.claims/reference
    try:
        _configuration(server)
        # The private directory claims this reference before any effect. A crash
        # after this point can only produce unknown, never another execution.
        try:claim.mkdir(mode=0o700)
        except FileExistsError:
            if _read_file(claim/'submit.json')!=raw:
                raise ValueError('Submission reference already belongs to different original bytes')
            binding_path=claim/'binding.json'
            binding=_validate_binding(c.read(c.regular(binding_path)),claim,
                step=server.client['step'],configuration=server.configuration,
                message='Submission original binding differs')
            response_path=claim/'response.json';outcome=claim/'outcome.json'
            if response_path.exists() and outcome.exists():
                expected=c.read(c.regular(outcome))
                if (not isinstance(expected,dict) or set(expected)-{'notes','receipts','receipt_version'}!={'submission','response','calls'}
                        or any(e.proof(binding_path).get(key)!=item for key,item in expected['submission'].items())
                        or any(e.proof(response_path).get(key)!=item for key,item in expected['response'].items())
                        or not isinstance(expected['calls'],list)):
                    raise ValueError('Submission original result differs')
                response=json.loads(_read_file(response_path))
                verified_receipts=_claim_receipts(binding,expected)
                receipt_version=_claim_receipt_version(binding,expected)
                complete=_verify_calls(server.configuration,expected['calls'],
                        arguments=request['arguments'],response=response,notes=expected.get('notes',()),
                        receipts=verified_receipts,receipt_version=receipt_version)
                same_attempt=(binding['attempt']==server.client['attempt']
                    and binding['configuration']==server.configuration)
                _verify_sealed_v1_research_declare(server.configuration,claim,binding,binding_path,
                    reference,request['arguments'],response,expected,verified_receipts=verified_receipts,
                    receipt_version=receipt_version,complete=complete,same_attempt=same_attempt,
                    read_only=not same_attempt)
                if not complete:response=_pending_cache(response,expected['calls'])
                if (binding.get('proof_version') in {1,2} and response['result'].get('status') in {'unknown','integrity_error'} and isinstance(request['arguments'],list)
                        and request['arguments'] and request['arguments'][0] in {'fetch','memo','register','research-declare'}):
                    recovered=_recover_submission(server,['resume','--submission-ref',reference])
                    if recovered['result'].get('status') not in {'unknown','integrity_error'}:
                        recovered.pop('operation_receipts',None)
                        recovered.pop('operation_receipt_version',None)
                        response=recovered
            elif isinstance(request['arguments'],list) and request['arguments'][:1]==['note']:
                # Note publication is independently idempotent, including a crash
                # after immutable publication but before the response is sealed.
                original_claim=_operation_claim_binding(binding,e.proof(binding_path),reference)
                response=_recover_note_ack(server,reference,request['arguments'],binding=original_claim)
                if response is None:response=_execute(server,request['arguments'],submission_ref=reference,claim_binding=original_claim)
                receipts=response.pop('operation_receipts',[])
                calls=_response_calls(server,request,response,{path.name for path in e.Records(server.configuration).calls()})
                note_proofs=_note_evidence(server.configuration,request['arguments'],response)
                _verify_calls(server.configuration,calls,arguments=request['arguments'],response=response,notes=note_proofs,receipts=receipts)
                response=dict(response,submission_ref=reference,request=request)
                _publish(response_path,_encoded(response))
                c.write(outcome,dict(submission=e.proof(binding_path),response=e.proof(response_path),calls=calls,receipts=receipts,
                    **(dict(notes=note_proofs) if note_proofs else {})))
            elif (isinstance(request['arguments'],list) and request['arguments']
                    and (request['arguments'][0]=='fetch' or binding.get('proof_version') in {1,2}
                        and request['arguments'][0] in {'memo','register','research-declare'})):
                if outcome.is_symlink() or response_path.is_symlink():
                    raise e.IntegrityError('Submission original outcome must be an ordinary original')
                response=_recover_submission(server,['resume','--submission-ref',reference])
                receipts=response.pop('operation_receipts',[])
                receipt_version=response.pop('operation_receipt_version',binding.get('proof_version',1))
                sealable=bool(receipts) or (request['arguments'][0]=='research-declare' and receipt_version<2)
                same_attempt=(binding['attempt']==server.client['attempt']
                    and binding['configuration']==server.configuration)
                if response['result'].get('status') not in {'unknown','integrity_error'} and sealable and not outcome.exists():
                    sealed_result=dict(response['result'])
                    sealed_result.pop('recovery',None)
                    sealed_result.pop('submission_ref',None)
                    sealed=dict(code=response['code'],result=sealed_result)
                    calls=_response_calls(server,request,sealed,{path.name for path in e.Records(server.configuration).calls()})
                    _verify_calls(server.configuration,calls,arguments=request['arguments'],response=sealed,notes=(),
                        receipts=receipts,receipt_version=receipt_version)
                    sealed_response=dict(sealed,submission_ref=reference,request=request)
                    if response_path.exists():
                        try:existing=json.loads(_read_file(response_path))
                        except ValueError as error:
                            raise e.IntegrityError('Submission original response changed') from error
                        if (not isinstance(existing,dict) or set(existing)!={'submission_ref','request','code','result'}
                                or existing['submission_ref']!=reference or existing['request']!=request
                                or type(existing['code']) is not int or not isinstance(existing['result'],dict)):
                            raise e.IntegrityError('Submission original response changed')
                        if existing==sealed_response:
                            if same_attempt:
                                c.write(outcome,dict(submission=e.proof(binding_path),response=e.proof(response_path),
                                    calls=calls,receipts=receipts,
                                    **(dict(receipt_version=receipt_version) if receipt_version!=binding.get('proof_version',1) else {})))
                        elif existing['result'].get('status') in {'unknown','integrity_error'}:
                            _verify_calls(server.configuration,[],arguments=request['arguments'],response=existing,notes=(),
                                receipts=[],receipt_version=binding.get('proof_version',1))
                            if same_attempt:
                                c.write(outcome,dict(submission=e.proof(binding_path),response=e.proof(response_path),
                                    calls=[],receipts=[]))
                            _record_recovery_outcome(server,claim,binding,request,
                                dict(response,operation_receipts=receipts,operation_receipt_version=receipt_version),
                                same_attempt=same_attempt)
                        else:
                            raise e.IntegrityError('Submission original response changed')
                    elif same_attempt:
                        _publish(response_path,_encoded(sealed_response))
                        c.write(outcome,dict(submission=e.proof(binding_path),response=e.proof(response_path),
                            calls=calls,receipts=receipts,
                            **(dict(receipt_version=receipt_version) if receipt_version!=binding.get('proof_version',1) else {})))
            else:response=_unknown(note='The submission reference was already claimed, but its original response and '
                'verified outcome acknowledgement are incomplete. Inspect the original claim and reconcile the same call; do not replay.')
        else:
            _publish(claim/'submit.json',raw)
            binding=dict(step=server.client['step'],attempt=server.client['attempt'],
                configuration=server.configuration,retained_at_start=retained,
                submission=e.proof(claim/'submit.json'),proof_version=2,
                submission_seq=_next_submission_seq(server))
            c.write(claim/'binding.json',binding)
            before={path.name for path in e.Records(server.configuration).calls()}
            try:
                if request.get('client_error')=='submission_frame_too_large':raise _frame_refusal()
                if len(raw)>MAX_REQUEST_BYTES:raise _frame_refusal(len(raw))
                if (not retained and isinstance(request['arguments'],list)
                        and request['arguments'] and isinstance(request['arguments'][0],str)
                        and request['arguments'][0] in {'query','lookup','collect','cancel','reconcile','retire','note'}):
                    purpose=_request_consumption(request['arguments'])
                    addressed=e.resolve_call_reference(purpose.call_id,before)
                    if addressed not in before:
                        # Only reject this operation's current addressing scope;
                        # absence here says nothing about another original's state.
                        raise e.CallerError(f'{purpose.command} requires an original call record addressable by the current W task. '
                            'This refusal concerns this operation request only. '
                            'Read earlier retained files from the assigned inputs/history node index and its material IDs. '
                            'Preserve any existing unknown submission and reconcile it with its original owner. '
                            'Do not resubmit the earlier experiment.',error='call_outside_current_task')
                if retained:response=_unknown(note='This submission was present when the bridge started, without a verified '
                    'original response acknowledgement. Preserve its exact reference and reconcile the original call; do not replay.')
                elif (isinstance(request['arguments'],list) and request['arguments']
                        and request['arguments'][0] in {'note','fetch','memo','register','research-declare'}):
                    original_claim=_operation_claim_binding(binding,e.proof(claim/'binding.json'),reference)
                    response=_execute(server,request['arguments'],submission_ref=reference,claim_binding=original_claim)
                else:response=_execute(server,request['arguments'],submission_ref=reference)
            except e.CallerError as error:
                response=_with_diagnostic(server,dict(code=2,result=e.caller_feedback(error)),error,reference)
            receipts=response.pop('operation_receipts',[])
            receipt_version=response.pop('operation_receipt_version',binding['proof_version'])
            calls=[] if retained else _response_calls(server,request,response,before)
            note_proofs=_note_evidence(server.configuration,request['arguments'],response)
            _verify_calls(server.configuration,calls,arguments=request['arguments'],response=response,notes=note_proofs,receipts=receipts,
                receipt_version=receipt_version)
            # A fresh e.main return owns its verified pending state and handle.
            # Only reuse of an older pending response is qualified as unknown.
            response=dict(response,submission_ref=reference,request=request)
            _publish(claim/'response.json',_encoded(response))
            c.write(claim/'outcome.json',dict(submission=e.proof(claim/'binding.json'),response=e.proof(claim/'response.json'),calls=calls,receipts=receipts,
                **(dict(receipt_version=receipt_version) if receipt_version!=binding['proof_version'] else {}),
                **(dict(notes=note_proofs) if note_proofs else {})))
        response=dict(response,submission_ref=reference,request=request)
    except e.CallerError as error:
        response=_with_diagnostic(server,dict(code=2,result=e.caller_feedback(error),submission_ref=reference,request=request),error,reference)
    except Exception as error:
        response=dict(code=3,result=dict(status='integrity_error',
            note='Scientific submission could not be verified; preserve original calls'),submission_ref=reference,request=request)
        response=_with_diagnostic(server,response,error,reference)
    arguments=request['arguments']
    if (isinstance(arguments,list) and arguments and isinstance(arguments[0],str)
            and (arguments[0] in {'run','query','lookup','collect','cancel','reconcile'}
                or arguments[0] in {'compile','retire','research-declare'} and response['result'].get('status')=='caller_error'
                and response['result'].get('accepted') is False)):
        # Recompute only the public projection, never cached claim originals.
        # A retained unknown remains unknown even if its old hint said to wait.
        from . import managed_wait
        control=_option_arguments(arguments)
        if '--' in control:control=control[:control.index('--')]
        call_id=response['result'].get('call_id')
        if '--call-id' in control:
            index=control.index('--call-id')
            if call_id is None and index+1<len(control):
                try:call_id=e.resolve_call_id(e.Records(server.configuration),control[index+1])
                except e.CallerError:pass
        response['result']=dict(response['result'],handoff=managed_wait.handoff(
            server.configuration,response['result'],arguments[0],call_id))
    if len(_encoded(response))>MAX_BYTES:
        from . import managed_wait
        result=dict(status='integrity_error',note='Execution response exceeds its declared bound')
        result['handoff']=managed_wait.handoff(None,result,'run')
        response=dict(code=3,result=result,submission_ref=reference,request=request)
    _publish(server.directory/'response.json',_encoded(response))


def terminal_caller_error(root,job,record):
    """Read a final rejected work command from its host claim, never public files."""
    from . import contracts as c,execution,experiments as e,public_output
    root=Path(root);record=Path(record)
    config_path=record/'experiment-config.json'
    if not config_path.exists():return None
    config=c.read(c.regular(config_path))
    attempt=config.get('native_attempt')
    if (not isinstance(attempt,dict) or config.get('scope',{}).get('step')!=job['step']
            or execution.record(root,job['step'],attempt['number'])!=record):
        raise e.IntegrityError('Caller-error evidence differs from its original native attempt')
    claims=Path(config['record_dir']).parent/'worker-submissions'
    if not claims.exists():return None
    entries=[];seen_seqs=set();accepted_claims={};accepted_claim_seqs={}
    readonly={'capabilities','describe','lineage-status','query','lookup','resume','help','--help','-h'}
    for claim in sorted(claims.iterdir()):
        if not SUBMISSION_REF.fullmatch(claim.name) or claim.resolve()!=claim or not claim.is_dir():
            raise e.IntegrityError('Original scientific submission namespace changed')
        binding_path=claim/'binding.json'
        if not binding_path.exists():
            if binding_path.is_symlink():
                raise e.IntegrityError('Caller-error submission binding changed')
            recovered_path=claim/'recovered-outcome.json'
            if recovered_path.is_symlink() or recovered_path.exists():
                raise e.IntegrityError('Submission recovery outcome changed')
            submit=claim/'submit.json'
            if submit.exists():
                pending=_submission(_read_file(submit)).get('arguments')
                if isinstance(pending,list) and pending and isinstance(pending[0],str) and pending[0] in readonly:continue
            return None
        binding=c.read(c.regular(binding_path))
        if not isinstance(binding,dict):
            raise e.IntegrityError('Caller-error submission binding changed')
        if binding.get('attempt')!=attempt['number']:continue
        _validate_binding(binding,claim,step=job['step'],attempt=attempt['number'],
            configuration=config,exact_config=True,message='Caller-error submission binding changed')
        seq=binding.get('submission_seq')
        if seq is not None:
            if seq in seen_seqs:
                raise e.IntegrityError('Submission sequence identity collided')
            seen_seqs.add(seq)
        request=_submission(_read_file(claim/'submit.json'))
        arguments=request.get('arguments')
        command=arguments[0] if isinstance(arguments,list) and arguments and isinstance(arguments[0],str) else None
        effect=command not in readonly
        outcome_path=claim/'outcome.json';response_path=claim/'response.json'
        recovered_path=claim/'recovered-outcome.json'
        if recovered_path.is_symlink():
            raise e.IntegrityError('Caller-error recovery outcome must be an ordinary original')
        if not outcome_path.exists() or not response_path.exists():
            if outcome_path.is_symlink() or response_path.is_symlink():
                raise e.IntegrityError('Caller-error submission outcome must be an ordinary original')
            if recovered_path.exists():
                raise e.IntegrityError('Submission recovery outcome changed')
            if effect:
                recovered=_recover_operation_proof(config,claim,binding,binding_path,claim.name,
                    arguments,same_attempt=False,read_only=True)
                if recovered is None:return None
                response=dict(code=0,result=recovered['result'],submission_ref=claim.name,request=request)
                outcome=dict(calls=[])
                entries.append((seq,recovered['orig_stamp'],recovered['orig_stamp'],(request,response,outcome)))
            continue
        outcome=c.read(c.regular(outcome_path))
        response=json.loads(_read_file(response_path))
        if (set(outcome)-{'notes','receipts','receipt_version'}!={'submission','response','calls'}
                or any(e.proof(binding_path).get(key)!=value for key,value in outcome['submission'].items())
                or any(e.proof(response_path).get(key)!=value for key,value in outcome['response'].items())
                or set(response)!={'code','result','submission_ref','request'}
                or response['submission_ref']!=claim.name or request['submission_ref']!=claim.name
                or response['request']!=request or not isinstance(outcome['calls'],list)):
            raise e.IntegrityError('Caller-error original response changed')
        receipt_evidence=_claim_receipts(binding,outcome)
        receipt_version=_claim_receipt_version(binding,outcome)
        complete=_verify_calls(config,outcome['calls'],arguments=request['arguments'],response=response,notes=outcome.get('notes',()),
            receipts=receipt_evidence,receipt_version=receipt_version)
        recoverable_status=(isinstance(response.get('result'),dict)
            and response['result'].get('status') in {'unknown','integrity_error'})
        has_recovered=recovered_path.exists()
        if has_recovered and not recoverable_status:
            raise e.IntegrityError('Submission recovery outcome changed')
        if recoverable_status:
            recovered=_recover_operation_proof(config,claim,binding,binding_path,claim.name,
                arguments,same_attempt=False,read_only=True)
            if has_recovered:
                if recovered is None:
                    raise e.IntegrityError('Submission recovery outcome changed')
                try:recovered_outcome=c.read(c.regular(recovered_path))
                except (OSError,ValueError) as error:
                    raise e.IntegrityError('Caller-error recovery outcome must be an ordinary original') from error
                if recovered['command']=='fetch':
                    if recovered['path'].parent!=Path(config['record_dir'])/'fetches':
                        raise e.IntegrityError('Submission recovery outcome changed')
                    expected_receipts=[dict(command='fetch',original=e.proof(recovered['path']))]
                else:
                    emit_receipt=not (recovered['command']=='research-declare' and recovered['receipt_version']<2)
                    expected_receipts=[dict(command=recovered['command'],original=e.proof(recovered['path']))] if emit_receipt else []
                _verify_recovered_outcome(config,claim,binding,request,recovered_outcome,
                    expected_code=0,expected_result=recovered['result'],
                    expected_receipts=expected_receipts,expected_receipt_version=recovered['receipt_version'])
            if recovered is not None:
                wall_stamp=outcome_path.stat().st_mtime_ns
                response=dict(code=0,result=recovered['result'],submission_ref=claim.name,request=request)
                entries.append((seq,recovered['orig_stamp'],wall_stamp,(request,response,outcome)))
                continue
        # Execution outcomes may acquire a current observation after their
        # original pending response. Metadata completeness is independent of
        # that wait state; ordinary calls still use their current originals.
        terminal=bool(receipt_evidence)
        if not terminal:
            terminal=True
            for call in outcome['calls']:
                current=_call_evidence(config,call['call_id'])
                if current['observation'] is None and current['retirement'] is None:
                    terminal=False;break
        if not terminal:return None
        if not effect:continue
        if recoverable_status and not outcome['calls']:
            return None
        wall_stamp=outcome_path.stat().st_mtime_ns
        if receipt_evidence:
            if command in {'memo','register','research-declare'}:
                pub_path=claim/'metadata-publication.json'
                try:pub_path.lstat()
                except FileNotFoundError:stamp=wall_stamp
                else:
                    try:regular_pub=c.regular(pub_path)
                    except (OSError,ValueError) as error:
                        raise e.IntegrityError('Caller-error metadata publication must be an ordinary original') from error
                    stamp=max(Path(receipt_evidence[0]['original']['path']).stat().st_mtime_ns,
                        regular_pub.stat().st_mtime_ns)
            elif command=='fetch' and binding.get('proof_version') in {1,2}:
                ready_path=e._fetch_ready_path(e.Records(config),
                    _operation_claim_binding(binding,e.proof(binding_path),claim.name))
                try:ready_path.lstat()
                except FileNotFoundError:stamp=wall_stamp
                else:
                    try:regular_ready=c.regular(ready_path)
                    except (OSError,ValueError) as error:
                        raise e.IntegrityError('Caller-error fetch ready original must be an ordinary original') from error
                    stamp=max(binding_path.stat().st_mtime_ns,regular_ready.stat().st_mtime_ns)
            else:
                stamp=wall_stamp
        else:
            v1_research=_verify_sealed_v1_research_declare(config,claim,binding,binding_path,claim.name,
                arguments,response,outcome,verified_receipts=receipt_evidence,receipt_version=receipt_version,
                complete=complete,same_attempt=False,read_only=True)
            stamp=v1_research['orig_stamp'] if v1_research is not None else wall_stamp
        if command=='run':
            # These host originals establish that the accepted call already
            # existed by this response, independent of its file's later mtime.
            for call in outcome['calls']:
                reference=call['call_id']
                accepted_claims[reference]=min(stamp,accepted_claims.get(reference,stamp))
                if seq is not None:
                    accepted_claim_seqs[reference]=min(seq,accepted_claim_seqs.get(reference,seq))
        entries.append((seq,stamp,wall_stamp,(request,response,outcome)))
    if not entries:return None
    use_seq=all(entry[0] is not None for entry in entries)
    if use_seq:
        winning_seq,winning_stamp,winning_wall_stamp,(request,response,outcome)=max(entries,key=lambda entry:entry[0])
    else:
        winning_seq=None
        winning_stamp=max(entry[1] for entry in entries)
        latest=[entry for entry in entries if entry[1]==winning_stamp]
        # An older tie cannot hide a later request encountered after it. Only an
        # actual latest tie leaves the final work request ambiguous.
        if len(latest)!=1:return None
        _,winning_stamp,winning_wall_stamp,(request,response,outcome)=latest[0]
    result=response['result']
    arguments=request['arguments']
    command=arguments[0] if isinstance(arguments,list) and arguments and isinstance(arguments[0],str) else None
    correctable=command in {'run','compile'} or (command not in COMMANDS and command not in readonly)
    if (not isinstance(arguments,list) or not correctable or response['code']!=2
            or result.get('status')!='caller_error' or result.get('accepted') is not False
            or outcome['calls'] or not isinstance(result.get('note'),str)):
        return None
    # A direct host operation after this response may have no bridge claim.
    # A later acceptance still prevents treating the rejected request as work.
    records=e.Records(config)
    for call in records.calls():
        accepted=records.accepted(call.name)
        if accepted.get('native_attempt')!=attempt:continue
        if use_seq and call.name in accepted_claim_seqs:
            if accepted_claim_seqs[call.name]>=winning_seq:return None
        elif use_seq:
            if (call/'accepted.json').stat().st_mtime_ns>=winning_wall_stamp:return None
        else:
            accepted_stamp=accepted_claims.get(call.name)
            if ((accepted_stamp is None and (call/'accepted.json').stat().st_mtime_ns>=winning_stamp)
                    or accepted_stamp is not None and accepted_stamp>=winning_stamp):return None
        current=_call_evidence(config,call.name)
        _verify_calls(config,[current])
        if current['observation'] is None and current['retirement'] is None:return None
    clean=public_output.cleaner(root,c.settings(root,job))
    note=clean(result['note'],2048).encode('utf-8')[:240].decode('utf-8',errors='ignore')
    return dict(diagnostic=note,arguments=request['arguments'])


def _watch(server, stop, initial, *, on_ready=None):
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
            if raw==previous:continue
            _handle(server,raw)
            previous=raw
        except (OSError,ValueError):
            # An unfinished manual edit is not a submission and has no effect.
            continue


class _BridgeStopped(BaseException):
    pass


def _descendants(owner):
    """Snapshot actual parentage, including children with their own session."""
    from . import runtime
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
    from . import contracts as c,instance_owner,runtime
    def interrupted(*_):raise _BridgeStopped()
    try:
        signal.signal(signal.SIGUSR1,lambda *_:server.stop.set())
        signal.signal(signal.SIGTERM,interrupted)
        os.setsid();runtime._subreaper()
        libc=ctypes.CDLL(None,use_errno=True)
        if libc.prctl(1,signal.SIGTERM,0,0,0)!=0:
            raise OSError(ctypes.get_errno(),'Cannot bind execution bridge to its runner')
        if os.getppid()!=parent_pid:raise _BridgeStopped()
        # Fork transfers only the immutable launch closure. Never retain the
        # parent's owner/controller/record locks or their logical held tokens.
        c._record_writers.set({})
        instance_owner._held.set({});instance_owner._gates.set({})
        for path in Path('/proc/self/fd').iterdir():
            descriptor=int(path.name)
            if descriptor>=3 and descriptor!=ready:
                try:os.close(descriptor)
                except OSError:pass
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
            c.write(server.record/'bridge-outcome.json',dict(process=identity,cleanup=cleanup))
        finally:os._exit(0)


def _bridge_deadline(root,configuration):
    """Freeze the original task's remaining wall permission, never extend it."""
    from . import budget,execution,native,contracts as c
    job=c.read(c.regular(root/'jobs'/f'{configuration['scope']['step']:03d}.json'))
    record=execution.record(root,job['step'],configuration['native_attempt']['number'])
    c.read(c.regular(record/'native-intent.json'))
    stamp=budget.clock_stamp();limits=budget.snapshot(root,sample_stamp=stamp)
    seconds=budget.execution_available(root,job,limits,native.usage(root))['seconds']
    budget.node_mode(root)  # Historical hard settings remain read-only.
    return None if seconds is None else time.clock_gettime(time.CLOCK_BOOTTIME)+max(0.,seconds)


@contextmanager
def serve(directory, config_path, work, *, launch, environment=None, diagnostic_clean=None, cancelled=None):
    """One isolated host bridge, stopped and reaped before the task can seal."""
    from . import contracts as c,experiment_client,experiments as e,execution,runtime
    directory=Path(directory).absolute();work=Path(work).absolute();config_path=Path(config_path).absolute()
    if (directory!=work/SUBMISSION_DIRECTORY or directory.resolve()!=directory
            or work.resolve()!=work or not callable(launch)
            or cancelled is not None and not callable(cancelled)):
        raise ValueError('Exact ordinary scientific submission directory required')
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    client=c.read(c.regular(config_path));configuration=experiment_client.resolve(config_path,client)
    root=experiment_client.root_for_configuration(configuration)
    if c.workspace(root,client['step'])!=work:
        raise ValueError('Submission workspace differs from its accepted task')
    e.load(configuration,path=config_path)
    private=Path(configuration['record_dir']).parent
    claims=private/'worker-submissions';claims.mkdir(mode=0o700,parents=True,exist_ok=True)
    diagnostic=private/'bridge-diagnostics';diagnostic.mkdir(mode=0o700,parents=True,exist_ok=True)
    record=execution.record(root,client['step'],client['attempt'])
    identity=execution.identity(root,client['step'],client['attempt'])
    server=SimpleNamespace(directory=directory,work=work,config_path=config_path,client=client,
        configuration=configuration,launch=launch,environment=dict(environment or {}),
        diagnostic_clean=diagnostic_clean,
        claims=claims,diagnostic=diagnostic/'latest-error.json',record=record,identity=identity,stop=threading.Event())
    try:initial=_read_file(directory/'submit.json')
    except FileNotFoundError:initial=None
    read_ready,write_ready=os.pipe()
    parent_pid=os.getpid();pid=os.fork()
    if pid==0:
        os.close(read_ready)
        _bridge_process(server,initial,parent_pid,write_ready)
    os.close(write_ready)
    receipt=None
    try:
        import select
        if not select.select([read_ready],[],[],5)[0] or os.read(read_ready,1)!=b'1':
            raise ValueError('Original execution bridge did not start')
        receipt=c.read(c.regular(record/'bridge-process.json'))
        if receipt.get('pid')!=pid or not runtime.process_matches(receipt,identity):
            raise ValueError('Original execution bridge identity changed')
        yield directory
    finally:
        os.close(read_ready)
        if receipt is None:
            try:receipt=runtime.process_identity(pid,identity)
            except (OSError,ValueError,IndexError):pass
        if receipt is not None and runtime.process_matches(receipt,identity):os.kill(pid,signal.SIGUSR1)
        idle_deadline=time.clock_gettime(time.CLOCK_BOOTTIME)+5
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
            if deadline is not None and time.clock_gettime(time.CLOCK_BOOTTIME)>=deadline:break
            time.sleep(.05)
        if receipt is not None and runtime.process_matches(receipt,identity):
            descendants=_descendants(receipt)
            os.kill(pid,signal.SIGTERM)
            cleanup_deadline=time.monotonic()+5
            while runtime.process_matches(receipt,identity) and time.monotonic()<cleanup_deadline:time.sleep(.02)
            for child in reversed(descendants):
                if runtime.process_matches(child,identity):
                    try:os.kill(child['pid'],signal.SIGKILL)
                    except ProcessLookupError:pass
            if runtime.process_matches(receipt,identity):os.kill(pid,signal.SIGKILL)
        os.waitpid(pid,0)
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
            response=json.loads(_read_response(reply))
            if not isinstance(response,dict):raise ValueError('Ordinary scientific response required')
            if response.get('submission_ref')!=request['submission_ref']:
                time.sleep(.05);continue
            if (set(response)!={'submission_ref','request','code','result'}
                    or response['request']!=request or _read_file(path)!=original
                    or type(response['code']) is not int or response['code'] not in {0,1,2,3}
                    or not isinstance(response['result'],dict)):
                raise ValueError('Scientific submission response is unavailable')
            return dict(code=response['code'],result=dict(response['result'],
                submission_ref=request['submission_ref']))
        except FileNotFoundError:time.sleep(.05)
    response=_unknown(reason='original_submission_response_pending',note='This helper segment ended before the exact submission response was available. '
        'Use exp resume --submission-ref '+request['submission_ref']+'; never repeat the original operation.')
    response['result']['submission_ref']=request['submission_ref']
    return response


def _client(directory, arguments, *, deadline=None):
    """Issue one slot RPC. Its caller owns only the short request/reply lock."""
    directory=Path(directory).absolute()
    if directory.resolve()!=directory or not directory.is_dir():
        raise ValueError('Ordinary scientific submission directory unavailable')
    if deadline is None:deadline=time.monotonic()+WAIT_SECONDS
    path=directory/'submit.json';reply=directory/'response.json'
    try:previous=_submission(_read_file(path))
    except FileNotFoundError:previous=None
    prior_response=None
    if reply.exists():prior_response=json.loads(_read_response(reply))
    pending=(previous is not None and (not isinstance(prior_response,dict)
        or prior_response.get('submission_ref')!=previous['submission_ref']
        or prior_response.get('request')!=previous))
    recovery_ref=None
    if arguments[:1]==['resume']:
        if len(arguments)==1:
            if previous is None:
                from .experiments import CallerError
                raise CallerError('There is no exact submission slot to resume',error='submission_claim_missing')
            arguments=['resume','--submission-ref',previous['submission_ref']]
        if len(arguments)!=3 or arguments[1]!='--submission-ref' or not SUBMISSION_REF.fullmatch(arguments[2]):
            from .experiments import CallerError
            raise CallerError('Use exp resume --submission-ref Snnn to recover that exact original submission')
        recovery_ref=arguments[2]
        if pending:
            # A dead helper cannot make the bridge process another request
            # before its original operation has supplied its exact response.
            original=_read_file(path)
            response=_await_response(directory,previous,original,deadline)
            if recovery_ref==previous['submission_ref']:return response
            if time.monotonic()>=deadline:
                response=_unknown(reason='original_submission_slot_blocked',note='The current slot still blocks recovery of this requested original submission. '
                    'Resume the requested reference again; never repeat either original operation.')
                response['result'].update(submission_ref=recovery_ref,
                    blocking_submission_ref=previous['submission_ref'])
                return response
            pending=False
    if pending:
        if previous!=_client_request(previous['submission_ref'],arguments):
            raise _SubmissionSlotBusy('An original submission still awaits its result; use exp resume --submission-ref '+previous['submission_ref'],
                blocking_submission_ref=previous['submission_ref'])
        request=previous
    else:
        if time.monotonic()>=deadline:
            response=_unknown(reason='submission_not_published',note='The helper segment ended before a new slot request was published. '
                'Preserve existing original calls; continue by query or exact submission recovery, never by repeating a run.')
            if recovery_ref is not None:response['result']['submission_ref']=recovery_ref
            return response
        number=1 if previous is None else int(previous['submission_ref'][1:])+1
        if number>999999:raise ValueError('Submission reference bound exhausted')
        request=_client_request(f'S{number:03d}',arguments)
        _submission(_encoded(request))
        # The recoverable reference is public before any accepted effect, even
        # if this helper dies before the host publishes its first response.
        _publish(path,_encoded(request))
    original=_read_file(path)
    if _submission(original)!=request:raise ValueError('Scientific submission slot was replaced')
    return _await_response(directory,request,original,deadline)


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


def _read_preview(work,relative,size_bytes,max_bytes,*,tail=False):
    """Optionally read one bounded ordinary public file, without following links."""
    fd=None
    try:
        raw_relative=os.fspath(relative);relative=Path(raw_relative)
        if (relative.is_absolute() or not relative.parts or len(relative.parts)>20
                or len(relative.as_posix().encode('utf-8'))>1024
                or relative.as_posix()!=raw_relative or '\\' in raw_relative
                or any(part in {'','.','..'} for part in relative.parts)
                or type(size_bytes) is not int or size_bytes<0
                or type(max_bytes) is not int or not 0<max_bytes<=2200):return None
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
            900 if kind=='stdout' else 400,remaining)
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
    return _output_previews(outputs,
        lambda item,limit,tail:_read_preview(work,Path(output_dir)/item['name'],item['size_bytes'],limit,tail=tail),
        lambda item,text,truncated:dict(name=item['name'],text=text,truncated=truncated),
        failed=failed,max_bytes=max_bytes)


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
