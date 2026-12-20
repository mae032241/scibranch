"""Git executable lookup for isolated code and project subprocesses."""
import os
import shutil
import sys


def executable() -> str | None:
    search = os.defpath
    if sys.platform == 'darwin':
        # /usr/bin/git can be a developer-tools stub. Prefer Homebrew's Git
        # formula without adding general-purpose bin directories to child PATH.
        search = os.pathsep.join(('/opt/homebrew/opt/git/bin', '/usr/local/opt/git/bin', search))
    return shutil.which('git', path=search)
