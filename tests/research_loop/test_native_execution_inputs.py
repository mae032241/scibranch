"""Public compile/seal/review/run contracts with injected local transport.

Native session files and scheduling eligibility are synthetic trusted fixture
inputs. This is not real platform independence, backend or solver qualification.
Real Git capture is process_e2e even when the transport itself is synthetic;
the compiler_case/fixed_code tests replace that Git boundary and stay source-only.
Opaque packages use the in-process project packager (tarfile, not a subprocess);
their mocked backend does not launch the configured command transport.
"""
import json
from pathlib import Path
import sys
import uuid

import pytest

from scidiscovery.operations.execution import LocalFileDescriptor
from scidiscovery.research_loop import (accepted_budget, budget, contracts as c, controller, execution_inputs as inputs,
    execution_authority as authority, experiments as e, formal_review as review, handoff_state, native,
    delivery_review)
from tcad_artifact import managed_execution as managed
from tcad_artifact.command_adapter import read_command_configuration
from tcad_artifact.execution_policy import execution_admission
from tcad_artifact.project_packager import (materialize_execution_inputs, package_execution_package_json,
    validate_execution_package_json)
from tests.operations.tcad_policy_fixtures import policy_snapshot
from test_history_handoff import finish


class InputBackend:
    def __init__(self, config=None):
        self.config = config
        self.prepared = []; self.submits = 0; self.policy_reads = 0
        self.state = 'queued'; self.submissions = {}; self.collection_directories = []

    def execution_admission(self, raw, *, preparation_profile):
        self.policy_reads += 1
        return execution_admission(policy_snapshot(), validate_execution_package_json(
            raw, preparation_profile=preparation_profile))

    def prepare(self, payload, *, preparation_profile, exchange_directory, input_metadata, open_input):
        raw = Path(payload.local_path).read_bytes()
        package = validate_execution_package_json(raw, preparation_profile=preparation_profile)
        resolved = materialize_execution_inputs(package, None, exchange_directory, 2,
            input_metadata=input_metadata, open_input=open_input)
        self.prepared.append({name: path.read_bytes() for name, path in resolved.items()})
        packed = package_execution_package_json(raw, preparation_profile=preparation_profile,
            input_payloads=resolved, output_root=exchange_directory / 'physical')
        self.output_root = exchange_directory / 'backend-output'
        return LocalFileDescriptor.model_validate(packed.job_spec_file.model_dump(mode='json'), strict=True)

    def lookup_submission(self, prepared):
        external = self.submissions.get(prepared.local_path)
        return (external, self.state) if external is not None else None

    def submit(self, prepared, *, authorization):
        self.submits += 1
        external = 'native-remote-id' if self.submits == 1 else f'native-remote-id-{self.submits}'
        self.submissions[prepared.local_path] = external
        return external, self.state

    def status_details(self, external):
        return dict(state=self.state, run_id=external)

    def collect_with_budget(self, external, *, context, output_directory=None):
        assert external in self.submissions.values()
        context.remaining_seconds()
        destination = self.output_root if output_directory is None else Path(output_directory)
        destination.mkdir(parents=True, exist_ok=True)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.collection_directories.append(destination)
        cancelled = self.state == 'cancelled'
        manifest = dict(started_at=None, completed_at='2026-10-17T00:00:00Z',
            terminal_state=self.state, exit_code=130 if cancelled else 0,
            error='synthetic cancellation' if cancelled else '', outputs=[])
        result = []
        for name, raw, media in [('tcad_log', b'cancelled\n' if cancelled else b'synthetic input-chain terminal\n', 'text/plain'),
                ('tcad_manifest', e.encoded(manifest), 'application/json')]:
            path = destination / name
            if destination == self.output_root:path.write_bytes(raw)
            else:
                # Model the transport's independent native producer and its
                # single download into the host-selected collection namespace.
                from scidiscovery.research_loop import atomic_files
                source = self.output_root / name; source.write_bytes(raw)
                atomic_files.copy_original(source, path, size_bytes=len(raw), mode=0o600, context=context)
            result.append(LocalFileDescriptor(name=name, local_path=str(path),
                 size_bytes=len(raw), media_type=media))
        return tuple(result)


