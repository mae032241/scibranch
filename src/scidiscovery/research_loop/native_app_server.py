"""One owned Codex app-server invocation, with a bounded metadata projection.

This adapter is executed inside the existing scientific namespace/process group.
It never opens a rollout or attaches another observer to an active thread. RPC
submission is single shot; an uncertain response is never retried. Tool bodies
remain opaque; only allowlisted lifecycle identities may be projected.
"""
from __future__ import annotations

import json
import math
import codecs
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tempfile
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
import queue
import threading

try:
    from .turn_input import Inbox, ENV as INPUT_ENV
    from .native_stall import (
        DEFAULT_STALL_SECONDS, DEFAULT_STALL_GRACE_SECONDS,
        STALL_SECONDS_ENV, STALL_GRACE_SECONDS_ENV,
        StallClock, diagnostic_event as _diagnostic_event,
        parse_stall_interval as _stall_setting, stall_error_event as _stall_error_event,
    )
except ImportError:  # This owned shim is also launched by exact script path.
    from turn_input import Inbox, ENV as INPUT_ENV
    from native_stall import (
        DEFAULT_STALL_SECONDS, DEFAULT_STALL_GRACE_SECONDS,
        STALL_SECONDS_ENV, STALL_GRACE_SECONDS_ENV,
        StallClock, diagnostic_event as _diagnostic_event,
        parse_stall_interval as _stall_setting, stall_error_event as _stall_error_event,
    )

NATIVE_PROFILE = 'scid-native'
MAX_EVENT = 65536
# A config/read reply includes the expanded native defaults as well as the
# per-task path rules. Its private bound is independent of ordinary events.
MAX_INVENTORY = 1024 * 1024
INVENTORY_IDS = ('profile', 'worker-hooks')
_REPLY_CONTROLS = dict(id=True, method=True)
MAX_HEADER = 2048
IDENTITY = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
SCOPE = 'codex_app_server_single_agent_v1'
_STRING = re.compile(rb'"(?:[^"\\]|\\.)*"')
_SCALAR = re.compile(rb'(?:-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null)')
_STRING_BOUNDARY=re.compile(rb'["\\\x00-\x1f]')
# Only these item types may emit public progress frames.
PROGRESS_ITEMS = {'commandExecution': 'tool', 'mcpToolCall': 'tool',
    'reasoning': 'model', 'agentMessage': 'model'}
PROGRESS_DELTAS = {'item/commandExecution/outputDelta': 'commandExecution',
    'item/reasoning/summaryTextDelta': 'reasoning', 'item/reasoning/summaryPartAdded': 'reasoning',
    'item/reasoning/textDelta': 'reasoning', 'item/agentMessage/delta': 'agentMessage'}


def _provider_error_code(error_obj):
    """Project allowlisted provider facts without publishing provider prose."""
    if not isinstance(error_obj, dict):return None
    if error_obj.get('codexErrorInfo') == 'usageLimitExceeded':return 'usage_limit_exceeded'
    message=error_obj.get('message')
    if not isinstance(message,str) or len(message)>16384 or not message.lstrip().startswith('{'):
        return None
    try:envelope=json.loads(message)
    except (ValueError,RecursionError):return None
    if not isinstance(envelope,dict):return None
    inner=envelope.get('error') if isinstance(envelope.get('error'),dict) else {}
    detail=inner.get('message')
    if (envelope.get('status')==400 and inner.get('type')=='invalid_request_error'
            and isinstance(detail,str)
            and (isinstance(inner['param'],str) and inner['param'].startswith('input[')
                if inner.get('param') is not None else detail.startswith("Invalid 'input["))
            and ('string too long' in detail or inner.get('code')=='string_above_max_length')):
        return 'native_session_payload_invalid'
    return None


def _bounded_provider_message(raw):
    # Ordinary error prose stays opaque, including in the JSON decoder.
    if len(raw)>MAX_EVENT or re.match(rb'"(?:[ \t]|\\[nrt])*\{',raw) is None:return None
    try:message=json.loads(raw)
    except (ValueError,RecursionError):return None
    return message if isinstance(message,str) and len(message)<=16384 else None


def effective_service_tier(requested,reported):
    """Only explicit standard routing maps native null to ``default``.

    Codex protocol config_types.rs defines the ``default`` request sentinel as
    selecting no service tier. An omitted request continues to mean inheritance.
    Callers must separately establish that the response field was present.
    """
    return 'default' if requested=='default' and reported is None else reported


def service_tier_classification(result):
    if 'serviceTier' not in result:return 'missing'
    value=result['serviceTier']
    if value is None:return 'null'
    return value if value in ('default','priority','flex') else 'other'


class AssistantSpool:
    """Exact assistant UTF-8 bytes; only its public preview is bounded."""
    def __init__(self):
        self.stream=tempfile.TemporaryFile()
        self.digest=hashlib.sha256();self.size=0;self.preview=b''

    def write(self,data):
        self.stream.write(data);self.digest.update(data);self.size+=len(data)
        if len(self.preview)<4096:self.preview+=data[:4096-len(self.preview)]

    def binding(self): return dict(sha256=self.digest.hexdigest(),size_bytes=self.size)
    def close(self): self.stream.close()


class _LineReader:
    def __init__(self,stream,prefix):
        self.stream,self.buffer,self.position=stream,prefix,0
        self.ended=prefix.endswith(b'\n')

    def fill(self):
        if self.position==len(self.buffer) and not self.ended:
            self.buffer=self.stream.readline(65536);self.position=0
            self.ended=not self.buffer or self.buffer.endswith(b'\n')
        return self.position<len(self.buffer)

    def peek(self): return self.buffer[self.position] if self.fill() else None
    def pop(self):
        value=self.peek()
        if value is None:raise ValueError('Native assistant item incomplete')
        self.position+=1;return value
    def whitespace(self):
        while self.peek() in (32,9,10,13):self.pop()

    def drain(self):
        """Discard exactly this LF frame, including its already-read remainder."""
        self.position=len(self.buffer)
        while not self.ended:
            self.buffer=self.stream.readline(65536)
            self.ended=not self.buffer or self.buffer.endswith(b'\n')
        self.position=len(self.buffer)


def assistant_message(stream,prefix):
    """Stream one genuine agentMessage string, never hydrate its JSON text."""
    return _stream_message(stream,prefix,dict(method=True,params=dict(threadId=True,turnId=True,
        item=dict(id=True,type=True,phase=True,text='spool'))))


def terminal_message(stream,prefix):
    """Select terminal controls while opaque hydrated items remain raw bytes."""
    return _stream_message(stream,prefix,dict(method=True,params=dict(threadId=True,
        turn=dict(id=True,status=True,error=dict(codexErrorInfo='quota',message='provider_message')))))


