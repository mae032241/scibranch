"""Git executable lookup for isolated code and project subprocesses."""
import os
import shutil
import subprocess
import sys


def executable() -> str | None:
    search = os.defpath
    if sys.platform == 'darwin':
        # /usr/bin/git can be a developer-tools stub. Prefer Homebrew's Git
        # formula without adding general-purpose bin directories to child PATH.
        search = os.pathsep.join(('/opt/homebrew/opt/git/bin', '/usr/local/opt/git/bin', search))
    git = shutil.which('git', path=search)
    if (sys.platform == 'darwin' and git == '/usr/bin/git'
            and not os.access('/Library/Developer/CommandLineTools/usr/bin/git', os.X_OK)):
        # The system shim may open an installation dialog. Full Xcode may
        # also provide Git when standalone command line tools are absent.
        try:
            selected = subprocess.run(['/usr/bin/xcode-select', '--print-path'],
                                      env={'PATH': os.defpath}, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        developer = os.fsdecode(selected.stdout).strip()
        if selected.returncode or not os.path.isabs(developer) or not os.access(
                os.path.join(developer, 'usr/bin/git'), os.X_OK):
            return None
    return git
