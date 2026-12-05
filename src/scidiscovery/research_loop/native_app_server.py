"""One owned Codex app-server invocation, with a bounded metadata projection.

This adapter is executed inside the existing scientific namespace/process group.
It never opens a rollout or attaches another observer to an active thread. RPC
submission is single shot; an uncertain response is never retried. Tool bodies
remain opaque; only allowlisted lifecycle identities may be projected.
"""
from __future__ import annotations

import json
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
except ImportError:  # This owned shim is also launched by exact script path.
    from turn_input import Inbox, ENV as INPUT_ENV

MAX_EVENT = 65536
MAX_HEADER = 2048
IDENTITY = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
SCOPE = 'codex_app_server_single_agent_v1'
_STRING = re.compile(rb'"(?:[^"\\]|\\.)*"')
_SCALAR = re.compile(rb'(?:-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null)')
_STRING_BOUNDARY=re.compile(rb'["\\\x00-\x1f]')
# Deliberately narrow: unsupported items do not imply observable tool waits.
PROGRESS_ITEMS = {'commandExecution': 'tool', 'mcpToolCall': 'tool',
    'reasoning': 'model', 'agentMessage': 'model'}
PROGRESS_DELTAS = {'item/commandExecution/outputDelta': 'commandExecution',
    'item/reasoning/summaryTextDelta': 'reasoning', 'item/reasoning/summaryPartAdded': 'reasoning',
    'item/reasoning/textDelta': 'reasoning', 'item/agentMessage/delta': 'agentMessage'}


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
        turn=dict(id=True,status=True,error=dict(codexErrorInfo='quota')))))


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
                if output is not None:
                    if key in seen:raise ValueError('Native assistant metadata duplicated')
                    seen.add(key)
                reader.whitespace()
                if reader.pop()!=58:raise ValueError('Native assistant metadata separator invalid')
                child=selected.get(key) if output is not None else None
                if child=='assistant':
                    child=('spool' if output.get('type')=='agentMessage' else
                        'deferred' if 'type' not in output else None)
                found=value(child,depth+1)
                if output is not None and child is not None:output[key]=found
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
            try:return json.loads(raw)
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


def metadata_json(line):
    """Decode only declared public/control leaves; opaque leaves stay bytes.

    Framing advances past unselected JSON values without decoding strings or
    constructing their objects. In particular thread previews, error prose, extra
    data, and instruction paths are never interpreted or retained.
    """
    # Official v2 TurnError: retain only the typed hard-limit enum. Native
    # message/additionalDetails and object error variants remain opaque.
    turn_error = dict(codexErrorInfo='quota')
    turn = dict(id=True, status=True, items='empty', error=turn_error)
    thread = dict(id=True, turns='empty')
    policy = dict(type=True, networkAccess=True, writableRoots='strings',
        excludeSlashTmp=True, excludeTmpdirEnvVar=True)
    result = dict(thread=thread, turn=turn, turnId=True, cwd=True, model=True, approvalPolicy=True,
        sandbox=policy, reasoningEffort=True, serviceTier=True)
    params = dict(threadId=True, turnId=True, turn=turn, error=turn_error,
        tokenUsage=dict(last=dict(totalTokens=True), modelContextWindow=True),
        item=dict(id=True, type=True, text=True, phase=True))
    shape = dict(id=True, result=result, method=True, params=params, error=dict(code=True))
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
            output = {} if isinstance(selected, dict) else None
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
                if output is not None and (len(match[0]) > 256 or key in seen):
                    raise ValueError('Native metadata key invalid')
                if output is not None: seen.add(key)
                position = match.end(); whitespace()
                if position >= len(line) or line[position] != 58: raise ValueError('Native metadata separator invalid')
                position += 1
                child = selected.get(key) if output is not None else None
                found = value(child, depth + 1)
                if output is not None and child is not None: output[key] = found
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
    if not model or not cwd or not pending or sandbox not in ('read-only', 'workspace-write', 'danger-full-access'):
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
    command = [argv[0], '-C', cwd, *config, '-c', 'sandbox_mode='+json.dumps(sandbox)]
    if trusted: command.append('--dangerously-bypass-hook-trust')
    command.extend(['app-server', '--stdio'])
    return dict(command=command, model=model, cwd=cwd, sandbox=sandbox, pending=Path(pending),
        schema=Path(schema) if schema else None, resumed=resumed, config=values, ignore_user_config=ignore,
        trusted_hook_bypass=trusted)


