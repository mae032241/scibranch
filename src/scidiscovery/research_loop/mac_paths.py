"""Conservative collision checks only. Never open or grant access by these keys."""
from pathlib import PurePosixPath
import unicodedata


_DATA = PurePosixPath('/system/volumes/data')
_SHARED_TEMPORARY = (PurePosixPath('/private/tmp'), PurePosixPath('/private/var/tmp'))
_SYSTEM = tuple(map(PurePosixPath, (
    '/system', '/library', '/applications', '/private/etc', '/private/var/db',
    '/usr', '/bin', '/sbin', '/dev',
    '/private/var/root', '/private/var/run', '/private/var/log',
)))


def folded(path):
    spelling = unicodedata.normalize('NFD', str(path)).casefold()
    return PurePosixPath('/' + spelling.lstrip('/') if spelling.startswith('/') else spelling)


def collision_key(path):
    """Compare host spellings, including the Data volume's alternate mount prefix."""
    key = folded(path)
    if key.is_relative_to(_DATA):
        return PurePosixPath('/') / key.relative_to(_DATA)
    return key


def overlaps_system(key):
    # Keep user-specific temporary work under /private/var/folders available.
    return (any(key.is_relative_to(root) or root.is_relative_to(key) for root in _SYSTEM)
            or key in _SHARED_TEMPORARY)


def shared_temporary(key):
    return any(key.is_relative_to(root) for root in _SHARED_TEMPORARY)