def _stream_message(stream,prefix,shape,*,optional=False):
    reader=_LineReader(stream,prefix);spools=[];raw_strings=[];strict_item=False;metadata_errors=[]

    def skip_string(sink=None):
        if reader.pop()!=34:raise ValueError('Native opaque string framing invalid')
        if sink is not None:sink(b'"')
        while True:
            if not reader.fill():raise ValueError('Native opaque string framing incomplete')
            match=_STRING_BOUNDARY.search(reader.buffer,reader.position)
            end=match.start() if match else len(reader.buffer)
            if sink is not None:sink(reader.buffer[reader.position:end])
            if match is None:reader.position=end;continue
            reader.position=match.start();tag=reader.pop()
            if sink is not None:sink(bytes((tag,)))
            if tag==34:return
            if tag!=92:raise ValueError('Native opaque string control invalid')
            escape=reader.pop()
            if sink is not None:sink(bytes((escape,)))
            if escape==117:
                raw=bytes(reader.pop() for _ in range(4))
                if sink is not None:sink(raw)

    def skip_value():
        # Only JSON framing is consumed. No opaque key, string, tool argument,
        # result, or nested item is decoded, searched or retained.
        reader.whitespace();tag=reader.peek()
        if tag==34:skip_string();return
        if tag in (123,91):
            reader.pop();depth=1
            boundaries=re.compile(rb'[{}\[\]"]')
            while depth:
                if not reader.fill():raise ValueError('Native opaque container framing incomplete')
                match=boundaries.search(reader.buffer,reader.position)
                if match is None:reader.position=len(reader.buffer);continue
                reader.position=match.start();tag=reader.peek()
                if tag==34:skip_string();continue
                reader.pop()
                depth+=1 if tag in (123,91) else -1
            return
        while reader.peek() not in (None,32,9,10,13,44,125,93):reader.pop()

    def string(sink=None,*,metadata=False):
        if reader.pop()!=34:raise ValueError('Native assistant string invalid')
        collected=bytearray() if metadata else None
        decoder=codecs.getincrementaldecoder('utf-8')()
        def write(data,*,escaped=False):
            nonlocal decoder,collected
            if escaped:
                decoder.decode(b'',final=True);decoder=codecs.getincrementaldecoder('utf-8')()
            else:decoder.decode(data,final=False)
            if sink is not None:sink.write(data)
            if collected is not None:
                collected.extend(data)
                if len(collected)>256:
                    if not optional or strict_item:raise ValueError('Native assistant metadata invalid')
                    if shape is not _REPLY_CONTROLS:
                        metadata_errors.append(ValueError('Native assistant metadata invalid'))
                    collected=None
        while True:
            if not reader.fill():raise ValueError('Native assistant string incomplete')
            match=_STRING_BOUNDARY.search(reader.buffer,reader.position)
            end=match.start() if match else len(reader.buffer)
            if end>reader.position:
                write(reader.buffer[reader.position:end]);reader.position=end
            if match is None:continue
            tag=reader.pop()
            if tag==34:
                decoder.decode(b'',final=True)
                return collected.decode('utf-8') if collected is not None else None
            if tag!=92:raise ValueError('Native assistant control character invalid')
            escape=reader.pop()
            simple={34:b'"',92:b'\\',47:b'/',98:b'\b',102:b'\f',110:b'\n',114:b'\r',116:b'\t'}
            if escape in simple:write(simple[escape],escaped=True);continue
            if escape!=117:raise ValueError('Native assistant escape invalid')
            def hex4():
                raw=bytes(reader.pop() for _ in range(4))
                if not re.fullmatch(rb'[0-9a-fA-F]{4}',raw):raise ValueError('Native assistant unicode invalid')
                return int(raw,16)
            code=hex4()
            if 0xD800<=code<=0xDBFF:
                if reader.pop()!=92 or reader.pop()!=117:raise ValueError('Native assistant surrogate invalid')
                low=hex4()
                if not 0xDC00<=low<=0xDFFF:raise ValueError('Native assistant surrogate invalid')
                code=0x10000+((code-0xD800)<<10)+low-0xDC00
            elif 0xDC00<=code<=0xDFFF:raise ValueError('Native assistant surrogate invalid')
            write(chr(code).encode('utf-8'),escaped=True)

    def value(selected,depth=0):
        nonlocal strict_item
        if depth>32:raise ValueError('Native assistant metadata nesting invalid')
        reader.whitespace();tag=reader.peek()
        if selected is None:skip_value();return None
        if selected=='provider_message':
            if tag!=34:skip_value();return None
            raw=bytearray();oversized=False
            def collect(data):
                nonlocal oversized
                if len(raw)+len(data)>MAX_EVENT:oversized=True;raw.clear()
                if not oversized:raw.extend(data)
            skip_string(collect)
            return None if oversized else _bounded_provider_message(bytes(raw))
        if selected=='quota':
            if tag!=34:skip_value();return None
            info=string(metadata=True)
            return info if info=='usageLimitExceeded' else None
        if selected=='deferred':
            if tag!=34:skip_value();return None
            # Before the exact item tag is known, text may be an opaque tool
            # field. Keep raw JSON bytes in an unnamed disk-backed inode;
            # neither Unicode decoding nor the assistant sink sees them yet.
            raw=None;storage_error=None
            try:raw=tempfile.TemporaryFile();raw_strings.append(raw)
            except OSError as error:storage_error=error
            def copy_raw(data):
                nonlocal storage_error
                if storage_error is None:
                    try:raw.write(data)
                    except OSError as error:storage_error=error
            skip_string(copy_raw)
            return raw,storage_error
        if selected=='spool' and tag!=34:raise ValueError('Native assistant text must be a string')
        if selected is True and tag in (123,91):
            if not optional or strict_item:raise ValueError('Native assistant metadata must be scalar')
            # The discriminator may follow this field. Keep its shape error
            # until exact structural item.type determines strictness.
            metadata_errors.append(ValueError('Native assistant metadata must be scalar'))
            skip_value();return None
        if tag==34:
            if selected=='spool':
                spool=AssistantSpool();spools.append(spool);string(spool);return spool
            return string(metadata=selected is True)
        if tag==123:
            reader.pop();reader.whitespace();output={} if isinstance(selected,dict) else None;seen=set()
            if reader.peek()==125:reader.pop();return output
            while True:
                reader.whitespace();key=string(metadata=output is not None)
                # Oversized frames may have arbitrarily many opaque top-level keys.
                if output is not None and (selected is not _REPLY_CONTROLS or key in selected):
                    if key in seen:raise ValueError('Native assistant metadata duplicated')
                    seen.add(key)
                reader.whitespace()
                if reader.pop()!=58:raise ValueError('Native assistant metadata separator invalid')
                child=selected.get(key) if output is not None else None
                if child=='assistant':
                    child=('spool' if output.get('type')=='agentMessage' else
                        'deferred' if 'type' not in output else None)
                found=value(child,depth+1)
                if (output is not None and child is not None
                        and (child!='provider_message' or found is not None)):output[key]=found
                if (output is not None and selected.get('text')=='assistant'
                        and key=='type' and found in ('agentMessage','contextCompaction')):
                    strict_item=True
                reader.whitespace();delimiter=reader.pop()
                if delimiter==125:
                    if (output is not None and selected.get('text')=='assistant'
                            and 'text' in output and not isinstance(output['text'],AssistantSpool)):
                        deferred=output.pop('text')
                        if output.get('type')=='agentMessage':
                            if deferred is None:raise ValueError('Native assistant text must be a string')
                            raw,storage_error=deferred
                            if storage_error is not None:raise storage_error
                            raw.seek(0)
                            output['text']=_stream_message(raw,b'','spool')
                            spools.append(output['text'])
                    return output
                if delimiter!=44:raise ValueError('Native assistant metadata separator invalid')
        if tag==91:
            reader.pop();reader.whitespace()
            if reader.peek()==93:reader.pop();return None
            while True:
                value(None,depth+1);reader.whitespace();delimiter=reader.pop()
                if delimiter==93:return None
                if delimiter!=44:raise ValueError('Native assistant array invalid')
        raw=bytearray()
        while reader.peek() not in (None,32,9,10,13,44,125,93):
            raw.append(reader.pop())
            if len(raw)>256:raise ValueError('Native assistant scalar invalid')
        if not raw:raise ValueError('Native assistant scalar missing')
        if selected is True:
            try:
                if raw==b'true':return True
                if raw==b'false':return False
                if raw==b'null':return None
                if _SCALAR.fullmatch(raw) is None:raise ValueError('Native assistant scalar invalid')
                return int(raw) if re.fullmatch(rb'-?[0-9]+',raw) else float(raw)
            except ValueError as error:
                if not optional or strict_item:raise
                metadata_errors.append(error)
        return None
    try:
        projected=value(shape);reader.whitespace()
        if reader.peek() is not None:raise ValueError('Native assistant trailing bytes')
        if metadata_errors:
            if strict_item:raise metadata_errors[0]
            return None
        return projected
    except BaseException as error:
        for spool in spools:spool.close()
        if (optional and not strict_item
                and isinstance(error,(ValueError,TypeError,RecursionError,OverflowError))):
            reader.drain()
            return None
        raise
    finally:
        for raw in raw_strings:
            try:raw.close()
            except OSError:pass


