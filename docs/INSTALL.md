# Install SciBranch

[简体中文](INSTALL.zh-CN.md) | English

Linux is the reference host. This source version also supports offline thin installation on Apple Silicon macOS. Native Windows is unsupported and WSL2 is unverified.

### Research session storage

Sign in once for standard Codex research runs. Use the same OS account that runs research. Follow the ChatGPT browser flow and check the result. In a source checkout use `.venv/bin/scid-research` in place of `scid-research`.

```sh
scid-research codex-login
scid-research codex-login --status
```

On both macOS and Linux, SciBranch defaults to a private file (`file`). Protect the research `auth.json` like a password. To use the system credential store, run `scid-research codex-login --store keyring`. Make sure the account running the job can access the unlocked store, especially over SSH or from a background service. Use `scid-research codex-login --store file` to switch back.

Both stores use the same research home, thread history and SQLite indexes. Successful explicit login saves the choice for new instances. Checking `--status` leaves it unchanged. Existing instances retain their selected mode. Switch only between jobs. Saving to the keyring can remove the file login. Sign in again with `--store file` if an existing file-based instance needs it.

For a headless host use `scid-research codex-login --device-auth`. SciBranch does not read, copy or link personal login credentials. Keep `XDG_STATE_HOME` consistent. The original Codex directory supplies managed policies only. If you set `policies.resume.native_home`, add `--native-home <same absolute path>` to both commands. Prepare new instances to replace instances that shared a login. Pi keeps its own authentication directory.

New instances use `$XDG_STATE_HOME/scidiscovery/sessions/`, defaulting to `~/.local/state/scidiscovery/sessions/`. Set an absolute state path before login. Keep it outside instances, public inputs, projects and writable task roots. Standard Codex keeps threads and SQLite indexes under `codex/`. Pi keeps sessions under `pi/` per instance. Both use owner-only directories. Upgrades and instance removal leave these records in place. Existing history is not migrated.

### macOS runtime requirements

macOS requires `psutil>=6,<8`. For local Python experiments use uv-managed CPython 3.12 or a symlink-based virtual environment created from it. We recommend Python 3.12 and a local filesystem such as APFS.
Durable writes require `F_FULLFSYNC`. Passive lock observation is unavailable
when Python lacks `F_OFD_GETLK`. Run from a terminal that can read the system boot UUID.

- For project snapshots and code versions, macOS checks the Git formula under
  `/opt/homebrew/opt/git/bin` and `/usr/local/opt/git/bin` before the system search
  path. Install Git there or make system Git available. The operator's shell
  `PATH` does not select the executable. A registered launcher that owns Linux
  read-only mounts requires a Linux host.
- Codex needs a compatible native sandbox and an exact skill inventory. A local Python experiment needs an absolute interpreter path and `/usr/bin/sandbox-exec`. Its outbound network access requires both `workspace-write` and an explicit `network = true` in the frozen role permissions.
- Standard Codex roles share host tools. The task command directory comes first when `exp` is bound, followed by the framework virtual environment's `bin` when present, the base Python `bin`, `/opt/homebrew/bin`, standalone Apple Command Line Tools, `/usr/sbin`, `/sbin`, `/usr/local/bin` and the system default path. Tasks do not inherit the operator's full `PATH`. Codex gets read-only access to the selected Python environment and its base runtime. If the virtual environment uses a uv version alias in its managed `python/` directory, Codex can also read that directory, including sibling Python versions. Keep credentials and private files outside these directories.
- The sandbox grants read access to system tools and runtimes, the dedicated Python installation, Homebrew's `bin`, `opt` and `Cellar` under `/opt/homebrew`, and `/Library/Developer/CommandLineTools`. Install the standalone tools and SDK for Apple Git and Clang. SciBranch sets `DEVELOPER_DIR` and `SDKROOT` when available and uses the task's `work/` for temporary files when writable. For optional PDF tools, install Poppler with `brew install poppler`. Linux experiment containers have their own tools and require binaries built for the target platform.
- When a new local Python call grants named shared memory, the parent can create one object with `SharedMemory(name=os.environ["SCIBRANCH_SHM_NAME"], create=True, size=n)`. A spawned child opens that name without `create=True`. Close every handle and unlink the object once in the parent. If the variable is absent, the call has no grant. Automatic names, other names and named semaphores are outside this grant.
- Use Pi only for trusted work. The `mac_pi_host` launcher runs with the user's filesystem and network access. Read-only access is a task convention. Neither Pi mode provides complete native authorship proof. Configure credentials in Pi's own home. Research tasks do not inherit API key variables.
- The macOS bridge supports managed local Python, Docker and legacy Harbor executors. Docker and Harbor use a Linux container. Use native ARM64 images on Apple Silicon. Translated amd64 images are unsupported.
- With a separate Linux VM clock, the host samples the VM before transfer and again before launch. The second sample can only shorten the execution window. A pause after launch can still separate the clocks. A late response alone cannot establish when execution stopped. A probe terminated by SIGSYS is not retried with weaker protections.
- The macOS bridge accepts frozen TCAD command transports. Provision the Linux runner separately and keep its credentials in the operator configuration. The bridge does not provide a local solver or a socket daemon. See the [TCAD plugin](../plugins/tcad_artifact/README.md) for SSH setup and legacy socket restrictions.

