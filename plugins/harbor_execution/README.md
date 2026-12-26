# Harbor task-container experiments

Harbor owns the benchmark container and verifier. Its host bridge binds that
container to the [Docker executor](../docker_execution/README.md), runs the
research instance and publishes the selected artifact. New templates use
`docker_execution:experiment`. Existing templates and frozen calls keep
`harbor_execution:experiment` and their original receipts.

The optional host entry `harbor_execution.harbor_agent:SciDiscoveryHarborAgent`
requires the installed host plugin and Harbor 0.25. Its required
`config_template` agent option names an absolute TOML template path. Optional
options are `scid_argv` (default `["scid-research"]`), `max_seconds` (default
1800), `poll_seconds` (default 2), and `task_profile` (default
`symbolic-regression`). The Harbor model must equal the template's
`agent.model`; H/W/A/E keep the template's declared native execution profiles.
The entry renders explicit host bindings privately, supplies the original task
objective and public starter, and leaves training data in the original container.
Its final delivery publishes only the exact confirmed task artifact. An ordinary
sealed A `finish` can instead end without nomination or delivery. The host entry
accepts that outcome only from the successful CLI terminal report bound to the
same instance, goal and latest sealed node, with host cleanup confirmed. It
preserves native usage, publishes no artifact and leaves the original task
container available for Harbor's verifier to grade its retained files. This
completion makes no scientific success claim; missing delivery alone, paused or
waiting work, and incomplete or failed host work do not qualify.

The explicit task profiles below bind public inputs and original `task.toml`
delivery paths. Large data stays in the original work container; navigation lists
the exact public container paths. Host public copies come only from the listed
original container files, including XRD metadata generated into that container.
An empty host public directory is used when no contract or helper copy is needed.
The task objective is passed through unchanged.

The interpreter readiness check also reports which Python commands, compilers
and build tools from a fixed list are on the work container's PATH. Navigation
shows the command names only. Presence does not guarantee that a specific
build will succeed. Missing optional tools do not prevent startup. Host
packages and macOS binaries cannot be assumed usable in the Linux container.

All twenty current host task profiles also declare an exact `workspace_projection`.
The host freezes it into either supported provider's configuration and checks
the named originals in the initial readiness probe. Each call receives
`work/project/` with the layout relative to the declared absolute `source`.
Navigation tells W/A which inputs to use through `./project`. Other public inputs
retain their original absolute paths. The declarations in `harbor_agent.py` and
`tbs_holdout_profiles.py` supply the exact projection lists without scanning.

| `task_profile` | Public inputs in the original container | Exact host public copies | Confirmed delivery shape and targets |
| --- | --- | --- | --- |
| `symbolic-regression` | `/app/regressor.py`, `/app/training_data.npz` | `regressor.py` | Single file → `/app/regressor.py` |
| `highdim-mediation-debiasing` | Public workspace and data under `/root/project` | `starter_code.R`, `helper_functions.R`, `evaluation_contract.md`, `run_public_check.R` | TAR with exactly root files `starter_code.R`, `helper_functions.R` → their `/root/project/` paths |
| `small-area-equivalence` | `/root/task_contract.json`, `/root/draw_contract.py`, `/root/validate_submission.py`, `/root/development` | The three named contract/helper files | TAR rooted at `small_area_submission/`, including `solve.py` and authored resources → `/app/small_area_submission/` |
| `diag-chipseq` | `/app/data/`: `sample_metadata.tsv`, `host_ip_counts.tsv`, `spikein_ip_counts.tsv`, `input_reference_counts.tsv`, `input_reference_region_counts.tsv`, `peak_metadata.tsv` | None | TAR with exactly root files `sample_qc.tsv`, `experiment_summary.tsv`, `peak_effects.tsv` → `/app/output/` |
| `genomic-model-ranking` | `/app/data/`: `examples.csv`, `candidate_scores.csv`, `baseline_evaluation.csv` | None | TAR with exactly root files `predictions.csv`, `model_ranking.json`, `predict.py` → `/app/submission/` |
| `eeg-erp-recovery` | `/app/data/`: `eeg.npy`, `stimulus_trigger.npy`, `events.tsv`, `channels.tsv`, `metadata.json`, `dev_reference_features.csv` | `metadata.json` | TAR with exactly root files `erp_features.csv`, `erp_waveforms.csv`, `qc_report.json` → `/app/results/` |
| `ode-law-discovery` | `/data/`: `train_trajectories.csv`, `validation_trajectories.csv`, `test_initial_conditions.csv`, `metadata.json`, `grammar.json`, `check_submission.py` | `metadata.json`, `grammar.json`, `check_submission.py` | TAR with exactly root files `equations.json`, `predictions.csv`, `report.md` → `/results/` |
| `xrd-multiphase-qpa` | `/workspace/data/`: `patterns/`, `cifs/`, `grain_size_um.json`, `internal_standard.json`, `instrument.json`, `xrf.json` | The four named JSON files | Single file → `/workspace/output/results.csv` |