def metadata_json(line, *, server_request=False):
    """Decode only declared public/control leaves; opaque leaves stay bytes.

    Framing advances past unselected JSON values without decoding strings or
    constructing their objects. In particular thread previews, error prose, extra
    data, and instruction paths are never interpreted or retained.
    """
    # Official v2 TurnError: retain the hard-limit enum and bounded JSON error
    # envelopes. Ordinary prose, additionalDetails and object variants stay opaque.
    turn_error = dict(codexErrorInfo='quota',message='provider_message')
    turn = dict(id=True, status=True, items='empty', error=turn_error)
    thread = dict(id=True, turns='empty')
    policy = dict(type=True, networkAccess=True, writableRoots='strings',
        excludeSlashTmp=True, excludeTmpdirEnvVar=True)
    result = dict(thread=thread, turn=turn, turnId=True, cwd=True, model=True, approvalPolicy=True,
        sandbox=policy, reasoningEffort=True, serviceTier=True, activePermissionProfile=dict(id=True))
    if _control_id(_top_level_controls(line, limit=MAX_INVENTORY)) == 'profile':
        profile = dict(filesystem='rules', network='rules', extends=True, credentials=True, workspace_roots=True)
        result['config'] = dict(default_permissions=True, sandbox_mode=True,
            mcp_servers='servers', notify='empty', approval_policy=True, web_search=True,
            features=dict(apps=True, plugins=True, multi_agent=True),
            permissions={NATIVE_PROFILE:profile})
    params = dict(threadId=True, turnId=True, requestId=True, turn=turn, error=turn_error,
        tokenUsage=dict(last=dict(totalTokens=True), modelContextWindow=True),
        item=dict(id=True, type=True, text=True, phase=True))
    shape = (dict(id=True,method=True) if server_request else
        dict(id=True, result=result, method=True, params=params, error=dict(code=True)))
    position = 0

    def whitespace():
        nonlocal position
        while position < len(line) and line[position] in b' \r\n\t': position += 1

    def value(selected, depth=0):
        nonlocal position
        if depth > 32: raise ValueError('Native metadata nesting exceeded')
        whitespace()
        if position >= len(line): raise ValueError('Native metadata incomplete')
        start = position
        tag = line[position]
        if selected is True and tag in (123,91):raise ValueError('Native metadata scalar invalid')
        if tag == 123:
            position += 1
            output = {} if isinstance(selected, dict) or selected in ('rules', 'servers') else None
            whitespace()
            if position < len(line) and line[position] == 125:
                position += 1
                return output
            seen = set()
            while True:
                whitespace()
                match = _STRING.match(line, position)
                if match is None: raise ValueError('Native metadata object invalid')
                key = json.loads(match[0]) if output is not None else None
                if output is not None and (len(match[0]) > (4096 if selected == 'rules' else 256) or key in seen):
                    raise ValueError('Native metadata key invalid')
                if output is not None: seen.add(key)
                position = match.end(); whitespace()
                if position >= len(line) or line[position] != 58: raise ValueError('Native metadata separator invalid')
                position += 1
                if selected == 'servers':
                    child = dict(enabled=True)
                else:
                    child = True if selected == 'rules' else selected.get(key) if output is not None else None
                found = value(child, depth + 1)
                if (output is not None and child is not None
                        and (child!='provider_message' or found is not None)): output[key] = found
                whitespace()
                if position >= len(line): raise ValueError('Native metadata incomplete')
                delimiter = line[position]; position += 1
                if delimiter == 125: return output
                if delimiter != 44: raise ValueError('Native metadata separator invalid')
        if tag == 91:
            position += 1; whitespace()
            output = [] if selected in ('empty', 'strings') else None
            if position < len(line) and line[position] == 93:
                position += 1
                return output
            if selected == 'empty': raise ValueError('Native metadata unexpectedly contains history/items')
            while True:
                found = value(True if selected == 'strings' else None, depth + 1)
                if output is not None:
                    if not isinstance(found,str) or len(output) >= 128: raise ValueError('Native metadata roots invalid')
                    output.append(found)
                whitespace()
                if position >= len(line): raise ValueError('Native metadata incomplete')
                delimiter = line[position]; position += 1
                if delimiter == 93: return output
                if delimiter != 44: raise ValueError('Native metadata separator invalid')
        match = (_STRING if tag == 34 else _SCALAR).match(line, position)
        if match is None: raise ValueError('Native metadata scalar invalid')
        position = match.end()
        if selected == 'provider_message':return _bounded_provider_message(line[start:position])
        if selected == 'present': return True
        if selected == 'quota':
            return 'usageLimitExceeded' if line[start:position]==b'"usageLimitExceeded"' else None
        return json.loads(line[start:position]) if selected is True else None

    projected = value(shape)
    whitespace()
    if position != len(line): raise ValueError('Native metadata trailing bytes')
    return projected


def identity(value):
    if not isinstance(value, str) or IDENTITY.fullmatch(value) is None:
        raise ValueError('Native identity unavailable')
    return value


def _verify_profile(expected, actual):
    """Compare only the active filesystem and network declarations, never config prose."""
    policy = expected['permissions'][NATIVE_PROFILE]
    if not isinstance(policy, dict) or not isinstance(actual.get('permissions'), dict):
        raise ValueError('Native permission profile unavailable')
    effective = actual['permissions'].get(NATIVE_PROFILE)
    if (actual.get('default_permissions') != NATIVE_PROFILE
            or not isinstance(effective, dict) or set(policy) != {'filesystem', 'network'}
            or any(effective.get(key) is not None for key in ('extends', 'credentials', 'workspace_roots'))
            or not isinstance(policy.get('filesystem'), dict) or policy['filesystem'].get(':minimal') != 'read'
            or not isinstance(policy.get('network'), dict) or set(policy['network']) != {'enabled'}
            or type(policy['network'].get('enabled')) is not bool
            or not isinstance(effective.get('network'), dict)
            or effective['network'].get('enabled') is not policy['network']['enabled']):
        raise ValueError('Native permission profile unavailable')
    for name in ('filesystem', 'network'):
        rules = effective.get(name)
        if not isinstance(rules, dict) or {k:v for k,v in rules.items() if v is not None} != policy[name]:
            raise ValueError('Native permission profile differs from declaration')


def _verify_worker_config(declaration, actual):
    """Only an explicit named profile may supersede legacy workspace preferences."""
    _verify_profile(declaration['config'], actual)
    expected = declaration['config']
    multi_agent = expected.get('features', {}).get('multi_agent', False)
    web = expected.get('web_search', 'disabled')
    servers = actual.get('mcp_servers')
    features = actual.get('features')
    if (not isinstance(servers, dict) or any(not isinstance(item, dict) or item.get('enabled') is not False
                                            for item in servers.values())
            or not isinstance(features, dict)
            or any(features.get(key) is not False for key in ('apps', 'plugins'))
            or type(multi_agent) is not bool or features.get('multi_agent') is not multi_agent
            or web not in ('disabled', 'cached', 'live') or actual.get('web_search') != web
            or actual.get('approval_policy') != 'never'
            or actual.get('notify') != []
            or actual.get('sandbox_mode') not in (None, 'workspace-write', 'read-only')):
        raise ValueError('Native Worker configuration differs from declaration')


def invocation(argv):
    """Translate only the existing supported exec contract; reject extensions."""
    if len(argv) < 3 or Path(argv[0]).name != 'codex' or argv[1] != 'exec':
        raise ValueError('App-server transport requires the standard Codex launcher')
    config, model, cwd, sandbox, pending, schema, resumed = [], None, None, None, None, None, None
    trusted, ignore = False, False
    index = 2
    while index < len(argv):
        key = argv[index]
        if key in ('-c', '--model', '-C', '--sandbox', '--output-last-message', '--output-schema'):
            if index + 1 >= len(argv):
                raise ValueError('Native option has no value')
            value = argv[index + 1]
            if key == '-c': config.extend(['-c', value])
            elif key == '--model': model = value
            elif key == '-C': cwd = value
            elif key == '--sandbox': sandbox = value
            elif key == '--output-last-message': pending = value
            elif key == '--output-schema': schema = value
            index += 2
            continue
        if key == '--dangerously-bypass-hook-trust': trusted = True
        elif key == '--ignore-user-config': ignore = True
        elif key in ('--json', '--skip-git-repo-check', '-'):
            pass
        elif key == 'resume' and resumed is None:
            resumed = ''
        elif resumed == '' and not key.startswith('-'):
            resumed = identity(key)
        else:
            raise ValueError('Unsupported native app-server launch option')
        index += 1
    if not model or not cwd or not pending:
        raise ValueError('Native app-server launch declaration unavailable')
    if resumed == '': raise ValueError('Native resume identity unavailable')
    values = {}
    def merge(target, update):
        for key,value in update.items():
            if isinstance(value,dict) and isinstance(target.get(key),dict): merge(target[key],value)
            else: target[key]=value
    for index in range(1, len(config), 2):
        parsed=tomllib.loads(config[index])
        # Dotted CLI assignments address a leaf, so successive feature/hook
        # assignments must preserve their siblings. Whole-table assignments
        # replace that table, matching the native config override operation.
        assignment=config[index].split('=',1)[0].strip()
        if '.' in assignment: merge(values,parsed)
        else: values.update(parsed)
    # Native values, including the exact bridge/config declarations, remain CLI
    # config overrides. The caller owns ignore-user-config's readonly overlay.
    command = [argv[0], '-C', cwd, *config]
    if 'default_permissions' in values or 'permissions' in values:
        if (sandbox is not None or 'sandbox_mode' in values or 'sandbox_workspace_write' in values
                or values.get('default_permissions') != NATIVE_PROFILE
                or not isinstance(values.get('permissions'), dict)
                or set(values['permissions']) != {NATIVE_PROFILE}):
            raise ValueError('Conflicting native permission declarations')
        _verify_profile(values, values)
    elif sandbox in ('read-only', 'workspace-write', 'danger-full-access'):
        command.extend(['-c', 'sandbox_mode='+json.dumps(sandbox)])
    else:
        raise ValueError('Native app-server launch declaration unavailable')
    if trusted: command.append('--dangerously-bypass-hook-trust')
    command.extend(['app-server', '--stdio'])
    return dict(command=command, model=model, cwd=cwd, sandbox=sandbox, pending=Path(pending),
        schema=Path(schema) if schema else None, resumed=resumed, config=values, ignore_user_config=ignore,
        trusted_hook_bypass=trusted)


SERVER_APPROVAL_METHODS = frozenset({
    'item/commandExecution/requestApproval',
    'item/fileChange/requestApproval',
    'item/tool/requestUserInput',
})


