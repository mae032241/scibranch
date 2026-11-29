# SciBranch architecture: W-led research with a thin control layer

[简体中文](ARCHITECTURE.zh-CN.md) | English

SciBranch runs a scientific research loop from an explicit objective, selected
original inputs, declared native permissions and finite budgets. W owns sustained
research and conclusions; the host preserves identity, enforces admission and
records what actually happened. Evidence, scientific qualification and execution
permission are separate facts.

`scid web` manages the optional workspace webpage and its separate Web process.
`scid-research` is the research application core; `scid-experiment` is the managed
execution entry point. The webpage uses the same public controls and read views.
Known workspaces and their explicit instance lists persist. Bounded discovery of
supported ordinary and Harbor instance layouts in the selected workspace adds
transient navigation only: it never recursively traverses arbitrary trees or follows
symlinks, grants no scientific qualification or execution permission, and starts no
computation. Stopping Web leaves independent research runners running. The UI adds
no scheduler or scientific state authority. There is no LLM Root or MCP scheduler.

<a id="ownership-and-flow"></a>

## Research flow

```text
Operator: objective + exact inputs + configuration + finite budgets
  -> prepare: freeze instance identity and effective settings
  -> one controller writer: admit work, bind inputs, budgets and permissions
  -> W: observe -> choose a question -> implement -> run -> compare -> adapt
       |-> H: alternative explanations ---------> W
       |-> E: bounded evidence -----------------> W
       |-> ordinary A: diagnostic advice --------> W
       |-> context handoff ----------------------> new W
       `-> decision -> mandatory Final A
                         |-> resume_research -> ordinary W -> later Final A
                         |-> one bounded W correction -> one reassessment
                         |-> finish: no delivery
                         `-> deliver exact candidate -> submit -> confirm

W -> scid-experiment -> frozen execution interface -> Local / domain adapter
                                               -> same-call query/collect/cancel
UI / CLI -> same controller operations and sealed result views
```

W starts autonomously and can explore before a candidate or mature hypothesis
exists. Before a managed batch it declares an exact mechanism and a question with
an observation that could change the next step. Small work stays with W or its
permitted native subagents; W chooses H/E consultation when useful. A weak score,
a completed call or a context change does not require an A cycle.

Ordinary A diagnoses evidence-backed lock-in, ignored counterevidence, goal drift
or severe reasoning flaws, and returns advice to W. W decides how to respond.
Final A independently assesses delivery claims, reproducibility, unmet objectives
and limitations. It distinguishes a requested current estimate, deliverable
completeness and verified scientific achievement: delivery does not certify a
quality target, and explicit original hard requirements still apply. It may
deliver or reject every candidate. When allowance remains it may choose
`resume_research`, returning W to ordinary research, method choices and H/A/E
consultations before a later fresh Final A. The instance, original calls,
permissions and consumed budgets remain unchanged; no candidate gains qualification.
The separate `continue_w` action permits one concrete bounded correction within
the original scope and budget, followed by at most one reassessment. Remaining
budget never requires more work. Exhaustion permits final reporting from originals,
with no new exploration. Final A is required before delivery; it does not replace
the separate explicit formal qualification and execution gates.

## Owners and boundaries

| Owner | Responsibility |
| --- | --- |
| Operator | Select objective, exact originals, native permissions, budgets and explicit control requests. |
| W | Research direction, mechanisms, experimental design, implementation, adaptation and candidate choice. |
| H / E | Answer W's concrete explanation / bounded evidence question and return to W. |
| Ordinary A / Final A | Diagnostic advice / final scientific delivery judgment; their authorities differ. |
| Controller | One advancing writer, immutable task and call identities, accepted decisions, admission, budget and pause. |
| Backend | Complete native lifecycle, permission projection, observations, terminal evidence, recovery and authorship facts. |
| Execution adapter | The selected execution contract and each original external call's lifecycle. |
| Result publisher / UI | Preserve authored originals and render derived navigation; neither authors scientific conclusions. |

Formal independent review binds the exact subject, complete required contributor
proof, an independent reviewer and an explicit sealed verdict. Ordinary A, a
passing test, transport completion and user chat supply none of those grants.

## Backends and execution

Codex is the default backend; explicit protocol transport and experimental Pi use
the same complete `Backend` class. Capabilities and limitations are projected to
control and UI through that boundary. There are no separate external launch,
observation, recovery or authorship subprotocols. Backend-specific profiles,
permissions, resources, Skills and defaults belong to
[Research configuration](RESEARCH_CONFIGURATION.md).

Managed execution freezes the selected adapter interface and exact accepted call.
The task-bound experiment tool waits for the original receipt within a bounded
segment. Standard Codex binds the tool over MCP, and Pi runs the same launcher
through its blocking shell. Pending calls with a verified query route can be
polled inside the tool. Host stop, collection, and recovery retain their original
admission rules.
Host-owned Git capture binds selected code; scientific inputs and outputs keep
their original references. Linux read-only mounts protect selected scientific
inputs at launch. Workers and same-user processes remain trusted: native
permissions and these mounts provide a soft boundary, not hostile-process isolation.
A backend or adapter capability is not scientific qualification or an execution grant.

Optional telemetry stays unknown when unavailable. Known usage lower bounds are
retained; missing billing alone does not stop ordinary work. Required identity and
admission evidence stays strict. Chunked reads remove raw RPC/selector/session
byte quotas; complete JSON parsing still uses memory proportional to the value.

## State and recovery