def selected_line(line):
    """Select typed controls/public assistant items before decoding their body.

    Item and delta methods carry arbitrary native tool/input/output bodies and
    are never decoded. The native terminal contract has an empty items array;
    unexpected hydrated terminal items fail closed instead of being inspected.
    """
    header = line[:MAX_HEADER]
    method = re.match(rb'^\s*\{\s*"method"\s*:\s*"([A-Za-z0-9_/]+)"', header)
    response = re.match(rb'^\s*\{\s*"id"\s*:\s*(?:[123]|"input-[0-9a-f]{32}")\s*,', header)
    if response:
        return len(line) <= MAX_EVENT
    if method is None:
        return False
    name = method[1].decode('ascii')
    if name in {'thread/tokenUsage/updated', 'turn/started', 'turn/completed', 'error'}:
        if name in {'turn/started','turn/completed'}:return True
        return len(line) <= MAX_EVENT
    if name == 'item/completed':
        item = re.search(rb'"item"\s*:\s*\{\s*"type"\s*:\s*"([A-Za-z]+)"', header)
        # Some producer versions serialize the item id before its tag.
        if item is None:
            item = re.search(rb'"item"\s*:\s*\{\s*"id"\s*:\s*"[A-Za-z0-9_-]{1,256}"\s*,\s*"type"\s*:\s*"([A-Za-z]+)"', header)
        return item is not None and (item[1]==b'agentMessage' or item[1]==b'contextCompaction' and len(line)<=MAX_EVENT)
    return False


def native_lines(stream):
    """Stream full assistant finals; compact selection never limits originals."""
    while True:
        prefix=stream.readline(MAX_HEADER)
        if not prefix:return
        method=re.match(rb'^\s*\{\s*"method"\s*:\s*"item/completed"',prefix)
        lifecycle = re.match(rb'^\s*\{\s*"method"\s*:\s*"item/(?:started|completed)"', prefix)
        delta = re.match(rb'^\s*\{\s*"method"\s*:\s*"([A-Za-z0-9_/]+)"', prefix)
        delta = delta if delta is not None and delta[1].decode('ascii') in PROGRESS_DELTAS else None
        if lifecycle is not None or delta is not None:
            # The selected shape never decodes arguments, output, deltas or
            # reasoning text, including bodies larger than MAX_EVENT. Only
            # exact params.item.type can select the assistant text decoder.
            projected = _stream_message(stream, prefix, dict(method=True,
                params=dict(threadId=True, turnId=True, itemId=True,
                    item=dict(id=True, type=True, status=True, phase=True,
                        text='assistant' if method is not None else None))), optional=True)
            params = projected.get('params') if isinstance(projected,dict) else None
            item = params.get('item') if isinstance(params,dict) else None
            identifiers = ((params.get('threadId'),params.get('turnId'),
                params.get('itemId') if delta is not None else item.get('id'))
                if isinstance(params,dict) and (delta is not None or isinstance(item,dict)) else ())
            if (method is not None and isinstance(item,dict)
                    and item.get('type') in ('agentMessage','contextCompaction')):
                # A genuine control remains strict even when its type followed
                # opaque fields outside the header selection window.
                yield projected
            elif identifiers and all(isinstance(value,str) and IDENTITY.fullmatch(value) for value in identifiers):
                yield projected
            elif projected is None:
                yield dict(method='scidiscovery/progressDropped',params={})
            continue
        terminal=re.match(rb'^\s*\{\s*"method"\s*:\s*"turn/(?:started|completed)"',prefix)
        if terminal is not None:
            yield terminal_message(stream,prefix)
            continue
        selected=selected_line(prefix)
        line=prefix if selected else b''
        part=prefix
        while part and not part.endswith(b'\n'):
            part=stream.readline(65536)
            if selected:
                if len(line)+len(part)>MAX_EVENT:selected=False;line=b''
                else:line+=part
        if selected:
            value=metadata_json(line)
            if not isinstance(value, dict): raise ValueError('Native RPC shape invalid')
            yield value