The ODE profile uses its original system Python command
`["/usr/bin/python3", "-B", "-u"]`; the other four added science profiles use
`["/usr/local/bin/python", "-B", "-u"]`. The template's `python_argv` must match
the selected profile. When adapting the symbolic example for ODE, set that exact
system Python argv, or use the existing `__SCID_CONTAINER_PYTHON_ARGV__` template
binding. Templates may also bind `runner_mode` with `__SCID_RUNNER_MODE__`.
ChIP-seq's original environment also has R; Python experiment entries can call
it as a subprocess. The existing mediation profile retains its Rscript runtime.
TAR delivery requires every declared file
and rejects extra, duplicate, traversing, linked or nonregular entries before
materialization. Small-area delivery retains its declared nested resources.
Only the exact confirmed delivery operation supplies final bytes; container
files or a later unconfirmed artifact cannot substitute for it. These bindings
and source tests do not establish a live model-to-Harbor-verifier result.

The tracked host examples are
[symbolic-regression.research.toml](harbor_execution/examples/symbolic-regression.research.toml)
and [symbolic-regression.trial.json](harbor_execution/examples/symbolic-regression.trial.json).
Copy both and replace the absolute-path placeholders in the trial JSON. Keep
the trial's `override_timeout_sec`, the entry's `max_seconds`, and the research
template's `budget.max_seconds` aligned at 1800 seconds. The example task source
is pinned to Terminal Bench v0.1.0 commit
`f81afac4f11048e77a15dfc8fb1dbfb897fea0ce`.

Install this package alongside SciDiscovery in the host environment. A trusted
host integration must bind the canonical full container ID for the original
trial. Container names, abbreviated IDs and selection by recency are not
accepted. Configuration checks are local and make no Docker calls:

```json
{
  "executor": "docker_execution:experiment",
  "configuration": {
    "container_id": "<exact 64-character lowercase hexadecimal ID>",
    "container_root": "/tmp/scid-trial-<original-trial-identity>",
    "docker_argv": ["docker"],
    "python_argv": ["/usr/local/bin/python", "-B", "-u"],
    "max_seconds": 60,
    "max_output_files": 128
  }
}
```

Select the original image's actual scientific interpreter. No interpreter,
scientific dependency, framework, credential or native agent environment is
installed in the container. `environment` supplies explicit string values;
`HOME`, `PYTHONHOME` and `PYTHONPATH` overrides are rejected. Optional `user`
selects an existing task-container user. Optional finite `deadline_epoch` retains
the compatible epoch-based whole-trial cutoff; each call also retains its original
`max_seconds` deadline. Recovery never grants a new execution window.

Optional `same_turn_wait: true` advertises the exact
`scidiscovery.same-turn-wait.v1` capability in the frozen execution interface.
The bridge publishes a recoverable submission receipt, then the Worker helper
waits and queries that original call in the same W turn. Each short RPC releases
the client, record-writer and Harbor dispatch locks before the helper waits,
so other admitted calls can use the serial bridge slot. Helper segments default
to 180 seconds. `--wait-seconds` accepts 0 through 300. Zero returns the receipt
without experiment polling. Continue a pending receipt with
`exp query --call-id <original-call-id>` while the host returns `poll_original`.
An enforced review boundary returns control to W to close its current response.
The helper also bounds its waits and follow-up requests by the verified
same-boot research cutoff and leaves time to return the current receipt.
After an interrupted submission, use `exp resume --submission-ref Snnn`, or
`exp resume` for the exact current submission slot, to recover the original
response. Completed replies, including research notes, are returned directly.
If a follow-up request cannot acquire the bridge slot, the last receipt remains
available. Never repeat `exp run` to retrieve a reply. A known terminal status
still requires same-call collection and original-output verification before
`consume_terminal` permits consumption.