def _control_string(raw):
    """Decode a JSON control string with at most 256 UTF-8 output bytes."""
    if len(raw)>1538 or len(raw)<2 or raw[:1]!=b'"' or raw[-1:]!=b'"':return None
    output=bytearray();position=1
    simple={34:b'"',92:b'\\',47:b'/',98:b'\b',102:b'\f',110:b'\n',114:b'\r',116:b'\t'}
    try:
        while position<len(raw)-1:
            tag=raw[position];position+=1
            if tag==92:
                escape=raw[position];position+=1
                if escape in simple:output.extend(simple[escape])
                elif escape==117:
                    def hex4():
                        nonlocal position
                        part=raw[position:position+4];position+=4
                        if not re.fullmatch(rb'[0-9a-fA-F]{4}',part):raise ValueError
                        return int(part,16)
                    code=hex4()
                    if 0xD800<=code<=0xDBFF:
                        if raw[position:position+2]!=b'\\u':return None
                        position+=2;low=hex4()
                        if not 0xDC00<=low<=0xDFFF:return None
                        code=0x10000+((code-0xD800)<<10)+low-0xDC00
                    elif 0xDC00<=code<=0xDFFF:return None
                    output.extend(chr(code).encode('utf-8'))
                else:return None
            elif tag<32 or tag==34:return None
            else:output.append(tag)
            if len(output)>256:return None
        return output.decode('utf-8') if position==len(raw)-1 else None
    except (ValueError,IndexError,UnicodeError):return None


def _top_level_controls(line, limit=MAX_HEADER):
    """Scan top-level controls within an explicit byte bound; skip bodies."""
    header=line[:limit]
    controls={};depth=0;position=0
    while position<len(header):
        tag=header[position]
        if tag==34:
            start=position;position+=1
            while position<len(header) and header[position]!=34:
                position+=2 if header[position]==92 else 1
            if position>=len(header):break
            position+=1
            key=header[start:position]
            if depth==1 and key in (b'"id"',b'"method"'):
                rest=header[position:]
                match=re.match(rb'\s*:\s*("(?:[^"\\\x00-\x1f]|\\.)*"|-?[0-9]+)(?=\s*[,}])',rest)
                if re.match(rb'\s*:',rest):
                    if key in controls:return {b'"method"':b''}
                    controls[key]=match[1] if match else b''
            continue
        if tag in (123,91):depth+=1
        elif tag in (125,93):
            depth-=1
            if depth<=0:break
        elif depth==0 and tag not in (32,9,10,13):break
        position+=1
    return controls


def _control_method(controls):
    raw=controls.get(b'"method"',b'')
    return _control_string(raw)


def _control_id(controls):
    raw=controls.get(b'"id"',b'')
    if raw.startswith(b'"'):return _control_string(raw)
    try:return int(raw) if len(raw)<=256 else None
    except ValueError:return None


def _server_request_id(line):
    controls=_top_level_controls(line)
    request_id=_control_id(controls)
    if _control_method(controls) not in SERVER_APPROVAL_METHODS or request_id is None:return False,None
    return True,request_id


def _server_request_line(line):
    return _server_request_id(line)[0]


def selected_line(line):
    """Route bounded controls by top-level method regardless of field order."""
    controls=_top_level_controls(line,limit=len(line) if len(line)<=MAX_INVENTORY else MAX_HEADER)
    name=_control_method(controls)
    if name in SERVER_APPROVAL_METHODS:return len(line)<=MAX_EVENT and _control_id(controls) is not None
    if b'"method"' not in controls:
        request_id=_control_id(controls)
        if request_id in INVENTORY_IDS:
            return len(line) <= MAX_INVENTORY
        return (len(line)<=MAX_EVENT and (type(request_id) is int and request_id in (1,2,3)
            or isinstance(request_id,str) and (request_id == 'interrupt-stall'
                or re.fullmatch(r'input-[0-9a-f]{32}',request_id) is not None)))
    if name in {'turn/started','turn/completed'}:return True
    if name in {'thread/tokenUsage/updated','error','serverRequest/resolved'}:return len(line)<=MAX_EVENT
    if name=='item/completed':
        header=line[:MAX_HEADER]
        item=re.search(rb'"item"\s*:\s*\{\s*"(?:type"\s*:\s*"([A-Za-z]+)|id"\s*:\s*"[A-Za-z0-9_-]{1,256}"\s*,\s*"type"\s*:\s*"([A-Za-z]+))"',header)
        kind=(item[1] or item[2]) if item is not None else None
        return kind==b'agentMessage' or kind==b'contextCompaction' and len(line)<=MAX_EVENT
    return False


def native_lines(stream):
    """Stream full assistant finals; compact selection never limits originals."""
    while True:
        prefix=stream.readline(MAX_HEADER)
        if not prefix:return
        controls=_top_level_controls(prefix)
        name=_control_method(controls)
        if name in SERVER_APPROVAL_METHODS:
            request_id=_control_id(controls)
            # Approval bodies are opaque, even when larger than MAX_EVENT.
            if request_id is not None:_LineReader(stream,prefix).drain()
            else:
                projected=_stream_message(stream,prefix,dict(id=True,method=True),optional=True)
                request_id=projected.get('id') if isinstance(projected,dict) else None
                if Transport._approval_key(request_id) is None:request_id=None
            yield dict(method='scidiscovery/approvalRequest',params=dict(requestId=request_id))
            continue
        method=name=='item/completed'
        lifecycle=name in ('item/started','item/completed')
        delta=name in PROGRESS_DELTAS
        if lifecycle or delta:
            # The selected shape never decodes arguments, output, deltas or
            # reasoning text, including bodies larger than MAX_EVENT. Only
            # exact params.item.type can select the assistant text decoder.
            projected = _stream_message(stream, prefix, dict(method=True,
                params=dict(threadId=True, turnId=True, itemId=True,
                    item=dict(id=True, type=True, status=True, phase=True,
                        text='assistant' if method else None))), optional=True)
            params = projected.get('params') if isinstance(projected,dict) else None
            item = params.get('item') if isinstance(params,dict) else None
            identifiers = ((params.get('threadId'),params.get('turnId'),
                params.get('itemId') if delta else item.get('id'))
                if isinstance(params,dict) and (delta or isinstance(item,dict)) else ())
            if (method and isinstance(item,dict)
                    and item.get('type') in ('agentMessage','contextCompaction')):
                # A genuine control remains strict even when its type followed
                # opaque fields outside the header selection window.
                yield projected
            elif identifiers and all(isinstance(value,str) and IDENTITY.fullmatch(value) for value in identifiers):
                yield projected
            elif projected is None:
                yield dict(method='scidiscovery/progressDropped',params={})
            elif (lifecycle and not method and isinstance(params,dict) and isinstance(params.get('threadId'),str)
                    and IDENTITY.fullmatch(params['threadId'])):
                yield dict(method='scidiscovery/progressDropped',params=dict(threadId=params['threadId']))
            continue
        if name in ('turn/started','turn/completed'):
            yield terminal_message(stream,prefix)
            continue
        # Buffer at most one byte past the inventory bound. For larger
        # frames stream only the controls, since the RPC id can come last.
        line=prefix
        while not line.endswith(b'\n') and len(line)<=MAX_INVENTORY:
            part=stream.readline(min(65536,MAX_INVENTORY+1-len(line)))
            if not part:break
            line+=part
        if len(line)>MAX_INVENTORY:
            reply=_stream_message(stream,line,_REPLY_CONTROLS,optional=True)
            if isinstance(reply,dict) and 'method' not in reply and reply.get('id') in INVENTORY_IDS:
                raise ValueError('Native permission profile exceeds the metadata limit')
            continue
        controls=_top_level_controls(line,limit=len(line))
        if len(line)>MAX_EVENT and (b'"method"' in controls or _control_id(controls) not in INVENTORY_IDS):
            continue
        name=_control_method(controls)
        if name in SERVER_APPROVAL_METHODS:
            yield dict(method='scidiscovery/approvalRequest',params=dict(requestId=_control_id(controls)))
            continue
        if b'"method"' in controls and name not in {'thread/tokenUsage/updated','turn/started',
                'turn/completed','error','serverRequest/resolved'}:continue
        if not selected_line(line):continue
        if name in ('turn/started','turn/completed'):
            yield terminal_message(stream,line)
            continue
        # The private inventory must retain exact hook commands for comparison.
        value = json.loads(line) if _control_id(controls) == 'worker-hooks' else metadata_json(line)
        if not isinstance(value, dict): raise ValueError('Native RPC shape invalid')
        yield value


def hook_inventory_digest(inventory):
    """Bind all qualified hooks without copying system policy commands into argv."""
    # The trusted launch can upgrade session flags from untrusted to trusted.
    # No system hook or other field may change between the two inventories.
    normalized = {key: (dict(hook, trustStatus='trusted')
        if hook.get('source') == 'sessionFlags' and not hook['isManaged']
        and hook['trustStatus'] == 'untrusted' else hook) for key, hook in inventory.items()}
    data = json.dumps(normalized, sort_keys=True, allow_nan=False, separators=(',', ':'))
    return hashlib.sha256(data.encode()).hexdigest()