def _project_base(tmp_path):
    """Two explicit tracked files; this fixture is used only by process_e2e."""
    import os
    import shutil
    import subprocess
    base = tmp_path / 'base-project'
    (base / 'src').mkdir(parents=True)
    (base / 'data').mkdir()
    (base / 'src/implementation.json').write_bytes(b'{"old_base_is_not_the_draft":true}\n')
    (base / 'data/context.txt').write_bytes(b'readonly project context\n')
    git = shutil.which('git', path=os.defpath)
    assert git
    environment = dict(PATH=os.defpath, HOME=os.devnull, XDG_CONFIG_HOME=os.devnull,
        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, LC_ALL='C',
        GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
        GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
    for command in [('init', '--quiet', '--object-format=sha1', '--template='),
            ('add', '--', 'src/implementation.json', 'data/context.txt'),
            ('commit', '--quiet', '-m', 'Exact fixture base')]:
        subprocess.run([git, '-c', 'core.hooksPath=' + os.devnull, *command], cwd=base,
            env=environment, check=True, capture_output=True, timeout=5)
    return dict(base_root=str(base), editable=['src'], scratch=['build'], outputs=['out'])


@pytest.fixture
def chain(tmp_path, monkeypatch, request):
    old = json.loads((Path(__file__).parents[1] / 'fixtures/tcad_analysis_package.json').read_bytes())
    snapshot = tmp_path / 'operator-capability.json'; c.write(snapshot, old['capability'])
    launcher = tmp_path / 'codex'; launcher.write_text('# synthetic identity files only; never executed\n'); launcher.chmod(0o700)
    public = tmp_path / 'public'; public.mkdir(); objective = public / 'objective.md'; objective.write_text('Use one exact supplied mesh.')
    command_config = tmp_path / 'fake-command-transport.json'
    c.write(command_config, dict(executable='/usr/bin/true'));command_config.chmod(0o400)
    backend = InputBackend(read_command_configuration(command_config))
    monkeypatch.setattr(e, 'registration', lambda name: (managed.REGISTRATION, 'tcad'))
    monkeypatch.setattr(managed, 'build_adapter', lambda *args, **kwargs: backend)
    root = tmp_path / 'instance'
    options = dict(transport='command', command_config_path=str(command_config),
        implementation_compilation=dict(capability_snapshot_path=str(snapshot)))
    plugin_config = tmp_path / 'tcad-plugin.json'; c.write(plugin_config, options)
    project = _project_base(tmp_path) if getattr(request, 'param', None) == 'project' else None
    controller.prepare(root, objective, public, [str(launcher)], max_tokens=4000, max_seconds=1000,
        max_steps=12, model='fixture', reasoning_effort='high', search_policy=None, experiment_mode='local',
        # Explicit retained H/W inputs use the current scientific contract.
        node_budget_mode='soft', execution_config=dict(executor='tcad_execution:tcad', config_file=str(plugin_config)),
        formal_review_policy={'version': 1}, execution_authority_policy={'version': 1},
        # This synthetic hook fixture declares exactly one W participant.
        role_profiles={'W': {'subagents': False}},
        execution_resource_policy=dict(version=1, allowance=dict(wall_time_seconds=100, max_storage_bytes=1000000)),
        source_restrictions=[] if getattr(request, 'param', None) == 'unknown_source' else [
            dict(source=str(objective), restriction='clear')],
        **(dict(max_output_item_bytes=1,max_output_total_bytes=1)
           if getattr(request,'param',None)=='legacy_byte_fields' else {}),
        **(dict(project=project, native_options=dict(workspace='workspace-write', network=False))
           if project is not None else {}))
    # Only the native scheduling/identity boundary is synthetic. Source binding,
    # compiler proofs, formal qualification rules, gate and resource ledger run
    # through their actual production functions if this test is later authorized.
    def remaining(*args, **kwargs):
        return budget.clock_stamp(), 100.
    monkeypatch.setattr(authority, '_remaining', remaining)
    monkeypatch.setattr(authority, '_remaining_for_attempt', remaining)
    original_seal = c.seal_result
    from scidiscovery.research_loop import budget_notice, execution_resume, native_usage, profiles
    original_write = c.write

    def write_fixture(path, value):
        # Bind the frozen profile at the original intent producer, BEFORE
        # accept_native. Never retrofit an already accepted control original.
        path = Path(path)
        if path.name == 'native-intent.json' and path.parent.parent == root / 'native-evidence':
            job = c.read_job(root / 'jobs' / (path.parent.name + '.json'))
            value = dict(value, **profiles.binding(c.settings(root), job))
        return original_write(path, value)

    monkeypatch.setattr(c, 'write', write_fixture)
    original_capture_pending = execution_resume._capture_pending
    pending_capture_failures = []

    def capture_pending(actual_root, job):
        try:
            return original_capture_pending(actual_root, job)
        except Exception as error:
            pending_capture_failures.append(dict(step=job['step'], error=type(error).__name__, message=str(error)[:240]))
            raise

    monkeypatch.setattr(execution_resume, '_capture_pending', capture_pending)

    def seal(root, step):
        from test_direct_public_collect import stopped_attempt
        work = c.workspace(root, step); record = c.host_record(work)
        thread = str(uuid.uuid5(uuid.NAMESPACE_URL, 'native-input-fixture-' + str(step)))
        home = tmp_path / 'native-home'; session = home / 'sessions' / (thread + '.jsonl'); session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text(json.dumps(dict(type='session_meta', payload=dict(id=thread, cwd=str(work)))) + '\n')
        job = c.read_job(root / 'jobs' / f'{step:03d}.json')
        intent = c.read(record / 'native-intent.json')
        profile = profiles.validate_intent(c.settings(root), job, intent)
        assert intent['native_profile'] == profile
        # Synthetic compact-proof mechanics, NOT a real backend qualification.
        # The source fixture delivers the current hook schema to the real
        # metadata producer/meter; a session_meta header alone is insufficient.
        metadata = budget_notice.start_metadata(work, 0, session=thread)
        budget_notice.record_metadata(work, 0, dict(hook_event_name='PostModelRequest',
            cwd=str(work), session_id=thread, transcript_path=str(session), status='completed',
            token_usage=c.read(record / 'usage.json')))
        meter = native_usage.SessionUsage(home, work)
        meter.configure(metadata, 0, available=True)
        observation = meter.poll()
        binding = observation['session_binding']
        assert binding and observation['metadata_delivery'] == dict(acknowledged=1, pending=False, fault=None)
        event = dict(type='thread.started', thread_id=thread, workspace=str(work),
            requested_profile=profile, effective_profile=profile)
        (record / 'native.jsonl').write_text(json.dumps(event) + '\n')
        outcome = c.read(record / 'native-outcome.json')
        outcome.update(native_backend='codex', thread_id=thread, native_thread_event=event,
            native_identity=dict(backend='codex', participant_scope='codex_exec_single_agent_v1',
                home=str(home), path=str(session), session=binding),
            budget_notification=dict(status='available', mechanism='codex_post_tool_use'))
        c.write(record / 'native-outcome.json', outcome)
        stopped_attempt(root, c.read(root / 'jobs' / f'{step:03d}.json'), record, monkeypatch)
        try:
            return original_seal(root, step)
        except Exception as error:
            if pending_capture_failures:
                if hasattr(error, 'add_note'):
                    error.add_note('Original pending capture failures: ' + json.dumps(pending_capture_failures, sort_keys=True))
            raise

    monkeypatch.setattr(c, 'seal_result', seal)
    finish(root, 1, 'H', [], action='experiment', files={'mesh.tdr': 'mesh'})
    job = c.build_job(root, 2, 'W', [1]); work = c.workspace(root, 2); record = c.host_record(work)
    c.write(record / 'native-intent.json', dict(task_ref=c.record_ref(root / 'jobs/002.json')))
    from scidiscovery.research_loop import accepted_budget
    accepted_budget.accept_native(root,2,record,c.read(record/'native-intent.json'))
    config_path = work / 'work/execution.json'; config = e.configure(root, 2, 'tcad_execution:tcad', options, config_path)
    research_file(config_path, 2)
    author = work / ('project/src/implementation.json' if project is not None else 'code/implementation.json')
    author.parent.mkdir(parents=True,exist_ok=True)
    c.write(author, dict(solver_kind='sdevice', files=[dict(relative_path='main.cmd', content='Solve {}\n')],
        input_slots=[dict(semantic_name='mesh', target_relative_path='inputs/mesh.tdr', media_type='application/octet-stream')],
        entrypoint='main.cmd', resource_limits=dict(wall_time_seconds=1, cpu_time_seconds=1,
            max_memory_bytes=1024, max_output_bytes=128, max_storage_bytes=100000)))
    aliases = work / 'work/scientific-files.json'; c.write(aliases, {'mesh': 'inputs/parents/001/artifacts/mesh.tdr'})
    compile_source = Path(project['base_root']) / 'src/implementation.json' if project is not None else author
    return root, backend, options, config, config_path, compile_source, aliases


@pytest.mark.process_e2e
@pytest.mark.parametrize('chain',['legacy_byte_fields'],indirect=True)
def test_compile_retains_full_inputs_and_package_despite_legacy_byte_fields(chain,capsys):
    root,backend,_,_,config_path,author,aliases=chain
    output=c.workspace(root,2)/'artifacts/package.json'
    author_bytes=author.read_bytes()
    assert e.main(['--config',str(config_path),'compile','--implementation',str(author),
        '--scientific-files',str(aliases),'--output',str(output)])==0
    assert json.loads(capsys.readouterr().out)['status']=='compiled'
    assert output.stat().st_size>1 and author.read_bytes()==author_bytes
    assert (c.workspace(root,1)/'artifacts/mesh.tdr').read_bytes()==b'mesh'
    assert not backend.prepared and backend.submits==0
    assert c.settings(root)['max_output_item_bytes']==c.settings(root)['max_output_total_bytes']==1


def research_file(config_path, step):
    """Author the exact current W batch question; grant no execution permission."""
    path = Path(config_path).with_name('research.json')
    ref = f'w{step:03d}.inputs'
    c.write(path, dict(declarations=[dict(mechanism_ref=ref, action='declare',
        question='Does this exact retained package preserve its declared scientific inputs?',
        exploration=True)], mechanism_ref=ref,
        experiment_question=dict(question='Can this exact package be admitted with its original input and review bindings?',
            change_criterion='A missing original, changed binding or refused permission stops this mechanical check.')))
    return path


def _reviewed_execution(chain, capsys, *, opaque=False):
    """Exercise formal qualification producers over sealed component originals.

    The explicit request/return calls below do not establish a public controller
    or CLI route; current ordinary and Final A payloads retain their own schema.
    """
    root, backend, options, config, config_path, author, aliases = chain
    output = c.workspace(root, 2) / 'artifacts/package.json'
    if opaque:
        from copy import deepcopy
        from scidiscovery.artifact_agent.schema.common import canonical_json
        from tcad_artifact.project_packager import ExecutionPackage
        old = json.loads((Path(__file__).parents[1] / 'fixtures/tcad_analysis_package.json').read_bytes())
        project = deepcopy(old['project'])
        project['resource_limits'] = c.read(author)['resource_limits']
        for field in ('source_tree_sha256', 'project_sha256', 'declarations_sha256'):
            project.get('preflight_attestation', {}).pop(field, None)
        package = ExecutionPackage.model_validate_json(json.dumps(dict(project=project, capability=old['capability'])),strict=True)
        output.write_bytes(canonical_json(package.model_dump(mode='json')))
    else:
        assert e.main(['--config', str(config_path), 'compile', '--implementation', str(author),
            '--scientific-files', str(aliases), '--output', str(output)]) == 0
        compiled = json.loads(capsys.readouterr().out)
        assert compiled['status'] == 'compiled' and not backend.prepared and not backend.policy_reads
    before = output.read_bytes(); finish(root, 2, 'W', [1])
    seal = c.read(c.host_record(c.workspace(root, 2)) / 'result-identity.json')
    authorship=c.read(root/seal['native_authorship']['path'])
    assert authorship['complete'] and authorship['attempts'][0]['proof_kind']=='native_metadata_hooks_v1'
    assert authorship['attempts'][0]['session']['source']=='native_metadata_hooks'
    assert 'header' not in authorship['attempts'][0]
    if opaque:
        assert 'compiled_implementations' not in seal
    else:
        assert len(seal['compiled_implementations']) == 1
        assert ('codex_exec', str(uuid.uuid5(uuid.NAMESPACE_URL, 'native-input-fixture-1'))) in {
            tuple(row) for row in review.authors(root, 2)['participants']}
    from scidiscovery.research_loop import delivery_review
    c.build_job(root, 3, 'A', [2],
        evidence_return=delivery_review.make('delivery_review', 2, 0))
    # Component fixture: Final A names the exact subject; the explicit formal
    # producer below performs independent qualification, outside advice routing.
    job, _, record = finish(root, 3, 'A', [2], action='continue_w', selection=['W002-I001'])
    role, parents, instruction, back = review.request_route(root, job, c.read(record / 'result.json'), [3])
    review_job = c.build_job(root, 4, role, parents, instruction, back)
    review_record = c.host_record(c.workspace(root, 4))
    c.write(review_record / 'native-intent.json', dict(task_ref=c.record_ref(root / 'jobs/004.json')))
    accepted_budget.accept_native(root, 4, review_record, c.read(review_record / 'native-intent.json'))
    c.write(review_record / 'science-output.json', dict(verdict='pass', summary='Synthetic exact review',
        scientific_result='Synthetic transport/input contract only.', limitations=['No real platform/solver qualification.']))
    c.write(review_record / 'usage.json', dict(input_tokens=1, cached_input_tokens=0, output_tokens=1))
    c.write(review_record / 'native-outcome.json', dict(returncode=0, stop_reason=None,
        usage=native.usage(root), raw_ref=c.file_ref(review_record / 'science-output.json')))
    c.seal_result(root, 4)
    _, parents, instruction, back = review.return_route(root, review_job, [2, 3, 4])
    c.build_job(root, 5, 'A', parents, instruction, back)
    finish(root, 5, 'A', parents, selection=['W002-I001'])
    job = c.build_job(root, 6, 'W', [5]); work = c.workspace(root, 6); record = c.host_record(work)
    c.write(record / 'native-intent.json', dict(task_ref=c.record_ref(root / 'jobs/006.json')))
    accepted_budget.accept_native(root, 6, record, c.read(record / 'native-intent.json'))
    active = work / 'work/execution.json'; current = e.configure(root, 6, 'tcad_execution:tcad', options, active)
    research_file(active, 6)
    secret = root / 'operator.key'; secret.write_bytes(b'x' * 32); secret.chmod(0o600)
    authority.bind_secret(root, b'x' * 32, source=secret)
    return root,backend,output,active,current,before


@pytest.mark.process_e2e
def test_public_compile_exact_review_and_existing_run_keep_native_original(chain, capsys):
    root,backend,output,active,current,before=_reviewed_execution(chain,capsys)
    assert e.main(['--config', str(active), 'run', '--payload', str(output), '--research', str(Path(str(active)).with_name('research.json'))]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'queued' and backend.prepared == [{'mesh': b'mesh'}] and backend.submits == 1
    accepted = e.Records(current).accepted(result['call_id'])
    seal = c.read(c.host_record(c.workspace(root, 2)) / 'result-identity.json')
    entry = next(row for row in seal['compiled_implementations'] if row['material']['source'] == str(output))
    compiled = inputs.verify_compilation(root, entry['compiler'], material=entry['material'], client_binding=entry['client_binding'])
    original = compiled['output']
    assert original == e.proof(original['path'])
    assert Path(original['path']).is_relative_to(root / 'host-runtime')
    assert accepted['tcad']['payload']['local_path'] == original['path'] != str(output)
    assert all(accepted['tcad']['payload'][key] == original[key] for key in ('size_bytes',))
    assert c.read(output) == dict(worker_implementation_version=1, implementation_ref='I001')
    assert accepted['execution_reservation'] is not None
    originals={path:path.read_bytes() for path in (
        e.Records(current).directory(result['call_id'])/'accepted.json',
        e.Records(current).directory(result['call_id'])/'submission.json')}
    assert e.main(['--config',str(active),'query','--call-id',result['call_id']]) == 0
    assert json.loads(capsys.readouterr().out)['call_id'] == result['call_id'] and backend.submits == 1
    assert e.Records(current).accepted(result['call_id'])==accepted
    assert {path:path.read_bytes() for path in originals}==originals
    assert output.read_bytes() == before


@pytest.mark.process_e2e
@pytest.mark.parametrize('chain', ['project'], indirect=True)
def test_project_json_compile_review_run_keeps_exact_single_file_source_and_base(chain, capsys, monkeypatch):
    diagnostics = []
    original_diagnostic = e._diagnostic

    def diagnostic(error, *args, **kwargs):
        diagnostics.append((type(error).__name__, str(error)))
        return original_diagnostic(error, *args, **kwargs)

    monkeypatch.setattr(e, '_diagnostic', diagnostic)
    root, backend, output, active, current, _ = _reviewed_execution(chain, capsys)
    author_job = c.read(root / 'jobs/002.json')
    seal = c.read(c.host_record(c.workspace(root, 2)) / 'result-identity.json')
    row = next(item for item in seal['compiled_implementations'] if item['material']['source'] == str(output))
    compiled = inputs.verify_compilation(root, row['compiler'], material=row['material'], client_binding=row['client_binding'])
    assert compiled['code_version']['selection'] == 'file'
    assert compiled['code_version']['logical_root'] == 'project'
    assert compiled['code_version']['entry'] == 'src/implementation.json'
    assert compiled['base_identity'] == author_job['project']['base_identity']
    assert not backend.prepared and not backend.submits
    assert e.main(['--config', str(active), 'run', '--payload', str(output), '--research', str(Path(str(active)).with_name('research.json'))]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'queued' and backend.prepared == [{'mesh': b'mesh'}] and backend.submits == 1, (
        result['status'], diagnostics, len(backend.prepared), backend.submits)
    accepted = e.Records(current).accepted(result['call_id'])
    assert accepted['base_identity'] == author_job['project']['base_identity']
    assert accepted['base_identity'] == c.read(root / 'jobs/006.json')['project']['base_identity']
    assert 'code_version' not in accepted  # The reviewed self-contained package owns this run.


def test_logical_inputs_mount_the_same_original_without_host_aliases(chain):
    from scidiscovery.research_loop import experiment_client, originals, shared_input_views
    root, _, _, config, _, _, _ = chain
    sources = {}
    job = handoff_state.material_inputs(root, c.read(root / 'jobs/002.json'), sources=sources)
    work = c.workspace(root, 2)
    selected = [*job['global_materials'], *job['direct_materials']]
    expected = []
    for material in selected:
        logical = work / material['path']
        assert not logical.exists()
        actual = originals.material_path(root, material)
        reference = experiment_client.input_reference(config, logical)
        assert reference == e.proof(actual)
        expected.append(('--ro-bind', str(actual), str(logical)))
    arguments = shared_input_views.mount_arguments(root, job, work, include_skills=False)
    temporary = [arguments[index + 1] for index, flag in enumerate(arguments) if flag == '--tmpfs']
    assert temporary == [str(work / 'inputs')]
    assert arguments[-2:] == ['--remount-ro', str(work / 'inputs')]
    mounted = [tuple(arguments[index:index + 3]) for index, flag in enumerate(arguments) if flag == '--ro-bind']
    for _,source,destination in expected:
        assert any(Path(destination).is_relative_to(view)
            and Path(original)/Path(destination).relative_to(view)==Path(source)
            for _,original,view in mounted)
    assert all(not (work / row['path']).exists() for row in selected)
    marker=work/'work/execution-results/001/outputs/mesh.tdr'
    shared_input_views._dynamic_mountpoints(work,work,{str(marker):Path(expected[-1][1])})
    assert marker.read_bytes()==b''
    marker.write_bytes(b'existing original stays untouched')
    shared_input_views._dynamic_mountpoints(work,work,{str(marker):Path(expected[-1][1])})
    assert marker.read_bytes()==b'existing original stays untouched'
    with pytest.raises(e.IntegrityError, match='bound inputs'):
        experiment_client.input_reference(config, work / 'inputs/undeclared.json')
    material = job['direct_materials'][0]
    actual = originals.material_path(root, material)
    old = actual.stat(); replacement = actual.with_name(actual.name + '.replacement')
    replacement.write_bytes(actual.read_bytes())
    import os
    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns)); replacement.replace(actual)
    with pytest.raises(ValueError, match='identity changed'):
        experiment_client.input_reference(config, work / material['path'])


def _acquire_current_call_facts(root, job):
    """Observe this unfinished owner's calls, then accept their coverage explicitly.

    Full CurrentInventory admission requires final scientific output. These
    call-level assertions instead consume the facts from the existing producers;
    they neither fabricate an inventory nor weaken terminal admission.
    """
    from scidiscovery.research_loop import history
    rows = history._observe_managed_calls(root, job)
    return rows, history._accept_managed_input_coverage(root, job, rows)


@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin registered inputs')
def test_online_eligibility_uses_reviewed_original_in_live_view(chain, capsys):
    from scidiscovery.research_loop import access_plan, experiment_client, mac_input_view, qualification as q
    from scidiscovery.research_loop import shared_input_views as views
    root, backend, output, _, config, _ = _reviewed_execution(chain, capsys, opaque=True)
    work = c.workspace(root, 6)
    job = c.read_job(root / 'jobs/006.json')
    facts = views.load_source_facts(root, job, work)
    plan = access_plan.preview(facts, workspace='workspace-write', code_mounts=[])
    mac_input_view.prepare(facts, plan)
    ref, = job['execution_qualifications']
    subject = review.subject_for_receipt(root, ref)
    logical = work / subject['material']['path']
    assert logical.is_symlink()
    payload = experiment_client.payload_path(config, logical)
    assert payload == output
    request = dict(job=q._ref(root, root / 'jobs/006.json'),
        native_intent=q._ref(root, c.host_record(work) / 'native-intent.json'),
        subject=subject, review=ref, payload=q._identity(payload), target={})
    authority.require_request_eligibility(root, request)
    source = logical.readlink()
    logical.unlink()
    logical.symlink_to(source)
    with pytest.raises(ValueError, match='link changed'):
        authority.require_request_eligibility(root, request)
    assert not backend.prepared and not backend.submits


def test_self_contained_v2_terminal_keeps_exact_inputs_and_next_subject_review(chain, capsys, monkeypatch):
    from copy import deepcopy
    from scidiscovery.research_loop import history, preparation_recovery, qualification as q
    root, backend, output, active, current, _ = _reviewed_execution(chain, capsys, opaque=True)
    assert e.main(['--config', str(active), 'run', '--payload', str(output), '--research', str(Path(str(active)).with_name('research.json'))]) == 2
    response = json.loads(capsys.readouterr().out)
    assert 'call_id' in response, response
    call = response['call_id']
    job = handoff_state.material_inputs(root, c.read(root / 'jobs/006.json'), sources={})
    accepted = e.Records(current).accepted(call)
    assert backend.submits == 1 and backend.prepared == [{}]
    assert not (e.Records(current).directory(call)/'source.py').exists()
    from scidiscovery.research_loop import experiment_client
    client_facts = experiment_client.load_client_facts(current)
    assert e._direct_execution_input(current,accepted,accepted['prepared'],accepted['script'],
        client_facts=client_facts)
    with monkeypatch.context() as patch:
        patch.setattr(experiment_client,'payload_path',lambda *args,**kwargs:
            pytest.fail('A copied original does not need its former draft'))
        assert not e._direct_execution_input(current,
            dict(source_script=accepted['prepared']['local_path']),accepted['prepared'],accepted['script'],
            client_facts=client_facts)
        frozen_alias=dict(acceptance_base=dict(source_script=str(output),script=accepted['script']),
            prepared=accepted['prepared'])
        assert preparation_recovery._direct_input(frozen_alias,current)
        frozen_copy=dict(acceptance_base=dict(source_script=accepted['prepared']['local_path'],
            script=dict(path=str(e.Records(current).directory(call)/'source.py'),
                size_bytes=accepted['prepared']['size_bytes'])),prepared=accepted['prepared'])
        assert not preparation_recovery._direct_input(frozen_copy,current)
    for field, replacement in (
            ('local_path',accepted['prepared']['local_path']+'.changed'),
            ('size_bytes',accepted['prepared']['size_bytes']+1),
            ('file_stat',[0,0,accepted['prepared']['size_bytes'],0])):
        changed=deepcopy(accepted);changed['tcad']['prepared'][field]=replacement
        with pytest.raises(e.IntegrityError,match='Prepared execution'):
            e._direct_execution_input(current,changed,changed['prepared'],changed['script'],
                client_facts=client_facts)
    assert 'config_record' not in accepted  # Local metadata is not a generic accepted field.
    assert accepted['interface']['config_record'] == current['execution_interface']['config_record']
    assert inputs.managed_source_contributions(root, job, accepted)['complete']
    pending_rows, pending_coverage = _acquire_current_call_facts(root, job)
    assert [row['call_id'] for row in pending_rows] == [call]
    assert pending_coverage[0]['complete'] is False
    backend.state = 'succeeded'
    assert e.main(['--config', str(active), 'reconcile', '--call-id', call]) == 0
    capsys.readouterr()
    from scidiscovery.research_loop.local_experiments import artifact_directory
    exact_outputs = artifact_directory(current, call)
    assert backend.collection_directories == [exact_outputs]
    assert (exact_outputs / 'tcad_log').read_bytes() == b'synthetic input-chain terminal\n'
    terminal_rows, terminal_coverage = _acquire_current_call_facts(root, job)
    call_row = next(row for row in terminal_rows if row['call_id'] == call)
    assert call_row['status'] == 'known_success' and terminal_coverage[0]['complete'] is True
    from scidiscovery.research_loop import originals
    history.validate_managed_original(originals.node(root, job['step']), job, [call_row])
    for required in (accepted['execution_authority'],accepted['script']):
        retained=history._retained_original(root,call_row,required)
        assert root/retained['snapshot']==Path(required['path'])
        changed_call=deepcopy(call_row)
        changed_call['originals']=[row for row in changed_call['originals']
            if not history._same_original(root,required,row)]
        with pytest.raises(history.ObserverIntegrityError,match='Managed execution observation original changed'):
            history.managed_status(root,changed_call,verify_files=False)
    native_intent=e.proof(c.host_record(c.workspace(root,6))/'native-intent.json')
    finish(root, 6, 'W', [5], files={'revised.txt':'A derivative of the exact opaque package.'},
        preserve_native_intent=True)
    assert e.proof(native_intent['path'])==native_intent
    record = c.host_record(c.workspace(root, 6)); seal = c.read(record / 'result-identity.json')
    proof = q._read(root, seal['source_provenance'])
    covered = proof['managed_input_coverage'][0]
    assert covered['complete'] and covered['binding']['subject']['producer_step'] == 2
    assert 'compiler_ref' not in covered and 'compiled_implementations' not in seal
    assert q.output_status(root, 6)['restriction'] == 'clear' and review.authors(root, 6)['complete']
    assert set(map(tuple,review.authors(root,2)['participants'])) <= set(map(tuple,review.authors(root,6)['participants']))
    selecting = c.build_job(root, 7, 'A', [6],
        evidence_return=delivery_review.make('delivery_review', 6, 0))
    material = c._public_materials([next(row for row in seal['materials']
        if row['source'].endswith('/revised.txt'))])[0]
    choices = [row['id'] for row in history.implementation_options(root, 6)
        if history.resolve_implementation(root,row['id'],selecting['history']['prefix'])==material]
    assert len(choices)==1
    requested,_,request_record=finish(root,7,'A',[6],action='continue_w',selection=choices)
    _,_,_,back=review.request_route(root,requested,c.read(request_record/'result.json'),[7])
    assert back['kind']=='formal_review' and q._read(root,back['request'])['subject']['material']==material
    changed=deepcopy(accepted);changed['input_sources']['view']['sources']['sources'][0]['original']['producer_step']=1
    with pytest.raises(q.IntegrityError,match='frozen compiler source'):
        inputs.managed_source_contributions(root,job,changed)
    changed=deepcopy(accepted);changed['input_sources']['view']['sources']['complete']=False
    assert inputs.managed_source_contributions(root,job,changed)['complete'] is False
    changed=deepcopy(accepted);changed['interface']['config_record']=dict(changed=True)
    with pytest.raises(q.IntegrityError,match='original native owner'):
        inputs.managed_source_contributions(root,job,changed)
    legacy={key:value for key,value in accepted.items() if key!='input_sources'}
    assert inputs.managed_source_contributions(root,job,legacy) is None
    changed=deepcopy(accepted);changed['input_sources']['view']['evidence'][0]['unexpected']=True
    with pytest.raises(q.IntegrityError,match='preparation original changed'):
        inputs.managed_source_contributions(root,job,changed)
    archive=root/accepted['input_sources']['view']['evidence'][1]['path']
    import os
    before=archive.read_bytes();original_stat=archive.stat()
    replacement=archive.with_name(archive.name+'.replacement');replacement.write_bytes(before)
    os.utime(replacement,ns=(original_stat.st_atime_ns,original_stat.st_mtime_ns));replacement.replace(archive)
    assert archive.read_bytes()==before and archive.stat().st_mtime_ns==original_stat.st_mtime_ns
    assert archive.stat().st_ino!=original_stat.st_ino
    with pytest.raises(q.IntegrityError,match='preparation original changed'):
        inputs.managed_source_contributions(root,job,accepted)
    assert inputs.managed_source_contributions(root,job,accepted,controls_only=True)['complete']
    archive.chmod(0o600);archive.write_bytes(b'changed actual prepared archive')
    with pytest.raises(q.IntegrityError,match='preparation original changed'):
        inputs.managed_source_contributions(root,job,accepted)
    packet=Path(accepted['script']['path']);packet_stat=packet.stat()
    replacement=packet.with_name(packet.name+'.replacement');replacement.write_bytes(packet.read_bytes())
    os.utime(replacement,ns=(packet_stat.st_atime_ns,packet_stat.st_mtime_ns));replacement.replace(packet)
    with pytest.raises(preparation_recovery.PreparationError,match='host preparation binding'):
        preparation_recovery.retained_preparations(root,Path(current['record_dir']))
    with pytest.raises(preparation_recovery.PreparationError,match='original bytes changed'):
        preparation_recovery._verify_ref(root,frozen_alias['acceptance_base']['script'])
    with pytest.raises(history.ObserverIntegrityError,match='observation original changed'):
        history.managed_status(root,call_row,verify_files=False)
    assert backend.submits==1


@pytest.mark.process_e2e
def test_native_observation_new_subject_review_and_next_run_use_covered_inputs(chain, capsys, monkeypatch):
    from copy import deepcopy
    from scidiscovery.research_loop import history, project_layout, qualification as q
    root, backend, output, active, current, _ = _reviewed_execution(chain, capsys)
    from scidiscovery.research_loop import atomic_files
    log=b'synthetic input-chain terminal\n'
    copies=[];copy=atomic_files.copy_original
    def counted_copy(source,target,**options):
        native_log=Path(source)==backend.output_root/'tcad_log'
        if native_log:
            producer=Path(source).stat()
            producer_identity=(producer.st_dev,producer.st_ino)
        result=copy(source,target,**options)
        if native_log:
            collected=Path(target).stat()
            copies.append((options['size_bytes'],producer_identity,(collected.st_dev,collected.st_ino)))
        return result
    monkeypatch.setattr(atomic_files,'copy_original',counted_copy)
    assert e.main(['--config', str(active), 'run', '--payload', str(output), '--research', str(Path(str(active)).with_name('research.json'))]) == 2
    response = json.loads(capsys.readouterr().out)
    assert 'call_id' in response, response
    call = response['call_id']
    job_before = handoff_state.material_inputs(root, c.read(root / 'jobs/006.json'), sources={})
    pending_rows, unknown = _acquire_current_call_facts(root, job_before)
    assert [row['call_id'] for row in pending_rows] == [call]
    assert len(unknown) == 1 and unknown[0]['complete'] is False
    backend.state = 'succeeded'
    assert e.main(['--config', str(active), 'reconcile', '--call-id', call]) == 0
    capsys.readouterr()
    assert backend.submits == 1 and backend.prepared == [{'mesh': b'mesh'}]
    observed=c.read(e.Records(current).directory(call)/'execution-observation.json')
    retained=next(item for item in observed['outputs'] if item['name']=='tcad_log')
    cas=Path(retained['path'])
    inode=(cas.stat().st_dev,cas.stat().st_ino)
    assert all((path.stat().st_dev,path.stat().st_ino)==inode
        for path in (Path(retained['path']),Path(retained['source']['path'])))
    # Terminal cleanup may retire the native producer's temporary directory.
    # Compare the actual download identities captured while both files existed.
    assert len(copies)==1
    size,producer_identity,collected_identity=copies[0]
    assert producer_identity!=collected_identity==inode
    assert size==len(log), 'Native output, call original and core observation freeze bytes only once'
    assert cas.read_bytes()==log
    work = c.workspace(root, 6)
    layout = project_layout.code_roots(job_before.get('project'), work)
    authored = layout['editable'][0]['source'] / 'revised.json'
    authored.parent.mkdir(parents=True, exist_ok=True)
    author = c.read(chain[5]); author['input_slots'] = []
    author['files'][0]['content'] = 'Solve { Coupled { Poisson } }\n'
    c.write(authored, author)
    revised = work / 'artifacts/revised-package.json'
    e.compile_implementation(current, e.load(current), authored, {}, revised)
    intent_path = c.host_record(work) / 'native-intent.json'
    original_intent = e.proof(intent_path)
    finish(root, 6, 'W', [5], preserve_native_intent=True)
    assert e.proof(intent_path) == original_intent
    record = c.host_record(work); seal = c.read(record / 'result-identity.json')
    proof = q._read(root, seal['source_provenance'])
    assert len(proof['managed_input_coverage']) == 1
    coverage = proof['managed_input_coverage'][0]
    assert coverage['call_id'] == call and coverage['complete'] is True
    assert proof['additional_input_restriction'] == 'clear'
    rows = history.read_observation(root, job_before, seal)['managed_calls']
    subject = coverage['binding']['subject']
    producer = q._read(root, subject['producer_seal'])
    entry = next(row for row in producer['compiled_implementations'] if row['material'] == subject['material'])
    assert coverage['compiler_ref'] == entry['compiler']
    assert coverage['client_binding'] == entry['client_binding']
    for mutation in ('changed', 'omitted'):
        altered = deepcopy(proof['managed_input_coverage'])
        if mutation == 'changed':
            altered[0]['client_binding']['path'] = '/wrong/compiler-client.json'
        else:
            altered[0].pop('client_binding')
        with pytest.raises(q.IntegrityError, match='no longer names its exact payload'):
            history.validate_input_coverage(root, job_before, rows, altered)
    for state in ('unknown', 'not_submitted'):
        with pytest.raises(q.IntegrityError, match='no complete coverage'):
            history.validate_input_coverage(root, job_before, [dict(rows[0], status=state)], proof['managed_input_coverage'])
    assert q.output_status(root, 6)['restriction'] == 'clear'
    assert review.authors(root, 6)['complete'] is True
    expected_authors = {tuple(row) for row in review.authors(root, 2)['participants']}
    assert expected_authors <= {tuple(row) for row in review.authors(root, 6)['participants']}
    # A changed ref cannot reuse the coverage fact; no extra backend action.
    changed = deepcopy(proof['managed_input_coverage'])
    changed[0]['binding']['request']['path'] = '/wrong/authorization-request.json'
    with pytest.raises(q.IntegrityError, match='binding changed'):
        q._output(root, job_before, seal, managed_coverage=changed)
    original_job = handoff_state.material_inputs(root, c.read(root / 'jobs/006.json'), sources={})
    accepted = e.Records(current).accepted(call)
    assert authority.accepted_input_subject(root, original_job,
        {key:value for key,value in accepted.items() if key != 'execution_authority'}) is None
    subject = coverage['binding']['subject']
    assert inputs.execution_input_coverage(root, dict(original_job, selected_inputs=[]), subject) is None
    wrong = dict(subject, producer_step=1)
    assert inputs.execution_input_coverage(root, original_job, wrong) is None
    # Legacy bytes without a projection keep the former conservative meaning.
    legacy = q._output(root, original_job, seal)
    assert 'managed_input_coverage' not in legacy
    assert legacy['additional_input_restriction'] == 'unknown'
    selecting = c.build_job(root, 7, 'A', [6],
        evidence_return=delivery_review.make('delivery_review', 6, 0))
    material = c._public_materials([item for item in seal['materials'] if item['source'] == str(revised)])[0]
    choices = [item['id'] for item in history.implementation_options(root, 6)
        if item['label'] == revised.name
        and history.resolve_implementation(root, item['id'], selecting['history']['prefix']) == material]
    assert len(choices) == 1, choices
    job, _, routed = finish(root, 7, 'A', [6], action='continue_w', selection=choices)
    role, parents, instruction, back = review.request_route(root, job, c.read(routed / 'result.json'), [7])
    assert back['kind'] == 'formal_review'
    assert q._read(root, back['request'])['subject']['material'] == material
    reviewed = c.build_job(root, 8, role, parents, instruction, back)
    review_record = c.host_record(c.workspace(root, 8))
    c.write(review_record / 'native-intent.json', dict(task_ref=c.record_ref(root / 'jobs/008.json')))
    accepted_budget.accept_native(root, 8, review_record, c.read(review_record / 'native-intent.json'))
    c.write(review_record / 'science-output.json', dict(verdict='pass', summary='Exact revised fixture',
        scientific_result='Declared input/author coverage only.', limitations=['Synthetic transport and native identities.']))
    c.write(review_record / 'usage.json', dict(input_tokens=1, cached_input_tokens=0, output_tokens=1))
    c.write(review_record / 'native-outcome.json', dict(returncode=0, stop_reason=None,
        usage=native.usage(root), raw_ref=c.file_ref(review_record / 'science-output.json')))
    c.seal_result(root, 8)
    qualification = q._read(root, c.read(review_record / 'result-identity.json')['formal_review'])
    assert qualification['status'] == 'passed' and qualification['independence'] == 'independent'
    assert qualification['subject']['material'] == material
    _, parents, instruction, back = review.return_route(root, reviewed, [6, 7, 8])
    returning = c.build_job(root, 9, 'A', parents, instruction, back)
    assert history.resolve_implementation(root, choices[0], returning['history']['prefix']) == material
    finish(root, 9, 'A', parents, selection=choices)
    c.build_job(root, 10, 'W', [9]); later = c.host_record(c.workspace(root, 10))
    c.write(later / 'native-intent.json', dict(task_ref=c.record_ref(root / 'jobs/010.json')))
    accepted_budget.accept_native(root, 10, later, c.read(later / 'native-intent.json'))
    config_path = c.workspace(root, 10) / 'work/execution.json'
    e.configure(root, 10, 'tcad_execution:tcad', chain[2], config_path)
    research_file(config_path, 10)
    backend.state = 'queued'
    assert e.main(['--config', str(config_path), 'run', '--payload', str(revised), '--research', str(Path(str(config_path)).with_name('research.json'))]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'queued', result
    assert backend.submits == 2
    assert backend.prepared == [{'mesh': b'mesh'}, {}]
    # Live qualification revalidation gains no dependency on the private key.
    original_bytes = (record / 'provenance.json').read_bytes(), (record / 'result-identity.json').read_bytes()
    (root / 'operator.key').unlink()
    assert q.output_status(root, 6)['restriction'] == 'clear'
    assert review.authors(root, 6)['complete'] is True
    history._source(root, 6)
    assert ((record / 'provenance.json').read_bytes(), (record / 'result-identity.json').read_bytes()) == original_bytes


@pytest.mark.process_e2e
@pytest.mark.parametrize('chain', ['unknown_source'], indirect=True)
def test_known_native_authors_with_unknown_restrictions_can_review_but_not_execute(chain, capsys):
    from scidiscovery.research_loop import qualification as q
    root, backend, output, active, current, _ = _reviewed_execution(chain, capsys)
    assert review.authors(root, 2)['complete'] is True
    assert q.output_status(root, 2)['restriction'] == 'unknown'
    before=output.read_bytes()
    assert e.main(['--config', str(active), 'run', '--payload', str(output), '--research', str(Path(str(active)).with_name('research.json'))]) == 2
    response=capsys.readouterr().out;result=json.loads(response)
    assert result['status']=='unresolved' and 'call_id' not in result
    assert all(private not in response for private in (str(root),str(output),str(active),'operator.key','nonce_hash','receipt_hmac'))
    assert e.Records(current).calls()==[] and output.read_bytes()==before
    assert budget.execution_accounting(root)['reservation_count']==0
    assert backend.submits == 0 and backend.prepared == [] and backend.policy_reads == 0


@pytest.mark.process_e2e
def test_unbound_alias_and_author_read_race_reject_before_gate(chain, monkeypatch):
    from scidiscovery.research_loop import code_versions
    root, backend, _, config, _, author, aliases = chain
    adapter = e.load(config); output = c.workspace(root, 2) / 'artifacts/package.json'
    with pytest.raises(ValueError, match='missing or ambiguous'):
        e.compile_implementation(config, adapter, author, {'mesh': 'mesh.tdr'}, output)
    # Current-W authoring now consumes a Git export, not the mutable draft's
    # q._identity. Race the actual fixed-source read and retain its rejection.
    materialize = code_versions.materialize; read_bytes = Path.read_bytes
    fixed_sources = []

    def exported(root, **options):
        tree = materialize(root, **options)
        fixed_sources.append(tree / options['code_version']['entry'])
        return tree

    def changed(path):
        raw = read_bytes(path)
        if path in fixed_sources:
            path.chmod(0o600)
            path.write_bytes(raw + b' ')
        return raw

    monkeypatch.setattr(code_versions, 'materialize', exported)
    monkeypatch.setattr(Path, 'read_bytes', changed)
    with pytest.raises(ValueError, match='changed while reading'):
        e.compile_implementation(config, adapter, author, c.read(aliases), output)
    assert not output.exists() and not backend.prepared and not backend.policy_reads


@pytest.mark.process_e2e
def test_same_hash_wrong_origin_and_changed_package_cannot_reuse_compiler_proof(chain):
    root, backend, _, config, _, author, aliases = chain
    job = handoff_state.material_inputs(root, c.read(root / 'jobs/002.json'), sources={})
    original_material = job['direct_materials'][0]
    original = inputs._producer(root, original_material)
    originals = {path:path.read_bytes() for path in (root / 'jobs/002.json',
        Path(original_material['source']), root / original['producer_seal']['path'])}
    wrong = dict(original, producer_step=2)
    with pytest.raises(ValueError, match='frozen compiler source'):
        inputs.resolve_native_original(root, wrong, compiler_job=job)
    with pytest.raises(ValueError, match='Native input differs from its frozen compiler source'):
        inputs.resolve_native_original(root, dict(original, instance_id='another-instance'), compiler_job=job)
    assert all(path.read_bytes() == raw for path,raw in originals.items())
    output = c.workspace(root, 2) / 'artifacts/package.json'
    e.compile_implementation(config, e.load(config), author, c.read(aliases), output)
    from scidiscovery.research_loop import experiment_client
    before = output.read_bytes()
    package = experiment_client.payload_path(config, output)
    assert package != output and package.is_relative_to(root / 'host-runtime')
    packet = c.read(package); packet['resolved_inputs'][0]['original'] = wrong
    package.chmod(0o600); c.write(package, packet)
    with pytest.raises(ValueError):
        finish(root, 2, 'W', [1])
    assert not (c.host_record(c.workspace(root, 2)) / 'result-identity.json').exists()
    assert output.read_bytes() == before
    assert not backend.policy_reads and not backend.prepared


@pytest.fixture
def late_call(chain,capsys,monkeypatch):
    """Synthetic cleanup; real Git compile requires process_e2e on every consumer."""
    from scidiscovery.research_loop import execution,runtime
    root,backend,output,active,config,_=_reviewed_execution(chain,capsys)
    admission=backend.execution_admission
    monkeypatch.setattr(backend,'execution_admission',lambda *a,**kw:admission(*a,**kw).model_copy(
        update={'outcome':'require_human_approval'}))
    c.write(root/'host-started.json',budget.clock_stamp())
    assert e.main(['--config',str(active),'run','--payload',str(output), '--research', str(Path(str(active)).with_name('research.json'))])==2
    pending=json.loads(capsys.readouterr().out)
    assert pending['status']=='authorization_required' and backend.submits==0 and not backend.prepared, pending
    assert pending['authorization_request']==dict(status='execution_decision_required')
    call=pending['call_id'];original_seal=c.seal_result

    def cleaned(root,step):
        if step==6:
            record=execution.record(root,step)
            outcome=c.read(record/'native-outcome.json');outcome['cleanup']='observed_group_cleaned'
            c.write(record/'native-outcome.json',outcome)
            owner=dict(pid=999999999,ppid=1,start_ticks=1,pgid=999999999,sid=999999999,
                boot_id='synthetic-original-boot',task_ref=execution.identity(root,step))
            for name in ('runner-process.json','native-process.json'):c.write(record/name,owner)
        return original_seal(root,step)

    monkeypatch.setattr(c,'seal_result',cleaned)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    finish(root,6,'W',[5])
    seal_path=c.host_record(c.workspace(root,6))/'result-identity.json'
    pending_set=inputs.q._read(root,c.read(seal_path)['pending_executions'])
    assert pending_set['complete'] is True
    allocations=[row for row in pending_set['allocations'] if row['call_id']==call]
    assert len(allocations)==1 and len(allocations[0]['requests'])==1
    request=allocations[0]['requests'][0]
    original,canonical=authority.request(root,Path(request['path']).parent.name)
    assert canonical==request and original['call_id']==call
    assert original['job']==inputs.q._ref(root,root/'jobs/006.json')
    assert original['native_intent']==inputs.q._ref(root,c.host_record(c.workspace(root,6))/'native-intent.json')
    return root,backend,config,call,request,seal_path.read_bytes()


def _approve(root,ref):
    key=Path(ref['path']).parent.name
    tokens=authority.form_tokens(root,key,secret=b'x'*32,boot='fixture-ui',browser_token='fixture-browser')
    return authority.record_decision(root,key,secret=b'x'*32,boot='fixture-ui',browser_token='fixture-browser',
        **tokens,selected_option=authority.OPTIONS[0],rationale='Explicit synthetic exact decision')


def _resume(root,call,**options):
    return controller.execution_resume(root,6,call,max_seconds=20,authorization_note='Explicit finite host recovery',**options)


@pytest.mark.process_e2e
def test_late_decision_public_resume_preserves_call_pending_prefix_and_cancelled(late_call,monkeypatch,capsys):
    from scidiscovery.research_loop import cli,execution_recovery as recovery,history,search
    root,backend,config,call,request,seal_bytes=late_call
    _approve(root,request)
    records=e.Records(config);call_directory=records.root/'calls'/call
    assert not call_directory.exists()
    # An already frozen A continues to see the old zero-accepted prefix.
    old_job=c.build_job(root,7,'A',[6]);old_job_bytes=(root/'jobs/007.json').read_bytes()
    backend.state='queued'
    monkeypatch.setattr(backend,'status_details',lambda external:dict(state=backend.state,run_id=external))
    args=['execution-resume','--root',str(root),'--step','6','--call-id',call,
          '--max-seconds','20','--authorization-note','Explicit finite fixture window']
    assert cli.main(args)==0
    assert json.loads(capsys.readouterr().out)['call_id']==call and backend.submits==1
    assert records.directory(call)==call_directory
    accepted=e.Records(config).accepted(call);reservation=accepted['execution_reservation']
    assert accepted['execution_authority']['path'].endswith('/authorization.json')
    assert recovery.prefix(root,7)==[]
    assert 'execution_recoveries' not in old_job['history']
    refs=recovery.prefix(root,9);view=recovery.call_view(root,[],refs)
    assert view[(6,call)]['native_state']=='queued' and view[(6,call)]['row']['status']=='unknown'
    assert recovery.resolved(root,refs)=={} and recovery.pending(root) and recovery.pending(root,live_only=True)
    count=len(refs);assert _resume(root,call)['status']=='execution_resume_recorded'
    assert len(recovery.prefix(root,9))==count and backend.submits==1
    backend.state='cancelling';_resume(root,call)
    assert recovery.call_view(root,[],recovery.prefix(root,9))[(6,call)]['native_state']=='cancelling'
    backend.state='cancelled'

    bound_collect=backend.collect_with_budget
    def collect(external,*,context,output_directory=None):
        return bound_collect(external,context=context,output_directory=output_directory)

    monkeypatch.setattr(backend,'collect_with_budget',collect,raising=False)
    _resume(root,call)
    refs=recovery.prefix(root,9);latest=recovery.call_view(root,[],refs)[(6,call)]
    assert latest['phase']=='terminal' and latest['row']['status']=='known_failed'
    assert latest['row']['execution']['native_state']=='cancelled' and not recovery.pending(root)
    sources=history.source_sequence(root,7)
    projected=recovery.project_records(root,history.records_from_sources(root,sources,write_cache=False),refs)
    assert len(projected[-1]['observation']['managed_calls'])==1
    assert projected[-1]['observation']['managed_calls'][0]['accepted']==latest['row']['accepted']
    assert search.fold(root,sources,recovery_refs=[])['opportunity_unknown'] is False
    assert budget.execution_reservation(root,reservation)['released'] is False
    assert (root/'jobs/007.json').read_bytes()==old_job_bytes
    assert (c.host_record(c.workspace(root,6))/'result-identity.json').read_bytes()==seal_bytes


@pytest.mark.process_e2e
def test_expired_request_requires_explicit_successor_without_retry_ttl_refresh(late_call,monkeypatch):
    from scidiscovery.research_loop import execution_recovery as recovery
    root,backend,_,call,original,_=late_call
    old_bytes=(root/original['path']).read_bytes();old=c.read(root/original['path'])
    monkeypatch.setattr(authority.time,'time',lambda:old['expires_at']+1)
    assert _resume(root,call)['status']=='authorization_renewal_required'
    first=_resume(root,call,request_valid_seconds=30)
    assert first['status']=='authorization_required' and not recovery.prefix(root,9)
    new=first['authorization_request'];new_bytes=(root/new['path']).read_bytes()
    assert c.read(root/new['path'])['supersedes']==original and authority.request_successor(root,original)==new
    again=_resume(root,call,request_valid_seconds=30)
    assert again['authorization_request']==new and (root/new['path']).read_bytes()==new_bytes
    with pytest.raises(ValueError,match='expired'):_approve(root,original)
    _approve(root,new);assert _resume(root,call)['status']=='execution_resume_recorded'
    assert backend.submits==1 and (root/original['path']).read_bytes()==old_bytes


@pytest.mark.process_e2e
def test_missing_positive_cleanup_and_contradictory_prepare_never_dispatch(late_call,monkeypatch):
    from scidiscovery.research_loop import execution_resume as resume,qualification as q,runtime
    root,backend,_,call,request,_=late_call
    _approve(root,request)
    seal=c.read(c.host_record(c.workspace(root,6))/'result-identity.json')
    allocation=q._ref(root,root/'execution-authority/calls'/call/'allocation.json')
    with pytest.raises(ValueError,match='no positive'):resume.verify_pending_set(root,dict(seal,pending_executions=None),allocation)
    proof=root/seal['pending_executions']['path'];before=proof.read_bytes();proof.chmod(0o600);proof.write_bytes(before+b' ')
    with pytest.raises(ValueError):_resume(root,call)
    proof.write_bytes(before);proof.chmod(0o400)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:True)
    with pytest.raises(ValueError,match='live or unknown'):_resume(root,call)
    monkeypatch.setattr(runtime,'process_matches',lambda *args:False)
    c.write(root/'execution-authority/calls'/call/'prepare-intent.json',dict(note='uncertain original side effect'))
    with pytest.raises(ValueError,match='contradict'):_resume(root,call)
    assert backend.submits==0 and not backend.prepared


@pytest.mark.process_e2e
def test_interrupted_resume_intent_never_regains_fresh_dispatch(late_call,monkeypatch):
    from scidiscovery.research_loop import execution_recovery as recovery
    root,backend,config,call,request,_=late_call;_approve(root,request)
    original=backend.prepare
    monkeypatch.setattr(backend,'prepare',lambda *args,**kwargs:(_ for _ in ()).throw(TimeoutError('synthetic uncertain prepare')))
    with pytest.raises(TimeoutError):_resume(root,call)
    assert recovery.call_view(root,[],recovery.prefix(root,9))[(6,call)]['phase']=='resume_intent'
    assert not (e.Records(config).root/'calls'/call).exists()
    monkeypatch.setattr(backend,'prepare',original)
    assert _resume(root,call)['status']=='unknown' and backend.submits==0 and not backend.prepared


@pytest.mark.process_e2e
def test_reservation_gap_renews_authority_without_second_reservation_or_refund(late_call,monkeypatch):
    from scidiscovery.research_loop import execution_resume as resume,execution_recovery as recovery
    root,backend,config,call,request,_=late_call;_approve(root,request)
    begin=resume._RecoveryAdmission.begin
    monkeypatch.setattr(resume._RecoveryAdmission,'begin',lambda *args:(_ for _ in ()).throw(TimeoutError('after reserve before prepare boundary')))
    with pytest.raises(TimeoutError):_resume(root,call)
    accounting=budget.execution_accounting(root)
    held=budget.audit_execution_accounting(root)['reservations']
    assert accounting['reservation_count']==accounting['reservations_omitted_count']==len(held)==1
    assert held[0]['bound'] is None and not held[0]['released'] and not held[0]['actual']
    assert held[0]['binding']['call_id']==call and held[0]['binding']['request']==request
    assert not recovery.prefix(root,9)
    reservation=held[0]['ref'];remaining=accounting['remaining'];grant=accounting['grant']
    original_request=c.read(root/request['path'])
    assert grant['ref']==original_request['grant_revision']
    assert held[0]['owner']==accounting['owner'] and held[0]['budget']==original_request['resources']
    assert remaining=={key:grant['allowance'][key]-held[0]['budget'][key] for key in remaining}
    assert budget.execution_reservation(root,reservation)==held[0]
    monkeypatch.setattr(resume._RecoveryAdmission,'begin',begin)
    expires=c.read(root/request['path'])['expires_at']
    monkeypatch.setattr(authority.time,'time',lambda:expires+1)
    renewal=_resume(root,call,request_valid_seconds=30)
    assert renewal['status']=='authorization_required' and not recovery.prefix(root,9)
    _approve(root,renewal['authorization_request'])
    assert _resume(root,call)['status']=='execution_resume_recorded' and backend.submits==1
    accepted=e.Records(config).accepted(call)
    assert accepted['execution_reservation']==reservation
    bound=budget.execution_reservation(root,reservation)
    assert bound['ref']==reservation and not bound['released'] and not bound['actual']
    assert bound['bound']==dict(accepted=inputs.q._ref(root,e.Records(config).directory(call)/'accepted.json'),
        prepared=accepted['prepared'])
    assert bound['binding']['request']==renewal['authorization_request']
    assert bound['budget']==held[0]['budget'] and bound['owner']==held[0]['owner']
    events=budget.audit_events(root)[0]
    assert sum(row['kind']=='resource_grant' for row in events)==1
    assert sum(row['kind']=='resource_reserve' for row in events)==1
    assert sum(row['kind']=='resource_rebind' for row in events)==1
    assert sum(row['kind']=='resource_bind' for row in events)==1
    assert not any(row['kind']=='resource_release' for row in events)
    final=budget.execution_accounting(root)
    assert final['reservation_count']==final['reservations_omitted_count']==1
    assert final['grant']==grant and final['remaining']==remaining


@pytest.mark.process_e2e
def test_native_compile_retains_distinct_originals_for_equal_package_bytes(chain,capsys):
    root,backend,options,config,config_path,author,aliases=chain
    for name in ('first','second'):
        output=c.workspace(root,2)/f'artifacts/{name}.json'
        assert e.main(['--config',str(config_path),'compile','--implementation',str(author),
            '--scientific-files',str(aliases),'--output',str(output)])==0
        assert json.loads(capsys.readouterr().out)['status']=='compiled'
    compiled=[c.read(path) for path in inputs._directory(root,2).glob('*/compiler.json')]
    assert len(compiled)==2
    outputs=[row['output'] for row in compiled]
    first,second=(Path(row['path']) for row in outputs)
    assert first!=second and first.read_bytes()==second.read_bytes()
    assert (first.stat().st_dev,first.stat().st_ino)!=(second.stat().st_dev,second.stat().st_ino)
    assert backend.submits==0


from test_mutable_run_inputs import fixed_code


@pytest.fixture
def compiler_case(tmp_path, monkeypatch, request):
    """Real accepted control owners; only admission and Git (fixed_code) are synthetic."""
    from scidiscovery.research_loop import profiles
    from scidiscovery.research_loop.protocol import stage_scope
    root = tmp_path / 'instance'
    public = tmp_path / 'public'; public.mkdir()
    objective = public / 'objective.md'; objective.write_text('Bind one synthetic compiler original.')
    controller.prepare(root, objective, public, ['fixture-never-launch'], max_tokens=1000,
        max_seconds=60, max_steps=4, model='fixture', reasoning_effort='high',
        search_policy=None, experiment_mode='external')
    bound = getattr(request, 'param', None) == 'bound_author'
    if bound:
        document = dict(solver_kind='sdevice', files=[dict(relative_path='main.cmd', content='Solve {}\n')],
            entrypoint='main.cmd', resource_limits=dict(wall_time_seconds=1, cpu_time_seconds=1,
            max_memory_bytes=1024, max_output_bytes=128, max_storage_bytes=100000))
        finish(root, 1, 'H', [], action='wait', files={'author.json': json.dumps(document)})
    job = c.build_job(root, 2, 'W', [1] if bound else [])
    work = c.workspace(root, 2); job_path = root / 'jobs/002.json'
    intent_path = root / 'native-evidence/002/native-intent.json'
    intent = dict(task_ref=c.record_ref(job_path), **profiles.binding(c.settings(root), job))
    allocation = budget.accept_node(root, job)
    if allocation is not None:intent['budget_slice'] = allocation
    accepted_budget.accept_native(root, 2, intent_path.parent, intent)
    contract = dict(key='implementation_authoring')
    config = dict(worker_view_version=1,
        record_dir=str(root / 'host-runtime/experiment-control/002/records'),
        scope=stage_scope(root, job),
        native_attempt=dict(number=0, execution_key=c.record_ref(job_path)),
        execution_interface=dict(public_capabilities=[contract]))
    c.write(root / 'host-runtime/experiment-control/002/interfaces/000.json', config)
    author = work / 'code/author.json'; author.parent.mkdir(parents=True, exist_ok=True)
    author.write_bytes(b'{"author":"v1"}\n')
    capability = root / 'operator-capability.json'; c.write(capability, dict(fixture=True))
    output = root / 'host-runtime/experiment-control/002/implementations/I001/package.json'
    output.parent.mkdir(parents=True)
    host = object.__new__(inputs.NativeInputHost)
    host.root, host.job, host.config = root, job, config
    host.intent = inputs.q._ref(root, intent_path)
    monkeypatch.setattr(authority, '_remaining', lambda *args: (None, 60.))
    receipts = []; save = inputs.q._save

    def saved(owner, path, value):
        ref = save(owner, path, value)
        if path.name == 'compiler.json':receipts.append((path, ref))
        return ref

    monkeypatch.setattr(inputs.q, '_save', saved)
    return dict(host=host, author=author, output=output, receipts=receipts,
        options=dict(slots=[], aliases={}, capability=inputs.q._identity(capability), contract=contract))


@pytest.mark.skipif(sys.platform != 'darwin', reason='Registered Darwin compiler source')
@pytest.mark.parametrize('compiler_case', ['bound_author'], indirect=True)
def test_mac_bound_compiler_keeps_original_after_view_retirement(compiler_case, monkeypatch):
    from scidiscovery.research_loop import experiment_client, mac_input_view, shared_input_views as views
    from scidiscovery.research_loop import worker_execution_bridge as bridge
    case = compiler_case
    host, output = case['host'], case['output']
    facts = experiment_client.load_client_facts(host.config)
    name = 'inputs/parents/001/artifacts/author.json'
    work = facts['work']
    logical = work / name
    original = facts['material_paths'][name]
    mac_input_view.prepare_links(host.root, work, [views.InputBinding(logical, original, 'material')])
    adapter = object.__new__(managed.TCADManagedExecution)
    adapter.compilation_original = case['options']['capability']
    adapter.compilation_capability = {}
    adapter.implementation_inputs = host
    monkeypatch.setattr(e, '_public_capabilities', lambda adapter: [case['options']['contract']])
    packages = []
    def pack(author, **kwargs):
        assert author.entrypoint == 'main.cmd'
        packages.append(author)
        return b'{"package":"fixture"}'
    monkeypatch.setattr(managed, 'compile_native_implementation', pack)
    args = bridge._arguments(['compile', '--implementation', name], work, host.config)
    assert args[2] == str(logical)
    for _ in range(2):
        assert adapter.compile_implementation(Path(args[2]), {}, output)['status'] == 'compiled'
    assert len(packages) == len(case['receipts']) == 1
    _, ref = case['receipts'][0]
    value = inputs.verify_compilation(host.root, ref)
    assert value['author_input']['material_path'] == name
    assert value['author_origin']['path'] == str(logical)
    mac_input_view.retire(host.root, work)
    assert not logical.exists()
    assert inputs.verify_compilation(host.root, ref) == value


def test_compiler_git_builder_reads_commit_after_draft_edit_and_export_cleanup(compiler_case, fixed_code, monkeypatch):
    from scidiscovery.research_loop import code_versions
    case = compiler_case; host = case['host']; before = case['author'].read_bytes()
    calls = []; exports = []; materialize = code_versions.materialize
    capture = code_versions.capture; cleanup = code_versions.cleanup_export

    def captured(root, **options):
        calls.append(options['call_id'])
        return capture(root, **options)

    def exported(root, **options):
        result = materialize(root, **options); exports.append(result)
        case['author'].write_bytes(b'{"author":"v2"}\n')
        assert options['call_id'] == calls[0]
        return result

    def cleaned(root, **options):
        assert options['call_id'] == calls[0]
        return cleanup(root, **options)

    monkeypatch.setattr(code_versions, 'capture', captured)
    monkeypatch.setattr(code_versions, 'materialize', exported)
    monkeypatch.setattr(code_versions, 'cleanup_export', cleaned)
    received = []
    result = host.compile(case['author'], case['output'], **case['options'],
        builder=lambda raw, slots: received.append((raw, slots)) or b'{"package":"v1"}\n')
    receipt, proof = case['receipts'][0]; value = c.read(receipt)
    assert received == [(before, [])] and receipt.parent.name == calls[0]
    assert set(value['code_version']) == {'version','object_format','commit','tree_path','selection','entry','logical_root'}
    assert not {'author','author_origin'} & set(value) and value.get('author_input') is None
    assert not (receipt.parent / 'author.json').exists()
    assert all(set(value[key])=={'path','size_bytes'} for key in ('job','configuration','native_intent','capability','capability_source'))
    assert set(value['output'])=={'path','size_bytes','file_stat'}
    assert len(exports) == 1 and not exports[0].exists()
    case['author'].unlink()
    assert inputs.verify_compilation(host.root, proof) == value
    assert case['output'].read_bytes() == b'{"package":"v1"}\n'


@pytest.mark.parametrize('damage', ['mixed_author', 'schema', 'pin', 'package'])
def test_compiler_git_verification_rejects_changed_binding_or_package(compiler_case, fixed_code, damage):
    case = compiler_case; host = case['host']
    host.compile(case['author'], case['output'], **case['options'], builder=lambda raw, slots: b'{}')
    receipt, proof = case['receipts'][0]; value = c.read(receipt)
    assert inputs.verify_compilation(host.root,proof)==value
    if damage == 'pin':
        fixed_code['bindings'].clear()
    elif damage == 'package':
        case['output'].chmod(0o600); case['output'].write_bytes(b'{"changed":true}')
    else:
        if damage == 'mixed_author':value['author'] = value['capability']
        elif damage == 'schema':value['code_version'].pop('tree_path')
        else:value['code_version']['selection'] = 'directory'
        receipt.chmod(0o600); c.write(receipt, value); proof = inputs.q._ref(host.root, receipt)
    with pytest.raises(ValueError):
        inputs.verify_compilation(host.root, proof)


def test_compiler_git_client_package_uses_execution_fingerprint_without_changing_controls(compiler_case,fixed_code):
    from scidiscovery.operations.execution import AdapterCapability
    from scidiscovery.research_loop import qualification as q
    case=compiler_case;host=case['host'];work=c.workspace(host.root,2)
    capability=AdapterCapability('implementation_authoring','authoring','fixture.compiler.v1',1,
        'application/json',b'{}',{})
    class Adapter:
        def capabilities(self):return (capability,)
        def compile_implementation(self,source,aliases,output):
            assert aliases=={}
            return host.compile(source,output,**dict(case['options'],contract=host.config['execution_interface']['public_capabilities'][0]),
                builder=lambda raw,slots:b'{"package":"fixed"}')
    adapter=Adapter();host.config['execution_interface']['public_capabilities']=e._public_capabilities(adapter)
    c.write(host.root/'host-runtime/experiment-control/002/interfaces/000.json',host.config)
    public=work/'artifacts/implementation.json';public.parent.mkdir(parents=True,exist_ok=True)
    result=e.compile_implementation(host.config,adapter,case['author'],{},public)
    receipt,reference=case['receipts'][0];compiler=inputs.verify_compilation(host.root,reference)
    package=Path(compiler['output']['path']);client=c.read(package.parent/'client.json')
    assert result['status']=='compiled' and client['package']==compiler['output']==e.proof(package)
    assert set(client['package'])=={'path','size_bytes','file_stat'}
    assert all(set(compiler[key])=={'path','size_bytes'} for key in ('job','configuration','native_intent','capability'))
    material=dict(path='inputs/parents/002/artifacts/implementation.json',source=str(public),size_bytes=public.stat().st_size)
    assert inputs.verify_compilation(host.root,reference,material=material,client_binding=q._ref(host.root,package.parent/'client.json'))==compiler
