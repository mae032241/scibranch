"""Tests for Markdown prompt templates and the importlib.resources loader."""
from __future__ import annotations

from importlib import resources
from pathlib import Path
import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib

from scidiscovery.research_loop import backends, contracts, delivery_review, guidance, native, prompts
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_result_schema import rendered_contract

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_TEMPLATES = (
    'role_a',
    'role_e',
    'role_h',
    'role_w',
    'runtime_protocol',
    'shared',
    'transitions',
    'w_contracts',
    'work_units',
)


def test_template_names_and_markdown_hygiene():
    names = prompts.template_names()
    assert names == EXPECTED_TEMPLATES
    root = resources.files(prompts.__name__)
    for name in names:
        raw = root.joinpath(f'{name}.md').read_text(encoding='utf-8')
        assert raw.strip(), f'{name}.md must be non-empty UTF-8'
        for lineno, line in enumerate(raw.splitlines(), start=1):
            assert not line.endswith((' ', '\t')), (
                f'Trailing whitespace in {name}.md:{lineno}'
            )
        sec_map = prompts.sections(name)
        assert sec_map, f'{name}.md must define at least one section'
        for section, body in sec_map.items():
            assert isinstance(body, str) and body.strip()
            # Every section's include references must resolve cleanly.
            resolved = prompts._resolve(name, section, ())
            assert resolved.strip()
            stripped = prompts._SLOT_RE.sub('', resolved)
            assert '{{' not in stripped and '}}' not in stripped


def test_loader_error_handling(monkeypatch):
    with pytest.raises(KeyError):
        prompts.sections('nonexistent_template_file')
    with pytest.raises(KeyError):
        prompts.load('nonexistent_template_file', 'instruction')
    with pytest.raises(KeyError):
        prompts.load('shared', 'nonexistent_section')

    # Missing required runtime slot fails closed (both via load and render).
    with pytest.raises(KeyError):
        prompts.load('transitions', 'decision_clarification')
    with pytest.raises(KeyError):
        prompts.render('transitions', 'decision_clarification')

    # Unexpected extra runtime kwarg fails closed.
    with pytest.raises(KeyError):
        prompts.render('shared', 'background_context', extra='value')
    with pytest.raises(KeyError):
        prompts.render('transitions', 'decision_clarification', reason='ok', extra='value')

    # Runtime slot values containing braces, other slots, includes, or regex/LaTeX backslashes
    # are substituted in a single pass without re-expansion.
    rendered = prompts.render('transitions', 'decision_clarification', reason='nested {{braces}}')
    assert 'nested {{braces}}' in rendered
    latex = r'\frac{a}{b} \1 \g<0>'
    multi = prompts.render(
        'transitions',
        'delivery_correction_question',
        question='{{change_criterion}} and {{> shared#background_context}}',
        change_criterion=latex,
    )
    assert '{{change_criterion}} and {{> shared#background_context}}' in multi
    assert latex in multi

    # Cache isolation: mutating the dict returned by sections() does not poison cached state.
    original_bg = prompts.load('shared', 'background_context')
    leaked = prompts.sections('shared')
    leaked['background_context'] = 'CORRUPTED'
    leaked['injected'] = 'BAD'
    assert prompts.sections('shared')['background_context'] == original_bg
    assert 'injected' not in prompts.sections('shared')
    assert prompts.load('shared', 'background_context') == original_bg

    # Duplicate, empty, missing, and malformed headings fail closed during parsing.
    with pytest.raises(ValueError):
        prompts._parse_sections('## dup\nhello\n## dup\nworld\n', source='dup.md')
    with pytest.raises(ValueError):
        prompts._parse_sections('## empty\n\n## ok\nhello\n', source='empty.md')
    with pytest.raises(ValueError):
        prompts._parse_sections('# Only a title\n', source='none.md')
    with pytest.raises(ValueError, match='Invalid prompt section heading'):
        prompts._parse_sections('## ok\nhello\n## Bad-Name\nworld\n', source='bad.md')

    # Circular include detection (both self-cycle and mutual A -> B -> A cycle),
    # unresolved syntax, and positional-only name/section slot non-collision.
    fake = {
        'self_cycle': {'a': 'start {{> self_cycle#a}} end'},
        'mutual_a': {'x': 'go {{> mutual_b#y}}'},
        'mutual_b': {'y': 'back {{> mutual_a#x}}'},
        'bad_syntax': {'u': 'leftover {{unclosed'},
        'pos_only': {'s': '{{name}}:{{section}}'},
    }
    monkeypatch.setattr(prompts, 'sections', lambda name: fake[name])
    with pytest.raises(ValueError, match='Circular prompt include'):
        prompts.load('self_cycle', 'a')
    with pytest.raises(ValueError, match='Circular prompt include'):
        prompts.load('mutual_a', 'x')
    with pytest.raises(KeyError, match='Unresolved template syntax'):
        prompts.load('bad_syntax', 'u')
    assert prompts.render('pos_only', 's', name='N', section='S') == 'N:S'


