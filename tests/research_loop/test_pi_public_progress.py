"""Pi public telemetry omits placeholders without changing native originals."""
import copy

import pytest

from scidiscovery.research_loop.pi_backend import Pi


ZERO = dict(input=0, output=0, cacheRead=0, cacheWrite=0, totalTokens=0)


@pytest.fixture
def backend():
    return Pi(dict(native_launcher_argv=['pi'],
        native_options=dict(resource_mode='closed', workspace='read-only', network=True,
            web='disabled', subagents=False),
        experiment_mode='external', model='fixture/exact-model',
        reasoning_effort='high', service_tier=None))


def usage_event(kind, usage):
    if kind == 'message_end':
        return dict(type=kind, message=dict(role='assistant', content=[], usage=usage))
    if kind == 'compaction_end':
        return dict(type=kind, result=dict(usage=usage))
    if kind == 'entry_appended':
        return dict(type=kind, entry=dict(type='usage', usage=usage))
    return dict(type=kind, usage=usage)


@pytest.mark.parametrize('kind', ['message_update', 'message_end', 'compaction_end', 'entry_appended'])
def test_zero_usage_placeholders_have_no_public_event(backend, kind):
    value = usage_event(kind, copy.deepcopy(ZERO))
    if kind == 'message_update':
        value['assistantMessageEvent'] = dict(type='thinking_delta', delta='private reasoning')
    before = copy.deepcopy(value)
    assert backend.public_events(value) == []
    assert value == before


@pytest.mark.parametrize('kind, usage, expected', [
    ('message_update', dict(input=10, output=2, cacheRead=7, cacheWrite=3, totalTokens=22),
        dict(input_tokens=20, cached_input_tokens=7, output_tokens=2)),
    ('message_end', dict(input=10, output=2, cacheRead=7, cacheWrite=3, totalTokens=22),
        dict(input_tokens=20, cached_input_tokens=7, output_tokens=2)),
    ('compaction_end', dict(input=10, output=2, cacheRead=7, cacheWrite=3, totalTokens=22),
        dict(input_tokens=20, cached_input_tokens=7, output_tokens=2)),
    ('entry_appended', dict(input=10, output=2, cacheRead=7, cacheWrite=3, totalTokens=22),
        dict(input_tokens=20, cached_input_tokens=7, output_tokens=2)),
    ('message_update', dict(input=0, output=1, cacheRead=0, cacheWrite=0),
        dict(input_tokens=0, cached_input_tokens=0, output_tokens=1)),
    ('message_update', dict(input=0, output=0, cacheRead=7, cacheWrite=0),
        dict(input_tokens=7, cached_input_tokens=7, output_tokens=0)),
])
def test_positive_usage_keeps_native_conversion_and_cache_fields(backend, kind, usage, expected):
    value = usage_event(kind, copy.deepcopy(usage))
    before = copy.deepcopy(value)
    assert backend.public_events(value) == [dict(type='usage', usage=expected)]
    assert value == before


def test_zero_usage_keeps_lifecycle_and_assistant_text(backend):
    values = [
        dict(type='session', usage=copy.deepcopy(ZERO)),
        dict(type='message_end', message=dict(role='assistant', usage=copy.deepcopy(ZERO),
            content=[dict(type='thinking', thinking='Public thinking summary'),
                dict(type='text', text='Visible model output'),
                dict(type='toolCall', name='bash', arguments=dict(command='private command'))])),
        dict(type='agent_settled', aborted=False, usage=copy.deepcopy(ZERO)),
    ]
    before = copy.deepcopy(values)
    assert [event for value in values for event in backend.public_events(value)] == [
        dict(type='session.started'), dict(type='thinking', text='Public thinking summary'),
        dict(type='message', text='Visible model output'),
        dict(type='turn.completed')]
    assert values == before


@pytest.mark.parametrize('usage', [None, {}, [], dict(input=3),
    dict(ZERO, input=True), dict(ZERO, input=-1), dict(ZERO, output='1'),
    dict(ZERO, totalTokens=1), dict(unknownTokens=9)])
def test_unknown_or_malformed_usage_never_becomes_public_zero(backend, usage):
    value = usage_event('message_update', copy.deepcopy(usage))
    before = copy.deepcopy(value)
    assert backend.public_events(value) == []
    assert value == before


def bind_progress_session(backend, tmp_path):
    backend.engine.binding = dict(workspace=str(tmp_path))
    backend.engine.profile = dict(model='fixture/exact-model', reasoning_effort='high')
    assert backend.event(dict(type='session', version=3, id='session-one',
        timestamp='2026-11-22T00:00:00Z', cwd=str(tmp_path))) == dict(session='session-one')


