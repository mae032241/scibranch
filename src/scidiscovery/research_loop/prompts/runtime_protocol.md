# Runtime Protocol Prompts

Native turn, resume, repair, closeout, task entry, and review-probe protocol instructions.

## native_task_instruction

Work from the current request and open exact linked originals when needed. Respect its goal, checks, scope, permissions and budget. Return JSON; you do not need to produce hashes, manifests or validators.

## resume_instruction

This continues the same task, with the same scope, permissions and budget. Do not rerun an accepted call or one whose outcome is unknown.

## output_repair_instruction

Fix only the JSON or layout problem diagnosed below and return the complete JSON. Keep the science, plans and limitations as they were. Do no new work, rerun nothing and resubmit nothing. Permissions and grants are unchanged, and this repair does not imply that any earlier experiment took place:

## work_repair_instruction

Fill the assigned gaps listed below, within the original scope, permissions and budget. Reuse existing results, do not rerun a call whose outcome is unknown, keep the recorded obstacles and limitations, and return the complete updated JSON:

## fragment_instruction

Read work/science-resume.json, then follow stage_response.

## new_context_instruction

Read work/science-resume.json first: the stopped attempt's frozen brief.

## codex_turn_scope

The host turn supplies the current task, IDs, response rules and limits; consult science-task.json if a rule is missing.

## author_instruction

Close out the retained scientific work from completed original evidence. Report findings, missing evidence and limitations truthfully. Preserve the original native permissions and declared write scope; the closeout restrictions below remain binding.

## review_probe_help

Write your temporary reviewer script at code/check.py within original native permissions. You have a fresh allowance of at most {{max_probe_calls}} accepted probes for this review step, independent of prior review rounds. Each probe runs in private execution scratch with the exact frozen candidate read-only at ../candidate and returns stdout/stderr only, with no registration or general execution. Override the default timeout with `--timeout-seconds`. Bundle static hash/schema checks in one probe and spend remaining probes on primary-objective failure modes, runtime micro-benchmarks, worst slices or post-rework regressions. Never repeat an uncertain run. See exp help run for CLI syntax.

## extract_probe_help

Absolute task paths such as /root/data/..., /app/data/... and /workspace/data/... live inside the bound task environment. Write your extraction script under code/<entry> within original native permissions. Each probe runs in private execution scratch, reads original files in place with zero copying or hashing, and returns stdout/stderr only. Do not modify original task files. The probe permits no registration or general execution. Override the default timeout with `--timeout-seconds`. Never repeat an uncertain run. See exp help run for CLI syntax.