def test_rendered_prompts_have_no_unresolved_markers(monkeypatch):
    req = {'question': 'Does X hold?', 'change_criterion': 'Metric > 0.9'}
    rendered_samples = [
        *guidance.ADVISORY_WORKER_FIRST.values(),
        *guidance.WORKER_DELIVERY_OWNER.values(),
        *guidance.WORK_UNITS.values(),
        guidance.REQUEST_CONVENTIONS,
        guidance.ASSESSMENT_SCOPE,
        guidance.ADVISORY_CANDIDATE_AUDIT,
        guidance.DELIVERY_CANDIDATE_COMPARISON,
        guidance.DELIVERY_JUDGMENT,
        guidance.DELIVERY_HIGH_LEVERAGE_GAPS,
        guidance.DELIVERY_REASSESSMENT_CONVERGENCE,
        guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE,
        guidance.DELIVERY_RETURN_REPAIR,
        guidance.WORKER_DELIVERY_OWNER_RETURN_REPAIR,
        guidance.EMPTY_DELIVERY_CATALOGUE,
        guidance.continue_wait(),
        guidance.consultation_return(1, 2),
        guidance.delivery_correction(3, req, 'Check it.', include_request=True, worker_delivery_owner=False),
        guidance.delivery_correction(3, req, 'Check it.', include_request=False, worker_delivery_owner=True),
        guidance.resume_research(4, req, 'Resume.', include_request=True, worker_delivery_owner=False),
        guidance.resume_research(4, req, 'Resume.', include_request=False, worker_delivery_owner=True),
        guidance.resume_research(4, req, 'Resume.', include_request=True, worker_delivery_owner=False, worker_review_consultation=False),
        guidance.resume_research(4, req, 'Resume.', include_request=False, worker_delivery_owner=True, worker_review_consultation=False),
        guidance.delivery_reassessment('Reassess.'),
        guidance.pre_delivery_assessment('Assess.', ordinary_request=False),
        guidance.pre_delivery_assessment('Assess.', ordinary_request=True),
        guidance.worker_assessment(
            5,
            'Review this.',
            ending={'reason': 'budget'},
            control_outcome={'worker_delivery': {'status': 'partial', 'reason': 'timeout', 'missing': ['m1'], 'blocked': ['b1']}},
        ),
        guidance.worker_assessment(
            5,
            '',
            ending=None,
            control_outcome={'stage_end_reason': 'continuation_unavailable'},
        ),
        guidance.worker_handoff(6, 'Carry on.'),
        guidance.worker_handoff(6, ''),
        guidance.final_report(),
        guidance.worker_consultation(7, 'Need ideas.', question='Why?', intent='revise_h', same_session=True),
        guidance.worker_consultation(7, '', question='', intent='review', same_session=False),
        guidance.worker_consultation(7, 'Check.', question='What?', intent='extract', same_session=True),
        guidance.advisory_return(8),
        guidance.extraction_return(9, 7),
        guidance.direction_reflection(),
        guidance.unavailable_advice(7, role='H', advice_step=8),
        guidance.correction_reconsideration('bad action', 9),
        guidance.decision_clarification('ambiguous criterion'),
        guidance.author_control_correction('invalid ref'),
        guidance.optional_route_reconsideration('declined'),
        native.CODEX_TURN_SCOPE,
        native.RESUME_INSTRUCTION,
        native.OUTPUT_REPAIR_INSTRUCTION,
        native.WORK_REPAIR_INSTRUCTION,
        native.FRAGMENT_INSTRUCTION,
        native.NEW_CONTEXT_INSTRUCTION,
        native.AUTHOR_INSTRUCTION,
        prompts.load('runtime_protocol', 'review_probe_help'),
        prompts.load('runtime_protocol', 'extract_probe_help'),
        contracts.NATIVE_TASK_INSTRUCTION,
        contracts.IMPLEMENTATION_REUSE,
        contracts.RESEARCH_MEMORY_RULE,
        contracts.MECHANISM_NAMING_RULE,
        contracts.W_STANDING_RULES,
    ]

    # Exercise all role_contract branches.
    role_jobs = [
        {'role': 'W', 'native_subagents': True},
        {'role': 'W', 'native_subagents': False},
        {'role': 'W'},
        {'role': 'W', 'engineering_repair': True, 'native_subagents': True},
        {'role': 'A'},
        {'role': 'A', 'final_only': True},
        {'role': 'A', 'formal_review': True},
        {'role': 'A', 'purpose': 'closeout'},
        {'role': 'A', 'author_correction': True},
        {'role': 'H'},
        {'role': 'H', 'purpose': 'worker_consultation'},
        {'role': 'E'},
    ]
    for job in role_jobs:
        rendered_samples.append(guidance.role_contract(job))

    # Exercise delivery_review (closed + initial/reassessment/unknown) and delivery_correction combos.
    monkeypatch.setattr(delivery_review, 'scope', lambda job: job.get('_scope'))
    monkeypatch.setattr(delivery_review, 'rework_reason', lambda job, **kwargs: job.get('_rework_reason'))
    delivery_cases = [
        ({'role': 'A', '_scope': 'delivery_review', '_rework_reason': 'closed', 'evidence_return': {'step': 2, 'corrections_used': 1}}, None),
        ({'role': 'A', '_scope': 'delivery_review', 'evidence_return': {'step': 1, 'corrections_used': 0}}, 'initial'),
        ({'role': 'A', '_scope': 'delivery_review', 'evidence_return': {'step': 1, 'corrections_used': 0}}, 'reassessment'),
        ({'role': 'A', '_scope': 'delivery_review', 'evidence_return': {'step': 1, 'corrections_used': 0}}, 'unknown'),
        ({'role': 'W', '_scope': 'delivery_correction', 'worker_delivery_owner': False, 'native_subagents': False}, None),
        ({'role': 'W', '_scope': 'delivery_correction', 'worker_delivery_owner': False, 'native_subagents': True}, None),
        ({'role': 'W', '_scope': 'delivery_correction', 'worker_delivery_owner': True, 'native_subagents': False}, None),
        ({'role': 'W', '_scope': 'delivery_correction', 'worker_delivery_owner': True, 'native_subagents': True}, None),
    ]
    for job, phase in delivery_cases:
        rendered = guidance.role_contract(job, review_phase=phase)
        assert rendered.strip()
        rendered_samples.append(rendered)

    for text in rendered_samples:
        assert '{{' not in text and '}}' not in text, f'Unresolved marker in: {text!r}'