Newly rendered host-entry configurations default to same-turn waiting when no
boot-bound cutoff is needed, or the original container shares the host's verified
boot. For a new trial reserving closeout time, the host requires a readable
Linux container boot identity before preparing the instance. It binds
`research_deadline = {boot_id, at_boottime}` to that exact original BOOTTIME
deadline and `collection_deadline` to an earlier cutoff than host-runner exit,
leaving time to return the receipt and export state.
Experiment execution and collection thus have separate BOOTTIME limits that
survive UTC clock changes. Completed authorized outputs can be collected in the
remaining closeout window, under `collection_seconds` and `collection_deadline`.
When Docker runs in a different VM, the host freezes its separate
`container_boot_id` and requires asynchronous execution. Each dispatch samples
Linux uptime and translates only the remaining host research allowance to
that VM's BOOTTIME. A changed VM boot prevents launch. A changed host boot
prevents dispatch and new collection. Sampling charges response latency to
the call. Subsequent VM suspension or drift can still separate the clocks.
Legacy epoch-only profiles retain their original `deadline_epoch` path. The
task-bound Worker tool also waits on verified queryable originals during its
bounded segment on those profiles. If the call is still pending, it returns
the original receipt and any authorised host-wake handoff.
Neither collection nor recovery
extends execution permission. The shell runner's conservative integer-uptime
bound may stop up to two seconds before the exact research cutoff.

This initial backend supports only an original root effective task-container
user. It rejects configured or observed non-root users before upload, and never
forces a different user or changes native permissions. Supporting another user
requires a separately validated code-transfer ownership contract.

Use the existing managed CLI with `--script code/experiment.py` and optional
script arguments after `--`. The declared directory capability receives the
whole host-frozen logical `code/` directory, including authored sibling modules.
Project selection uses its existing complete frozen code contract. The provider
rejects `--experiment-dir`, which describes a Local host runtime. Standalone
single-file calls upload only the accepted source through an isolated launch
view, excluding private call records.

Each call has independent `code/`, `work/` and `control/` locations below the
trial scratch root. The experiment's current directory is `work/`, outside
`/app`. A configured `workspace_projection` adds `./project` with its declared
relative layout. The provider accepts a declaration such as the following.

```json
{"source": "/app", "copy": ["lakefile.lean", "FiniteFree/Defs.lean"], "share": [".lake/packages"]}
```

Both lists are required and either may be empty. Copy entries must name regular
files. Share entries may name public files or directories. Treat these symlinks as
read-only by convention. Native same-user permissions do not enforce that rule.
Run project commands in `./project` and keep builds and authored outputs local.
Lean profiles copy the prebuilt module for their immutable definitions and share
only `.lake/packages`. Unconfigured standalone and frozen
legacy calls retain their previous layout and use original absolute data paths.
Experiments must not modify original task files. Final delivery owns publication
of the selected task artifact such as
`/app/regressor.py`. This preserves the original task user's native permissions
and remains a same-user soft boundary.

Declare scientific observations with the existing optional local-result
protocol at `artifacts/result.json`, using `version: 1`, `metrics`, `outputs` and
optional `candidates`. Output and candidate paths use canonical
`artifacts/<file>` names. The provider downloads only that result and explicitly
declared output files, with finite deadlines and file-count limits, directly into the
existing retained call output directory. It never scans the container or its
artifact tree. Metric meanings, candidate selection, scientific qualification
and final delivery remain with the existing scientific workflow.

Scientific originals, arrays, artifacts, scripts/code and logs have no framework
per-file or aggregate byte quota. Legacy `max_file_bytes`, `max_total_bytes` and
log/result byte configuration remains accepted and frozen without enforcing file
quotas; it is not exposed as an active UI file-size control. Transfer uses chunked
IO and preserves exact `size_bytes`, including declared-size mismatch and real
truncation checks, canonical paths, symlink safety and explicit permissions.
Compact result declarations, delivery manifests, handoffs, control metadata and
public views remain bounded. Removing file-byte quotas does not promise unlimited
RAM or hard isolation from same-user processes.

