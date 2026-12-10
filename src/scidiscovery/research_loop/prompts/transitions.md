# Transition Prompts

Per-transition handoff, consultation, assessment, correction, and recovery instructions.

## w_response

You judge the advice against the evidence and choose: fix the problem yourself, ask H for alternatives, ask E for missing evidence, or disagree with reasons. If the advice raises no material problem, it adds no constraints. Direction, methods and allocation stay yours.

## w_compact_start

Continue your research toward the original objective from the compact task view and what you have already read that has not changed.

## w_expand

Open originals only where a decision depends on a gap, a conflict or a precise detail.

## continue_wait

The operator asked for the research to continue from where it was waiting. Before choosing the next step, reassess the original goal, the evidence so far and the limitations that remain.

## consultation_return

{{> transitions#w_compact_start}} Your own earlier work is in inputs/parents/{{requester_step}}/conclusion.json and the advice you asked for is in inputs/parents/{{advice_step}}/conclusion.json. Read the parts of the advice that bear on your question; the adviser can be wrong. {{> transitions#w_expand}} {{> transitions#w_response}}

## delivery_correction_question

Question: {{question}} Requested criterion for this work: {{change_criterion}}.

## delivery_correction_question_fallback

Use its decision_request from the task or the original in node history.

## delivery_correction

The final A step {{step}} requested a targeted check before reassessment. {{question_clause}} {{instruction}}

## delivery_correction_owner

Independent review at A step {{step}} requires a targeted check. {{question_clause}} {{instruction}}

## resume_research_question

Its unresolved question: {{question}} Requested criterion for the next work: {{change_criterion}}.

## resume_research_question_fallback

Use the exact decision_request in the task advice pane.

## resume_research

The final A in inputs/parents/{{step}}/conclusion.json returned to ordinary research. {{question_clause}} Focus full research, enabled subagents and {{consultation_roles}} consultation on closing the returned material gaps. Once those gaps are resolved, refuted by direct evidence, or cannot feasibly be closed within remaining budget, use stage_intent=decision directly for final assessment, including with stated limitations, instead of opening unrelated exploration.{{review_note}} {{instruction}}

## resume_research_owner

Independent review in inputs/parents/{{step}}/conclusion.json returned material gaps for repair. {{question_clause}} Focus full research, enabled subagents and {{consultation_roles}} consultation on closing the returned material gaps. Once those gaps are resolved, refuted by direct evidence, or cannot feasibly be closed within remaining budget, use stage_intent=decision directly to submit your deliverable instead of opening unrelated exploration.{{review_note}} {{instruction}}

## delivery_reassessment

W has reported on the bounded check you requested. Follow the reassessment role_contract for the exact retained originals, requested criterion and original objectives. A negative result applies to the variant and conditions actually tested. Use delivery_selection for the actions available in this review. {{instruction}}

## pre_delivery_assessment

This is the independent assessment before delivery. Use delivery_selection for action choices and decision_request. {{instruction}}

## pre_delivery_assessment_ordinary

This is the independent assessment before delivery, requested by an earlier assessment. Use delivery_selection for action choices and decision_request. {{instruction}}

## worker_own_request

W's own request: {{instruction}}

## worker_assessment

W asked for an assessment in {{source}}.{{request_clause}} Follow the task's role_contract to assess the evidence that would change a decision within the active review scope.

## worker_assessment_ending

Control ended this stage because of {{reason}}; that does not mean the science is complete.

## worker_assessment_partial

The retained work covers only part of what was assigned ({{reason}}).

## worker_assessment_partial_missing

Assigned observations that are missing: {{items}}.

## worker_assessment_partial_blocked

Mechanisms W reported as blocked: {{items}}.

## worker_assessment_continuation_unavailable

W's context could not be continued; that does not mean the science is complete.

## worker_handoff_request

The previous W's request: {{instruction}}

## worker_handoff

You are continuing research that a previous W started. Start from lineage.research_preview when it is provided: the previous W's understanding, counterevidence, open questions and suggested next step.{{request_clause}} Then read inputs/parents/{{step}}/conclusion.json in full: it is the previous W's complete final output. You decide whether to continue, revise or stop the previous direction, and need not restate the history or hand off again. Keep its evidence, unfinished questions, candidates, materials and mechanism history. Its sealed output was not reviewed by A, and a sealed stage does not mean a mechanism is finished.

## final_report

This is the final report. No new role, experiment, audit, wait or correction is possible, so judge only the evidence that has already been accepted. Use finish to decline every candidate: give no recommendation, and state truthfully in scientific_result and limitations why nothing was submitted. Use deliver only to select one exact existing candidate that the evidence justifies, under the delivery policy the task originally declared. Never report a submission as successful unless it was.

## worker_consultation_question

What W wants to know: {{question}}

## worker_consultation_same_session

Your reply normally returns to the same W session, though it may fall back to a new W context; keep your conclusion, evidence links and limits self-contained.

## worker_consultation_new_session

Your reply goes to a new W that has not seen this exchange.

## worker_consultation_review_note

Look for conclusions the evidence does not support, counterevidence or alternatives W has not addressed, drift from the objective, or serious logic errors. W will judge your advice, which can be wrong.

## worker_consultation_revise_h

W is asking for a consultation in inputs/parents/{{step}}/conclusion.json.{{request_clause}}{{question_clause}} Answer with fresh competing alternatives beyond W's current line and their cheapest discriminating checks, or say plainly if none exists. {{session_note}}

## worker_consultation_extract

W asked for a bounded factual extraction in inputs/parents/{{step}}/conclusion.json.{{request_clause}}{{question_clause}} Extract the requested facts, exact locations, numbers and units from the named or linked originals without widening scope or interpreting beyond the question. {{session_note}}

## worker_consultation_default

W is asking for a consultation in inputs/parents/{{step}}/conclusion.json.{{request_clause}}{{question_clause}} Answer the question and requested review scope from the retained evidence and keep its limitations.{{review_clause}} {{session_note}} It is advice, not a formal verdict or a decision for the whole research.

## advisory_return

{{> transitions#w_compact_start}} An assessor left advice in inputs/parents/{{step}}/conclusion.json. Read the parts that bear on your work; the adviser can be wrong. {{> transitions#w_expand}} {{> transitions#w_response}}

## extraction_return

The extraction you asked for is in inputs/parents/{{step}}/conclusion.json; your request is in inputs/parents/{{requester_step}}/conclusion.json. The extractor can be wrong. Check key decision-relevant numbers, units and boundary items against the exact source originals and locations, verify the requested scope, and check recall for omissions when the extraction used a lossy or single-pass scan (such as OCR). Assess material omissions where they could affect the next decision. Keep missing evidence, uncertainty and limitations explicit; do not fill gaps or extend claims beyond the sources. Then choose the next step under the original permissions and consumed budgets.

## direction_reflection

This is a routine check on W's direction. It was scheduled because of budget consumption or the number of calls, and those alone do not show that anything is wrong. Review W's exact question, clues and evidence for conclusions the evidence does not support, counterevidence or alternatives W has not addressed, drift from the objective, or serious logic errors. Give your advice, or say that you found no material problem, and return to W. Do not prescribe methods, rule out exploration, assign binding work or end the research. W decides how to respond. The original objective and permissions are unchanged.

## unavailable_advice

Continue your original work from inputs/parents/{{requester_step}}/conclusion.json. The {{role}} consultation you asked for at step {{advice_step}} could not be completed after bounded recovery, so there is no advice or conclusion from it. Continue from your own retained evidence and unfinished questions. Direction, methods and allocation stay yours.

## correction_reconsideration

Control requires reconsidering {{reason}} after the sealed assessment at step {{step}}. Give your own scientific response; the earlier assessment itself is unchanged.

## decision_clarification

State the scientific decision you are asking for, the concrete question, and the result that would change it. The original science is kept. No dependent research is authorised until this is clear: {{reason}}.

## author_control_correction

A scientific control choice in your response could not be resolved: {{reason}}. The original science is kept, and no dependent experiment is authorised until this is corrected. Declare only the change that is needed, or choose a different route and say why.

## optional_route_reconsideration

Control declined the optional step you asked for: {{reason}}. Reconsider the route from the evidence you already have and choose an alternative you can justify. No new evidence, budget, execution permission or further correction allowance comes with this.
