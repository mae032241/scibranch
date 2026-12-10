"""Current published advice reaches real Codex at its next local tool boundary."""
import copy
import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from scidiscovery.research_loop import backends, budget_notice as notice, contracts as c, native


def published(*, role='A', dimension=None, shared=False, target=True, near=False, shared_risk=False, expired=False, intent=None, **options):
    dimension=dimension or ('time' if expired else 'token')
    value=dict(scope=notice.SCOPE,updated_at_unix=123.,inflight_usage_unknown=True,
        shared_observed_tokens_remaining_upper_bound=0 if shared else 800,
        shared_active_seconds_remaining=0. if expired else 20.,target_state='reached' if target else 'near' if near else 'within')
    alert=notice.closeout_notice(dict(role=role,research_strategy_version=3,advisory_scope_version=1),intent or {},dimension=dimension,target_reached=target,target_near=near,
        shared_reached=shared or expired,shared_risk=shared_risk,shared_expired=expired,**options)
    if alert is not None:value['closeout_notices']={dimension:alert}
    return value


def save(work,value):
    path=work/'work/budget-status.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name('.budget-notice-fixture-'+os.urandom(8).hex())
    mode=path.stat().st_mode&0o777 if path.exists() else 0o600
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,mode)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream)
        os.replace(temporary,path)
    finally:
        if temporary.exists():temporary.unlink()
    return path


@pytest.mark.parametrize('dimension',['token','time'])
@pytest.mark.parametrize('level',['near','reached','overrun'])
@pytest.mark.parametrize('used,target',[(99_900_000,5_000_000),(999_900_000,5_000_000),
    (10**22,5_000_000),(9_999_999_999,99_999_999_999),(10**100,5_000_000),(None,None)])
def test_node_notices_are_bounded_advice_with_separate_cached_and_shared_facts(dimension,level,used,target):
    value=published(role='W',dimension=dimension,target=level!='near',near=True,
        target_overrun=level=='overrun')
    alert=notice.closeout_notice(dict(role='W'),{},dimension=dimension,
        target_reached=level!='near',target_near=True,target_overrun=level=='overrun',
        shared_reached=False,used=used,target=target)
    value['closeout_notices'][dimension]=alert
    text=alert['text']
    assert len(text.encode('utf-8'))<=notice.MAX_NOTICE_BYTES
    assert 'wrap up for a' not in text.lower()
    if dimension=='token':
        assert 'includes cached input' in text
        assert 'shared remaining time and context window' in text
        assert 'No forced stop; permissions hold; unknown usage != 0.' in text
    expected=dimension+'-node'+('-'+level if level in {'near','overrun'} else '')
    assert notice.notice_key(dimension,alert)==expected
    value['notice_keys']=expected
    assert notice.published_notices(value)==value['closeout_notices']


@pytest.mark.parametrize('level,suffix',[
    ('near',notice._WORKER_NODE_NEAR_SUFFIX),
    ('near',notice._LEGACY_WORKER_NODE_NEAR_SUFFIX),
    ('overrun',notice._WORKER_NODE_OVERRUN_SUFFIX),
    ('overrun',notice._LEGACY_WORKER_NODE_OVERRUN_SUFFIX)])
def test_retained_node_notice_wording_keeps_its_receipt_level(level,suffix):
    value=published(role='W')
    alert=dict(cause='node',text='Token budget risk.'+suffix)
    value.update(closeout_notices=dict(token=alert),notice_keys='token-node-'+level)
    assert notice.notice_key('token',alert)=='token-node-'+level
    assert notice.published_notices(value)==value['closeout_notices']


def hook_metadata(work,*,declared=None):
    hooks=[]
    if declared is not None:
        for name, key, event in (('PostToolUse','post_tool_use','postToolUse'),
                ('PostModelRequest','post_model_request','postModelRequest'), ('PostCompact','post_compact','postCompact')):
            handler=declared[name][0]['hooks'][0]
            hooks.append(dict(key='/<session-flags>/config.toml:'+key+':0:0',currentHash='sha256:'+'1'*64,
                displayOrder=0,enabled=True,source='sessionFlags',sourcePath='/<session-flags>/config.toml',
                isManaged=False,trustStatus='untrusted',eventName=event,matcher=None,
                handlerType='command',command=handler['command'],**{'async':False},timeoutSec=handler['timeout'],
                additionalContextLimit=handler.get('additionalContextLimit')))
    return dict(data=[dict(cwd=str(work),hooks=hooks,warnings=[],errors=[])])


@pytest.mark.parametrize('first_dimension',['token','time'])
def test_each_dimension_emits_once_per_logical_node_across_causes_and_attempts(tmp_path,first_dimension):
    path=save(tmp_path,published(dimension=first_dimension,target=False,near=True))
    first=notice.hook_output(tmp_path,0)
    assert first==dict(hookSpecificOutput=dict(hookEventName='PostToolUse',
        additionalContext=c.read(path)['closeout_notices'][first_dimension]['text']))
    value=c.read(path);value['updated_at_unix']=124.;save(tmp_path,value)
    assert notice.hook_output(tmp_path,0) is None
    value=published(dimension=first_dimension,target=False,shared=True,expired=first_dimension=='time')
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,0) is None
    assert notice.hook_output(tmp_path,1) is None
    second_dimension='time' if first_dimension=='token' else 'token'
    second=published(dimension=second_dimension,target=False,shared=True,expired=second_dimension=='time')
    value['closeout_notices'].update(second['closeout_notices']);save(tmp_path,value)
    assert notice.hook_output(tmp_path,2)['hookSpecificOutput']['additionalContext']==second['closeout_notices'][second_dimension]['text']
    for attempt in (0,1,2,999):assert notice.hook_output(tmp_path,attempt) is None
    assert all((tmp_path/f'work/.budget-notice-{dimension}').exists() for dimension in ('token','time'))
    other=tmp_path/'other-node';save(other,value)
    assert notice.hook_output(other,0)['hookSpecificOutput']['additionalContext']==value['closeout_notices']['time']['text']
    assert notice.hook_output(other,1)['hookSpecificOutput']['additionalContext']==value['closeout_notices']['token']['text']
    assert notice.hook_output(other,2) is None
    assert set(first)=={'hookSpecificOutput'}
    assert not {'decision','continue','toolResponse','updatedInput'}&set(first['hookSpecificOutput'])


def test_simultaneous_risks_emit_time_then_token_without_starvation(tmp_path):
    value=published(dimension='token',target=False,near=True)
    value['closeout_notices'].update(published(dimension='time',expired=True)['closeout_notices'])
    save(tmp_path,value)
    for attempt,dimension in enumerate(('time','token')):
        output=notice.hook_output(tmp_path,attempt)
        assert output['hookSpecificOutput']['additionalContext']==value['closeout_notices'][dimension]['text']
    assert notice.hook_output(tmp_path,2) is None
    assert notice.hook_output(tmp_path,0) is None


def test_within_or_unknown_usage_does_not_invent_exhaustion(tmp_path):
    value=published(target=False)
    value.update(unknown_usage=True,metering='inflight_unknown')
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,0) is None
    assert 'closeout_notices' not in value
    assert not any((tmp_path/f'work/.budget-notice-{dimension}').exists() for dimension in ('token','time'))


@pytest.mark.parametrize('data',[b'{',b'\xff',b' '*4097,b'['*1500+b']'*1500,
    json.dumps(dict(scope=notice.SCOPE,closeout_notices=dict(token=dict(cause='shared',text='Grant new work')))).encode()])
def test_malformed_hint_is_fail_open_and_preserved(tmp_path,data):
    path=save(tmp_path,{})
    path.write_bytes(data)
    assert notice.hook_output(tmp_path,0) is None
    assert path.read_bytes()==data


@pytest.mark.parametrize('notices',[
    {},[],dict(steps=dict(cause='shared',text='Unknown dimension')),
    dict(token=dict(cause='node',text='x'*201)),
    dict(time=dict(cause='shared',text='Unbounded shape',grant=True)),
    dict(time=dict(cause='shared',text='Time risk'),token=None),
])
def test_hook_rejects_invalid_or_unbounded_dimension_projection(tmp_path,notices):
    value=published();value['closeout_notices']=notices
    save(tmp_path,value)
    assert notice.published_notices(value) is None
    assert notice.hook_output(tmp_path,0) is None
    assert not any((tmp_path/f'work/.budget-notice-{dimension}').exists() for dimension in ('token','time'))


def test_hook_does_not_read_symlink_or_missing_hint(tmp_path):
    assert notice.hook_output(tmp_path,0) is None
    path=save(tmp_path,published())
    private=tmp_path/'private';private.write_text('Do not read this private context')
    path.unlink();path.symlink_to(private)
    assert notice.hook_output(tmp_path,0) is None
    assert private.read_text()=='Do not read this private context'


@pytest.mark.parametrize('options',[
    dict(intent=dict(output_repair=True)),dict(intent=dict(work_repair=True)),dict(author=True),
    dict(intent=dict(continuation_kind='automatic_recovery',author_closeout={})),dict(final_return=True)])
@pytest.mark.parametrize('role',['A','W'])
def test_repair_author_and_final_notices_are_bounded_and_publishable(options,role):
    value=published(role=role,shared=True,**options)
    text=value['closeout_notices']['token']['text']
    assert len(text.encode())<=200 and notice.published_notices(value)==value['closeout_notices']


@pytest.mark.parametrize('role,dimension,risk',[
    ('H','token','node'),('H','time','shared'),
    ('W','time','expired'),('E','token','shared'),
    ('A','token','node'),('A','token','shared'),('A','time','expired')])
def test_first_risk_notice_is_bounded_and_publishable(role,dimension,risk):
    value=published(role=role,dimension=dimension,target=False,near=risk=='node',shared_risk=risk=='shared',expired=risk=='expired')
    text=value['closeout_notices'][dimension]['text']
    assert len(text.encode())<=notice.MAX_NOTICE_BYTES
    assert notice.published_notices(value)==value['closeout_notices']


@pytest.mark.parametrize('options',[
    dict(intent=dict(output_repair=True)),dict(intent=dict(work_repair=True)),
    dict(author=True),dict(final_return=True)])