Ordinary W admission uses the common retained acceptance, budgets, permissions
and a matching dispatch lease. The optional formal reviewed-subject
`execution_resource_policy` host gate is unsupported and fails before transport.
Neither configuration nor a completed container command supplies scientific
qualification or execution authority.

Dispatch intent is retained before the first Docker effect. A lost response
keeps that exact call unknown until same-call lookup can reconcile it; lookup,
query and repeated submit never launch it again. Query retains native terminal
facts but does not download or parse results. Cancellation addresses only the
original call's process group and remains pending until shutdown is confirmed;
an already terminal success or failure is preserved.

Result collection has one exact-call writer lease. Native terminal facts are
saved before fallible output collection. Genuine raw stdout and stderr are
required even when empty. Complete downloads publish sealed final files
atomically; interrupted transfers retry the same original output, and already
published files are adopted without another download. Completion is published
only after the original outputs have been accounted for. Missing or invalid
declared artifacts, or an oversized compact result declaration, produce actionable author diagnostics alongside
the known native completion. Available metrics and artifacts remain retained;
unavailable artifacts produce no candidate. W can then run corrected code through
ordinary admission. Missing or invalid optional result declarations produce no
invented candidates. Container
IDs, native bindings and transport diagnostics remain private; public status and
results use the existing sanitized projections.

After a transport or storage failure leaves collection unresolved, `result`
returns the retained safe diagnostic without repeating the failed transfer.
Query still reports the known native state. An explicit `collect` retries only
the original outputs, reusing complete retained files; it cannot dispatch code
again. Every transfer receives the remaining collection time and original trial
cutoff. Original raw logs are retained in full without file-byte truncation;
compact declarations retain their document bounds.

The fake-backend tests cover admission, lost replies, no resubmission, retained
terminal facts, single collection, candidates, cancellation races, interrupted
collection and binding privacy. Docker/process tests and a pinned Harbor host
entry integration require separately scoped verification; source tests alone
make no benchmark or scientific outcome claim.


## Maintained serial batch entry

`python -m harbor_execution.batch --config /absolute/new-batch.json --plan`
loads a fresh explicit batch without starting a process, container, native model
or verifier. In framework mode, `--check` checks metadata, cached images and
original state without probing login directories.
`ready` describes only `ready_scope = "metadata_preflight"`,
`native_home_checked` and `launch_ready` remain false, and
`remaining_launch_prerequisites` lists `research_codex_home_writable` for
standard Codex and `original_native_home_writable` for Pi or custom launchers.
Before any claim, launch checks that each required directory exists and is
writable. This check reads directory metadata only and cannot verify sign-in.

Run `scid-research codex-login` on the host before using standard framework
Codex. Batch templates pin the bare Codex command, so leave its resume policy
at the default to let preparation bind the executable. Use the same host
environment for login and launch. The personal Codex directory need not exist. Native mode keeps its
original `CODEX_HOME` check even with `--check` and reports
`ready_scope = "launch_preflight"`. A passed preflight does
not start a model or establish scientific qualification. Invocation without
either flag claims and runs each original Harbor trial once,
serially. Before launching, the caller must create the fresh `run_root` directory;
the batch entry does not create it. An existing batch or case claim requires
reconciliation of that exact original call; never delete a claim to restart it.
The entry never retries an uncertain submission, replaces its identity or
resets consumed budgets. This entry is for new calls; historical launchers,
source pins, snapshots and claim records retain their original bytes and meaning.

