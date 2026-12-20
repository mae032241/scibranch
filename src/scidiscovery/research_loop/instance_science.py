"""Only sealed scientific output and explicitly sealed deliverables, without advancement."""
import json
import os
from pathlib import Path, PurePosixPath
import stat

from scidiscovery import archive_io
from . import budget, contracts as c, execution


class Original:
    """Verify and serve the same open regular file; never reopen a caller path."""
    def __init__(self, path, proof=None):
        self.stream = None
        try:
            if proof is not None and (type(proof.get('size_bytes')) is not int or proof['size_bytes']<0):
                raise ValueError('Scientific original proof is malformed')
            archive_io.check_path(path)
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            self.stream = os.fdopen(descriptor, 'rb')
            before = os.fstat(self.stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError('Scientific original must be a regular file')
            self.identity = self._identity(before)
            self.size = before.st_size
            if proof is not None and self.size != proof['size_bytes']:
                raise ValueError('Sealed scientific original size changed')
            self.check()
        except OSError:
            self.close()
            raise ValueError('Sealed scientific original is missing or inaccessible') from None
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _identity(info):
        content = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)
        # Controlled hardlinks may change both nlink and ctime of a sealed
        # inode. Mutable files need both checks even within one clock tick.
        if stat.S_IMODE(info.st_mode) == 0o400:
            return content
        return content + (info.st_nlink, info.st_ctime_ns)

    def check(self):
        current = self._identity(os.fstat(self.stream.fileno()))
        if current == self.identity:
            return
        raise ValueError('Scientific original changed during reading')

    def copy_to(self, output):
        remaining = self.size
        while remaining:
            self.check()
            block = self.stream.read(min(1024 * 1024, remaining))
            if not block:
                raise ValueError('Scientific original ended during transfer')
            output.write(block)
            remaining -= len(block)
        self.check()

    def close(self):
        if self.stream is not None:
            self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _json(path, proof=None):
    with Original(path, proof) as original:
        value = json.load(original.stream)
        original.check()
        return value


def _proof(path, reference):
    if not isinstance(reference, dict) or reference.get('path') != str(path):
        raise ValueError('Scientific original reference changed')
    return dict(path=str(path), size_bytes=reference.get('size_bytes', c.regular(path).stat().st_size))


def _sealed(root, step):
    root = Path(root).resolve()
    from . import originals
    if type(step) is int and originals.inherited(root, step):
        source = originals.node(root, step)
        c.validate_original(source)
        seal = _json(originals.source_record(source, 'result-identity.json'))
        raw = originals.source_raw(source)
        return root, seal, raw, dict(path=str(raw),size_bytes=seal['raw_ref']['size_bytes'])
    try:
        settings = c.settings(root)
        if type(step) is not int or not 1 <= step <= budget.historical_step_limit(root):
            raise ValueError('Exact sealed scientific node required')
        record = execution.origin(root, step)
        seal = _json(record/'result-identity.json')
        job_path = root/'jobs'/f'{step:03d}.json'
        job = _json(job_path, _proof(job_path, seal['job_ref']))
        if job['step'] != step or job['role'] not in {'H','W','A','E'}:
            raise ValueError('Sealed scientific node identity changed')
        reference = execution.reference(root, step)
        if seal.get('execution_ref') != reference:
            raise ValueError('Sealed scientific attempt reference changed')
        # The explicit original attempt avoids unrelated continuation/budget validation.
        raw = execution.record(root, step, attempt=reference['attempt'] if reference else 0)/'science-output.json'
        with Original(record/'result.json', _proof(record/'result.json', seal['result_ref'])):
            pass
        return root, seal, raw, _proof(raw, seal['raw_ref'])
    except OSError:
        raise ValueError('Sealed scientific node is unavailable') from None


def science(root, step):
    _, _, raw, proof = _sealed(root, step)
    return Original(raw, proof)


def _label(material, step):
    prefix = f'inputs/parents/{step:03d}/artifacts/'
    logical = material['path']
    if (not isinstance(logical, str) or not logical.startswith(prefix) or '\\' in logical
            or '..' in PurePosixPath(logical).parts or PurePosixPath(logical).as_posix() != logical
            or not logical.removeprefix(prefix)):
        raise ValueError('Scientific deliverable has no exact node-owned name')
    return logical.removeprefix(prefix)