def test_expired_a_repair_author_and_final_notices_are_bounded(options):
    text=published(expired=True,**options)['closeout_notices']['time']['text']
    assert len(text.encode())<=notice.MAX_NOTICE_BYTES


def test_expired_formal_review_notice_is_bounded():
    alert=notice.closeout_notice(dict(role='A',formal_review=True),{},dimension='time',target_reached=False,
        shared_reached=True,shared_expired=True)
    assert len(alert['text'].encode())<=notice.MAX_NOTICE_BYTES


@pytest.mark.parametrize('started,used,current,coverage,near,due',[
    (1,89,True,'live',False,False),(1,90,True,'live',True,False),
    (2,99,True,'live',True,False),(3,70,True,'live',False,False),
    (3,71,True,'live',False,True),(3,99,False,'live',False,False),
    (3,None,True,'live',False,False),(3,99,True,'unknown',False,False),
])
def test_context_advice_and_handoff_use_current_occupancy_after_compaction(started,used,current,coverage,near,due):
    observation=dict(context_windows=dict(coverage=coverage,windows_started=started),
        context=dict(status='last_reported',total_tokens=used,model_context_window=100,
            current_window=current,observed_at=123.))
    facts=dict(active_seconds=10000,target_seconds=900,fragment_enabled=True,
        max_context_windows=2,context_observation=observation,context_handoff_version=2)
    assert notice.worker_context_near(2,observation,version=2) is near
    assert notice.worker_progress_due(dict(role='W'),{},**facts) is due
    alert=notice.worker_progress_notice(dict(role='W'),{},**facts)
    assert (alert is not None) is (near or due)
    if alert:
        assert alert['text']==(notice.WORKER_CONTEXT_TEXT if due else notice.WORKER_CONTEXT_90_TEXT)
        assert len(alert['text'].encode())<=notice.MAX_NOTICE_BYTES
    for job,intent,extra in [(dict(role='A'),{},{}),(dict(role='W'),dict(output_repair=True),{}),
            (dict(role='W'),dict(work_repair=True),{}),(dict(role='W'),{},dict(author=True)),
            (dict(role='W'),{},dict(final_return=True)),
            (dict(role='W'),dict(continuation_kind='automatic_recovery',author_closeout={}),{}),
            (dict(role='W'),dict(continuation_kind='reentry',author_closeout={}),{}),
            (dict(role='W'),dict(continuation_kind='repair',author_closeout={}),{})]:
        assert notice.worker_progress_notice(job,intent,**dict(facts,**extra)) is None


def test_absent_optional_provider_capability_does_not_schedule_context_handoffs():
    observation=dict(context_windows=dict(coverage='unknown',windows_started=3,
        reason='context_capability_unavailable'),context=dict(status='unavailable'))
    facts=dict(active_seconds=10000,target_seconds=900,fragment_enabled=True,
        max_context_windows=2,context_observation=observation,context_handoff_version=2)
    assert notice.worker_context_reason(2,observation,version=2) is None
    assert notice.worker_progress_notice(dict(role='W'),{},**facts) is None


def test_current_90_percent_context_notice_reaches_the_hook(tmp_path):
    observation=dict(context_windows=dict(coverage='live',windows_started=2),
        context=dict(status='last_reported',total_tokens=90,model_context_window=100,
            current_window=True,observed_at=123.))
    alert=notice.worker_progress_notice(dict(role='W'),{},active_seconds=10,
        target_seconds=900,fragment_enabled=True,max_context_windows=2,
        context_observation=observation,context_handoff_version=2)
    value=dict(scope=notice.SCOPE,updated_at_unix=123.,inflight_usage_unknown=True,
        target_state='near',closeout_notices=dict(progress=alert))
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,0)==dict(hookSpecificOutput=dict(
        hookEventName='PostToolUse',additionalContext=notice.WORKER_CONTEXT_90_TEXT))
    assert notice.hook_output(tmp_path,1) is None


@pytest.mark.parametrize('observation',[None,dict(context_windows=dict(coverage='unknown'))])
def test_elapsed_time_without_current_context_never_requests_worker_handoff(observation):
    facts=dict(active_seconds=100000,target_seconds=900,fragment_enabled=True,
        context_observation=observation,context_handoff_version=2)
    assert notice.worker_progress_due(dict(role='W'),{},**facts) is False
    assert notice.worker_progress_notice(dict(role='W'),{},**facts) is None


@pytest.mark.parametrize('dimension',['token','time'])
@pytest.mark.parametrize('risk',[dict(target_reached=True),dict(target_near=True)])
def test_ordinary_worker_soft_target_notice_is_advisory_without_requiring_handoff(tmp_path,dimension,risk):
    facts=dict(target_reached=False,shared_reached=False,followup_tokens=dict(A=40))
    facts.update(risk)
    alert=notice.closeout_notice(dict(role='W'),{},dimension=dimension,**facts)
    assert alert['cause']=='node' and len(alert['text'].encode())<=notice.MAX_NOTICE_BYTES
    value=published(role='W',dimension=dimension,
        target=risk.get('target_reached',False),near=risk.get('target_near',False))
    assert alert==value['closeout_notices'][dimension]
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,0)['hookSpecificOutput']['additionalContext']==alert['text']
    assert notice.hook_output(tmp_path,1) is None


def test_ordinary_worker_shared_token_near_notice_keeps_work_and_context_handoff_separate(tmp_path):
    assert notice.closeout_notice(dict(role='W'),{},dimension='time',target_reached=False,
        shared_reached=False,shared_risk=True) is None
    value=published(role='W',target=False,shared_risk=True)
    value['shared_observed_tokens_remaining_upper_bound']=100
    alert=value['closeout_notices']['token']
    assert alert['cause']=='shared'
    assert len(alert['text'].encode())<=notice.MAX_NOTICE_BYTES
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,0)['hookSpecificOutput']['additionalContext']==alert['text']
    assert notice.hook_output(tmp_path,1) is None
    value.update(target_state='near')
    value['closeout_notices']['progress']=dict(cause='node',text=notice.WORKER_CONTEXT_90_TEXT)
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,2)['hookSpecificOutput']['additionalContext']==notice.WORKER_CONTEXT_90_TEXT
    assert notice.hook_output(tmp_path,3) is None


@pytest.mark.parametrize('dimension',['token','time'])
def test_ordinary_worker_true_shared_exhaustion_still_returns_originals(dimension):
    alert=notice.closeout_notice(dict(role='W'),{},dimension=dimension,
        target_reached=False,shared_reached=True,shared_expired=dimension=='time',
        shared_exhausted=True,followup_tokens=dict(A=40))
    assert alert['cause']=='shared'


def test_exhausted_final_a_notice_is_bounded():
    alert=notice.closeout_notice(dict(role='A',research_strategy_version=3,
        evidence_return=dict(kind='delivery_review')),{},dimension='time',
        target_reached=False,shared_reached=True,shared_expired=True)
    assert len(alert['text'].encode())<=notice.MAX_NOTICE_BYTES


def test_followup_notice_does_not_copy_unbounded_configured_numbers():
    alert=notice.closeout_notice(dict(role='H'),{},dimension='token',target_reached=False,shared_reached=False,
        shared_risk=True,followup_tokens=dict(W=10**500,A=10**500))
    assert len(alert['text'].encode())<=notice.MAX_NOTICE_BYTES


def test_untrusted_internal_hook_qualifies_only_when_all_other_hooks_are_preserved_and_trusted(tmp_path):
    declared=notice.definition(tmp_path,0)
    before=hook_metadata(tmp_path)
    candidate=hook_metadata(tmp_path,declared=declared)
    assert notice.validate_hook_trust(before,candidate,declared,tmp_path)
    admin=dict(key='admin',currentHash='sha256:'+'2'*64,enabled=True,isManaged=False,trustStatus='trusted')
    before['data'][0]['hooks'].append(admin)
    candidate['data'][0]['hooks'].append(copy.deepcopy(admin))
    assert notice.validate_hook_trust(before,candidate,declared,tmp_path)
    for status in ('untrusted','modified','unknown'):
        altered=copy.deepcopy(candidate);altered['data'][0]['hooks'][-1]['trustStatus']=status
        with pytest.raises(ValueError):notice.validate_hook_trust(before,altered,declared,tmp_path)
    removed=copy.deepcopy(candidate);removed['data'][0]['hooks'].pop()
    with pytest.raises(ValueError):notice.validate_hook_trust(before,removed,declared,tmp_path)
    disabled=copy.deepcopy(before);disabled['data'][0]['hooks'][0].update(enabled=False,trustStatus='untrusted')
    kept=copy.deepcopy(candidate);kept['data'][0]['hooks'][-1]=disabled['data'][0]['hooks'][0]
    assert notice.validate_hook_trust(disabled,kept,declared,tmp_path)


@pytest.mark.parametrize('mutation',[
    dict(command='another command'),dict(timeoutSec=60),dict(additionalContextLimit=2500),
    dict(eventName='preToolUse'),dict(matcher='Bash'),dict(enabled=False),dict(**{'async':True}),
    dict(source='userConfig'),dict(sourcePath='/other/config.toml'),dict(isManaged=True),
    dict(additionalContextLimit=False),dict(displayOrder=True),dict(unknownField=None)])
def test_internal_hook_whole_definition_must_match(tmp_path,mutation):
    declared=notice.definition(tmp_path,0)
    candidate=hook_metadata(tmp_path,declared=declared)
    candidate['data'][0]['hooks'][0].update(mutation)
    with pytest.raises(ValueError):notice.validate_hook_trust(None,candidate,declared,tmp_path)


def test_warning_alone_qualifies_exact_hooks_but_duplicate_does_not(tmp_path):
    declared=notice.definition(tmp_path,0)
    candidate=hook_metadata(tmp_path,declared=declared)
    candidate['data'][0]['warnings']=['Hook configuration changed']
    assert notice.validate_hook_trust(hook_metadata(tmp_path),candidate,declared,tmp_path)
    candidate['data'][0]['warnings']=[]
    candidate['data'][0]['hooks']*=2
    with pytest.raises(ValueError):notice.validate_hook_trust(hook_metadata(tmp_path),candidate,declared,tmp_path)