### Prepare the host

The SciBranch installer builds and publishes `scid`, `scid-research`, `scid-experiment` and selected
plugins offline. Operators must provide dependencies beforehand. Installation does
not contact a model, create a research instance or start services.
`SCID_DEPLOY_MODE` accepts only `thin`; other values fail before filesystem changes.

Install as the current user, without `sudo` or root. Python 3.12 is recommended;
the package supports Python 3.10+. Provide a Python with pip, the runtime dependencies
in [pyproject.toml](../pyproject.toml) (`cryptography>=42,<47`, `jsonschema>=4,<5`,
`pydantic>=2,<3`, `packaging>=23,<27`, `psutil>=6,<8` on macOS and `tomli>=2` on Python 3.10), and the
installer/build tools `setuptools>=68` and `wheel` beforehand.

For example, prepare one reusable user environment once. This preparation may
download dependencies; use your prepared local packages if operating offline:

```sh
python3.12 -m venv "$HOME/.local/share/scidiscovery-python"
"$HOME/.local/share/scidiscovery-python/bin/python" -m pip install \
  'cryptography>=42,<47' 'jsonschema>=4,<5' 'pydantic>=2,<3' \
  'packaging>=23,<27' 'setuptools>=68' wheel "psutil>=6,<8; sys_platform == 'darwin'"
```