class Transport:
    def __init__(self, declaration, *, emit, send):
        self.declaration, self.emit, self.send = declaration, emit, send
        features = declaration['config'].get('features')
        self.multi_agent = isinstance(features, dict) and features.get('multi_agent') is True
        self.stage = 1
        self.thread, self.turn, self.final = None, None, None
        self.finished = False
        self.completed = False
        self.turn_submission_possible = False
        self.input_pending = {}
        self.input_seen = set()
        self.progress_items = {}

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
            if phase is None or item_id in self.progress_items:
                return
            if len(self.progress_items) >= 256:
                self.emit(dict(type='native.progress_limited'))
                self.progress_items.clear()
                return
            if phase == 'tool' and item.get('status') != 'inProgress': return
            self.progress_items[item_id] = item['type']
            state = 'started'
        else:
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
                    self.emit(dict(type='native.progress_limited'))
                    return
                # item/completed is the lifecycle fact. Optional status enums
                # can evolve without leaving a matched tool falsely open.
                del self.progress_items[item_id]
                state = 'completed'
            phase = PROGRESS_ITEMS[item_type]
        self.emit(dict(type='native.progress', progress=dict(phase=phase, state=state,
            thread_id=self.thread, turn_id=self.turn, item_id=item_id)))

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

    def _thread_params(self):
        d = self.declaration
        value = dict(model=d['model'], cwd=d['cwd'], sandbox=d['sandbox'], approvalPolicy='never')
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
        if message.get('method')=='scidiscovery/progressDropped':
            if self.progress_items:
                self.progress_items.clear()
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
                self.stage = 2
                self.send(dict(id=2, method='thread/resume' if self.declaration['resumed'] else 'thread/start',
                    params=self._thread_params()))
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
            if (self.thread is not None and self.turn is not None
                    and params.get('threadId')==self.thread and params.get('turnId')==self.turn
                    and (params.get('error') or {}).get('codexErrorInfo')=='usageLimitExceeded'):
                error['code']='usage_limit_exceeded'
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
            if item.get('type') == 'contextCompaction':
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
            self._bind_turn(turn)
            if turn.get('status') == 'completed':
                if self.final is None: raise ValueError('Native final assistant message unavailable')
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
                self.finished = True
                self.completed = True
            elif turn.get('status') in ('failed', 'interrupted'):
                error=dict(message='Native turn '+turn['status'])
                if (turn.get('error') or {}).get('codexErrorInfo')=='usageLimitExceeded':
                    error['code']='usage_limit_exceeded'
                self.emit(dict(type='turn.'+turn['status'], error=error))
                self.finished = True
            else:
                raise ValueError('Native terminal status unavailable')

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
        selected=dict(phase=phase,code=code,
            original_call_state='terminal' if self.finished else
                'unknown' if self.turn_submission_possible else 'not_submitted',
            thread_bound=self.thread is not None,turn_bound=self.turn is not None)
        if error is not None:selected['public_error']=exception_diagnostic(error)
        self.emit(dict(type='transport.diagnostic',diagnostic=selected))

    def _bind_turn(self, turn):
        if not isinstance(turn, dict): raise ValueError('Native turn metadata unavailable')
        current = identity(turn.get('id'))
        if self.turn is not None and current != self.turn: raise ValueError('Native turn changed')
        if self.turn is None:
            self.turn = current
            self.emit(dict(type='turn.started', turn_id=current))


def run(argv, prompt, *, output=sys.stdout, input_path=None):
    try:d = invocation(argv)
    except Exception as error:
        error._scid_never_submitted=True
        raise
    def emit(value):
        output.write(json.dumps(value, ensure_ascii=False, separators=(',', ':'))+'\n')
        output.flush()
    # Inherit the outer native group. The existing controller owns group
    # termination; this helper must never create an untracked new session.
    try:process = subprocess.Popen(d['command'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None)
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
            if inbox is not None and transport.stage >= 4 and not transport.finished:
                for request in inbox.requests(transport.thread, transport.turn):
                    transport.queue_input(request)
            phase='event_projection'
            try: message, reader_error = messages.get(timeout=.1)
            except queue.Empty: continue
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