def test_extract_probe_help_has_no_raw_template_markers():
    help_text = prompts.load('runtime_protocol', 'extract_probe_help')
    assert 'See exp help run for CLI syntax.' in help_text
    assert 'Override the default timeout with `--timeout-seconds`.' in help_text
    assert 'Do not modify original task files.' in help_text
    assert '/root/data/...' in help_text and 'private execution scratch' in help_text
    assert 'See Execution for default timeout and output bounds.' in help_text
    assert 'stdout/stderr only' not in help_text
    assert 'zero copying or hashing' in help_text
    assert 'Never repeat an uncertain run.' in help_text
    assert 'exp run --probe' not in help_text
    assert 'exp query --call-id' not in help_text
    assert '{{' not in help_text and '}}' not in help_text


def test_worker_delivery_validation_requires_individual_probes_and_runtime_tradeoffs():
    rendered = prompts.load('role_w', 'delivery_validation')
    for clause in (
        'verify each hard gate and independent graded output separately',
        'Reuse valid checks.',
        'Prioritize reproducible structural errors over random noise.',
        'invariants at admissible extremes, rescalings and boundaries',
        'Verify end-to-end claims on a representative full workload.',
        'measure end-to-end performance against the stated objective',
        'profile bottlenecks and balance speed with required accuracy',
        'Avoid over-solving tolerances.',
        'do not run a separate whole-package pre-audit before final delivery.',
    ):
        assert clause in rendered
    assert '{{' not in rendered and '}}' not in rendered
    for guidance_by_role in (guidance.ADVISORY_WORKER_FIRST, guidance.WORKER_DELIVERY_OWNER):
        worker = guidance_by_role['W']
        assert rendered in worker
        assert 'Identify hard gates, independent objectives and runtime limits early.' in worker
        assert 'Compare feasible alternatives under comparable conditions and reuse adequate evidence.' in worker
        assert 'Before dropping a direction, distinguish method failure from bugs or weak tests.' in worker
        assert 'Keep exploratory checks fast and bounded and adapt when results change the next step.' in worker
        assert 'while a material failure, an unresolved validation gap, or a credible opportunity to improve an open primary objective admits a feasible check or improvement that could change the decision.' in worker
        assert 'Once no such work remains, submit the verified candidate promptly rather than burning remaining budget on speculative detours.' in worker
        assert 'Push beyond the first working or baseline-beating candidate:' not in worker