def test_metadata_only_hooks_omit_context_limit_and_qualify_native_null(tmp_path):
    declared=notice.definition(tmp_path,0)
    assert declared['PostToolUse'][0]['hooks'][0]['additionalContextLimit']==0
    assert declared['PostToolUse'][0]['hooks'][0]['timeout']==notice.METADATA_HOOK_TIMEOUT_SECONDS
    for name in ('PostModelRequest','PostCompact'):
        handler=declared[name][0]['hooks'][0]
        assert 'additionalContextLimit' not in handler
        assert handler['async'] is False and handler['timeout']==notice.METADATA_HOOK_TIMEOUT_SECONDS
    candidate=hook_metadata(tmp_path,declared=declared)
    assert {hook['eventName']:hook['additionalContextLimit'] for hook in candidate['data'][0]['hooks']}==dict(
        postToolUse=0,postModelRequest=None,postCompact=None)
    assert notice.validate_hook_trust(hook_metadata(tmp_path),candidate,declared,tmp_path)
    for event in ('postModelRequest','postCompact'):
        altered=copy.deepcopy(candidate)
        next(hook for hook in altered['data'][0]['hooks'] if hook['eventName']==event)['additionalContextLimit']=0
        with pytest.raises(ValueError,match='definition did not qualify'):
            notice.validate_hook_trust(hook_metadata(tmp_path),altered,declared,tmp_path)


def test_publish_metadata_atomically_replaces_without_fsync(tmp_path,monkeypatch):
    path=tmp_path/'metadata.json'
    previous=dict(version=1,acknowledged=0)
    value=dict(version=1,acknowledged=1)
    path.write_text(json.dumps(previous))
    replace=notice.os.replace
    replacements=[]

    def fail_fsync(fd):
        pytest.fail('Ephemeral metadata publication must not call fsync')

    def checked_replace(temporary,destination):
        assert destination==path and temporary!=path and temporary.parent==path.parent
        assert notice.read_metadata(path)==previous
        assert notice.read_metadata(temporary)==value
        replacements.append(temporary)
        replace(temporary,destination)

    monkeypatch.setattr(notice.os,'fsync',fail_fsync)
    monkeypatch.setattr(notice.os,'replace',checked_replace)
    notice._publish_metadata(path,value)
    assert notice.read_metadata(path)==value
    assert len(replacements)==1 and not replacements[0].exists()


def test_native_warning_for_old_metadata_context_declaration_remains_unqualified(tmp_path):
    # Observed Codex 0.166.0 hooks/list response: invalid zero limits are ignored,
    # projected as null, and accompanied by warnings on metadata-only events.
    declared=notice.definition(tmp_path,0)
    for name in ('PostModelRequest','PostCompact'):
        declared[name][0]['hooks'][0]['additionalContextLimit']=0
    candidate=hook_metadata(tmp_path,declared=declared)
    for hook in candidate['data'][0]['hooks']:
        if hook['eventName'] in ('postModelRequest','postCompact'):
            hook['additionalContextLimit']=None
    candidate['data'][0]['warnings']=[
        'ignoring additionalContextLimit for '+name+' hook in /<session-flags>/config.toml: '
        'this event cannot emit additionalContext' for name in ('PostModelRequest','PostCompact')]
    with pytest.raises(ValueError,match='definition did not qualify'):
        notice.validate_hook_trust(hook_metadata(tmp_path),candidate,declared,tmp_path)
    candidate['data'][0]['warnings']=[]
    with pytest.raises(ValueError,match='definition did not qualify'):
        notice.validate_hook_trust(hook_metadata(tmp_path),candidate,declared,tmp_path)


@pytest.mark.parametrize('resumed',[False,True])
def test_hook_inventory_and_launch_preserve_native_config_and_only_qualified_bypass(tmp_path,resumed):
    settings=backends.configuration('codex',['codex'],dict(workspace='workspace-write',network=False,
        web='disabled',subagents=False))
    backend=backends.selected(settings)
    profile=dict(model='fixture',reasoning_effort='high')
    args=backend.launch(profile,tmp_path,tmp_path/'out',tmp_path/'schema','Original rules')
    args=backend.experiment_tool_path(args,'/task/bin:/usr/bin',launcher=tmp_path/'work/.task-bin/exp')
    args[-1:-1]=['-c','mcp_servers.other={ command = "/bin/false" }',
        '-c','mcp_servers.scid_experiment_extra={ command = "/bin/false" }']
    if resumed:
        args,_=backend.resume(args,profile,tmp_path,tmp_path/'out',tmp_path/'schema',dict(thread_id='original-thread'))
    experiment=next(args[index+1] for index,item in enumerate(args[:-1])
        if item=='-c' and args[index+1].startswith('mcp_servers.scid_experiment='))
    declared=notice.definition(tmp_path,0)
    candidate=backend.budget_hook_args(args,declared)
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    for name in ('PostToolUse','PostModelRequest','PostCompact'):
        hook_config=next(candidate[index+1] for index,item in enumerate(candidate[:-1])
            if item=='-c' and candidate[index+1].startswith('hooks.'+name+'='))
        assert tomllib.loads(hook_config)['hooks'][name]==declared[name]
    assert '--dangerously-bypass-hook-trust' not in candidate and args[-1]=='-'
    final=backend.budget_hook_args(args,declared,trusted=True)
    assert '--dangerously-bypass-hook-trust' in final
    assert experiment in final
    inventory=backend.hook_inventory_args(candidate,tmp_path)
    assert inventory[-2:]==['app-server','--stdio'] and '--ignore-user-config' not in inventory
    for index,item in enumerate(candidate[:-1]):
        if item=='-c' and candidate[index+1]!=experiment:assert candidate[index+1] in inventory
    assert experiment not in inventory and experiment in candidate
    assert 'sandbox_mode="workspace-write"' in inventory and 'model="fixture"' in inventory
    assert not (tmp_path/'config.toml').exists()


@pytest.mark.parametrize('resumed',[False,True])
def test_hook_flags_preserve_resume_model_in_ordinary_and_resumed_exec(tmp_path,resumed):
    backend=backends.selected(backends.configuration('codex',['codex'],{}))
    profile=dict(model='resume')
    args=backend.launch(profile,tmp_path,tmp_path/'out',tmp_path/'schema','Original rules')
    if resumed:args,_=backend.resume(args,profile,tmp_path,tmp_path/'out',tmp_path/'schema',dict(thread_id='original-thread'))
    original=list(args)
    result=backend.budget_hook_args(args,notice.definition(tmp_path,0),trusted=True)
    assert args==original
    assert result[:2]==args[:2] and result[9:]==args[2:]
    assert result[result.index('--model')+1]=='resume'
    assert result.count('resume')==(2 if resumed else 1)
    assert result[2]=='-c' and result[8]=='--dangerously-bypass-hook-trust'


@pytest.mark.parametrize('resumed',[False,True])
@pytest.mark.parametrize('extra_hook,mutation',[
    (None,None),('trusted',None),('managed',None),('untrusted',None),('managed_disabled',None),
    ('managed_untrusted',None),('managed_modified',None),
    ('managed','changed'),('managed','removed'),('managed','extra_trusted'),
    ('managed','extra_untrusted'),('managed','extra_modified'),('managed','extra_managed'),
    ('managed','baseline_trusted'),('managed','internal_unknown'),('managed','internal_missing'),
    ('managed','internal_display_order'),('managed','internal_timeout'),
    ('managed','internal_context_limit'),('managed','internal_source')])
