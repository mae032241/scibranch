"""Host-side projection of accepted inputs for a native macOS workspace."""
from pathlib import Path

from . import accepted_prefix, contracts, originals, shared_input_views as views
from .access_plan import HistoryScope


def history_nodes(sources, plan, *, context=None):
    """Bind sealed node directories only. Mutable branch indexes are separate.

    Walk the accepted ordinal index, never the live public directory. A fork's
    public view belongs to the new branch but each node retains its origin.
    """
    root, job, work = sources['root'], sources['job'], sources['work']
    if job.get('formal_review'):
        if plan.history is not None:
            raise ValueError('Formal review cannot inherit a public history scope')
        return ()
    prefix = accepted_prefix.for_job(job)
    public = accepted_prefix.visibility(root, prefix)
    if plan.history != HistoryScope(public, prefix['count'], prefix['cutoff']):
        raise ValueError('History scope changed after planning')
    ordinals = root / accepted_prefix.MEMBERS / public.name / 'ordinals'
    nodes = []
    steps = set()
    tip = prefix['tip']
    if (tip is None) != (prefix['count'] == 0):
        raise ValueError('History tip disagrees with prefix count')
    for ordinal in range(1, prefix['count'] + 1):
        if context is not None:
            context.remaining_seconds()
        record = views._exact(ordinals / f'{ordinal:09d}.json')
        binding = contracts.read(contracts.regular(record))
        step, origin = binding['step'], binding['origin_identity']
        if type(step) is not int or step in steps or not 0 < step <= prefix['cutoff']:
            raise ValueError('Invalid history step in the accepted prefix')
        steps.add(step)
        key = originals.identity_key(origin)
        views._exact(accepted_prefix._member_path(root, prefix, origin, step))
        member = accepted_prefix.member(root, prefix, step, origin=origin)
        relative = Path('nodes') / key / f'{step:03d}'
        index = relative / 'index.json'
        if member['ordinal'] != ordinal or member['navigation']['path'] != index.as_posix():
            raise ValueError('History ordinal or navigation path changed')
        path = contracts.regular(views._exact(public / index))
        if path.stat().st_size != member['navigation']['size_bytes']:
            raise ValueError('History navigation size changed')
        if ordinal == prefix['count'] and (tip['step'] != step or tip['origin_identity'] != origin
                or tip['navigation'] != member['navigation']):
            raise ValueError('History tip changed')
        nodes.append(views.InputBinding(work / 'inputs/history' / relative, path.parent, 'history_node'))
    return tuple(nodes)