@pytest.mark.parametrize('section', ['contract_delivery_review_open', 'contract_delivery_review_closed'])
def test_assessor_delivery_review_requires_direct_probes_and_preserves_existing_clauses(section):
    if section == 'contract_delivery_review_open':
        rendered = prompts.render('role_a', section, phase='Frozen phase.',
            return_routing=prompts.load('role_a', 'delivery_return_routing_full'))
        for clause in (
            'Check original requirements, graded outputs and hard gates on exact candidate bytes and original inputs.',
            'State uncovered scopes.',
            'Use continue_w only for one focused check',
            'use resume_research when they require new mechanisms',
            'Leave methods to W.',
            'Do not repeat unchanged returns or return solely for unused budget or irreducible uncertainty.',
            'deliver the best usable candidate with stated limitations.',
            'Choose finish only if none is responsibly deliverable',
            'unmet delivery condition, major factual conflict or disqualifying uncertainty',
        ):
            assert clause in rendered
        assert 'distinguish suspicions from confirmed findings' not in rendered
    else:
        rendered = prompts.load('role_a', section)
        for clause in (
            'The control-plane rework gate is closed. Choose only deliver or finish.',
            'Reuse verified evidence for unaffected work',
            'check affected objectives, gates and prior witnesses for regressions where permitted.',
            'Choose finish only when no retained candidate is responsibly deliverable',
            'Report achievements, shortcomings, unverified targets and limitations.',
        ):
            assert clause in rendered
        for forbidden in ('continue_w', 'resume_research', 'decision_request', 'verify it first'):
            assert forbidden not in rendered
    assert guidance.DELIVERY_CANDIDATE_COMPARISON in rendered
    assert prompts.load('role_a', 'delivery_review_strategy') in rendered
    assert '{{' not in rendered and '}}' not in rendered


def test_assessor_distinguishes_pseudo_target_success_from_material_negative_evidence():
    instruction = prompts.load('role_a', 'instruction')
    falsification = (
        'Original-data holdout or cross-validation failures, physical or residual breakdowns, '
        'cross-modal conflicts and validation leakage can falsify claims and justify return;'
    )
    guardrail = (
        'do not certify success, score, rank, pick a winner or reject a candidate using fabricated '
        'pseudo-targets or proxy benchmarks.'
    )
    assert falsification in instruction and guardrail in instruction
    assert instruction.index(falsification) < instruction.index(guardrail)
    assert 'select or reject candidates using synthetic or source-resampled' not in instruction
    for evidence in (
        "W's validation",
        'invariants on original or admissible inputs',
        'Cite deciding evidence.',
    ):
        assert evidence in instruction


def test_assessor_returns_feasible_primary_gaps_before_accepting_limitations():
    section = 'contract_delivery_review_open'
    phase = prompts.load('role_a', 'delivery_high_leverage_gaps')
    text = prompts.render('role_a', section, phase=phase,
        return_routing=prompts.load('role_a', 'delivery_return_routing_full'))
    for clause in (
        'Return material defects or high-risk gaps only when',
        'a feasible original-data check or fix within remaining permissions and time could change the decision',
        'severe unexplained errors',
        'physical or cross-modal conflicts',
        'unsupported primary claims',
        'leakage, failed holdouts',
        'discarded candidates better supported by the original objectives and evidence',
        'unchecked shortcuts or runtime at risk',
        'Bundle actionable gaps in one decision_request with the evidence and decision-changing outcome.',
    ):
        assert text.count(clause) == 1
        assert clause not in phase
    for phase_clause in (
        'Beating a baseline alone does not establish primary or runtime targets.',
        'For a pivotal assumption, test the strongest credible rival',
        'when a feasible original-data probe could change the decision.',
        'Check material risks from early stopping or narrow coverage.',
        'Use feasible decision-changing probes before citing limitations.',
        'A short probe timeout alone cannot establish a runtime violation.',
        'Apply the same standard to W and rivals.',
        'Require discriminating evidence to overturn a supported conclusion.',
    ):
        assert phase_clause in phase
    assert 'Return via an open route' not in phase
    assert 'resume_research' not in phase
    assert 'otherwise deliver' not in phase
    assert 'unquantified reproduction mismatches' not in phase
    raw = prompts.sections('role_a')[section]
    assert '{{> role_a#delivery_judgment}}' not in raw
    assert '{{return_routing}}' in raw and '{{phase}}' in raw
    assert raw.index('{{return_routing}}') < raw.index('{{phase}}')