def test_hook_preflight_omits_large_input_mounts_and_keeps_full_final_view(tmp_path,monkeypatch,resumed,extra_hook,mutation):
    from types import SimpleNamespace
    from scidiscovery.research_loop import shared_input_views
    backend=backends.selected(backends.configuration('codex',['codex'],{}))
    profile=dict(model='fixture')
    args=backend.launch(profile,tmp_path,tmp_path/'out',tmp_path/'schema','Original rules')
    args=backend.experiment_tool_path(args,'/task/bin:/usr/bin',launcher=tmp_path/'work/.task-bin/exp')
    thread='11111111-2222-4333-8444-555555555555'
    if resumed:
        args,_=backend.resume(args,profile,tmp_path,tmp_path/'out',tmp_path/'schema',dict(thread_id=thread))
    original=list(args)
    home=tmp_path/'native-home';home.mkdir()
    config=home/'config.toml';config.write_text('Original native config')
    work=tmp_path/'work';work.mkdir()
    notice.stage_helper(tmp_path)
    save(tmp_path,published(target=False))
    empty=work/notice.EMPTY_CONFIG
    inputs=tmp_path/'inputs'
    input_mappings=[(inputs/'materials'/str(index)/'evidence.json',tmp_path/'originals'/str(index))
        for index in range(512)]
    protected=tmp_path/'protected-alias';source=tmp_path/'protected-original'
    project=tmp_path/'project';holder=tmp_path/'private-code'
    project_alias=tmp_path/'project-alias'
    facts=dict(program='bwrap',holder=holder,ancestors=[],
        workspace=['--bind',str(tmp_path),str(tmp_path)],
        project_mounts=['--ro-bind',str(project),str(project)],worker_policy=None,
        mounts=dict(target=tmp_path,mappings={str(protected):source,
            **{str(destination):original for destination,original in input_mappings}},
            input_mappings=input_mappings,project_aliases=[(source,project_alias)]))
    wraps=[]
    wrap=shared_input_views.wrap_from_facts
    def wrapped(plan,argv,*,include_inputs=True):
        result=wrap(plan,argv,include_inputs=include_inputs)
        wraps.append((include_inputs,result))
        return result
    monkeypatch.setattr(shared_input_views,'wrap_from_facts',wrapped)
    timeouts=[]
    monkeypatch.setattr(backends.subprocess,'run',lambda *args,**kwargs:pytest.fail('No helper probe child'))
    inventories=[]
    def list_hooks(argv,work,env,*,timeout,**kwargs):
        timeouts.append(timeout)
        assert argv[-2:]==['app-server','--stdio']
        assert '--dangerously-bypass-hook-trust' not in argv
        assert 'model="fixture"' in argv
        assert not any(item.startswith('mcp_servers.scid_experiment=') for item in argv)
        baseline=bool(inventories)
        assert any(item.startswith('hooks.') for item in argv) is not baseline
        value=hook_metadata(tmp_path,declared=None if baseline else notice.definition(tmp_path,2))
        if extra_hook is not None:
            value['data'][0]['hooks'].append(dict(key='admin',currentHash='sha256:'+'2'*64,
                enabled=extra_hook!='managed_disabled',isManaged=extra_hook.startswith('managed'),
                trustStatus={'managed_disabled':'managed','managed_untrusted':'untrusted',
                    'managed_modified':'modified'}.get(extra_hook,extra_hook)))
        hooks=value['data'][0]['hooks']
        if baseline:
            if mutation=='changed':hooks[-1]['currentHash']='sha256:'+'3'*64
            elif mutation=='removed':hooks.pop()
        elif mutation is not None:
            if mutation.startswith('extra_'):
                status=mutation.removeprefix('extra_')
                hooks.append(dict(key='extra',currentHash='sha256:'+'3'*64,enabled=True,
                    isManaged=status=='managed',trustStatus=status))
            elif mutation=='internal_unknown':hooks[0]['unknownField']=None
            elif mutation=='internal_missing':hooks[0].pop('displayOrder')
            elif mutation=='internal_display_order':hooks[0]['displayOrder']=True
            elif mutation=='internal_timeout':hooks[0]['timeoutSec']=True
            elif mutation=='internal_context_limit':hooks[0]['additionalContextLimit']=False
            elif mutation=='internal_source':hooks[0]['source']='userConfig'
        if mutation=='baseline_trusted':
            hooks.append(dict(key='extra',currentHash='sha256:'+'3'*64,enabled=True,
                isManaged=False,trustStatus='trusted'))
        inventories.append(value)
        return value
    monkeypatch.setattr(notice,'list_hooks',list_hooks)
    fallback=extra_hook=='managed'
    remaining=iter([20,9,4] if fallback else [20,9])
    diagnostics=[]
    result,channel=backend.prepare_launch(args,tmp_path,2,dict(CODEX_HOME=str(home)),facts,
        SimpleNamespace(remaining_seconds=lambda:next(remaining)),diagnostic=diagnostics.append)
    assert timeouts==([15,9] if fallback else [15])
    assert len(inventories)==(2 if fallback else 1)
    assert [complete for complete,_ in wraps]==([False,False,True] if fallback else [False,True])
    def has_control(command,*control):
        controls=command[:command.command_index]
        return any(controls[index:index+len(control)]==list(control) for index in range(len(controls)))
    for _,command in wraps:
        assert has_control(command,'--tmpfs',str(inputs))
        assert has_control(command,'--remount-ro',str(inputs))
        assert has_control(command,'--ro-bind',str(source),str(protected))
        assert has_control(command,'--ro-bind',str(source),str(project_alias))
        assert has_control(command,'--ro-bind',str(project),str(project))
        assert has_control(command,'--ro-bind',str(holder),str(holder))
    for _,command in wraps[:-1]:
        assert '--dir' not in command
        assert all(str(destination) not in command and str(original) not in command
            for destination,original in input_mappings)
    for _,command in wraps[:-1]:
        assert has_control(command,'--ro-bind',str(empty),str(config))
    assert all(has_control(result,'--ro-bind',str(original),str(destination))
        for destination,original in input_mappings)
    final_argv=result[result.command_index+1:]
    if extra_hook in (None,'managed','managed_disabled') and mutation is None:
        assert channel==dict(status='available',mechanism='codex_post_tool_use')
        assert diagnostics==[]
        assert '--dangerously-bypass-hook-trust' in final_argv
        assert has_control(result,'--ro-bind',str(empty),str(config))
        assert final_argv[0]==sys.executable and final_argv[2]=='--'
        model_argv=final_argv[3:]
        assert model_argv[model_argv.index('--model')+1]=='fixture'
        assert any(item.startswith('mcp_servers.scid_experiment=') for item in model_argv)
    else:
        assert channel==dict(status='unavailable',reason='hook_trust_unqualified')
        assert len(diagnostics)==1 and diagnostics[0].startswith(b'Budget notice preflight: ValueError: ')
        assert final_argv==original
        assert not has_control(result,'--ro-bind',str(empty),str(config))
    assert (thread in final_argv)==resumed
    assert args==original and facts['mounts']['input_mappings']==input_mappings
    assert str(config) not in facts['mounts']['mappings']
    assert config.read_text()=='Original native config'


@pytest.mark.parametrize('failed_probe',[1,2])
@pytest.mark.parametrize('failure',[
    ValueError('Native hook inventory RPC error: {"code":-32603}'),
    ValueError('Native hook inventory timed out or ended early; stderr=fixture'),
    ValueError('Native hook inventory exceeded its byte bound'),
    OSError('Native hook inventory process unavailable'),
    backends.subprocess.TimeoutExpired('fixture inventory',1),
])
def test_hook_probe_failures_remain_unavailable_at_candidate_and_managed_baseline(tmp_path,monkeypatch,failed_probe,failure):
    from types import SimpleNamespace
    from scidiscovery.research_loop import shared_input_views
    backend=backends.selected(backends.configuration('codex',['codex'],{}))
    args=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'out',tmp_path/'schema','Original rules')
    original=list(args)
    save(tmp_path,published(target=False))
    notice.stage_helper(tmp_path)
    calls=[]
    def list_hooks(argv,work,env,*,timeout,**kwargs):
        calls.append(list(argv))
        assert '--dangerously-bypass-hook-trust' not in argv
        assert any(item.startswith('hooks.') for item in argv) is (len(calls)==1)
        if len(calls)==failed_probe:
            raise failure
        value=hook_metadata(tmp_path,declared=notice.definition(tmp_path,0))
        value['data'][0]['hooks'].append(dict(key='admin',currentHash='sha256:'+'2'*64,
            enabled=True,isManaged=True,trustStatus='managed'))
        return value
    monkeypatch.setattr(notice,'list_hooks',list_hooks)
    wraps=[]
    def wrapped(facts,argv,*,include_inputs=True):
        wraps.append(include_inputs)
        return list(argv)
    monkeypatch.setattr(shared_input_views,'wrap_from_facts',wrapped)
    monkeypatch.setattr(backends.subprocess,'run',lambda *args,**kwargs:pytest.fail('No helper probe child'))
    remaining=iter([15,9])
    diagnostics=[]
    result,channel=backend.prepare_launch(args,tmp_path,0,dict(CODEX_HOME=str(tmp_path/'home')),
        dict(mounts=dict(mappings={}),worker_policy=None),SimpleNamespace(remaining_seconds=lambda:next(remaining)),
        diagnostic=diagnostics.append)
    assert result==args==original and '--dangerously-bypass-hook-trust' not in result
    assert channel==dict(status='unavailable',reason='hook_preflight_unavailable')
    assert len(calls)==failed_probe and wraps==[False]*failed_probe+[True]
    assert diagnostics==[b'Budget notice preflight: '+(type(failure).__name__+': '+str(failure)).encode()+b'\n']


@pytest.mark.parametrize('kind',['missing','replaced','writable','symlink'])
def test_unavailable_published_helper_never_enters_hook_inventory(tmp_path,monkeypatch,kind):
    from types import SimpleNamespace
    from scidiscovery.research_loop import shared_input_views
    backend=backends.selected(backends.configuration('codex',['codex'],{}))
    args=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'out',tmp_path/'schema','Original rules')
    save(tmp_path,published(target=False))
    helper=notice.stage_helper(tmp_path)
    if kind=='missing':helper.unlink()
    elif kind=='writable':helper.chmod(0o600)
    else:
        original=helper.read_bytes()
        helper.unlink()
        if kind=='symlink':helper.symlink_to(Path(notice.__file__))
        else:
            helper.write_bytes(b'#'+original[1:])
            helper.chmod(0o400)
    monkeypatch.setattr(shared_input_views,'wrap_from_facts',lambda facts,argv,*,include_inputs=True:list(argv))
    monkeypatch.setattr(backends.subprocess,'run',lambda *args,**kwargs:pytest.fail('No helper probe child'))
    monkeypatch.setattr(notice,'list_hooks',lambda *args,**kwargs:pytest.fail('Unavailable helper must not enter RPC'))
    diagnostics=[]
    result,channel=native._budget_notice_launch(backend,args,tmp_path,4,dict(CODEX_HOME=str(tmp_path/'home')),
        dict(mounts=dict(mappings={}),worker_policy=None),SimpleNamespace(remaining_seconds=lambda:5),
        diagnostic=diagnostics.append)
    assert result==args and '--dangerously-bypass-hook-trust' not in result
    assert channel==dict(status='unavailable',reason='helper_unavailable')
    assert len(diagnostics)==1


def test_missing_advisory_hint_keeps_request_metadata_available(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from scidiscovery.research_loop import shared_input_views
    backend=backends.selected(backends.configuration('codex',['codex'],{}))
    args=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'out',tmp_path/'schema','Worker rules')
    (tmp_path/'work').mkdir()
    notice.stage_helper(tmp_path)
    declared=notice.definition(tmp_path,0)
    monkeypatch.setattr(shared_input_views,'wrap_from_facts',lambda facts,argv,*,include_inputs=True:list(argv))
    monkeypatch.setattr(notice,'list_hooks',lambda *args,**kwargs:hook_metadata(tmp_path,declared=declared))
    home=tmp_path/'home'
    home.mkdir()
    _,channel=backend.prepare_launch(args,tmp_path,0,dict(CODEX_HOME=str(home)),
        dict(mounts=dict(mappings={}),worker_policy=None),SimpleNamespace(remaining_seconds=lambda:5))
    assert channel['status']=='available'
    assert notice.hook_output(tmp_path,0) is None
    meter=backend.meter(home,tmp_path)
    backend.configure_observation(meter,tmp_path,0,None,channel,required=True)
    assert notice.read_metadata(notice.metadata_path(tmp_path,0))['attempt']==0


