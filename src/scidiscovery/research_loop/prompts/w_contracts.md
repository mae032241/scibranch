# Worker Contract Rules

Standing Worker (W) contract rules referenced by task packet builders.

## implementation_reuse

implementation_selection: null keeps resolved inputs; [] clears; exact ID lists replace. Selection is atomic: any unresolved ID refuses the whole selection.

## worker_implementation_reuse

Optional implementation_selection selects only frozen prior input implementations. Omission keeps resolved inputs. {{> w_contracts#implementation_reuse}} Name newly registered deliverables in scientific_result, never in implementation_selection.

## research_memory_rule

Use `exp memo` for durable cross-step findings, negatives, open questions or handoffs. Memos compile automatically when optional JSON `research_memory` is omitted or null. An empty question without rows or next_step clears memory. Full memory is at `/candidate_memory` in `lineage.indexes.research`. See exp help memo for CLI options.

## mechanism_naming_rule

Short new mechanism names auto-prefix with mechanism_identity (ASCII letter, then letters/digits/_/-).

## w_standing_rules

Standing W rules. research_memory, whenever stage_response offers it: {{> w_contracts#research_memory_rule}}
Mechanism IDs, whenever mechanism_identity is given: {{> w_contracts#mechanism_naming_rule}}
Handoff: keep new or changed work a successor needs in artifacts/. Cite existing notes, scripts and packages at their assigned paths and experiments by exact call ID and frozen code version. Put managed experiment scripts in code/ and temporary files in work/. Copy sealed sources into a writable directory with `cp --no-preserve=mode` (or `cp`, then `chmod u+w` on the copy). Include all files required for a standalone deliverable.