@pytest.mark.parametrize('section', ['contract_delivery_review_open', 'contract_delivery_review_closed'])
def test_assessor_audits_full_scope_from_first_principles_and_probes_top_risks(section):
    strategy = prompts.load('role_a', 'delivery_review_strategy')
    text = (prompts.render('role_a', section, phase='Frozen phase.',
        return_routing=prompts.load('role_a', 'delivery_return_routing_full'))
        if section == 'contract_delivery_review_open' else prompts.load('role_a', section))
    assert text.count(strategy) == 1
    for clause in (
        'Check original requirements, graded outputs and hard gates on exact candidate bytes and original inputs.',
        'Cover every item required by the task.',
        'For material gaps or changed evidence, inspect relevant assumptions, logic',
        'frozen code/history (`inputs/code`, `inputs/code.git`), logs and invariants independently',
        'Where permitted, batch direct probes of material gaps',
        'including omitted cases, worst or borderline items',
        'unexplained reversals',
        'runtime claims',
        'State uncovered scopes.',
    ):
        assert clause in strategy
    assert 'exact-byte reproduction' not in strategy


def test_assessor_reassessment_reuses_evidence_and_checks_affected_work():
    text = guidance.DELIVERY_REASSESSMENT_CONVERGENCE
    assert 'If a correction was requested, verify it first.' in text
    assert 'Reuse valid evidence for unaffected work.' in text
    assert 'Recheck affected objectives, gates and prior witnesses directly where permitted.' in text
    assert 'Broaden checks when shared changes or conflicting evidence could invalidate earlier results.' in text


@pytest.mark.parametrize('section', [
    'delivery_return_routing_full',
    'delivery_return_routing_correction_only',
    'delivery_return_routing_resume_only',
])
def test_assessor_return_routing_prioritizes_primary_risk_over_hypothetical_polish(section):
    text = prompts.load('role_a', section)
    priority = prompts.load('role_a', 'delivery_return_priority')
    assert text.count(priority) == 1
    assert ('Prioritize primary-objective accuracy, generalization, physical consistency and end-to-end runtime '
        'over untriggered defensive parsing or formatting polish; never return solely for such polish.') in priority


@pytest.mark.parametrize('backend_name', ['codex', 'protocol'])
@pytest.mark.parametrize('enabled_fields', [False, True])
@pytest.mark.parametrize('phase', ['initial', 'reassessment', 'unknown'])
@pytest.mark.parametrize('remaining,used,resumes,section', [
    (900., 0, 0, 'delivery_return_routing_full'),
    (300., 0, 0, 'delivery_return_routing_correction_only'),
    (900., 1, 0, 'delivery_return_routing_resume_only'),
    (900., 0, 2, 'contract_delivery_review_closed'),
])
def test_delivery_review_contracts_and_fixed_responses_fit_frozen_byte_bounds(
        tmp_path, backend_name, enabled_fields, phase, remaining, used, resumes, section):
    assert guidance.MAX_BYTES == contracts.MAX_FIXED_RESPONSE_BYTES == 12288
    job = dict(step=3, role='A', handoff_protocol=contracts.HANDOFF_PROTOCOL, research_strategy_version=3,
        advisory_scope_version=1, formal_review_version=1, native_role_instruction=guidance.ADVISORY_WORKER_FIRST['A'],
        evidence_return=delivery_review.make('delivery_review', 2, used),
        delivery_review_state=dict(version=1, lineage_known=True, resume_research_used=resumes,
            max_resume_research=2, window=dict(seconds_remaining=remaining,
                total_seconds=3600., rework_seconds=600.)))
    if enabled_fields:
        job['scientific_response_fields'] = contracts.response_fields(job, {})
    rendered = job['role_purpose_instruction'] = guidance.role_contract(job, review_phase=phase)
    expected = prompts.load('role_a', section)
    if section == 'contract_delivery_review_closed':
        expected_phase = None
        assert rendered == expected
    else:
        expected_phase = (guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE if phase == 'unknown'
            else guidance.DELIVERY_REASSESSMENT_CONVERGENCE if phase == 'reassessment' or used
            else guidance.DELIVERY_HIGH_LEVERAGE_GAPS)
        assert rendered == prompts.render('role_a', 'contract_delivery_review_open',
            phase=expected_phase, return_routing=expected)
    for advice in (guidance.DELIVERY_HIGH_LEVERAGE_GAPS,
            guidance.DELIVERY_REASSESSMENT_CONVERGENCE, guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE):
        assert rendered.count(advice) == (advice == expected_phase)
    assert prompts.load('role_a', 'delivery_review_strategy') in rendered
    assert guidance.DELIVERY_CANDIDATE_COMPARISON in rendered
    assert '{{' not in rendered and '}}' not in rendered
    response = contracts.response_instructions(job)
    assert response['role_contract'] == rendered
    backend = backends.selected(dict(native_backend=backend_name,
        native_launcher_argv=['codex' if backend_name == 'codex' else 'independent'],
        native_options={} if backend_name == 'codex' else None),
        schema_transport='prompt' if backend_name == 'codex' else None)
    intent = dict(output_repair=OutputRepairRequired('candidate_recommendation_missing', '').request())
    fixed_size, _, _, _ = rendered_contract(tmp_path, job, response, intent, backend, remaining={},
        final_return=False, budget_status=dict(shared_seconds_remaining=None, shared_observed_tokens_remaining=None),
        execution_interface=None, managed_command=None)
    assert fixed_size + 512 <= contracts.MAX_FIXED_RESPONSE_BYTES - 400
    probe_size, _, _, _ = rendered_contract(tmp_path, job, response, {}, backend, remaining={},
        final_return=False, budget_status=dict(shared_seconds_remaining=None, shared_observed_tokens_remaining=None),
        execution_interface=dict(reviewer_probe_only=True, capabilities=dict(query=True),
            result_protocol='local-result-v1', executor='local_execution:command'),
        managed_command=['exp'])
    assert probe_size <= contracts.MAX_FIXED_RESPONSE_BYTES - 400