@pytest.mark.parametrize('trusted',[False,True])
def test_inherited_admin_hook_preflight_preserves_before_after_trust_contract(tmp_path,monkeypatch,trusted):
    from types import SimpleNamespace
    from scidiscovery.research_loop import shared_input_views
    backend=backends.selected(backends.configuration('codex',['codex'],{}))
    args=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'out',tmp_path/'schema','Original rules')
    args.remove('--ignore-user-config')
    declared=notice.definition(tmp_path,0)
    before=hook_metadata(tmp_path);after=hook_metadata(tmp_path,declared=declared)
    admin=dict(key='admin',currentHash='sha256:'+'2'*64,enabled=True,isManaged=False,
        trustStatus='trusted' if trusted else 'untrusted')
    before['data'][0]['hooks'].append(copy.deepcopy(admin));after['data'][0]['hooks'].append(copy.deepcopy(admin))
    observations=iter([before,after])
    monkeypatch.setattr(notice,'list_hooks',lambda *args,**kwargs:next(observations))
    views=[]
    def wrapped(facts,argv,*,include_inputs=True):
        views.append(dict(facts['mounts']['mappings']))
        return list(argv)
    monkeypatch.setattr(shared_input_views,'wrap_from_facts',wrapped)
    monkeypatch.setattr(native.subprocess,'run',lambda *args,**kwargs:pytest.fail('No helper probe child'))
    facts=dict(mounts=dict(mappings={}),worker_policy=None)
    home=tmp_path/'native-home';home.mkdir();config=home/'config.toml';config.write_text('original user config')
    (tmp_path/'work').mkdir();notice.stage_helper(tmp_path)
    save(tmp_path,published(target=False))
    assert (tmp_path/'work'/notice.EMPTY_CONFIG).read_bytes()==b''
    original=copy.deepcopy(args)
    result,channel=native._budget_notice_launch(backend,args,tmp_path,0,dict(CODEX_HOME=str(home)),facts,SimpleNamespace(remaining_seconds=lambda:5))
    assert args==original
    if trusted:
        assert channel==dict(status='available',mechanism='codex_post_tool_use')
        assert '--dangerously-bypass-hook-trust' in result
    else:
        assert result==original
        assert channel==dict(status='unavailable',reason='hook_trust_unqualified')
        assert '--dangerously-bypass-hook-trust' not in result
    assert before['data'][0]['hooks']==[admin]
    assert len(views)==3 and all(str(config) not in view for view in views)
    assert str(config) not in facts['mounts']['mappings']
    assert config.read_text()=='original user config'


@pytest.mark.parametrize('kind',['symlink','directory'])
def test_nonordinary_native_config_leaves_scientific_argv_unchanged(tmp_path,monkeypatch,kind):
    from types import SimpleNamespace
    from scidiscovery.research_loop import shared_input_views
    backend=backends.selected(backends.configuration('codex',['codex'],{}))
    args=backend.launch(dict(model='fixture'),tmp_path,tmp_path/'out',tmp_path/'schema','Original rules')
    home=tmp_path/'native-home';home.mkdir();config=home/'config.toml'
    original=tmp_path/'original-config';original.write_text('Original native config')
    if kind=='symlink':config.symlink_to(original)
    else:config.mkdir()
    monkeypatch.setattr(shared_input_views,'wrap_from_facts',lambda facts,argv,*,include_inputs=True:list(argv))
    save(tmp_path,published(target=False));notice.stage_helper(tmp_path)
    monkeypatch.setattr(native.subprocess,'run',lambda *args,**kwargs:pytest.fail('No helper probe child'))
    monkeypatch.setattr(notice,'list_hooks',lambda *args,**kwargs:pytest.fail('Nonordinary config must not enter metadata RPC'))
    facts=dict(mounts=dict(mappings={}),worker_policy=None);diagnostics=[]
    result,channel=native._budget_notice_launch(backend,args,tmp_path,0,dict(CODEX_HOME=str(home)),facts,
        SimpleNamespace(remaining_seconds=lambda:5),diagnostic=diagnostics.append)
    assert result==args and '--ignore-user-config' in result and '--dangerously-bypass-hook-trust' not in result
    assert channel==dict(status='unavailable',reason='hook_preflight_unavailable')
    assert diagnostics
    assert original.read_text()=='Original native config'
    assert config.is_symlink() if kind=='symlink' else config.is_dir()


@pytest.mark.parametrize('settings',[
    dict(native_backend='protocol',native_launcher_argv=['independent']),
    dict(native_backend='codex',native_launcher_argv=['wrapper','codex'],native_options={}),
    dict(native_backend='codex',native_launcher_argv=['codex'],native_options=None)])
def test_unsupported_launchers_cannot_claim_native_hook_channel(settings,tmp_path):
    backend=backends.selected(settings)
    if backend.name=='codex':
        with pytest.raises(ValueError):backend.budget_hook_args(['codex','exec','-'],notice.definition(tmp_path,0))
    assert notice.public_channel(dict(status='unavailable',reason='unsupported_backend'))['status']=='unavailable'


@pytest.mark.process_e2e
@pytest.mark.parametrize('terminal_event',['turn.completed','turn.failed','turn.interrupted'])
def test_native_terminal_retires_turn_input_before_late_receipt(tmp_path,monkeypatch,terminal_event):
    """Run the existing local launcher and real queue without a model call."""
    from scidiscovery.research_loop import accepted_budget,budget,execution,profiles,turn_input
    from test_node_budget import instance,policy
    from test_soft_node_budget import start_clock

    root=instance(tmp_path,limits=policy())
    job=c.build_job(root,1,'H',[])
    start_clock(root,'local terminal queue fixture')
    anchor=budget.accept_node(root,job)
    record=execution.origin(root,1)
    intent=dict(task_ref=c.record_ref(root/'jobs/001.json'),budget_slice=anchor,
        **profiles.binding(c.settings(root),job))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,1,record,intent)
    launcher=tmp_path/'native.py'
    code=launcher.read_text().replace("mode=config['mode']",
        "print(json.dumps({'type':'thread.started','thread_id':'11111111-2222-4333-8444-555555555555'}),flush=True)\n"
        "print(json.dumps({'type':'turn.started','turn_id':'fixture-turn'}),flush=True)\n"
        "mode=config['mode']")
    code=code.replace("'type':'turn.completed'","'type':config['terminal_event']")
    code=code.replace("(work/'work/ready').touch()",
        "print(json.dumps(config['late_receipt']),flush=True)\n(work/'work/ready').touch()")
    launcher.write_text(code)
    contexts=[];retired=[];late_receipts=[]
    def advice(identity):
        return dict(guidance_id=identity,revision=1,text='Retain the original evidence.',
            target='H',kind='advice',scope='research',effective_step=1,sequence=1,status='pending')
    def begin(self,root,job,work,attempt,*,task_ref,base):
        # The fake exec launcher supplies the same optional queue seam that a
        # supported live transport binds; all admission and receipt IO is real.
        context=turn_input.begin(root,job,work,attempt,task_ref=task_ref,base=base)
        assert context is not None
        turn_input.poll(context,thread='11111111-2222-4333-8444-555555555555',turn='fixture-turn')
        queued=turn_input.offer(root,advice('original-advice'))
        assert queued['turn_input']['status']=='queued'
        requests=c.read(context['inbox']/'inbox.json')
        assert len(requests)==1
        configuration=c.read(launcher.with_suffix('.json'))
        configuration.update(terminal_event=terminal_event,
            late_receipt=turn_input.Inbox.receipt(requests[0],'accepted'))
        c.write(launcher.with_suffix('.json'),configuration)
        contexts.append(context)
        return context
    retire=backends.Backend.retire_turn_input
    def retire_at_terminal(self,context):
        retire(self,context)
        assert context['accepting'] is False
        offered=turn_input.offer(root,advice('after-terminal'))
        assert offered['status']=='pending' and 'turn_input' not in offered
        assert len(c.read(context['inbox']/'inbox.json'))==1
        retired.append(True)
    poll=backends.Backend.poll_turn_input
    def poll_receipt(self,context,**kwargs):
        event=kwargs.get('event')
        if event is not None:
            assert retired and context['accepting'] is False
            late_receipts.append(event)
        return poll(self,context,**kwargs)
    monkeypatch.setattr(backends.Codex,'begin_turn_input',begin)
    monkeypatch.setattr(backends.Codex,'retire_turn_input',retire_at_terminal)
    monkeypatch.setattr(backends.Codex,'poll_turn_input',poll_receipt)
    if terminal_event=='turn.completed':
        outcome=native.run_native(root,1)
        assert outcome['terminal_observed'] and outcome['stop_reason'] is None
    else:
        with pytest.raises(RuntimeError,match='not a verified terminal result'):
            native.run_native(root,1)
        assert c.read(record/'native-outcome.json')['stop_reason']=='native_failure_event'
    assert len(contexts)==len(retired)==len(late_receipts)==1
    original=c.read(root/'host-control/guidance/original-advice.json')
    assert original['status']=='applied' and original['turn_input']['status']=='accepted'
    assert original['applied_step']==1 and original['applied_role']=='H'
    assert (contexts[0]['inbox']/'retired.json').exists()
    assert not (root/'host-control/guidance/after-terminal.json').exists()


@pytest.mark.process_e2e
def test_native_turn_input_end_error_still_cleans_original_process(tmp_path,monkeypatch):
    from scidiscovery.research_loop import accepted_budget,budget,execution,profiles,turn_input
    from test_node_budget import instance,policy
    from test_soft_node_budget import start_clock

    root=instance(tmp_path,limits=policy(),mode='hold')
    job=c.build_job(root,1,'H',[])
    start_clock(root,'local queue cleanup failure fixture')
    anchor=budget.accept_node(root,job)
    record=execution.origin(root,1)
    intent=dict(task_ref=c.record_ref(root/'jobs/001.json'),budget_slice=anchor,
        **profiles.binding(c.settings(root),job))
    c.write(record/'native-intent.json',intent)
    accepted_budget.accept_native(root,1,record,intent)
    def begin(self,*args,**kwargs):return turn_input.begin(*args,**kwargs)
    refusal=ValueError('Fixture queue writer lease changed')
    def refused_end(self,context):
        assert context is not None
        raise refusal
    stop_node=budget.stop_node
    def stop_after_observation(root,job,intent,limits,meter):
        return 'fixture_stop' if meter['input_tokens'] else stop_node(root,job,intent,limits,meter)
    cleaned=[]
    cleanup=native.runtime.cleanup_owned_group
    def cleanup_original(identity):
        result=cleanup(identity)
        cleaned.append(result)
        return result
    monkeypatch.setattr(backends.Codex,'begin_turn_input',begin)
    monkeypatch.setattr(backends.Codex,'end_turn_input',refused_end)
    monkeypatch.setattr(budget,'stop_node',stop_after_observation)
    monkeypatch.setattr(native.runtime,'cleanup_owned_group',cleanup_original)
    with pytest.raises(ValueError,match='queue writer lease changed') as failure:
        native.run_native(root,1)
    assert failure.value is refusal
    outcome=c.read(record/'native-outcome.json')
    assert outcome['native_started'] and outcome['returncode']<0
    assert outcome['stop_reason']=='native_error_unknown'
    assert outcome['cleanup']=='observed_group_cleaned' and cleaned==['observed_group_cleaned']
    assert (c.workspace(root,1)/'work/launches.txt').read_text().splitlines()==['launch']
    assert c.read(record/'usage.json')['input_tokens']==7