def _directory(value):
    if (not isinstance(value, str) or value == '.' or '\\' in value
            or value and (PurePosixPath(value).is_absolute()
                          or '..' in PurePosixPath(value).parts
                          or PurePosixPath(value).as_posix() != value)):
        raise ValueError('Exact scientific deliverable directory required')
    return value


def _directory_items(rows, step, directory):
    prefix = directory+'/' if directory else ''
    folders = {}
    files = []
    found = not directory
    for number, row in enumerate(rows, 1):
        name = _label(row, step)
        if not name.startswith(prefix):
            continue
        found = True
        relative = name.removeprefix(prefix)
        child, separator, _ = relative.partition('/')
        if separator:
            if child not in folders:
                folders[child] = dict(kind='directory', name=child, path=prefix+child, file_count=0)
            folders[child]['file_count'] += 1
        else:
            files.append(dict(kind='file', index=number, name=child, path=name, size_bytes=row['size_bytes']))
    if not found:
        raise ValueError('Scientific deliverable directory is unavailable')
    return ([folders[name] for name in sorted(folders)]
            + sorted(files, key=lambda row: (row['name'], row['index'])))


def materials(root, step, *, after=0, limit=20, directory=None):
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Exact scientific deliverable continuation required')
    if directory is not None:
        directory = _directory(directory)
    _, seal, raw, proof = _sealed(root, step)
    with Original(raw, proof):
        pass
    rows = seal['materials']
    if directory is None:
        page = [dict(index=number+1, name=_label(row,step), size_bytes=row['size_bytes'])
                for number,row in enumerate(rows[after:after+limit], after)]
        total = len(rows)
    else:
        entries = _directory_items(rows, step, directory)
        page = entries[after:after+limit]
        total = len(entries)
    last = after+len(page)
    result = dict(step=step, items=page, total=total, after=after, next_after=last if last<total else None,
        scope='Exact sealed scientific deliverables; original membership is not scientific qualification or execution permission.')
    if directory is not None:
        result.update(directory=directory, total_files=len(rows))
    return result


def artifact(root, step, index):
    root, seal, raw, proof = _sealed(root, step)
    with Original(raw, proof):
        pass
    rows = seal['materials']
    if type(index) is not int or not 1 <= index <= len(rows):
        raise ValueError('Exact sealed scientific deliverable index required')
    material = rows[index-1]; name = _label(material,step)
    # The ordinal selects an existing seal member, never a caller-provided path.
    if sum(row['path']==material['path'] for row in rows)!=1:
        raise ValueError('Scientific deliverable name is ambiguous')
    from . import originals
    if originals.inherited(root, step):
        c.material_name(c.workspace(root, step), material)
        return Original(originals.material_path(root, material), material), name
    source = Path(material['source']); work = c.workspace(root,step)
    if not source.is_absolute() or not source.is_relative_to(root) or source.resolve()!=source:
        raise ValueError('Scientific deliverable source escaped its exact output owner')
    if material.get('original_source') is not None:
        c.material_name(work, material)
        original=Path(material['original_source'])
        if source.parent==root/'host-history/objects' and (original==work/'artifacts'/name or name.startswith('experiments/') and original==work/name):
            return Original(source,material),name
    if source == work/'artifacts'/name or name.startswith('experiments/') and source == work/name:
        return Original(source,material), name
    # Managed results may have an existing retained original outside artifacts/.
    # Only the sealed output membership authorizes that exact existing object.
    receipt = seal.get('observations')
    if receipt is not None:
        if receipt['path'] != f'host-history/observations/{step:03d}.json':
            raise ValueError('Scientific output receipt escaped its sealed node')
        observation = _json(root/receipt['path'], dict(path=str(root/receipt['path']),size_bytes=receipt['size_bytes']))
        if observation['binding']['source_ref'] != seal['raw_ref']:
            raise ValueError('Scientific output receipt differs from its sealed conclusion')
        for call in observation.get('managed_calls',[]):
            for output in call.get('outputs',[]):
                if (name == f'experiments/{call["call_id"]}/artifacts/{output["name"]}'
                        and call['scope']['step'] == step and call['scope']['job_ref'] == seal['job_ref']
                        and output.get('retention') == 'archived'
                        and output['size_bytes'] == material['size_bytes']
                        and root/output['snapshot'] == source
                        and source.resolve() == source and source.is_relative_to(root)):
                    return Original(root/output['snapshot'],material), name
    raise ValueError('Scientific deliverable is outside its exact sealed output owner')