@pytest.mark.parametrize('phase', ['initial', 'reassessment', 'unknown'])
@pytest.mark.parametrize('remaining,used,stateful,section', [
    (300., 0, True, 'delivery_return_routing_correction_only'),
    (600., 0, True, 'delivery_return_routing_full'),
    (600., 1, True, 'delivery_return_routing_resume_only'),
    (900., 0, False, 'delivery_return_routing_full'),
    (900., 1, False, 'delivery_return_routing_resume_only'),
])
def test_delivery_review_contract_selects_available_return_routing(phase, remaining, used, stateful, section):
    job = dict(step=3, role='A', evidence_return=delivery_review.make('delivery_review', 2, used))
    if stateful:
        job['delivery_review_state'] = dict(version=1, lineage_known=True, resume_research_used=0,
            max_resume_research=2, window=dict(seconds_remaining=remaining,
                total_seconds=3600., rework_seconds=600.))
    expected_phase = (guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE if phase == 'unknown'
        else guidance.DELIVERY_REASSESSMENT_CONVERGENCE if phase == 'reassessment' or used
        else guidance.DELIVERY_HIGH_LEVERAGE_GAPS)
    rendered = guidance.role_contract(job, review_phase=phase)
    assert rendered == prompts.render('role_a', 'contract_delivery_review_open',
        phase=expected_phase, return_routing=prompts.load('role_a', section))
    assert '{{' not in rendered and '}}' not in rendered
    if section == 'delivery_return_routing_correction_only':
        assert 'Full resume_research is closed.' in rendered
        assert rendered.count('resume_research') == 1
        assert 'use resume_research when' not in rendered
        assert 'under resume_research' not in rendered
    elif section == 'delivery_return_routing_resume_only':
        assert 'do not request continue_w' in rendered
        assert 'Use continue_w only' not in rendered
        assert 'restrict continue_w decision_request' not in rendered
        assert 'use resume_research for any remaining returnable gap' in rendered
        assert 'focused checks, small patches, missing registration' in rendered
    else:
        assert 'Use continue_w only' in rendered and 'use resume_research when' in rendered


def test_generic_templates_are_executor_neutral():
    for name in EXPECTED_TEMPLATES:
        for section, text in prompts.sections(name).items():
            assert 'container' not in text.lower(), f'{name}#{section}'


@pytest.mark.parametrize('section',['contract_protected_closeout','contract_closeout'])
def test_closeout_contracts_require_full_candidate_result_evidence(section):
    text=prompts.load('role_a',section)
    requirement=prompts.load('role_a','closeout_result_evidence')
    assert text.count(requirement)==1
    assert "each candidate's retained `result.json`" in text
    assert "inspect every eligible candidate's `result_path`" in text
    assert 'full multi-metric results, constraint/safety outcomes and validation scope' in text
    assert ('do not select solely from a bare `metric` in `delivery-candidates.json` '
        'while unread `result_path` records exist.') in text


def test_delivery_guidance_uses_the_same_evidence_standard_for_a_and_w():
    comparison = guidance.DELIVERY_CANDIDATE_COMPARISON
    assert 'fallback or pre-return candidate intact for comparison' in comparison
    assert 'every eligible candidate and competing interpretation on equal footing' in comparison
    assert 'registration order confers no scientific preference' in comparison
    assert 'Justify any tradeoff from evidence' in comparison
    for role_guidance in (guidance.ADVISORY_WORKER_FIRST, guidance.WORKER_DELIVERY_OWNER):
        worker = role_guidance['W'].lower()
        assert 'all eligible candidates and competing interpretations' in worker
        assert 'on equal footing' in worker
        assert 'registration order gives a fallback no scientific preference' in worker
        assert 'justify any tradeoff from evidence' in worker
        assert 'replace your fallback only' not in worker
        assert 'otherwise' not in worker
        assert 'complete candidate meets delivery requirements, run public checks and register it if eligible' in worker
        assert 'preserve it while exploring improvements' in worker
        assert 'never register incomplete work' in worker