Both existing `mode = "native"` and `mode = "framework"` batch modes are
supported. The native mode uses the maintained
`harbor_execution.native_agent:NativeCodexHarborAgent`, its same-package process
guard, task-only stdio transport and original-container command resources. Its
single native Codex invocation preserves original HOME, CODEX_HOME and native
permissions. Its host scratch path includes a SHA-256 identity of the full
canonical Harbor trial log directory; preflight and the agent use the same
producer. Different run roots or trial UUIDs with the same short name have
different scratch paths. Existing legacy short-name scratch and original claims
are retained; they are never deleted or migrated over. The same original trial's
claims and retained logs still require reconciliation and cannot be replayed
through a new scratch path. Its `task_exec` records each exact original before dispatch; a lost
response leaves that call available through read-only `task_call` with its
registered `call_id`, while different independent requests can continue. The
query accepts no paths, resubmits nothing, and preserves deadlines and consumed
budgets. Python command receipts retain terminal facts but do not retain raw
logs; shell logs are returned only when actually present. Missing evidence stays
explicit. Querying cannot satisfy the successful execution preflight.

At native completion, the agent reconciles every registered original, including
calls preceding later successes. Confirmed cleanup remains valid with missing
logs. An independent bounded container process observation is always
compared with its pre-agent PID/start-time baseline at the delivery boundary. Additional active processes refuse stable delivery and enter existing
failure cleanup; missing receipts alone do not prove activity. A successful
completion preserves Harbor's live task container and verifier lifecycle. These
observations use the existing trusted same-user boundary, not hard isolation.

The framework mode uses the existing host agent and registered
experiment provider. Neither mode imports executable code or case tables from
ignored `.agents/` or historical `.trial/` directories. JSON, summary and usage
helpers, the no-pull Compose resource and the complete native transport resources
ship in this plugin package.

A version-1 batch retains the existing explicit schema: `mode`, `run_root`,
`profile`, `budget`, `source_hashes`, `cases`, `sidecar_image`,
`kernel_probe_image` and `kernel_probe_id`. Each case supplies `id`, `trial_name`,
`task_path`, `public_source_hashes`, `environment_id` and `verifier_id`; framework
cases also supply `config_template`. Paths are explicit absolute local bindings;
image IDs use complete `sha256:` identities, and source maps bind exact SHA-256
hashes. Sources, original task resource declarations, separate bundled verifier
shape, original runtimes and once-claims keep the existing acceptance behavior.
Profiles remain bounded to the existing `gpt-6.1-sol`/default-tier policy and its
explicit reasoning, permissions and finite budget declarations. Native profiles
also declare boolean `ephemeral`, `native_permissions = "original_defaults"`
and their original `native_version`. Framework permissions remain the explicit
`workspace-write`, network false, web disabled and subagents false declaration. This migration
does not make the entry an arbitrary-backend or arbitrary-task launcher.

For a framework A/B batch, the default synchronous group needs only global
`NAVIGATION`: the blocking tool already gives W its usage instructions, so a
duplicate wait-mode update can be omitted. For an asynchronous group, put its
approved early-return instructions in the case's optional nonempty
`worker_guidance` text, for example
`"worker_guidance": "Use --wait-seconds 0 for the approved asynchronous calls; retain each original call identity."`.
The asynchronous group's existing `same_turn_wait = false` setting remains in
its research configuration.
The exact text is bound in the plan and submitted after fresh `prepare`, before
`run`, through `guidance-submit --root <instance> --target W --scope research
--text=<text>`. Existing advice gates and research lifetime apply; refusal stops
the launch. Updates intended for all participants retain their original global
assignment in `research.user_updates`. An absent field preserves the old launch
sequence; native batches reject the field.

Framework batches also declare `framework.runtime_root`, `pythonpath` and
`scid_argv`. Launch this module from that exact accepted runtime snapshot and its
explicit dependency environment. The entry checks the origins of the CLI, the Harbor agent and the Docker provider selected from the pinned source tree; changing `sys.path` cannot hot-switch an already imported
plugin to another snapshot. Use a fresh explicit interpreter invocation with the
target snapshot's PYTHONPATH instead. A source snapshot does not install or prove
the identity of external dependencies. Install the Docker plugin distribution in the framework interpreter so its execution entry point is discoverable.

### Rolling holdout scheduling

For a fresh holdout schedule, prepare one case per batch configuration with
`defer_verification=true` and `forbid_work_probe=true`. During preparation,
`scripts/acceptance/run_holdout_pool.py` provides `freeze_scheduler(root, plan)`
to bind the rolling scheduler to the run. The prepared `launch.py --check`
reports the cases eligible for overlapping verification before any work starts.

