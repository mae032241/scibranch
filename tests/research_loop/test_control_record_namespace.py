"""Host record relocation preserves exact task ownership and frozen old paths."""
from pathlib import Path

import pytest

from scidiscovery.research_loop import accepted_budget, contracts as c, experiment_client, protocol
from ledger_fixture import lineage as cov_lineage
from scidiscovery.research_loop import experiments as e, instance_archive, instance_owner
from test_fork_source import completed_source


def task(root, step=2):
    job=dict(step=step, role='W', handoff_protocol=protocol.CURRENT)
    path=root/'jobs'/f'{step:03d}.json'
    c.write(path,job)
    directory=experiment_client.record_directory(root,step)
    config=dict(record_dir=str(directory),scope=dict(step=step,role='W',job_ref=c.record_ref(path)))
    return path,config


def test_record_namespace_preserves_exact_job_and_owner(tmp_path):
    path,config=task(tmp_path)
    original=path.read_bytes()
    expected=tmp_path/'host-runtime/experiment-control/002/records'
    assert Path(config['record_dir'])==expected
    assert experiment_client.root_for_configuration(config)==tmp_path
    assert instance_owner.configuration_root(config)==tmp_path
    assert path.read_bytes()==original
    changed=dict(config,scope=dict(config['scope'],job_ref=dict(path=str(tmp_path/'jobs/999.json'))))
    with pytest.raises(instance_owner.files.ArchiveError,match='original job'):
        instance_owner.configuration_root(changed)


@pytest.mark.parametrize('damage',['task_directory','scope','relative','symlink'])
def test_managed_namespace_never_falls_back_for_changed_identity(tmp_path,damage):
    _,config=task(tmp_path)
    if damage=='task_directory':
        config['record_dir']=str(tmp_path/'host-runtime/experiment-control'/('f'*64)/'records')
    elif damage=='scope':
        config['scope']['step']=True
    elif damage=='relative':
        config['record_dir']='host-runtime/experiment-control/'+('a'*64)+'/records'
    else:
        actual=tmp_path/'actual';actual.mkdir()
        link=tmp_path/'link';link.symlink_to(actual,target_is_directory=True)
        config['record_dir']=str(link/'host-runtime/experiment-control'/('a'*64)/'records')
    with pytest.raises(e.IntegrityError):
        experiment_client.root_for_configuration(config,allow_standalone=True)


def test_standalone_commands_keep_no_managed_owner(tmp_path):
    config=dict(record_dir=str(tmp_path/'work/lineage'))
    assert instance_owner.configuration_root(config) is None
    with pytest.raises(e.IntegrityError):
        experiment_client.root_for_configuration(config)


@pytest.mark.parametrize('orphan',['003','f'*64])
def test_archive_includes_accepted_records_and_leases_and_rejects_orphans(tmp_path,orphan):
    root=completed_source(tmp_path)
    head=accepted_budget.read(root)
    expected={root/'host-runtime/experiment-control'/f'{step:03d}'/'records' for step in (1,2)}
    for records in expected:
        records.mkdir(parents=True,exist_ok=True)
        c.write(records/'calls/original/accepted.json',{})
        for name in ('node.lock','tcad-submission-original.lock'):
            parts=(records/name).relative_to(root).parts
            assert instance_archive._excluded(root,parts,head=head)=='managed_records_lease'
    assert set(instance_archive._managed_roots(root,head=head))==expected
    (root/'jobs/003.json').write_bytes(b'{unaccepted job draft')
    assert set(instance_archive._managed_roots(root,head=head))==expected
    unknown=root/'host-runtime/experiment-control'/orphan/'records'
    unknown.mkdir(parents=True)
    with pytest.raises(instance_archive.files.ArchiveError,match='Unknown managed records'):
        list(instance_archive._managed_roots(root,head=head))


def test_live_progress_uses_the_exact_job_selected_control_namespace(tmp_path,monkeypatch):
    _,config=task(tmp_path)
    monkeypatch.setattr(cov_lineage,'_progress',lambda value,scope:value)
    value=cov_lineage.progress(dict(root=str(tmp_path),step=2,scope=config['scope'],
        config=dict(calls='project/nodes',evaluation_key='fixture')))
    assert value['record_dir']==config['record_dir']
    with pytest.raises(e.IntegrityError):
        cov_lineage.progress(dict(root=str(tmp_path),step=2,scope=config['scope'],
            config=dict(calls='unrelated/nodes',evaluation_key='fixture')))