@pytest.mark.parametrize('role_guidance,review_enabled', [
    (guidance.ADVISORY_WORKER_FIRST, True),
    (guidance.WORKER_DELIVERY_OWNER, True),
    (guidance.ADVISORY_WORKER_FIRST_NO_REVIEW, False),
    (guidance.WORKER_DELIVERY_OWNER_NO_REVIEW, False),
])
def test_worker_consultation_is_stall_conditioned_and_avoids_whole_package_pre_audit(role_guidance, review_enabled):
    worker = role_guidance['W']
    assert 'When rival mechanisms could change a primary outcome' in worker
    assert 'a cross-regime or cross-modal anomaly dominates' in worker
    assert 'refinement stops yielding useful evidence' in worker
    assert 'run a discriminating test, switch to a promising method family' in worker
    assert 'consult H via `revise_h` with observations and constraints' in worker
    assert ('ask an independent reviewer (A) for scoped critique' in worker) == review_enabled
    assert 'Ask E for large extractions when cheaper' in worker
    if review_enabled:
        assert 'Reserve consultation for a decision-changing question or check' in worker
        assert 'do not run a separate whole-package pre-audit before final delivery' in worker
    else:
        assert 'Reserve H/E consultation for a decision-changing' in worker
        assert 'independent reviewer (A)' not in worker
    assert 'leave time for independent pre-delivery review' not in worker


def test_role_guidance_headroom():
    for role_guidance in (
        guidance.ADVISORY_WORKER_FIRST,
        guidance.WORKER_DELIVERY_OWNER,
        guidance.ADVISORY_WORKER_FIRST_NO_REVIEW,
        guidance.WORKER_DELIVERY_OWNER_NO_REVIEW,
    ):
        checked = guidance.policy(role_guidance)
        assert sum(len(text.encode('utf-8')) for text in checked.values()) <= guidance.MAX_BYTES - 1024
    no_review_owner = guidance.WORKER_DELIVERY_OWNER_NO_REVIEW['W']
    assert 'or A for a critique' not in no_review_owner
    assert 'Ask A for scoped critique' not in no_review_owner
    assert 'independent reviewer (A)' not in no_review_owner
    assert 'final A' not in no_review_owner
    assert 'revise_h' in no_review_owner and 'Ask E for large extractions' in no_review_owner


def test_worker_delivery_checks_are_scoped_to_the_primary_objectives():
    checks = next(clause for clause in prompts.load('role_w', 'delivery_validation').split('. ')
        if clause.startswith('Where relevant'))
    assert all(check in checks for check in ('generalization', 'worst slices',
        'borderline items', 'recall', 'admissible extremes, rescalings and boundaries'))
    runtime = next(clause for clause in prompts.load('role_w', 'delivery_validation').split('. ')
        if clause.startswith('Where runtime matters'))
    assert 'against the stated objective' in runtime
    for guidance_by_role in (guidance.ADVISORY_WORKER_FIRST, guidance.WORKER_DELIVERY_OWNER):
        worker = guidance_by_role['W']
        assert checks in worker and runtime in worker
        assert 'Follow the current role_contract. In ordinary research' in worker
        assert 'Open originals when details could change a decision.' in worker
        assert 'Agreement under shared assumptions cannot validate those assumptions.' in worker
        assert 'For unobserved truth or extrapolation, consider cross-modal checks or synthetic recovery' in worker
        assert 'Reconcile unknown calls via original handles without resubmitting.' in worker


def test_empty_delivery_catalogue_routes_incomplete_work_to_resume_research_before_finish():
    text = prompts.load('role_a', 'empty_delivery_catalogue')
    assert text == guidance.EMPTY_DELIVERY_CATALOGUE
    for clause in (
        'If only declaration is missing, ask W to register exact retained bytes in a permitted packaging-only call',
        'If no usable deliverable exists yet because primary work is incomplete and resume_research is open '
        'with remaining budget to plausibly finish or materially advance it, return via resume_research '
        'with the exact remaining gaps rather than choosing finish prematurely.',
        'Choose finish only when nothing is responsibly deliverable and no feasible completion or registration route remains.',
    ):
        assert clause in text
    assert 'container' not in text.lower()