Clone the current source from the [SciBranch repository](https://github.com/mae032241/scibranch):

```sh
git clone --branch dev https://github.com/mae032241/scibranch.git
cd scibranch
```

`main` carries the current product, `dev` carries ongoing development, and
`maintenance/v0.1` retains the older product line. See the
[release policy](RELEASE.md#branches-and-tags) before selecting a historical version.

### Optional scientific Python packages

On Linux and macOS, standard host research shells look up `python` and `python3`
in the virtual environment running SciBranch before the base Python installation.
The optional `science` extra supplies NumPy, SciPy, Numba, pandas, SymPy, Matplotlib
and Pillow. Prepare it once before starting jobs. SciBranch never installs these
packages automatically. Host packages do not change Docker or Harbor images.

For a source checkout with an existing uv environment, run the following command
from the repository root. It can download packages.

```sh
uv pip install --python .venv/bin/python -e '.[science]'
```

If the environment includes pip, you can also use `.venv/bin/python -m pip install -e '.[science]'`.

For a thin installation, provision just the extra dependencies in the same
`SCID_PYTHON` environment prepared above. Replace `/path/to/wheels` with a local
directory containing all required wheels for the host and Python version.

```sh
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python"
"$SCID_PYTHON" - /path/to/wheels <<'PY'
import subprocess, sys
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib
with open("pyproject.toml", "rb") as f:
    science = tomllib.load(f)["project"]["optional-dependencies"]["science"]
subprocess.run([sys.executable, "-m", "pip", "install", "--no-index",
                "--only-binary=:all:", "--find-links", sys.argv[1], *science], check=True)
PY
```

### Install the core on Linux or macOS

```sh
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python" \
  bash deploy/install.sh --dry-run
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python" \
  bash deploy/install.sh install
export PATH="$HOME/.local/bin:$PATH"
scid web --help
```

Omit `SCID_PLUGINS` for the core alone. Persist the PATH export in your shell
configuration if needed. The installer uses offline `--no-deps` publication and
does not create a virtual environment.

Use the common installed framework and dependency environment across research
projects. `SCID_PYTHON` can select an existing base Python or virtual environment;
fresh scientific cases do not require creating a virtual environment, copying
dependencies or reinstalling the framework. Select the existing runtime explicitly
and keep it unchanged while frozen instances use it. Linux namespace launchers mount the
declared runtime paths read-only. A fresh instance still has its own explicit root,
exact input originals and new budgets; environment reuse does not inherit another
instance's scientific state or usage. Clean-package installation checks use an
isolated installation to validate distribution contents, independently of this
scientific runtime policy.

The control Python selected by `SCID_PYTHON` and the scientific Python in an
executor's `run_argv[0]` may be different existing environments. Installing a
plugin checks that plugin's declared application dependencies; it does not supply
an arbitrary task's numerical or ML libraries. Declare those libraries with
[`python_requirements`](RESEARCH_CONFIGURATION.md#scientific-python-dependencies--科学-python-依赖)
and run `config-check` before preparing the research instance.

The defaults are `SCID_INSTALL_ROOT=$HOME/.local/share/scidiscovery` (containing
`site/` and `skills/`), `SCID_BIN_ROOT=$HOME/.local/bin`, and
`SCID_BACKUP_ROOT=$HOME/.local/state/scidiscovery/install`. Installation creates
the command directory if needed; `--dry-run` only checks and writes nothing.
The Python package remains `scidiscovery`; its name, the `scid` / `scid-*` commands and
these installation paths remain stable under the SciBranch project name.
Override these `SCID_*` settings explicitly with canonical absolute paths when
needed, choosing directories writable by the current user.
Select `SCID_PLUGINS=docker_execution` for [managed Docker experiments](../plugins/docker_execution/README.md). For the Harbor integration, select `docker_execution,harbor_execution` and install the Harbor SDK for the benchmark host.
The core supplies `local_execution:command`.
This version no longer ships the Cov plugin. For an upgrade, use a clean
environment without the old plugin and remove it from `SCID_PLUGINS`.
Keep the original environment and receipts for reconciling existing calls.
`SCID_PLUGINS=tcad_artifact` selects TCAD; it no longer depends on a curve plugin.
The installer checks active runtime and build dependency versions and markers for
the core and selected plugins using `SCID_PYTHON` before publication. Requirements
between packages being installed use their source versions; external requirements
use that interpreter's installed metadata. Active extras and direct URL dependencies
are rejected because this offline check cannot validate their closure or origin.
Package probing also imports the browser/UI entry points. No external dependencies
are fetched.
Bundled runtime Skills from the repository's root `skills/` directory are copied
as ordinary files to `$SCID_INSTALL_ROOT/skills`,
independently of pip's temporary build tree. Skill discovery locates this directory
from the actual CLI installation prefix; neither `[skills].root` nor
`SCID_SKILLS_ROOT` is a supported override. Publishing Skills does not enable
them: select sets explicitly per role or named Worker. Skill dependencies are
optional for core: use each bundle's
`requirements.txt` and CLI preflight. Pillow is required for image tools;
Poppler `pdfimages` is required only for PDF image extraction. Installation does not qualify SSH,
licenses or real solvers. See the [transport contract](tcad_transport_contract.md)
for the independently deployed remote runner.

Installation publishes `scid`, `scid-research` and `scid-experiment`. It creates no
instance, budget, credential, platform profile or service. Fresh `install` refuses
existing package roots or command wrappers. To update the existing installation,
stop its research controllers, Workers and UI processes, then use `reinstall`
with the same Python, installation paths and explicit plugin selection:

```sh
SCID_PYTHON="$HOME/.local/share/scidiscovery-python/bin/python" \
  bash deploy/install.sh reinstall
```

`bash deploy/reinstall.sh` defaults to this same update mode; its explicit
`install` argument still requests a fresh install. Reinstall builds and validates
temporary package and Skill stages before replacing the original `site/`,
`skills/` and matching command wrappers. Publication failures restore the old
directories and wrappers. Success removes temporary old package trees; the
existing installation transaction retains small wrapper evidence. No new permanent
installation prefix is required. Unknown files beside the managed trees, scientific
Python environments and research instances are preserved. An incomplete deployment,
symlink target or command owned by another configuration is refused.
An older owned thin installation with the original two matching wrappers can gain
the new `scid` wrapper when that path is absent. An existing foreign `scid`, including
a retired legacy command, is preserved and blocks publication; the installer does
not adopt or delete it.
The installer does not discover or stop live writers; stopping them is an operator
step, not a guarantee supplied by the deployment lock.
Scientific configuration, original identities and frozen Skill selections and
source bindings remain instance-owned; Skill assets remain in the installation.
Changing shared implementation code is a separate upgrade and provides no
compatibility guarantee for old protocols.

`bash deploy/install.sh status` checks wrapper ownership. `bash deploy/install.sh uninstall`
removes only the three matching wrappers, retaining code and instance originals.
Publication failure uses the existing transaction; foreign command owners are
preserved and reported. These commands do not stop or modify
leftover host services or delete databases and historical results.

After installation, `scid web` starts workspace management in the background and
prints its actual URL. Its default workspace is prepared on first use; known
workspaces and each workspace's explicit instance list persist across Web restarts.
`scid web stop` stops Web while independent research runners continue.
See the [CLI guide](ROOTLESS_CLI.zh-CN.md#web-工作区管理) for Web lifecycle, paths and
ports, and the rest of the guide for research, approval and recovery.
See the [configuration reference](RESEARCH_CONFIGURATION.md) for model, execution
environment and permission requirements. Successful installation does not qualify
a real model, browser or solver. Prepare model/bootstrap access
and the scientific execution environment separately; installation starts no research.
