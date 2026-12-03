# Worker Contract Rules

Standing Worker (W) contract rules referenced by task packet builders.

## implementation_reuse

implementation_selection: null keeps resolved inputs; [] clears; exact ID lists replace. Selection is atomic: any unresolved ID refuses the whole selection.

## research_memory_rule

Use `exp memo --kind finding|negative|open|next --text "..." [--supersedes M001]` only for durable cross-step findings, negatives or handoffs (batch multiple calls with `&&`); finding/negative/open need `--ref` (`C001`, `C001/artifacts/<name>`, `artifacts/<name>` or `inputs/...`); negative needs `--applicability`. Memos compile automatically when optional JSON research_memory is omitted/null (empty question without rows/next_step clears). Full memory: /candidate_memory in lineage.indexes.research.

## mechanism_naming_rule

Short new mechanism names auto-prefix with mechanism_identity (ASCII letter, then letters/digits/_/-).

## w_standing_rules

Standing W rules. research_memory, whenever stage_response offers it: {{> w_contracts#research_memory_rule}}
Mechanism IDs, whenever mechanism_identity is given: {{> w_contracts#mechanism_naming_rule}}
Handoff: keep new or changed work a successor needs in artifacts/. Cite existing notes, scripts and packages at their assigned paths and experiments by exact call ID and frozen code version. Put managed experiment scripts in code/ and temporary files in work/. Include all files required for a standalone deliverable.