def test_extractor_guidance_requires_scope_coverage_check_and_source_reinspection():
    text = prompts.load('role_e', 'instruction')
    assert 'Verify coverage against the requested scope' in text
    assert 'record which pages, sections, or objects were checked' in text
    assert 'go back to the original source (including visual inspection where needed) for low-text or missed items' in text
    assert 'any remaining unreadable, truncated, or lossy/single-pass range' in text


def test_worker_guidance_requires_public_metric_margins_worst_slice_and_full_workload_route_comparison():
    for guidance_by_role in (
        guidance.ADVISORY_WORKER_FIRST,
        guidance.WORKER_DELIVERY_OWNER,
        guidance.ADVISORY_WORKER_FIRST_NO_REVIEW,
        guidance.WORKER_DELIVERY_OWNER_NO_REVIEW,
    ):
        worker = guidance_by_role['W']
        assert 'For a large runtime gap, compare a distinct approach early on a representative full workload.' in worker
        assert worker.count('retaining target, measured value, margin, and worst slice') == 1
        assert worker.count('publicly reproducible primary metrics') == 1


def test_pyproject_packages_markdown_prompt_data():
    data = tomllib.loads((REPO_ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    package_data = data['tool']['setuptools']['package-data']
    assert '*.md' in package_data['scidiscovery.research_loop.prompts']


@pytest.mark.parametrize('delivery_owner', [False, True])
@pytest.mark.parametrize('empty_history', [False, True])
def test_first_worker_omits_input_selector_and_names_deliverable_in_scientific_result(delivery_owner, empty_history):
    job=dict(role='W',step=1,worker_delivery_owner=delivery_owner,
        implementation_options=[],implementation_options_omitted_count=0,
        selected_inputs=[],material_refs=[])
    if empty_history:
        job['history']=dict(prefix=dict(count=0),view=dict(node_count=0,
            implementation_options=[],implementation_options_omitted_count=0))
    response=contracts.response_instructions(job)
    stage=response['stage_response']
    assert 'implementation_selection' not in stage
    assert 'implementation_reuse' not in response
    assert 'implementation_navigation' not in response
    assert 'candidate and intended use in scientific_result' in stage
    assert contracts.RESEARCH_MEMORY_RULE in stage
    assert 'consultation_question' in stage


@pytest.mark.parametrize('frozen_inputs', [
    dict(implementation_options=[dict(id='W001-I001')]),
    dict(implementation_options_omitted_count=3),
    dict(history=dict(view=dict(implementation_options=[dict(id='W001-I001')]))),
    dict(history=dict(view=dict(implementation_options=[],implementation_options_omitted_count=3,
        indexes=dict(nodes='inputs/history/nodes/001/index.json')))),
    dict(selected_inputs=[dict(label='Retained input')]),
    dict(material_refs=[dict(list_ref=dict(path='retained-materials.json'),ids=['material-1'])]),
    # Direct options can be empty while an older exact implementation remains
    # addressable through the frozen prefix, outside the compact preview.
    dict(history=dict(prefix=dict(count=3),view=dict(node_count=3,implementation_options=[]))),
    dict(history=dict(view=dict(node_count=3,implementation_options=[]))),
    dict(history=dict(nodes=[dict(step=1)],view=dict(implementation_options=[]))),
])
def test_worker_with_frozen_history_distinguishes_input_selection_from_new_deliverable(frozen_inputs):
    import copy
    job=dict(role='W',step=4,**frozen_inputs)
    original=copy.deepcopy(job)
    response=contracts.response_instructions(job)
    stage=response['stage_response']
    assert contracts.W_IMPLEMENTATION_REUSE in stage
    assert 'selects only frozen prior input implementations' in stage
    assert 'Omission keeps resolved inputs' in stage
    assert contracts.IMPLEMENTATION_REUSE in stage
    assert 'Name newly registered deliverables in scientific_result, never in implementation_selection' in stage
    assert job==original


def test_worker_input_selection_prompt_change_preserves_correction_and_consultation_contracts():
    correction=dict(role='W',step=3,evidence_return=delivery_review.make('delivery_correction',2,1))
    stage=contracts.response_instructions(correction)['stage_response']
    assert stage.endswith(contracts.IMPLEMENTATION_REUSE)
    assert 'leave search_plan null or omitted' in stage
    assert contracts.W_IMPLEMENTATION_REUSE not in stage
    for role in ('H','A','E'):
        response=contracts.response_instructions(dict(role=role,purpose='worker_consultation'))
        assert 'carry forward unchanged' in response['implementation_reuse']
        assert 'cannot clear or replace those inputs' in response['implementation_reuse']
    for role in ('H','E'):
        response=contracts.response_instructions(dict(role=role))
        assert response['implementation_reuse']==contracts.IMPLEMENTATION_REUSE