@pytest.mark.process_e2e
@pytest.mark.parametrize(('role','shared'),[('H',False),('A',True),('W',False)])
def test_real_codex_post_tool_notice_preserves_tool_output_in_final_scientific_namespace(tmp_path,monkeypatch,role,shared):
    """Local Responses fixture only: no external model, authentication or billing."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from scidiscovery.research_loop import accepted_budget,budget,controller,execution,profiles
    codex=shutil.which('codex')
    if codex is None or shutil.which('bwrap') is None:pytest.skip('Real installed Codex and bwrap are required')
    requests=[]
    expected_tool='get_goal'
    expected_result=dict(goal=None,remainingTokens=None,completionBudgetReport=None)
    final=dict(summary='Fixture completed',scientific_result='Tool output and closeout context received',limitations=['Transport fixture'],
        next_action='continue_w' if role=='A' else 'wait',route_reason='No scientific claim')
    if role=='A':final['decision_request']=None
    if role=='W':
        final.pop('next_action');final.pop('route_reason');final['stage_intent']='handoff'

    class Provider(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=1_000_000:
                self.send_error(400);return
            request=json.loads(self.rfile.read(size))
            requests.append(request)
            number=len(requests)
            if number>2:
                self.send_error(400,'Only two deterministic fixture requests are supported');return
            if number==1:
                def functions(tools):
                    for tool in tools:
                        if tool.get('type')=='namespace':yield from functions(tool.get('tools',[]))
                        else:yield tool
                offered={tool.get('name'):tool for tool in functions(request.get('tools',[]))}
                if os.environ.get('SCID_TEST_LOG_DIR'):
                    report=Path(os.environ['SCID_TEST_LOG_DIR']);report.mkdir(parents=True,exist_ok=True)
                    (report/'budget-notice-offered-tools.json').write_text(json.dumps(
                        dict(offered_tool_names=sorted(str(name)[:96] for name in offered if name is not None)[:128]),indent=2))
                if expected_tool not in offered:
                    self.send_error(400,'Fixture requires actually offered read-only get_goal tool');return
                arguments={}
                item=dict(type='function_call',id='fc_fixture',call_id='call_fixture',name=expected_tool,arguments=json.dumps(arguments))
            else:
                item=dict(type='message',id='msg_fixture',role='assistant',status='completed',
                    content=[dict(type='output_text',text=json.dumps(final),annotations=[])])
            response=dict(id=f'resp_fixture_{number}',object='response',created_at=0,status='completed',model='fixture',output=[item],
                usage=dict(input_tokens=10,output_tokens=2,total_tokens=12))
            events=[dict(type='response.created',response=dict(response,status='in_progress',output=[])),
                dict(type='response.output_item.added',output_index=0,item=dict(item,arguments='') if number==1 else dict(item,content=[]))]
            if number==1:
                events.extend([dict(type='response.function_call_arguments.delta',item_id=item['id'],output_index=0,delta=item['arguments']),
                    dict(type='response.function_call_arguments.done',item_id=item['id'],output_index=0,arguments=item['arguments'])])
            else:
                part=item['content'][0]
                events.extend([dict(type='response.content_part.added',item_id=item['id'],output_index=0,content_index=0,part=dict(part,text='')),
                    dict(type='response.output_text.delta',item_id=item['id'],output_index=0,content_index=0,delta=part['text']),
                    dict(type='response.output_text.done',item_id=item['id'],output_index=0,content_index=0,text=part['text']),
                    dict(type='response.content_part.done',item_id=item['id'],output_index=0,content_index=0,part=part)])
            events.extend([dict(type='response.output_item.done',output_index=0,item=item),dict(type='response.completed',response=response)])
            payload=''.join('event: '+event['type']+'\ndata: '+json.dumps(event)+'\n\n' for event in events).encode()
            self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(payload)));self.end_headers()
            self.wfile.write(payload)

    provider=ThreadingHTTPServer(('127.0.0.1',0),Provider)
    thread=threading.Thread(target=provider.serve_forever,daemon=True);thread.start()
    home=tmp_path/'native-home';home.mkdir()
    original_config='invalid_native_user_config = [\n'
    (home/'config.toml').write_text(original_config)
    monkeypatch.setenv('CODEX_HOME',str(home))
    for key in ('OPENAI_API_KEY','OPENAI_BASE_URL'):monkeypatch.delenv(key,raising=False)
    launch=backends.Codex.launch
    def fixture_provider(self,*args,**kwargs):
        argv=launch(self,*args,**kwargs)
        config=dict(name='scid-budget-local-fixture',base_url=f'http://127.0.0.1:{provider.server_port}/v1',
            wire_api='responses',requires_openai_auth=False)
        argv[-1:-1]=['-c','model_provider="scid_budget_fixture"',
            '-c','model_context_window=1000',
            '-c','model_providers.scid_budget_fixture='+backends._toml(config)]
        return argv
    monkeypatch.setattr(backends.Codex,'launch',fixture_provider)
    public=tmp_path/'public';public.mkdir();goal=public/'goal';goal.write_text('Deterministic budget notice fixture')
    root=tmp_path/'instance'
    controller.prepare(root,goal,public,[codex],native_options=dict(workspace='workspace-write',network=False,web='disabled',subagents=False),
        model='fixture',reasoning_effort='high',max_tokens=10000,max_seconds=60,max_steps=3,search_policy=None,
        experiment_mode='external',node_budget_policy={role:dict(max_observed_tokens=1,max_seconds=30) for role in 'HWAE'})
    job=c.build_job(root,1,role,[])
    c.write(root/'host-started.json',budget.clock_stamp());budget.transition(root,'advance','Local provider fixture')
    anchor=budget.accept_node(root,job)
    record=execution.origin(root,1)
    native_intent=dict(task_ref=c.record_ref(root/'jobs/001.json'),budget_slice=anchor,
        **profiles.binding(c.settings(root),job))
    c.write(record/'native-intent.json',native_intent)
    accepted_budget.accept_native(root,1,record,native_intent)
    hint=published(role=role,shared=shared,target=role!='W',shared_risk=role=='W')
    if role=='W':hint['shared_observed_tokens_remaining_upper_bound']=1000
    write_hint=budget.write_node_hint
    def reached(*args,**kwargs):
        write_hint(*args,**kwargs)
        # Only this published current hint changes; the hook receives no
        # controller/history facts and the native invocation remains accepted.
        save(c.workspace(root,1),hint)
    monkeypatch.setattr(budget,'write_node_hint',reached)
    try:
        outcome=native.run_native(root,1)
    finally:
        provider.shutdown();provider.server_close();thread.join(timeout=2)
        if os.environ.get('SCID_TEST_LOG_DIR'):
            report=Path(os.environ['SCID_TEST_LOG_DIR']);report.mkdir(parents=True,exist_ok=True)
            for source,destination,limit,tail in (
                ('native.stderr','budget-notice-native.stderr',4096,True),
                ('native.jsonl','budget-notice-native.jsonl',4096,True),
                ('native-outcome.json','budget-notice-native-outcome.json',16384,False)):
                try:
                    with (record/source).open('rb') as stream:
                        if tail:stream.seek(0,os.SEEK_END);stream.seek(max(0,stream.tell()-limit))
                        (report/destination).write_bytes(stream.read(limit))
                except OSError:pass
    assert outcome['returncode']==0 and outcome['stop_reason'] is None
    assert outcome['budget_notification']==dict(status='available',mechanism='codex_post_tool_use'), (record/'native.stderr').read_text()[-2000:]
    identity=backends.participant_provider(outcome['native_identity']).validate_participant_event(
        outcome['native_thread_event'],outcome,native_intent,c.workspace(root,1))
    assert identity==('codex_exec',outcome['thread_id'])
    observation=c.read(record/'usage-observation.json')
    current=observation['context']
    assert current['status']=='last_reported' and current['current_window'] is True
    # Codex reports its effective window (95% of the configured capacity).
    assert current['model_context_window']==950 and current['total_tokens']==12
    assert current['ratio']==12/950
    assert len(requests)==2
    packet=requests[1]
    text=hint['closeout_notices']['token']['text']
    developer=[item for item in packet['input'] if item.get('role')=='developer']
    if os.environ.get('SCID_TEST_LOG_DIR'):
        report=Path(os.environ['SCID_TEST_LOG_DIR'])/'budget-notice-requests.json'
        report.parent.mkdir(parents=True,exist_ok=True)
        contexts=[item for item in developer if text in json.dumps(item)]
        report.write_text(json.dumps(dict(notice=text,notice_utf8_bytes=len(text.encode()),
            notice_developer_items=contexts,request_count=len(requests),
            tool_name=expected_tool,
            tool_outputs=[str(item.get('output',''))[:8192] for item in packet['input'] if item.get('type')=='function_call_output'],
            tool_outputs_truncated=any(len(str(item.get('output','')))>8192 for item in packet['input'] if item.get('type')=='function_call_output'),
            expected_result_preserved=any(json.loads(item['output'])==expected_result
                for item in packet['input'] if item.get('type')=='function_call_output')),
            indent=2))
    assert any(text in json.dumps(item) for item in developer)
    assert [part['text'] for item in developer for part in item.get('content',[])
        if part.get('type')=='input_text' and text in part.get('text','')]==[text]
    outputs=[item for item in packet['input'] if item.get('type')=='function_call_output']
    assert len(outputs)==1 and isinstance(outputs[0]['output'],str) and outputs[0]['output'].strip(),outputs
    assert json.loads(outputs[0]['output'])==expected_result and text not in outputs[0]['output'],outputs
    assert c.read(record/'science-output.json')==final
    assert (home/'config.toml').read_text()==original_config
    assert observation['tokens']['input_tokens']+observation['tokens']['output_tokens']==24


def test_opted_in_worker_shared_time_advice_saves_candidate_and_prepares_a(tmp_path):
    value=published(role='W',dimension='time',target=False,shared_risk=True,wall_deadline=True)
    alert=value['closeout_notices']['time']
    assert alert==dict(cause='shared',text=notice.WORKER_SHARED_TIME_NEAR_TEXT)
    assert 'candidate, evidence and gaps' in alert['text'] and 'A handoff' in alert['text']
    assert len(alert['text'].encode())<=notice.MAX_NOTICE_BYTES
    save(tmp_path,value)
    output=notice.hook_output(tmp_path,0)
    assert output==dict(hookSpecificOutput=dict(hookEventName='PostToolUse',additionalContext=alert['text']))
    assert notice.hook_output(tmp_path,1) is None
    assert notice.closeout_notice(dict(role='W'),{},dimension='time',target_reached=False,
        shared_reached=False,shared_risk=True) is None


@pytest.mark.parametrize('remaining,lead',[
    (104.9,'Shared time <=10% (~104s left).'),
    (12.0,'Shared time <=10% (~12s left).'),
    (11.99,'Shared time <=10% (~11s left).'),
    (0.,'Shared time <=10% (~0s left).'),
    (10**100,'Shared time <=10% remaining.'),
    (1e308,'Shared time <=10% remaining.'),
    (10**1000,'Shared time <=10% remaining.'),
    (None,'Shared time <=10% remaining.'),
    (-1.,'Shared time <=10% remaining.'),
    (float('inf'),'Shared time <=10% remaining.'),
    (float('nan'),'Shared time <=10% remaining.'),
])
def test_worker_shared_time_countdown_is_bounded_and_delivered(tmp_path,remaining,lead):
    value=published(role='W',dimension='time',target=False,shared_risk=True,
        wall_deadline=True,shared_remaining=remaining)
    alert=value['closeout_notices']['time']
    assert alert==dict(cause='shared',text=notice.worker_shared_time_near_text(remaining))
    assert alert['text']==lead+(' Host stops at wall deadline. Skip heavy checks; save candidate, '
        'evidence and gaps for A handoff and return scientific JSON now. Never replay unknown calls.')
    assert 'Skip heavy checks' in alert['text']
    assert len(alert['text'].encode('utf-8'))<=notice.MAX_NOTICE_BYTES
    if lead=='Shared time <=10% remaining.':
        assert alert['text']==notice.WORKER_SHARED_TIME_NEAR_TEXT
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,0)==dict(hookSpecificOutput=dict(
        hookEventName='PostToolUse',additionalContext=alert['text']))
    assert notice.hook_output(tmp_path,1) is None


@pytest.mark.parametrize('percent',[25,35])
@pytest.mark.parametrize('remaining,countdown',[
    (104.9,104),
    (0.,0),
    (10**100,None),
    (1e308,None),
    (10**1000,None),
    (None,None),
    (True,None),
    (-1.,None),
    (float('inf'),None),
    (float('nan'),None)])
def test_worker_shared_time_early_text_is_bounded_and_has_no_assessor(remaining,countdown,percent):
    text=notice.worker_shared_time_early_text(remaining,percent=percent)
    lead=(f'Shared time <={percent}% (~{countdown}s left).' if countdown is not None
        else f'Shared time <={percent}% remaining.')
    assert text==lead+(' Prioritize decisive checks, register your best verified candidate, '
        'and avoid oversized runs near cutoff. Permissions hold; unknown usage != 0.')
    assert len(text.encode())<=notice.MAX_NOTICE_BYTES
    assert 'A' not in text and 'handoff' not in text and 'reviewer' not in text
    assert notice.notice_key('time',dict(cause='shared',text=text),shared_exhausted=False)=='time-shared-early'
    alert=notice.closeout_notice(dict(role='W',worker_delivery_owner=True),{},dimension='time',
        target_reached=False,shared_reached=False,shared_early=True,wall_deadline=True,
        shared_remaining=remaining,shared_early_percent=percent)
    assert alert==dict(cause='shared',text=text)
    assert notice.notice_key('time',alert,shared_exhausted=False)=='time-shared-early'
    if percent==25 and countdown is None:
        assert text==notice.WORKER_SHARED_TIME_EARLY_TEXT


@pytest.mark.parametrize('percent',[None,True,False,0,-1,100,101,25.0,'35'])
def test_worker_shared_time_early_rejects_invalid_percent(percent):
    with pytest.raises(ValueError):
        notice.worker_shared_time_early_text(percent=percent)


@pytest.mark.parametrize('kind',['worker','delivery_review','delivery_review_resume_closed'])
def test_shared_time_notice_keys_allow_early_risk_and_exhausted_delivery(tmp_path,kind):
    job=dict(role='W') if kind=='worker' else dict(role='A',
        evidence_return=dict(kind='delivery_review',corrections_used=0))
    for remaining,key in ((239.9,'time-shared-early'),(119.9,'time-shared-risk'),
            (0.,'time-shared-exhausted')):
        if kind == 'delivery_review' and remaining > 0:
            key = 'time-rework-closed' if remaining > 120 else 'time-shared-risk-closed'
        elif kind == 'delivery_review_resume_closed' and 0 < remaining <= 120:
            key = 'time-shared-risk-resume-closed'
        exhausted=remaining==0
        alert=notice.closeout_notice(job,{},dimension='time',target_reached=False,
            shared_reached=exhausted,shared_expired=exhausted,shared_risk=0<remaining<=120,
            shared_early=remaining>120 and kind=='worker',wall_deadline=True,
            shared_remaining=remaining,delivery_rework_closed=kind=='delivery_review',
            delivery_rework_time_closed=kind=='delivery_review',
            delivery_resume_closed=kind!='worker')
        assert notice.notice_key('time',alert,shared_exhausted=exhausted)==key
        if kind=='delivery_review':
            text=alert['text']
            assert len(text.encode('utf-8'))<=notice.MAX_NOTICE_BYTES
            assert 'continue_w' not in text and 'resume_research' not in text
            if key=='time-rework-closed':
                assert text.startswith('Rework window closed. A: finish independent probes')
                assert 'Time budget risk' not in text and 'Stop new probes' not in text
            elif exhausted:
                assert text.startswith('Time budget risk. A: conclude from originals; '
                    'exact deliver or reject all with finish.')
            else:
                assert text.startswith('Time budget risk (~119s left). Stop new probes; '
                    'conclude from originals and return deliver or finish JSON now.')
        value=dict(scope=notice.SCOPE,updated_at_unix=123.,inflight_usage_unknown=True,
            shared_observed_tokens_remaining_upper_bound=800,shared_active_seconds_remaining=remaining,
            target_state='within',notice_keys=key,closeout_notices=dict(time=alert))
        save(tmp_path,value)
        assert notice.hook_output(tmp_path,0)['hookSpecificOutput']['additionalContext']==alert['text']
        assert notice.hook_output(tmp_path,1) is None
    command=notice.definition(tmp_path,0)['PostToolUse'][0]['hooks'][0]['command']
    assert 'time-shared-early|' in command
    assert 'time-rework-closed|' in command and 'time-shared-risk-closed|' in command
    assert 'time-shared-risk-resume-closed|' in command
    legacy=dict(cause='shared',text='Time budget risk. Finish bounded actions.')
    assert notice.notice_key('time',legacy)=='time-shared-risk'


@pytest.mark.parametrize('closed_flag',['delivery_rework_closed','delivery_rework_time_closed'])
@pytest.mark.parametrize('remaining',[120.01,239.9,900.,1200.])
def test_closed_rework_window_keeps_independent_review_open(closed_flag,remaining):
    alert=notice.closeout_notice(dict(role='A',evidence_return=dict(kind='delivery_review',corrections_used=1)),
        {},dimension='time',target_reached=False,shared_reached=False,
        shared_remaining=remaining,**{closed_flag:True})
    text=alert['text']
    assert text==('Rework window closed. A: finish independent probes and compare eligible candidates '
        'from originals, then deliver or finish. No rework/new W/E; permissions hold.')
    assert 'Time budget risk' not in text and 'Stop new probes' not in text
    assert 'continue_w' not in text and 'resume_research' not in text
    assert len(text.encode('utf-8'))<=notice.MAX_NOTICE_BYTES
    assert notice.notice_key('time',alert)=='time-rework-closed'


def test_closed_rework_token_target_preserves_token_budget_risk():
    alert=notice.closeout_notice(dict(role='A',evidence_return=dict(kind='delivery_review',corrections_used=0)),
        {},dimension='token',target_reached=True,shared_reached=False,
        delivery_rework_closed=True,delivery_rework_time_closed=False)
    assert alert['text'].startswith('Token budget risk. A: conclude from originals; exact deliver or reject all with finish.')
    assert 'resume_research' not in alert['text'] and 'continue_w' not in alert['text']
    assert notice.notice_key('token',alert)=='token-shared-risk'


def test_legacy_rework_closed_hint_retains_key_and_delivery(tmp_path):
    alert=dict(cause='shared',text=('Time budget risk. A: conclude from originals; '
        'exact deliver or reject all with finish. No correction/new W/E/extra FINAL; '
        'permissions hold; unknown usage != 0.'))
    key='time-rework-closed'
    value=dict(scope=notice.SCOPE,updated_at_unix=123.,inflight_usage_unknown=True,
        target_state='within',notice_keys=key,closeout_notices=dict(time=alert))
    assert notice.notice_key('time',alert)==key
    assert notice.published_notices(value)=={'time':alert}
    assert notice.typed_notice_keys(value,{'time':alert})=={'time':key}
    save(tmp_path,value)
    assert notice.hook_output(tmp_path,0)['hookSpecificOutput']['additionalContext']==alert['text']
    assert notice.hook_output(tmp_path,1) is None


@pytest.mark.parametrize('remaining',[120.,119.99,None,True,-1.,float('nan'),1e308])
@pytest.mark.parametrize('closed,resume_closed',[(True,True),(False,True),(False,False)])
@pytest.mark.parametrize('target_reached',[False,True])
def test_delivery_review_low_time_stops_probes_with_bounded_countdown(remaining,closed,resume_closed,target_reached):
    alert=notice.closeout_notice(dict(role='A',evidence_return=dict(kind='delivery_review',corrections_used=0)),
        {},dimension='time',target_reached=target_reached,shared_reached=False,shared_risk=True,
        shared_remaining=remaining,delivery_rework_closed=closed,delivery_resume_closed=resume_closed)
    text=alert['text']
    assert alert['cause']=='shared' and 'Stop new probes' in text
    assert len(text.encode())<=notice.MAX_NOTICE_BYTES
    expected_key=('time-shared-risk-closed' if closed else
        'time-shared-risk-resume-closed' if resume_closed else 'time-shared-risk')
    assert notice.notice_key('time',alert)==expected_key
    if remaining in (120.,119.99) and type(remaining) is not bool:
        assert text.startswith(f'Time budget risk (~{int(remaining)}s left).')
    else:
        assert text.startswith('Time budget risk. ')
    if closed:
        assert 'deliver or finish JSON now' in text and 'No rework/extra FINAL' in text
    elif resume_closed:
        assert 'one bounded continue_w JSON now' in text and 'No resume_research' in text
    else:
        assert 'deliver/finish or bounded return JSON now' in text


@pytest.mark.parametrize('corrections_used',[0,1])
@pytest.mark.parametrize('used',[480.,599.6])
def test_delivery_review_near_node_time_target_is_silent(corrections_used,used):
    job=dict(role='A',evidence_return=dict(kind='delivery_review',corrections_used=corrections_used))
    assert notice.closeout_notice(job,{},dimension='time',shared_reached=False,
        target_reached=False,target_near=True,used=used,target=600.) is None


@pytest.mark.parametrize('corrections_used,gates,expected',[
    (0,{},'. Return via resume_research/continue_w for a material gap; else deliver/finish. Permissions hold.'),
    (1,{},'. Return via resume_research for a material gap; else deliver/finish. Permissions hold.'),
    (0,dict(delivery_resume_closed=True),
        '. Return via continue_w for a material gap; else deliver/finish. No resume_research.'),
    (1,dict(delivery_resume_closed=True),' from originals via deliver or finish. No rework; permissions hold.'),
    (0,dict(delivery_rework_closed=True,delivery_rework_time_closed=False,delivery_resume_closed=True),
        ' from originals via deliver or finish. No rework; permissions hold.'),
    (0,dict(delivery_rework_time_closed=True),' from originals via deliver or finish. No rework; permissions hold.'),
])
@pytest.mark.parametrize('early,overrun',[(False,False),(True,True)])
@pytest.mark.parametrize('used,target',[
    (600.,600.),(10**10,10**9),(10**11,10**10),(10**100,600.),
    (None,None),(float('nan'),600.),(True,600.)])
def test_delivery_review_node_time_target_prompts_neutral_decision(
        corrections_used,gates,expected,early,overrun,used,target):
    job=dict(role='A',evidence_return=dict(kind='delivery_review',corrections_used=corrections_used))
    original=copy.deepcopy(job)
    alert=notice.closeout_notice(job,{},dimension='time',shared_reached=False,
        target_reached=True,target_near=True,target_overrun=overrun,shared_early=early,
        used=used,target=target,**gates)
    text=alert['text']
    assert alert['cause']=='node' and notice.notice_key('time',alert)=='time-node'
    assert len(text.encode('utf-8'))<=notice.MAX_NOTICE_BYTES
    usage=notice._format_node_usage('time',used,target)
    if used==10**10:
        assert usage=='10000000000s/1000000000s' and len(usage)==24
    prefix=f'Time soft target ({usage}).' if usage else 'Time soft target.'
    assert text==prefix+' A: stop routine probes; decide now'+expected
    assert job==original


@pytest.mark.parametrize('corrections_used',[0,1])
@pytest.mark.parametrize('dimension,options,prefix,key',[
    ('time',dict(shared_risk=True),
        'Time budget risk. Stop new probes; return deliver/finish or bounded return JSON now.',
        'time-shared-risk'),
    ('time',dict(shared_reached=True),
        'Time budget risk. A: conclude from originals','time-rework-closed'),
    ('time',dict(shared_expired=True),
        'Time budget risk. A: conclude from originals','time-rework-closed'),
    ('time',dict(shared_exhausted=True),
        'Time budget risk. A: conclude from originals','time-rework-closed'),
    ('token',{},None,'token-node')])
def test_delivery_review_node_time_advice_preserves_other_branches(
        corrections_used,dimension,options,prefix,key):
    alert=notice.closeout_notice(dict(role='A',evidence_return=dict(
        kind='delivery_review',corrections_used=corrections_used)),{},dimension=dimension,
        target_reached=True,**{'shared_reached':False,**options})
    text=alert['text']
    assert 'stop routine probes' not in text and 'Time soft target' not in text
    assert len(text.encode('utf-8'))<=notice.MAX_NOTICE_BYTES
    if prefix is not None:
        assert text.startswith(prefix)
    if key is not None:
        assert notice.notice_key(dimension,alert)==key
    if dimension=='token':
        assert 'A: deliver, reject all with finish' in text
        assert ('continue_w' in text)==(corrections_used==0)
    else:
        assert alert['cause']=='shared'


def test_delivery_review_pre_target_resume_closed_keeps_shared_early_key():
    alert=notice.closeout_notice(dict(role='A',evidence_return=dict(
        kind='delivery_review',corrections_used=0)),{},dimension='time',
        target_reached=False,target_near=True,shared_reached=False,delivery_resume_closed=True)
    assert alert['cause']=='shared' and notice.notice_key('time',alert)=='time-shared-early'
    assert 'continue_w for one bounded check' in alert['text']
    assert 'resume_research window closed' in alert['text']
    assert 'stop routine probes' not in alert['text']
    assert len(alert['text'].encode('utf-8'))<=notice.MAX_NOTICE_BYTES


@pytest.mark.parametrize('exhausted',[False,True])
def test_delivery_correction_node_time_notice_is_unchanged(exhausted):
    alert=notice.closeout_notice(dict(role='W',evidence_return=dict(
        kind='delivery_correction',corrections_used=1)),{},dimension='time',
        target_reached=True,shared_reached=exhausted)
    assert alert['text'].startswith('Time budget risk. W: return retained correction/gaps' if exhausted
        else 'Time budget risk. W: save the exact correction/gaps')
    assert alert['cause']==('shared' if exhausted else 'node')
    assert len(alert['text'].encode('utf-8'))<=notice.MAX_NOTICE_BYTES


@pytest.mark.parametrize('percent',[10,25])
@pytest.mark.parametrize('remaining,countdown',[
    (0.,0),(.99,0),(11.99,11),(104.9,104),(120.,120),(9999.,9999),
    (99_999_999.,99_999_999),(100_000_000.,None),
    (10**100,None),(1e308,None),(10**1000,None),
    (None,None),(True,None),(False,None),(-1.,None),
    (float('inf'),None),(float('-inf'),None),(float('nan'),None),('120',None)])
def test_worker_delivery_owner_shared_time_near_omits_a_handoff_and_skips_consultations(remaining,countdown,percent):
    owner_job=dict(role='W',worker_delivery_owner=True)
    alert=notice.closeout_notice(owner_job,{},dimension='time',target_reached=False,shared_reached=False,
        shared_risk=True,wall_deadline=True,shared_remaining=remaining,shared_risk_percent=percent)
    text=alert['text']
    assert alert['cause']=='shared'
    assert text==notice.worker_shared_time_near_text(remaining,worker_delivery_owner=True,percent=percent)
    lead=(f'Shared time <={percent}% (~{countdown}s left).' if countdown is not None
        else f'Shared time <={percent}% remaining.')
    assert text==lead+(' Host stops at wall deadline. Stop new checks/consultations; submit retained candidate, '
        'evidence and gaps via stage_intent=decision now. Never replay unknown calls.')
    assert len(text.encode('utf-8'))<=notice.MAX_NOTICE_BYTES
    assert 'A' not in text and all(word not in text.lower() for word in ('handoff','reviewer','rework'))
    assert notice.notice_key('time',alert,shared_exhausted=False)=='time-shared-risk'
    non_owner=notice.closeout_notice(dict(role='W'),{},dimension='time',target_reached=False,shared_reached=False,
        shared_risk=True,wall_deadline=True,shared_remaining=remaining,shared_risk_percent=percent)
    assert 'for A handoff' in non_owner['text']
    assert len(non_owner['text'].encode('utf-8'))<=notice.MAX_NOTICE_BYTES


@pytest.mark.parametrize('percent',[None,True,False,0,-1,100,101,10.0,'15'])
@pytest.mark.parametrize('owner',[False,True])
def test_worker_shared_time_near_rejects_invalid_percent(percent,owner):
    with pytest.raises(ValueError):
        notice.worker_shared_time_near_text(worker_delivery_owner=owner,percent=percent)


def test_worker_investment_notice_omits_a_when_review_consultation_disabled():
    no_review=notice.worker_investment_notice(worker_review_consultation=False)
    assert no_review['cause']=='node'
    assert 'H/A' not in no_review['text'] and 'continuation or H.' in no_review['text']
    assert len(no_review['text'].encode('utf-8'))<=notice.MAX_NOTICE_BYTES
    hint=dict(scope=notice.SCOPE,updated_at_unix=123.,inflight_usage_unknown=True,target_state='within',
        research_investment=dict(mode='notice',due=True),closeout_notices=dict(investment=no_review))
    assert notice.published_notices(hint)==dict(investment=no_review)
    assert notice.notice_key('investment',no_review)=='investment'