def test_accepted_pi_lifecycle_projects_payload_free_progress_on_backend_event(backend, tmp_path):
    bind_progress_session(backend, tmp_path)
    message = dict(role='assistant', provider='fixture', model='exact-model', api='fixture',
        timestamp=1, stopReason='toolUse', usage=copy.deepcopy(ZERO),
        content=[dict(type='thinking', thinking='PRIVATE')])
    values = [
        dict(type='message_start', message=dict(role='assistant', content=[])),
        dict(type='message_update', assistantMessageEvent=dict(type='thinking_delta', delta='PRIVATE')),
        dict(type='message_end', message=message),
        dict(type='tool_execution_start', toolCallId='call-one', toolName='bash', args=dict(command='PRIVATE')),
        dict(type='tool_execution_update', toolCallId='call-one', partialResult=dict(content='PRIVATE')),
        dict(type='tool_execution_end', toolCallId='call-one', isError=False, result=dict(content='PRIVATE')),
        dict(type='compaction_start'),
        dict(type='compaction_end', aborted=False, result=dict(usage=copy.deepcopy(ZERO), summary='PRIVATE')),
        dict(type='auto_retry_start', errorMessage='PRIVATE'),
        dict(type='auto_retry_end', success=True),
    ]
    before = copy.deepcopy(values)
    observed = [backend.event(value)['progress'] for value in values]
    assert [(value['phase'], value['state']) for value in observed] == [
        ('model', 'started'), ('model', 'progress'), ('model', 'completed'), ('tool', 'started'),
        ('tool', 'progress'), ('tool', 'completed'), ('compaction', 'started'),
        ('compaction', 'completed'), ('retry', 'started'), ('retry', 'completed')]
    assert all(value['thread_id'] == 'session-one' and 'turn_id' not in value for value in observed)
    assert all(set(value) <= {'phase', 'state', 'thread_id', 'item_id'} for value in observed)
    assert all('PRIVATE' not in str(value) for value in observed)
    assert values == before
    final = dict(message, timestamp=2, stopReason='stop', content=[dict(type='text', text='Final fixture')])
    backend.event(dict(type='message_start', message=dict(role='assistant', content=[])))
    backend.event(dict(type='message_end', message=final))
    settled = backend.event(dict(type='agent_settled', aborted=False))
    assert settled == dict(completed=True, result_text='Final fixture',
        progress=dict(phase='model', state='completed', thread_id='session-one'))


def test_pi_progress_absent_for_unbound_unmatched_or_failed_lifecycle(backend, tmp_path):
    assert 'progress' not in backend.event(dict(type='tool_execution_start', toolCallId='unbound'))
    bind_progress_session(backend, tmp_path)
    assert 'progress' not in backend.event(dict(type='tool_execution_update', toolCallId='unknown', partialResult='PRIVATE'))
    assert 'progress' not in backend.event(dict(type='tool_execution_end', toolCallId='unknown', isError=True))
    assert 'progress' not in backend.event(dict(type='auto_retry_end', success=True))
    start = dict(type='tool_execution_start', toolCallId='call-one')
    assert backend.event(start)['progress']['state'] == 'started'
    assert 'progress' not in backend.event(start)


@pytest.mark.parametrize('call',['opaque/call+with space=一','ordinary-call'])
def test_pi_accepted_opaque_tool_identity_and_end_without_optional_error_flag(backend,tmp_path,call):
    bind_progress_session(backend,tmp_path)
    start=backend.event(dict(type='tool_execution_start',toolCallId=call))
    end=backend.event(dict(type='tool_execution_end',toolCallId=call,result=dict(content='PRIVATE')))
    assert start['progress']==dict(phase='tool',state='started',thread_id='session-one',item_id=call)
    assert end['progress']==dict(phase='tool',state='completed',thread_id='session-one',item_id=call)
    assert backend.engine.tools==set() and not backend.engine.failed
    assert 'progress' not in backend.event(dict(type='tool_execution_end',toolCallId=call,isError=True))


def test_pi_failure_settlement_and_retry_projection_preserve_core_recovery_facts(backend,tmp_path):
    bind_progress_session(backend,tmp_path)
    reference=copy.deepcopy(backend.engine)
    values=[dict(type='auto_retry_start'),dict(type='auto_retry_end',success=False,finalError='PRIVATE'),
        dict(type='auto_retry_start'),dict(type='auto_retry_end',success=True),
        dict(type='compaction_start'),dict(type='compaction_end',aborted=True),
        dict(type='agent_settled',aborted=True)]
    phases=[]
    for value in values:
        expected=reference._event(value)
        result=backend.event(value)
        assert {key:item for key,item in result.items() if key not in {'progress','progress_limited'}}==expected
        for attr in ['retrying','retry_final','failed','settled','recovering','recovered','failures']:
            assert getattr(backend.engine,attr)==getattr(reference,attr)
        if 'progress' in result:phases.append((result['progress']['phase'],result['progress']['state']))
        if result.get('failed'):assert result['progress_limited'] is True
    assert phases==[('retry','started'),('retry','completed'),('retry','started'),('retry','completed'),
        ('compaction','started'),('compaction','completed'),('model','completed')]


def test_pi_unprojectable_accepted_tool_end_marks_progress_coverage_limited(backend,tmp_path):
    bind_progress_session(backend,tmp_path)
    call='x'*257
    assert 'progress' not in backend.event(dict(type='tool_execution_start',toolCallId=call))
    end=backend.event(dict(type='tool_execution_end',toolCallId=call))
    assert end['progress_limited'] is True and 'progress' not in end
    assert not backend.engine.tools


@pytest.mark.parametrize('kind',[[],{}])
def test_pi_unhashable_event_type_keeps_core_structured_failure(backend,tmp_path,kind):
    bind_progress_session(backend,tmp_path)
    reference=copy.deepcopy(backend.engine)
    value=dict(type=kind)
    expected=reference._event(value)
    result=backend.event(value)
    assert result==dict(expected,progress_limited=True)
    assert result['failed'] is True and 'progress' not in result
    assert backend.engine.failures==reference.failures
