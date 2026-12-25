"""Prepare one editable task file under the caller's native permissions."""
import argparse
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile


def copy_file(work, source, destination):
    if source.is_absolute() or '..' in source.parts or '..' in destination.parts:
        raise ValueError('Use task-relative paths without parent traversal.')
    if not any(root in destination.parents for root in map(Path, ('code', 'artifacts', 'work/copies'))):
        raise ValueError('Choose a file in code/, artifacts/ or work/copies/.')
    target = work / destination
    if any((work / parent).is_symlink() for parent in destination.parents):
        raise ValueError('Destination directories must not be links.')

    # macOS presents assigned inputs as links. Read through the view, never
    # change its mode, and avoid blocking on a FIFO mistaken for a file.
    with open(work / source, 'rb', opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK)) as original:
        info = os.fstat(original.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Source must be a regular file.')
        try:
            old = target.lstat()
        except FileNotFoundError:
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            if not stat.S_ISREG(old.st_mode) or old.st_nlink != 1 or os.path.samestat(info, old):
                raise ValueError('Destination must be a separate regular file without links.')

        descriptor, name = tempfile.mkstemp(dir=target.parent, prefix='.work-copy-')
        try:
            with os.fdopen(descriptor, 'wb') as draft:
                shutil.copyfileobj(original, draft)
                draft.flush()
                os.fchmod(descriptor, 0o600 | (info.st_mode & stat.S_IXUSR))
                os.fsync(descriptor)
            os.replace(name, target)
        finally:
            Path(name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(prog='work-copy', description=__doc__)
    parser.add_argument('source', type=Path, help='task-relative input file')
    parser.add_argument('destination', type=Path, help='file in code/, artifacts/ or work/copies/')
    args = parser.parse_args(sys.argv[2:])
    try:
        copy_file(Path(sys.argv[1]), args.source, args.destination)
    except (OSError, ValueError) as error:
        reason = error.strerror if isinstance(error, OSError) else str(error)
        parser.exit(1, f'work-copy: {type(error).__name__}: {reason}\n')


if __name__ == '__main__':
    main()
