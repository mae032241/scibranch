"""Transport genuinely published task acceptance for focused inherited fixtures."""
from pathlib import Path

from scidiscovery import archive_io
from scidiscovery.research_loop import accepted_budget, contracts as c, originals, protocol


def retain_accepted_task(root, storage, identity, job):
    """Publish a fixture task through its owner, then copy its exact controls."""
    root, storage = Path(root), Path(storage)
    settings = dict(goal_id=identity['goal_id'], handoff_protocol=protocol.CURRENT,
        max_tokens=1000, max_seconds=60, max_steps=8)
    c.write(root / 'settings.json', settings)
    job.setdefault('handoff_protocol', protocol.CURRENT)
    head = accepted_budget.initialize(root, settings, search_seed={}, search_ref=None)
    facts = accepted_budget.job_acceptance_from_head(job['step'], head=head)
    head = c.publish_task(root, job,
        science_task=dict(step=job['step'], role=job['role'], instruction='Focused control fixture.'),
        result_schema=dict(type='object'), facts=facts, guidance_current={})
    return retain_published_task(root, storage, identity, job['step'], head=head)


def retain_published_task(root, storage, identity, step, *, head=None):
    """Transport an existing accepted task without rebuilding its publication."""
    root, storage = Path(root), Path(storage)
    head = accepted_budget.read(root) if head is None else head
    accepted = head.row(f'job/{step:03d}')
    paths = [*c.task_paths(root, step).values(), Path(accepted['job_accept_ref']['path'])]
    entries = []
    for path in paths:
        relative = path.relative_to(root).as_posix()
        entry = dict(origin_identity=identity, path=relative,
            storage_path=f'inherited/{originals.identity_key(identity)}/{relative}',
            size_bytes=path.stat().st_size, visibility='host_proof', mode=0o400,
            content_sha256=originals._content_digest(path))
        if relative == f'jobs/{step:03d}.json':
            entry['job_accept_ref'] = accepted['job_accept_ref']
        archive_io.copy_original(path, storage / entry['storage_path'], dict(entry, kind='file'))
        entries.append(entry)
    return entries