Work can occupy up to three slots sharing 12 CPUs and 12 GiB of task-container
memory. As a slot clears, the next case that fits can start. Ready verifiers
share one scoring slot and can run alongside work within the Docker host's
capacity. Only bounded scores qualify for overlap. Docker enforces the
4 CPU and 4 GiB reservation across the verifier and its auxiliaries.
When those bounds cannot be enforced or the slot itself would exceed
capacity, the original verifier runs alone after work finishes.
The work and score processes record completion independently in `progress.json`.

New rolling launches take a local lock per user and Docker daemon before
claiming the schedule. A second launch on the same daemon fails before its
claim is written. Direct work and score children keep the lock if their
scheduler exits early. The lock does not cover older frozen launchers,
orphan containers, other users, other hosts or unrelated Docker workloads.
Check for leftover resources before launching after an interruption.

#### Optional elastic scheduling for framework batches

Use `freeze_scheduler(root, plan, elastic={})` when preparing a **new** schedule
with a matching framework and Docker plugin. Run `launch.py --check` before
launch. Existing plans and calls without `elastic` keep the static policy.
The following example spells out the elastic defaults.

```python
freeze_scheduler(root, plan, work_memory_mb=20480, elastic={
    "work_slots": 4, "reserve_mb": 1024, "wait_seconds": 10, "history": {},
})
```

The 20 GiB cap covers the sum of declared work limits. Two tasks declaring
8 GiB each can now research concurrently on a 16 GiB VM. Their two 8 GiB
experiments must take turns. Docker keeps each container's original limits.
The scheduler charges the full CPU and memory limits for each container with
an active experiment, counts concurrent calls in that container once, and
leaves 1 GiB in reserve. Only bounded verification can overlap research,
using the same capacity and including its auxiliary services.

The scheduler waits for a first host sample and pauses on known host
headroom below the reserve. VM headroom becomes measurable once a container
is running. Each startup reserves its full limits. At registration the
framework compares Docker's actual memory and CPU limits with the frozen
reservation. Work swap settings remain unchanged. A fresh reading begun
after binding or after the last experiment finishes can establish idle
usage. Busy work and scores receive no credit for earlier memory readings
when checking current VM headroom.

Overlap requires available host and VM memory, host CPU utilization below
95%, and fresh readings for the active services. Missing readings stop
additional task and score overlap. Existing experiments keep their grants.
With incomplete memory data, queued requests can proceed when all active
containers fit at full limits plus reserve. If only CPU utilization is
missing, one experiment can proceed with adequate memory measurements.
Once all work containers are bound, a ticket blocked solely by missing
measurements for 30 seconds or three heartbeat intervals, whichever is
longer, ends as `meter_unavailable`. The client
reports a known non-start. Ordinary resource pressure has no such timeout.

Idle work is charged at least its observed memory and normally at least
512 MiB. To increase that estimate for familiar images, pass a prior run's
parsed `resource-history.json` as `history`. A quarter of the sampled image
peak can raise the idle floor up to half the task limit. Samples can miss
short peaks, and idle containers or unrelated processes can grow between
samples. Overcommit cannot guarantee freedom from OOM.

The host keeps a single ticket for each waiting request. Capacity pressure
alone does not require the agent to resubmit. The queue preserves arrival
order and allows smaller requests to use spare capacity. After one check
interval, new reservations must leave room for the oldest waiter once
conflicting reservations drain. Calls in an already charged container can
still proceed within its limits. Compatible work and bounded scoring can
continue while another request waits.

In the version 4 admission protocol, `wait_seconds` (1–30, default 10)
sets the heartbeat interval. The scheduler and client update the same
ticket while waiting. Three missed intervals indicate a lost peer.
Unclaimed grants also expire after three intervals from grant time.
The research wall clock includes queuing. The experiment timeout starts
at dispatch. When a waiting client observes cancellation, scheduler loss
or a research cutoff, it reports a known non-start. A forced stop can
interrupt that receipt. Reconcile the original call in that case and
never replay an uncertain launch.
A claimed reservation remains charged after a possible launch until the
original terminal or confirmed task cleanup. The client waits up to two
seconds for SQLite locks. If a release still encounters lock contention,
it leaves a private marker in `admission-releases/` for the scheduler.
The scheduler reconciles the original task, container and call before
granting capacity and records `release_deferred=1` on that ticket.
Idle ticks take no write lock for ticket maintenance. During a scheduler
lock timeout, `database_busy` marks the last committed status. New grants
and starts pause while the scheduler keeps polling child processes.
Persistent contention for the longer of 30 seconds or three heartbeat
intervals surfaces the SQLite error. Freeze the scheduler and
framework together. Existing frozen runs keep their original policy.