class Transport:
    def __init__(self, declaration, *, emit, send):
        self.declaration, self.emit, self.send = declaration, emit, send
        features = declaration['config'].get('features')
        self.multi_agent = isinstance(features, dict) and features.get('multi_agent') is True
        self.stage = 1
        self.pending_check = None
        self.thread, self.turn, self.final = None, None, None
        self.finished = False
        self.completed = False
        self.turn_submission_possible = False
        self.input_pending = {}
        self.input_seen = set()
        self.progress_items = {}
        self.active_other_items = set()
        self.active_compactions = set()
        self.progress_limited = False
        self.pending_approvals = set()
        self._stall = StallClock()
        self.stall_emitted = False

    @property
    def last_progress_at(self):
        return self._stall.last_progress_at

    @last_progress_at.setter
    def last_progress_at(self, value):
        self._stall.last_progress_at = value

    @property
    def stall_requested_at(self):
        return self._stall.stall_requested_at

    @stall_requested_at.setter
    def stall_requested_at(self, value):
        self._stall.stall_requested_at = value

    @property
    def stalled(self):
        return self._stall.stalled

    @stalled.setter
    def stalled(self, value):
        self._stall.stalled = value

    @property
    def waiting_for_approval(self):
        return bool(self.pending_approvals)

    @staticmethod
    def _approval_key(value):
        if type(value) is int:return ('int',value)
        if isinstance(value,str) and 1 <= len(value) <= 256:return ('str',value)
        return None

    def _progress(self, method, params):
        """Optional matched lifecycle; never a completion or timeout decision."""
        if (self.finished or self.thread is None or self.turn is None
                or params.get('threadId') != self.thread or params.get('turnId') != self.turn):
            return
        item = params.get('item')
        if not isinstance(item, dict): item = {}
        item_id = params.get('itemId') if method in PROGRESS_DELTAS else item.get('id')
        if not isinstance(item_id, str) or IDENTITY.fullmatch(item_id) is None:
            return
        if method == 'item/started':
            item_type=item.get('type')
            phase = PROGRESS_ITEMS.get(item_type) if isinstance(item_type,str) else None
            if isinstance(item_type,str) and item_type not in PROGRESS_ITEMS:
                active=(self.active_compactions if item_type=='contextCompaction' else self.active_other_items)
                if len(active) >= 256 and item_id not in active:
                    self.progress_limited = True
                    self.progress_items.clear()
                    self.active_other_items.clear()
                    self.active_compactions.clear()
                    self.emit(dict(type='native.progress_limited'))
                else:
                    active.add(item_id)
                    self.last_progress_at = time.monotonic()
                return
            if phase is None or item_id in self.progress_items:
                return
            if len(self.progress_items) >= 256:
                self.progress_limited = True
                self.emit(dict(type='native.progress_limited'))
                self.progress_items.clear()
                self.active_other_items.clear()
                self.active_compactions.clear()
                return
            if phase == 'tool' and item.get('status') != 'inProgress': return
            self.progress_items[item_id] = item['type']
            state = 'started'
        else:
            if method == 'item/completed' and item_id in self.active_other_items:
                self.active_other_items.remove(item_id)
                self.last_progress_at = time.monotonic()
                return
            item_type = self.progress_items.get(item_id)
            if item_type is None:
                return
            if method in PROGRESS_DELTAS:
                if item_type != PROGRESS_DELTAS[method]: return
                state = 'progress'
            else:
                if item.get('type') != item_type:
                    # A matching completion with unusable type metadata cannot
                    # leave the previously observed interval running forever.
                    self.progress_items.clear()
                    self.active_other_items.clear()
                    self.active_compactions.clear()
                    self.progress_limited = True
                    self.emit(dict(type='native.progress_limited'))
                    return
                # item/completed is the lifecycle fact. Optional status enums
                # can evolve without leaving a matched tool falsely open.
                del self.progress_items[item_id]
                state = 'completed'
            phase = PROGRESS_ITEMS[item_type]
        self.last_progress_at = time.monotonic()
        self.emit(dict(type='native.progress', progress=dict(phase=phase, state=state,
            thread_id=self.thread, turn_id=self.turn, item_id=item_id)))

    def has_open_tool(self):
        return (any(PROGRESS_ITEMS.get(item_type)=='tool' for item_type in self.progress_items.values())
            or bool(self.active_other_items) or bool(self.active_compactions))

    def check_stall(self, now, *, stall_seconds, grace_seconds):
        if self.finished:return 'continue'
        active = bool(self.stage>=4 and self.thread is not None and self.turn is not None
            and not self.progress_limited and not self.waiting_for_approval
            and not self.multi_agent and not self.has_open_tool())
        action = self._stall.check(now, active=active, stall_seconds=stall_seconds, grace_seconds=grace_seconds)
        if action == 'interrupt':
            try:self.send(dict(id='interrupt-stall',method='turn/interrupt',
                params=dict(threadId=self.thread,turnId=self.turn)))
            except (OSError,ValueError):return 'abort'
            return 'interrupt_sent'
        return action

    def queue_input(self, request):
        """Append advice to the exact existing turn, without another model call."""
        identity = 'input-' + request['input_id']
        if identity in self.input_seen:
            return
        self.input_seen.add(identity)
        if self.finished or self.stage < 4 or request['binding']['thread'] != self.thread or request['binding']['turn'] != self.turn:
            self.emit(Inbox.receipt(request, 'unavailable', not_submitted=True))
            return
        self.input_pending[identity] = request
        self.emit(Inbox.receipt(request, 'submitting'))
        try:
            self.send(dict(id=identity, method='turn/steer', params=dict(threadId=self.thread,
                expectedTurnId=self.turn, input=[dict(type='text', text=request['payload'])],
                clientUserMessageId=request['input_id'])))
        except (OSError, ValueError) as error:
            self.input_pending.pop(identity, None)
            self.emit(Inbox.receipt(request, 'unknown',public_error=exception_diagnostic(error)))

    def finish_inputs(self):
        for request in self.input_pending.values():
            self.emit(Inbox.receipt(request, 'unknown',public_error=dict(code='steer_acknowledgement_missing',
                diagnostic='The original turn/steer advice has no matching native acknowledgement before transport closure. '
                    'This concerns only advice delivery; it does not establish failure of the main native turn.')))
        self.input_pending.clear()

    def initialize(self):
        self.send(dict(id=1, method='initialize', params=dict(
            clientInfo=dict(name='scidiscovery-native', version='1'),
            capabilities=dict(experimentalApi=True))))

    def _start_thread(self):
        self.stage = 2
        self.send(dict(id=2, method='thread/resume' if self.declaration['resumed'] else 'thread/start',
            params=self._thread_params()))

    def _thread_params(self):
        d = self.declaration
        value = dict(model=d['model'], cwd=d['cwd'], approvalPolicy='never')
        if d.get('sandbox') is None:
            value['permissions'] = NATIVE_PROFILE
        else:
            value['sandbox'] = d['sandbox']
        # Native exec forwards its already-qualified session bypass through
        # this supported thread config override; the top-level CLI flag alone
        # does not apply it to app-server thread/start or thread/resume.
        if d.get('trusted_hook_bypass') is True:value['config']=dict(bypass_hook_trust=True)
        if d['config'].get('developer_instructions') is not None:
            value['developerInstructions']=d['config']['developer_instructions']
        if d['config'].get('service_tier') is not None: value['serviceTier'] = d['config']['service_tier']
        if d['resumed']:
            value.update(threadId=d['resumed'], excludeTurns=True)
        else:
            value.update(experimentalRawEvents=False, allowProviderModelFallback=False)
        return value

    def _turn_params(self, prompt):
        d = self.declaration
        value = dict(threadId=self.thread, input=[dict(type='text', text=prompt)],
            model=d['model'], approvalPolicy='never')
        if d['config'].get('model_reasoning_effort') is not None:
            value['effort'] = d['config']['model_reasoning_effort']
        if d['config'].get('service_tier') is not None:
            value['serviceTier'] = d['config']['service_tier']
        if d['schema'] is not None:
            value['outputSchema'] = json.loads(d['schema'].read_bytes())
        return value

    def _permissions_match(self, actual):
        return not self._permission_mismatches(actual)

    def _permission_mismatches(self, actual):
        if not isinstance(actual, dict): return ['sandbox_shape']
        mode = self.declaration['sandbox']
        expected_type = {'read-only':'readOnly', 'workspace-write':'workspaceWrite',
            'danger-full-access':'dangerFullAccess'}[mode]
        if actual.get('type') != expected_type: return ['sandbox_type']
        if mode == 'danger-full-access': return []
        mismatches=[]
        configured = self.declaration['config'].get('sandbox_workspace_write') or {}
        network = configured.get('network_access', False) if mode == 'workspace-write' else False
        if actual.get('networkAccess', False) != network:mismatches.append('sandbox_network')
        if mode == 'read-only': return mismatches
        roots = actual.get('writableRoots', [])
        declared = configured.get('writable_roots', [])
        if (not isinstance(roots, list) or any(not isinstance(path,str) for path in roots)
                or not set(roots).issubset({*declared, self.declaration['cwd']})
                or not set(declared).issubset(set(roots))):mismatches.append('sandbox_roots')
        if actual.get('excludeSlashTmp',False)!=configured.get('exclude_slash_tmp',False):mismatches.append('sandbox_slash_tmp')
        if actual.get('excludeTmpdirEnvVar',False)!=configured.get('exclude_tmpdir_env_var',False):mismatches.append('sandbox_tmpdir')
        return mismatches

    def receive(self, message, prompt):
        if (message.get('method') == 'scidiscovery/approvalRequest'
                or isinstance(message.get('method'), str)
                and message['method'] in SERVER_APPROVAL_METHODS
                and 'result' not in message and 'error' not in message):
            params=message.get('params')
            request_id=(params.get('requestId') if isinstance(params,dict) else None)
            if request_id is None:request_id=message.get('id')
            key=self._approval_key(request_id) or ('unidentified',None)
            if len(self.pending_approvals) >= 256 and key not in self.pending_approvals:
                self.progress_limited = True
                self.progress_items.clear()
                self.active_other_items.clear()
                self.active_compactions.clear()
                self.emit(dict(type='native.progress_limited'))
            else:self.pending_approvals.add(key)
            return
        if message.get('id')=='interrupt-stall':return
        if message.get('type')=='native.progress_limited':
            self.progress_limited = True
            self.progress_items.clear()
            self.active_other_items.clear()
            self.active_compactions.clear()
            return
        if message.get('method')=='scidiscovery/progressDropped':
            params=message.get('params')
            thread=params.get('threadId') if isinstance(params,dict) else None
            if (self.multi_agent and self.thread is not None and isinstance(thread,str)
                    and IDENTITY.fullmatch(thread) and thread!=self.thread):return
            self.progress_limited = True
            if self.progress_items or self.active_other_items or self.active_compactions:
                self.progress_items.clear()
                self.active_other_items.clear()
                self.active_compactions.clear()
                self.emit(dict(type='native.progress_limited'))
            return
        if 'id' in message:
            request_id = message.get('id')
            if isinstance(request_id, str) and request_id.startswith('input-'):
                request = self.input_pending.pop(request_id, None)
                if request is None:
                    return
                result = message.get('result')
                if isinstance(result, dict) and result.get('turnId') == self.turn == request['binding']['turn']:
                    self.last_progress_at = time.monotonic()
                    self.emit(Inbox.receipt(request, 'accepted'))
                else:
                    error = message.get('error')
                    code = error.get('code') if isinstance(error, dict) else None
                    if type(code) is not int or not -(2**31)<=code<2**31:code=None
                    rejected = type(code) is int and code in {-32700, -32600, -32601, -32602}
                    self.emit(Inbox.receipt(request, 'unavailable' if rejected else 'unknown',
                        public_error=dict(code='steer_rpc_response_unverified',
                            diagnostic=f'The original turn/steer response has native RPC code {code} and no matching turn acknowledgement. '
                                'No safe public provider message was supplied; the main native turn remains independent.'),
                        **(dict(not_submitted=True) if rejected else {})))
                return
            if self.pending_check:
                if request_id != self.pending_check or 'error' in message:
                    raise ValueError('Native permission profile response unavailable')
                if self.pending_check == 'profile':
                    _verify_worker_config(self.declaration, message.get('result', {}).get('config') or {})
                    if self.declaration['trusted_hook_bypass']:
                        self.pending_check = 'worker-hooks'
                        self.send(dict(id=self.pending_check, method='hooks/list',
                                       params=dict(cwds=[self.declaration['cwd']])))
                        return
                else:
                    if __package__:
                        from . import budget_notice
                    else:
                        import budget_notice
                    expected = self.declaration.get('qualified_hooks')
                    if expected is not None:
                        actual = budget_notice.inventory(message.get('result'), self.declaration['cwd'])
                        if hook_inventory_digest(actual) != expected:
                            raise ValueError('Native hook inventory changed after preflight')
                    else:
                        budget_notice.validate_hook_trust(None, message.get('result'),
                            self.declaration['config']['hooks'], self.declaration['cwd'], owned_config=True)
                self.pending_check = None
                self._start_thread()
                return
            if message.get('id') != self.stage:
                raise ValueError('Native RPC submission response unavailable')
            if 'error' in message:
                error=message['error'];code=error.get('code') if isinstance(error,dict) else None
                if type(code) is not int or not -(2**31)<=code<2**31:code=None
                self.emit(dict(type='error',rpc_rejection=dict(code=code,stage=self.stage,
                    not_accepted=self.stage<3 or code in {-32700,-32600,-32601,-32602}),
                    message=f'Native RPC rejected the original request with code {code}, stage {self.stage}; no safe public provider message was supplied.'))
                raise ValueError('Native RPC submission response unavailable')
            if not isinstance(message.get('result'),dict):
                raise ValueError('Native RPC submission response unavailable')
            result = message['result']
            if self.stage == 1:
                self.send(dict(method='initialized'))
                if self.declaration['sandbox'] is None:
                    self.pending_check = 'profile'
                    self.send(dict(id='profile', method='config/read', params=dict(cwd=self.declaration['cwd'])))
                else:
                    self._start_thread()
            elif self.stage == 2:
                thread = result.get('thread')
                if not isinstance(thread,dict):raise ValueError('Native thread launch metadata unavailable')
                self.thread=identity(thread.get('id'))
                requested_tier=self.declaration['config'].get('service_tier')
                effective_tier=effective_service_tier(requested_tier,result.get('serviceTier'))
                checks=[('history',thread.get('turns')!=[]),
                    ('cwd',result.get('cwd')!=self.declaration['cwd']),
                    ('model',result.get('model')!=self.declaration['model']),
                    ('approval_policy',result.get('approvalPolicy')!='never'),
                    ('resume_thread',bool(self.declaration['resumed'] and self.thread!=self.declaration['resumed'])),
                    ('reasoning_effort',self.declaration['config'].get('model_reasoning_effort') is not None
                        and result.get('reasoningEffort')!=self.declaration['config']['model_reasoning_effort']),
                    ('service_tier',requested_tier is not None
                        and ('serviceTier' not in result or effective_tier!=requested_tier))]
                mismatch_fields=[name for name,mismatch in checks if mismatch]
                if self.declaration['sandbox'] is None:
                    if (result.get('activePermissionProfile') or {}).get('id') != NATIVE_PROFILE:
                        mismatch_fields.append('active_permission_profile')
                    profile = self.declaration['config']['permissions'][NATIVE_PROFILE]
                    writes = {path for path, mode in profile['filesystem'].items() if mode == 'write'}
                    policy = result.get('sandbox') or {}
                    # Only readOnly may omit networkAccess when networking is disabled.
                    network = policy.get('networkAccess', None if writes else False)
                    if (policy.get('type') != ('workspaceWrite' if writes else 'readOnly')
                            or network is not profile['network']['enabled']
                            or set(policy.get('writableRoots', [])) != writes
                            or writes and (policy.get('excludeTmpdirEnvVar') is not True
                                           or policy.get('excludeSlashTmp') is not True)):
                        mismatch_fields.append('effective_sandbox')
                else:
                    mismatch_fields.extend(self._permission_mismatches(result.get('sandbox')))
                if mismatch_fields:
                    # Retain an actual created/resumed identity even when it
                    # fails qualification. It cannot confer a participant proof
                    # or authorize retrying an uncertain original submission.
                    self.emit(dict(type='thread.observed',thread_id=self.thread,transport='codex_app_server',
                        rpc_request_id=2,qualified=False,mismatch_fields=mismatch_fields,
                        service_tier_wire_classification=service_tier_classification(result)))
                    print('Native app-server launch mismatch fields: '+','.join(mismatch_fields),file=sys.stderr)
                    raise ValueError('Native thread launch did not match declaration')
                self.emit(dict(type='thread.started', thread_id=self.thread, transport='codex_app_server',
                    rpc_method='thread/resume' if self.declaration['resumed'] else 'thread/start',
                    rpc_request_id=2, requested_thread_id=self.declaration['resumed'],
                    model=result['model'], workspace=result['cwd'],
                    requested_profile=dict(model=self.declaration['model'],
                        reasoning_effort=self.declaration['config'].get('model_reasoning_effort'),
                        service_tier=self.declaration['config'].get('service_tier')),
                    effective_profile=dict(model=result['model'],reasoning_effort=result.get('reasoningEffort'),
                        service_tier=effective_tier),
                    service_tier_wire_classification=service_tier_classification(result)))
                self.stage = 3
                request=dict(id=3,method='turn/start',params=self._turn_params(prompt))
                # Mark before writing: a short/broken write gives no proof
                # that the provider did not accept this original call.
                self.turn_submission_possible = True
                self.send(request)
            else:
                self._bind_turn(result.get('turn'))
                self.stage = 4
                self.last_progress_at = time.monotonic()
            return
        params = message.get('params')
        if not isinstance(params, dict): raise ValueError('Native notification metadata invalid')
        thread = params.get('threadId')
        if (self.multi_agent and self.thread is not None and isinstance(thread, str)
                and IDENTITY.fullmatch(thread) is not None and thread != self.thread):
            # Native multi-agent notifications share this connection. Only the
            # owned root thread can supply its errors, lifecycle or evidence.
            return
        method = message.get('method')
        if method == 'serverRequest/resolved':
            if params.get('threadId') is not None and params.get('threadId') != self.thread:
                raise ValueError('Native notification thread changed')
            key=self._approval_key(params.get('requestId'))
            if key is not None:self.pending_approvals.discard(key)
            elif params.get('requestId') is None:self.pending_approvals.discard(('unidentified',None))
            self.last_progress_at = time.monotonic()
            return
        item = params.get('item')
        if method == 'item/started' or method in PROGRESS_DELTAS:
            self._progress(method, params)
            return
        if (method == 'item/completed' and isinstance(item,dict)
                and item.get('type') not in ('agentMessage','contextCompaction')):
            # Let matched tracking handle evolving types; foreign or untracked
            # optional items carry no public/control fact.
            self._progress(method,params)
            return
        if method == 'error':
            # Error strings can contain request/tool bodies. Keep only the
            # typed fact and preserve the real terminal as the completion gate.
            error=dict(message='Native app-server error')
            matched=(self.thread is not None and self.turn is not None
                and params.get('threadId')==self.thread and params.get('turnId')==self.turn)
            code=_provider_error_code(params.get('error')) if matched else None
            if self.stalled and code!='usage_limit_exceeded':return
            if code is not None:
                error['code']=code
            self.emit(dict(type='error', error=error))
            return
        if params.get('threadId') != self.thread:
            raise ValueError('Native notification thread changed')
        if method == 'turn/started':
            self._bind_turn(params.get('turn'))
            return
        if method in {'thread/tokenUsage/updated', 'item/completed'}:
            reported_turn = identity(params.get('turnId'))
            if method == 'thread/tokenUsage/updated' and self.turn is None:
                # Resume may report thread usage before the new turn is bound.
                # This optional sample cannot establish current-turn identity
                # or be retained as current context after a later binding.
                return
            if reported_turn != self.turn:
                raise ValueError('Native notification turn changed')
        if method == 'thread/tokenUsage/updated':
            self.last_progress_at = time.monotonic()
            usage = params.get('tokenUsage')
            last = usage.get('last') if isinstance(usage, dict) else None
            used = last.get('totalTokens') if isinstance(last, dict) else None
            window = usage.get('modelContextWindow') if isinstance(usage, dict) else None
            self.emit(dict(type='context.reported', context=dict(status='last_reported', total_tokens=used,
                model_context_window=window, observed_at=time.time(), thread_id=self.thread,
                turn_id=self.turn, current_window=True)))
        elif method == 'item/completed':
            item = params.get('item')
            if not isinstance(item, dict): raise ValueError('Native public item invalid')
            if item.get('type') == 'agentMessage': self._progress(method, params)
            self.last_progress_at = time.monotonic()
            if item.get('type') == 'contextCompaction':
                item_id = item.get('id')
                if isinstance(item_id, str):
                    self.active_compactions.discard(item_id)
                else:self.active_compactions.clear()
                self.emit(dict(type='context.compacted'))
            elif item.get('type') == 'agentMessage' and isinstance(item.get('text'), str):
                spool=AssistantSpool()
                for offset in range(0,len(item['text']),32768):spool.write(item['text'][offset:offset+32768].encode('utf-8'))
                self._assistant(item,spool)
            elif item.get('type')=='agentMessage' and isinstance(item.get('text'),AssistantSpool):
                self._assistant(item,item['text'])
            elif item.get('type')=='agentMessage':raise ValueError('Native assistant text unavailable')
        elif method == 'turn/completed':
            turn = params.get('turn')
            if self.stage < 4 or self.turn is None:
                raise ValueError('Native turn metadata unavailable')
            self._bind_turn(turn)
            if turn.get('status') == 'completed':
                if self.final is None or self.final.size == 0:
                    if self.final is not None:self.final.close();self.final=None
                    self.emit(dict(type='turn.incomplete',error=dict(code='final_unavailable',
                        message='Native final assistant message unavailable')))
                else:
                    descriptor=os.open(self.declaration['pending'],os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
                    with os.fdopen(descriptor,'wb') as stream:
                        self.final.stream.seek(0)
                        while True:
                            data=self.final.stream.read(65536)
                            if not data:break
                            stream.write(data)
                        stream.flush();os.fsync(stream.fileno())
                    self.final.close();self.final=None
                    # This event is an explicit real native terminal. Billing usage
                    # remains owned by request hooks, never inferred from context.
                    self.emit(dict(type='turn.completed', native_terminal=True))
                    self.completed = True
                self.finished = True
            elif turn.get('status') in ('failed', 'interrupted'):
                error=dict(message='Native turn '+turn['status'])
                code=_provider_error_code(turn.get('error'))
                if self.stalled:
                    self.finished = True
                    quota=code=='usage_limit_exceeded'
                    self.diagnostic('turn_completion','native_execution_stopped' if quota else 'native_turn_stalled')
                    if code is None:code='native_turn_stalled'
                if code is not None:error['code']=code
                self.emit(dict(type='turn.'+turn['status'], error=error))
                if self.stalled:self.stall_emitted = True
                self.finished = True
            else:
                raise ValueError('Native terminal status unavailable')
            self.pending_approvals.clear()

    def _assistant(self,item,spool):
        final=item.get('phase') in (None,'final_answer')
        preview=spool.preview.decode('utf-8',errors='ignore')
        projected=dict(type='agent_message',text=preview,text_truncated=len(preview.encode('utf-8'))!=spool.size,native_final=final)
        if final:
            if self.final is not None:self.final.close()
            self.final=spool
            projected.update(native_final=True,final_binding=spool.binding())
        else:spool.close()
        self.emit(dict(type='item.completed',item=projected))

    def close(self):
        if self.final is not None:self.final.close();self.final=None

    def diagnostic(self, phase, code, *, error=None):
        self.emit(_diagnostic_event(phase, code,
            'terminal' if self.finished else 'unknown' if self.turn_submission_possible else 'not_submitted',
            thread_bound=self.thread is not None, turn_bound=self.turn is not None,
            public_error=exception_diagnostic(error) if error is not None else None))

    def _bind_turn(self, turn):
        if not isinstance(turn, dict): raise ValueError('Native turn metadata unavailable')
        current = identity(turn.get('id'))
        if self.turn is not None and current != self.turn: raise ValueError('Native turn changed')
        self.last_progress_at = time.monotonic()
        if self.turn is None:
            self.turn = current
            self.emit(dict(type='turn.started', turn_id=current))


def run(argv, prompt, *, output=sys.stdout, input_path=None, stall_seconds=None, stall_grace_seconds=None):
    try:
        stall_seconds=_stall_setting(stall_seconds,STALL_SECONDS_ENV,DEFAULT_STALL_SECONDS)
        stall_grace_seconds=_stall_setting(stall_grace_seconds,STALL_GRACE_SECONDS_ENV,DEFAULT_STALL_GRACE_SECONDS)
        qualified = None
        if argv[:1] == ['--qualified-hooks']:
            if len(argv) < 4 or argv[2] != '--' or not re.fullmatch('[0-9a-f]{64}', argv[1]):
                raise ValueError('Native hook preflight binding unavailable')
            qualified, argv = argv[1], argv[3:]
        d = invocation(argv)
        if qualified is not None:
            if not d['trusted_hook_bypass'] or d['sandbox'] is not None:
                raise ValueError('Unexpected native hook preflight binding')
            d['qualified_hooks'] = qualified
    except Exception as error:
        error._scid_never_submitted=True
        raise
    def emit(value):
        output.write(json.dumps(value, ensure_ascii=False, separators=(',', ':'))+'\n')
        output.flush()
    # Inherit the outer native group. The existing controller owns group
    # termination; this helper must never create an untracked new session.
    # Only this transport consumes the controller's turn inbox.
    child_env = os.environ.copy()
    child_env.pop(INPUT_ENV, None)
    try:
        process = subprocess.Popen(d['command'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=None, env=child_env)
    except Exception as error:
        error._scid_never_submitted=True
        raise
    def send(value):
        process.stdin.write((json.dumps(value, ensure_ascii=False, separators=(',', ':'))+'\n').encode())
        process.stdin.flush()
    transport = Transport(d, emit=emit, send=send)
    inbox = Inbox(input_path) if input_path is not None else None
    phase='initialization_submit'
    try:
        transport.initialize()
        messages = queue.Queue()
        def read_messages():
            try:
                for message in native_lines(process.stdout):
                    messages.put((message, None))
            except BaseException as error:
                messages.put((None, error))
            finally:
                messages.put((None, None))
        reader = threading.Thread(target=read_messages, daemon=True)
        reader.start()
        while True:
            if transport.check_stall(time.monotonic(),stall_seconds=stall_seconds,
                    grace_seconds=stall_grace_seconds)=='abort':break
            if inbox is not None and transport.stage >= 4 and not transport.finished:
                for request in inbox.requests(transport.thread, transport.turn):
                    transport.queue_input(request)
            phase='event_projection'
            wait_timeout = transport._stall.wait_timeout(time.monotonic(), default=.1, grace_seconds=stall_grace_seconds)
            try: message, reader_error = messages.get(timeout=wait_timeout)
            except queue.Empty: continue
            if transport.stall_requested_at is not None and transport.check_stall(time.monotonic(),stall_seconds=stall_seconds,
                    grace_seconds=stall_grace_seconds)=='abort':break
            if reader_error is not None:
                raise reader_error
            if message is None:
                break
            phase=({1:'initialization_response',2:'thread_response',3:'turn_response'}.get(message.get('id'),'rpc_response')
                if 'id' in message else {'turn/completed':'turn_completion','turn/started':'turn_start_notice',
                    'item/completed':'assistant_or_compaction','thread/tokenUsage/updated':'context_report'}.get(
                        message.get('method'),'native_notification'))
            try:transport.receive(message,prompt)
            finally:
                item=(message.get('params') or {}).get('item') or {}
                spool=item.get('text')
                if isinstance(spool,AssistantSpool) and spool is not transport.final:spool.close()
            if transport.finished: break
        if transport.stalled and not transport.completed:
            if not transport.stall_emitted:
                transport.diagnostic('turn_completion' if transport.finished else 'event_stream','native_turn_stalled')
                emit(_stall_error_event())
            print('Native app-server transport diagnostic: native_turn_stalled',file=sys.stderr)
            return 1
        if not transport.finished:
            transport.diagnostic('event_stream','native_terminal_unreported')
            print('Native app-server transport diagnostic: '+json.dumps(dict(error_stage='event_stream',
                error_code='native_terminal_unreported')),file=sys.stderr)
        elif not transport.completed:
            transport.diagnostic('turn_completion','native_execution_stopped')
        return 0 if transport.completed else 1
    except Exception as error:
        error._scid_transport_stage=phase
        transport.diagnostic(phase,diagnostic_code(error),error=error)
        error._scid_diagnostic_emitted=True
        raise
    finally:
        try:
            transport.finish_inputs()
            transport.close()
            try:process.stdin.close()
            except BrokenPipeError:pass
            if process.poll() is None: process.terminate()
            try: process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=2)
            process.stdout.close()
        except Exception as error:
            error._scid_transport_stage='native_cleanup'
            transport.diagnostic('native_cleanup',diagnostic_code(error),error=error)
            error._scid_diagnostic_emitted=True
            raise


def diagnostic_code(error):
    codes={'Native terminal status unavailable':'terminal_status_unavailable',
        'Native final assistant message unavailable':'final_unavailable',
        'Native assistant text unavailable':'assistant_text_unavailable',
        'Native notification turn changed':'turn_identity_changed',
        'Native turn changed':'turn_identity_changed',
        'Native notification thread changed':'thread_identity_changed',
        'Native thread launch did not match declaration':'launch_binding_mismatch',
        'Native RPC submission response unavailable':'rpc_response_unavailable',
        'Native metadata scalar invalid':'metadata_scalar_invalid',
        'Native permission profile unavailable':'native_profile_unavailable',
        'Native permission profile differs from declaration':'native_profile_mismatch',
        'Native Worker configuration differs from declaration':'native_worker_config_mismatch',
        'Conflicting native permission declarations':'native_permission_conflict',
        'Native permission profile response unavailable':'native_profile_response_unavailable',
        'Native permission profile exceeds the metadata limit':'native_inventory_too_large',
        'Native assistant item incomplete':'assistant_item_incomplete',
        'Native opaque string framing invalid':'opaque_string_framing_invalid',
        'Native opaque string framing incomplete':'opaque_string_framing_incomplete',
        'Native opaque string control invalid':'opaque_string_control_invalid',
        'Native opaque container framing incomplete':'opaque_container_framing_incomplete',
        'Native assistant string invalid':'assistant_string_invalid',
        'Native assistant metadata invalid':'metadata_invalid',
        'Native assistant string incomplete':'assistant_string_incomplete',
        'Native assistant control character invalid':'assistant_control_character_invalid',
        'Native assistant escape invalid':'assistant_escape_invalid',
        'Native assistant unicode invalid':'assistant_unicode_invalid',
        'Native assistant surrogate invalid':'assistant_surrogate_invalid',
        'Native assistant metadata nesting invalid':'assistant_metadata_nesting_invalid',
        'Native assistant text must be a string':'assistant_text_must_be_string',
        'Native assistant metadata must be scalar':'assistant_metadata_must_be_scalar',
        'Native assistant metadata duplicated':'assistant_metadata_duplicated',
        'Native assistant metadata separator invalid':'assistant_metadata_separator_invalid',
        'Native assistant array invalid':'assistant_array_invalid',
        'Native assistant scalar invalid':'assistant_scalar_invalid',
        'Native assistant scalar missing':'assistant_scalar_missing',
        'Native assistant trailing bytes':'assistant_trailing_bytes',
        'Native metadata nesting exceeded':'metadata_nesting_exceeded',
        'Native metadata incomplete':'metadata_incomplete',
        'Native metadata object invalid':'metadata_object_invalid',
        'Native metadata key invalid':'metadata_key_invalid',
        'Native metadata separator invalid':'metadata_separator_invalid',
        'Native metadata unexpectedly contains history/items':'metadata_history_items_unexpected',
        'Native metadata roots invalid':'metadata_roots_invalid',
        'Native metadata trailing bytes':'metadata_trailing_bytes',
        'Native identity unavailable':'identity_unavailable',
        'App-server transport requires the standard Codex launcher':'standard_launcher_required',
        'Native option has no value':'launch_option_value_missing',
        'Unsupported native app-server launch option':'launch_option_unsupported',
        'Native stall interval must be finite and nonnegative':'launch_option_unsupported',
        'Native app-server launch declaration unavailable':'launch_declaration_unavailable',
        'Native resume identity unavailable':'resume_identity_unavailable',
        'Native RPC shape invalid':'rpc_shape_invalid',
        'Native thread launch metadata unavailable':'thread_launch_metadata_unavailable',
        'Native notification metadata invalid':'notification_metadata_invalid',
        'Native public item invalid':'public_item_invalid',
        'Native turn metadata unavailable':'turn_metadata_unavailable'}
    return codes.get(str(error),'native_io_error' if isinstance(error,OSError) else 'native_projection_invalid')


def exception_diagnostic(error):
    """Expose actual safe exception scalars from the standalone shim.

    Do not stringify arbitrary errors: their args can contain a request, prompt,
    launch declaration or provider body. The outer owner applies its existing
    public cleaner to this small diagnosis before any role consumes it.
    """
    kind=type(error).__name__
    note=kind;result=dict(code=kind)
    if isinstance(error,OSError) and type(error.errno) is int:
        note+=f': errno={error.errno}: {os.strerror(error.errno)}'
    elif isinstance(error,json.JSONDecodeError):
        note+=f': {error.msg[:256]} at line {error.lineno}, column {error.colno}'
    elif isinstance(error,KeyError) and error.args and isinstance(error.args[0],str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}',error.args[0]):
        note+=f': required native field {error.args[0]} is unavailable'
    elif isinstance(error,subprocess.TimeoutExpired) and type(error.timeout) in (int,float):
        note+=f': subprocess exceeded {error.timeout} seconds'
    elif isinstance(error,subprocess.CalledProcessError) and type(error.returncode) is int:
        result['returncode']=error.returncode
        note+=f': subprocess exited with code {error.returncode}'
    elif (code:=diagnostic_code(error)) not in {'native_io_error','native_projection_invalid'}:
        # Reuse the reviewed literal mapping, never arbitrary exception text.
        note+=': '+code.replace('_',' ')
    else:
        note+=': no safe scalar exception message is available; inspect the original transport diagnostic without replaying the call'
    result['diagnostic']=note
    return result


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['--']: argv = argv[1:]
    try:
        return run(argv, sys.stdin.read(), input_path=os.environ.get(INPUT_ENV))
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        # Keep real exception type and safe scalars. Arbitrary exception args
        # may contain native request bodies and are never printed.
        stage=getattr(error,'_scid_transport_stage','launch_or_declaration')
        if stage not in {'initialization_submit','event_projection','initialization_response','thread_response',
                'turn_response','rpc_response','turn_completion','turn_start_notice','assistant_or_compaction',
                'context_report','native_notification','native_cleanup'}:stage='launch_or_declaration'
        code=diagnostic_code(error)
        if not getattr(error,'_scid_diagnostic_emitted',False):
            print(json.dumps(dict(type='transport.diagnostic',diagnostic=dict(
                phase='launch_or_declaration',code=code,
                original_call_state='not_submitted' if getattr(error,'_scid_never_submitted',False) else 'unknown',
                thread_bound=False,turn_bound=False,public_error=exception_diagnostic(error))),separators=(',',':')),flush=True)
        print('Native app-server transport diagnostic: '+json.dumps(dict(error_stage=stage,error_code=code,
            public_error=exception_diagnostic(error))),file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