Settings, jobs, authored outputs, accepted calls, receipts and the control ledger
are the originals. Read views, lineage, candidate navigation and UI caches are
projections of them. One operation owner loads and accepts each immutable fact
once, then passes it to consumers; mutable state refreshes at its writer or
admission boundary. The controller's recovery cursor and single-step advancement
reuse accepted decisions. The internal immutable `Route` value adds no durable
schema or second state authority. `guidance.py` owns new-task instruction text;
recovery never regenerates retained task instructions.

The bounded `execution_facts` view describes managed calls from accepted values.
Existing call feedback, W continuation and Final A share this presentation; the
accepted-prefix publisher carries its frozen history without scanning old logs.
Scope, missing results and omissions remain explicit. Execution success does not
establish scientific validity. See [execution facts](RESEARCH_LOOP_CONTRACTS.md#execution-facts)
for the view's coverage and reading limits.

An unresolved execution state is an error fact for the agent to handle. Feedback
retains the original call, the concrete cause and the missing observations across
handoffs. `unknown` alone never refuses a role handoff, suspends it indefinitely,
or blocks an independently requested experiment. Process termination and output
completeness are separate facts: a confirmed nonzero exit with confirmed cleanup
is a failed execution even when its output is incomplete. Reconciliation keeps
the original records and consumed budget; it does not replay the original call.

W may preserve optional [authored notes](RESEARCH_LOOP_CONTRACTS.md#research-notes)
after reading a result. They persist during the task, retain revisions and enter
existing recovery/navigation paths, separately from execution facts.

New W starts from the existing compact task and `lineage` view, using
`lineage.research_preview` when provided (bounded to 16384 bytes with the view).
A W continuing a sealed W handoff then reads the previous W's complete
`conclusion.json`; other lineage views and exact originals are opened where a
decision needs them.
The preview projects existing authored research memory, notes and original indexes;
it adds no mutable scientific authority. Complete entries retain applicability and
limitations, with visible omissions and readable expansion entries. Optional authored
next-step advice includes its reason; W decides whether to follow it. Fragment
resume previews remain within 16384 bytes and do not redefine the original task,
permissions, budgets or unknown-call reconciliation.
Absent prior memory or new preview fields remain valid for first W tasks and
retained sealed or fork source views; control invents no authored understanding
and does not reread science to backfill them.

New nodes bind an exact operational configuration revision. Saving edits queues
future settings; it does not change existing tasks, reset budgets or launch work.
Pause prevents new work while accepted originals retain their own limits. Typed
pause diagnostics preserve already admitted resume actions. Native continuation,
output repair, execution wake and service recovery reuse the original accepted
scope and permissions without a duplicate permission grant; declared native
profiles, finite retry budgets and consumed task limits remain binding. Recovery
retains exact task and call identities, using the original session when available
or a fresh context within the same scope when it is unavailable.
Owners acquire original facts once per operation and pass them to pure consumers;
the recovery writer obtains current process/session facts at its own boundary,
without caching a previous UI operation's observations as admission facts.
Unknown external submissions require reconciliation of that same call and are
never automatically resubmitted. Fork and deletion use explicit identities and
quiescence checks; neither creates new qualification or restores missing science.

Protocol 34 is the only supported runtime format; it directly subsumes strategy 3,
advisory scope 1, and worker/lineage view 1 without separate settings/job sub-version
markers. `final_a_completion_policy` v1, supervision v4 (or `None`, with frozen v4
requiring a boolean `require_fresh_input`, new default `true`, configurable `false`),
and enabled fragment handoff v2 (or `None`) remain explicit. Protocol 33 and earlier
formats, earlier scientific policy variants, and missing required markers are rejected
without migration. Automatic recovery defaults share eight attempts and 5–300 second
backoff; explicit native profiles and consumed original limits remain binding. Precise
fields and limits belong to the configuration reference.

## Implementation and reference map

Files below are in `src/scidiscovery/research_loop/` unless stated otherwise.

| Boundary | Main owners |
| --- | --- |
| Web command and process lifecycle | `../app_cli.py`, `web_service.py` |
| Preparation, routing and advancement | `research_config.py`, `controller.py`, `runtime.py`, `instance_control.py` |
| Native lifecycle and recovery | `backends.py`, `native.py`, `execution.py`, `continuation.py`, `native_recovery.py` |
| Scientific contracts and guidance | `contracts.py`, `semantic.py`, `guidance.py`, `instance_science.py` |
| Calls, code and execution authority | `experiments.py`, `local_experiments.py`, `code_versions.py`, `execution_inputs.py`, `execution_authority.py` |
| Host-private submission ledger | `submission_ledger.py` (`host-runtime/submission-ledger.sqlite` + `host-runtime/.submission-staging`) |
| Qualification and delivery | `qualification.py`, `formal_review.py`, `selection.py`, `delivery.py` |
| Controls, lifecycle and UI | `control_operations.py`, `configuration_updates.py`, `user_guidance.py`, `fork_service.py`, `instance_delete.py`, `instance_ui.py`, `workspace_catalog.py` |

- [Research-loop contracts](RESEARCH_LOOP_CONTRACTS.md): exact routing, materials,
  identity, budgets, final reporting, fork/delete and recovery rules.
- [Research configuration](RESEARCH_CONFIGURATION.md): declarations, backend
  profiles, permission limits, projects, Skills and recovery fields.
- [CLI guide](ROOTLESS_CLI.zh-CN.md): preparation, operation and original-call maintenance.
- [Execution adapter API](PLUGIN_RUNTIME_API.md): the surviving execution extension seam.
- [Release scope](RELEASE.md) and [TCAD qualification boundary](../plugins/tcad_artifact/README.md#qualification-boundary):
  implemented support and the evidence required for stronger claims. Source,
  synthetic and transport checks do not qualify real scientific outcomes.
