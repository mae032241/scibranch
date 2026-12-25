# Docker execution

Install this plugin to run SciDiscovery experiments in an already-running Docker container. SciDiscovery freezes the Worker's code on the host, copies it into a per-call scratch directory in the selected container, and retains the results on the host. The Assessor reviews those retained originals. The operator owns the container lifecycle and its scientific dependencies.

On macOS, use a native container image. On Apple Silicon, select
`linux/arm64`. Running `linux/amd64` under translation on macOS is
unsupported. If a task requires amd64, use a native amd64 Linux host.

## Install

From the checkout, with a [prepared host Python environment](../../docs/INSTALL.md):

```sh
SCID_PYTHON="$(command -v python)" SCID_PLUGINS=docker_execution bash deploy/install.sh install
```

For an existing virtual environment, `python -m pip install . ./plugins/docker_execution` installs the core and the Docker plugin. The registered executor is `docker_execution:experiment`. The host needs access to the Docker CLI and daemon. The container must run with the supported root effective user and have the configured Python interpreter.

## Bind an existing container

Get the canonical ID with `docker inspect --format '{{.Id}}' my-container`. In your [research configuration](../../research.example.toml), set the following fields. Choose a dedicated scratch root for this instance.

```toml
[executor]
mode = "local"

[executor.config]
executor = "docker_execution:experiment"

[executor.config.configuration]
container_id = "<full 64-character lowercase container ID>"
container_root = "/tmp/scid-my-study"
python_argv = ["/usr/local/bin/python", "-B", "-u"]
# Omit both run limits to use the automatic default and separate hard cap.
# default_timeout_seconds = 60
# max_seconds = 3600
```

Prepare and run the instance through the usual SciDiscovery CLI. A Worker can reuse a declared mechanism with `exp run --script code/probe.py --mechanism <ref>`. The container receives the frozen code directory, including sibling modules. Write `artifacts/result.json` in the call's working directory to declare metrics, retained outputs and candidate artifacts. The host retains stdout and stderr as well.

In a managed non-project task shell, `work-copy SOURCE DEST` creates an editable
file or atomically replaces a previous draft. Both paths start at the task root.
Choose a destination under `code/`, `artifacts/` or `work/copies/`. The tool rejects
destination links and preserves the previous draft if copying fails. For example,
to submit an existing source under a fresh name, set `ref` to an active mechanism
reference and run

```sh
work-copy inputs/example.py code/task_example.py && exp run --script code/task_example.py --mechanism "$ref"
```

Chain edits and validation with `&&` as well. A shell can still execute independent
commands after a failure. Project tasks use their declared editable project paths.
Avoid naming a script or sibling module after a Python standard library module
such as `inspect.py`. The runner preserves Python import behavior.

An optional `workspace_projection` declares public container inputs needed by each call, including review probes. For example, add this beneath `executor.config.configuration`:

```toml
[executor.config.configuration.workspace_projection]
source = "/app"
copy = ["lakefile.lean", "FiniteFree/Defs.lean"]
share = [".lake/packages"]
```

Both lists are required and may be empty. Each call creates `./project` under its fresh work directory, retaining the usual working directory. Only the named regular files are copied as independent editable files, retaining owner execution permission when the original has an executable bit. Named public regular files or directories in `share` become symlinks for read use. Relative parent directories are preserved, with no source-tree scan or recursive copy. Sources and entries must use canonical paths without symlink components. Missing inputs, overlapping entries and existing projection targets fail before the entry runs. Preparation shares the call's original execution slot, deadline and cancellation. Shared targets retain their original native permissions and must be treated as read-only by convention. Existing Python review probe restrictions remain in effect. Shell execution retains a trusted same-user soft boundary. Omit the field to retain the existing call layout.

When both run limits are omitted, new research uses `max(1, floor(min(initial research seconds / 8, 900)))` seconds by default; unlimited research uses 900 seconds. The separate `max_seconds` hard cap is the initial research allowance, or 86400 seconds for unlimited research. Set `default_timeout_seconds` and `max_seconds` explicitly to override them. With unlimited research and no explicit cap, the automatic cap is at least the explicit default. An explicit `max_seconds` alone preserves its historical default and cap.

Use `--timeout-seconds N` for a longer or shorter per-call limit, within the hard cap and remaining research deadline. For an interrupted submission, query or collect the original call by its ID, or use `exp resume --submission-ref <ref>` if only the submission reference is available. The [managed execution contract](../../docs/RESEARCH_LOOP_CONTRACTS.md) describes these commands and their receipts.

Review and extraction probes get their own mode-0700 temporary directory inside
the call's work directory via `TMPDIR`, `TMP` and `TEMP`. In the protected Python
runner, subprocesses can redirect output to the Linux null device. Writes to the
candidate and sibling calls remain restricted. The shell runner supplies the
temporary directory under its existing trusted same-user permissions.

For a separate Linux VM, bind `container_boot_id` to the original container's
`/proc/sys/kernel/random/boot_id`, set `same_turn_wait = false` and specify
`research_deadline` and `collection_deadline` as host `{boot_id, at_boottime}`
values. The runner receives its own boot ID and Linux uptime plus the host
allowance remaining after sampling. Independent suspension or drift can
separate these clocks after dispatch. Collection uses the original host
clock. A protected Python probe terminated by SIGSYS reports `probe_sigsys`.
Check syscall and seccomp support on the original runtime. The runner
never retries without protection.
If Linux rejects `PR_SET_CHILD_SUBREAPER`, the Python runner reports
`subreaper_unavailable` before starting the entry script. The original
call retains empty output streams and a failed receipt with no child exit
code. Use a runtime that supports descendant tracking for future calls.