Inspect `progress.json` under `resources` for admission state and
`resources.jsonl` for periodic samples. The private `admission.sqlite` records
task bindings and per-call tickets. Query `tickets` for `state`, `blocked_by`,
`coalesce(granted, finished) - requested` (queue seconds), `peak_mb`, and
`peak_cpu` (cores). Peaks represent the shared container during that call.
Only tickets running throughout the sampling interval receive that reading.
Samples spanning a call transition still count toward the image history.
A call without a qualifying sample has a null peak.

#### Trial time accounting

For a framework batch, `budget.max_seconds` and the accepted template's
original `budget.max_seconds` declare the trial wall allowance. The host agent
starts that clock before staging task inputs and reserves up to 600 seconds for
final assessment, delivery and cleanup. The generated research configuration
uses the earlier cutoff on the SciBranch host boot clock. Only a matching
container boot ID permits forwarding the host boot deadline. Managed execution waits use
that research allowance, and ordinary W receives an advisory at the last 10%
when a local tool boundary is available. If the research cutoff arrives during
an experiment wait, the host retains the original execution state and then
proceeds to protected final assessment without another W wake.

The wait for explicit recovery ends at the host runner cutoff, leaving time
for final export. After active work is cancelled, the agent gives the exact
host, recovery owner, and container separate bounded stop attempts. A timeout
leaves that cleanup unconfirmed.

The batch owner reads and accepts each pinned template original once and passes
its immutable `config_template_text` through the Harbor agent kwargs. The agent
renders that accepted original when a queued trial starts, even if its source
path has since changed or disappeared. `config_template` remains its explicit
provenance path. Ordinary independent Harbor configurations that supply only
`config_template` retain their existing file-based behavior; callers supplying
accepted text own its acceptance and exact source binding.

Install SciDiscovery and this plugin in the original host Python environment;
for the batch and host-agent entry install the declared optional SDK dependency,
for example `pip install . ./plugins/docker_execution './plugins/harbor_execution[harbor]'` from this checkout.
The provider-only install has no Harbor SDK requirement. The host entries use
Python 3.12 or later with Harbor 0.25.0 on Linux or macOS. Docker must run
Linux containers. Native mode needs the original `codex` launcher. Framework mode also needs the explicitly bound
SciDiscovery CLI and its dependencies. Supply these prerequisites in the host
environment; this entry does not install them, build/pull cached images or copy
credentials. Shared work/verifier images remain separately prepared exact
originals. The Harbor wheel includes the batch templates. The source release includes both plugins.

`tests/harbor_execution/test_batch.py` uses new inert public fixtures and SDK
records to check the two modes, original resources, queued-template identity,
original-call claims, retained upload receipts and summaries without Docker or
models. These checks establish mechanical contracts, not clean-host dependency
qualification or a scientific/model-to-verifier end-to-end result.

### macOS host checks

Use native `linux/arm64` work and grading images on Apple Silicon.
Harbor runs under `linux/amd64` translation on macOS are unsupported.
Run amd64-only tasks on a native amd64 Linux host.

Install the optional Harbor dependency in the SciBranch environment. Use a
writable native login directory and select the local Colima Docker context.
Linux supervisors adopt orphaned descendants. macOS supervisors track observed
descendants by PID and birth time and require the original process group to
disappear before confirming cleanup. They cannot guarantee detection of a
process that detaches and is reparented entirely between observations.

From the repository root, these checks use no model. The SDK check uses the
existing local `scid-local/python:3.12-arm64` image and a synthetic directory
layout. It does not download images or run a verifier.

```sh
.venv/bin/python scripts/run_tests.py --lane process --output ".trial/mac-harbor-guard-$(date +%s)" tests/harbor_execution/test_host_children.py
.venv/bin/python scripts/acceptance/mac_harbor.py
```
