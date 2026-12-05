"""Tests for Markdown prompt templates and the importlib.resources loader."""
from __future__ import annotations

from importlib import resources
import hashlib
from pathlib import Path
import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib

from scidiscovery.research_loop import contracts, delivery_review, guidance, native, prompts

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
        'Audit each independent graded output and gate separately so a strong result cannot mask a weak or unverified gate.',
        'While substantial budget remains, inspect individual worst-residual or borderline samples/regimes—not just aggregate metrics—and test rival physical or statistical assumptions on any outlier before calling the work ready.',
        'Where applicable to the original primary objectives, prioritize decision-changing checks',
        'run randomized and adversarial stress tests of invariants and constraints across admissible inputs',
        'When runtime or throughput matters, profile full-workload runtime bottlenecks and tail-versus-median anomalies against the algorithmic or hardware cost floor.',
        'Where both accuracy and speed are graded, verify the end-to-end runtime target directly and tune accuracy-versus-runtime tradeoffs rather than over-solving tolerances at the expense of wall time.',
        'do not run a separate whole-package pre-audit before final delivery.',
    ):
        assert clause in rendered
    assert '{{' not in rendered and '}}' not in rendered
    for guidance_by_role in (guidance.ADVISORY_WORKER_FIRST, guidance.WORKER_DELIVERY_OWNER):
        assert rendered in guidance_by_role['W']


@pytest.mark.parametrize('section', ['contract_delivery_review_open', 'contract_delivery_review_closed'])
def test_assessor_delivery_review_requires_direct_probes_and_preserves_existing_clauses(section):
    if section == 'contract_delivery_review_open':
        rendered = prompts.render('role_a', section, phase='Frozen phase.',
            return_routing=prompts.load('role_a', 'delivery_return_routing_full'))
        addition = (" While remaining review time permits, do not skip direct probes on a worst-case/borderline "
            "individual item or a stated runtime target merely because W's prose calls it supported or unidentifiable.")
        assert 'state uncovered scopes explicitly.' + addition in rendered
        for clause in (
            "Review the exact candidate comprehensively and independently of W's framing",
            'using direct checks on original inputs, exact code, physical or cross-modal invariants and real runtime where permitted.',
            'prioritize highest-risk gates and worst slices with cost-proportional stratified sampling',
            'Separate confirmed findings from suspicions.',
            'Use continue_w only for a bounded single-check verification',
            'use resume_research when closing a defect requires new mechanisms',
            'without prescribing specific algorithms, model families or implementation routes',
            'Blocked gaps, irreducible hidden-truth uncertainty or unused budget alone do not warrant reopening',
            'State uncovered scopes, limitations and why no feasible work remains.',
        ):
            assert clause in rendered
        # All original open-review bytes remain unchanged around the exact addition.
        assert rendered.count(addition) == 1
        original = rendered.replace(addition, '')
        assert hashlib.sha256(original.encode('utf-8')).hexdigest() == (
            '25e45f9eb47a04acc5feaf57435d0a94551f2d136eb8a7f8593d0b5448155edf')
    else:
        rendered = prompts.load('role_a', section)
        for clause in (
            'The control-plane rework gate is closed. Choose only deliver or finish;',
            'do not return work, request a correction or start another research round.',
            'Directly verify every independent requirement, gate and enumerable real-data item or boundary lacking independent verification on the exact candidate bytes',
            'rather than relying on static inspection alone; do not skip direct probes on worst-case/borderline items or stated runtime targets while review time permits;',
            'preserve prior verified results on unchanged bytes',
            're-verify all primary objectives, gates and prior witnesses for regressions where permitted.',
            'Report achievements, shortcomings, unverified targets and limitations.',
        ):
            assert clause in rendered
    assert guidance.DELIVERY_CANDIDATE_COMPARISON in rendered
    assert '{{' not in rendered and '}}' not in rendered


@pytest.mark.parametrize('remaining,used,stateful,section', [
    (300., 0, True, 'delivery_return_routing_correction_only'),
    (600., 0, True, 'delivery_return_routing_full'),
    (600., 1, True, 'delivery_return_routing_resume_only'),
    (900., 0, False, 'delivery_return_routing_full'),
    (900., 1, False, 'delivery_return_routing_resume_only'),
])
def test_delivery_review_contract_selects_available_return_routing(remaining, used, stateful, section):
    job = dict(step=3, role='A', evidence_return=delivery_review.make('delivery_review', 2, used))
    if stateful:
        job['delivery_review_state'] = dict(version=1, lineage_known=True, resume_research_used=0,
            max_resume_research=2, window=dict(seconds_remaining=remaining,
                total_seconds=3600., rework_seconds=600.))
    rendered = guidance.role_contract(job, review_phase='unknown')
    assert rendered == prompts.render('role_a', 'contract_delivery_review_open',
        phase=guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE, return_routing=prompts.load('role_a', section))
    assert '{{' not in rendered and '}}' not in rendered
    if section == 'delivery_return_routing_correction_only':
        assert 'Full resume_research is closed' in rendered
        assert 'use resume_research when' not in rendered
        assert 'under resume_research' not in rendered
    elif section == 'delivery_return_routing_resume_only':
        assert 'do not request continue_w' in rendered
        assert 'Use continue_w only' not in rendered
        assert 'restrict continue_w decision_request' not in rendered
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
        assert 'register one complete fallback' in worker


def test_worker_consultation_is_stall_conditioned_and_avoids_whole_package_pre_audit():
    for role_guidance in (guidance.ADVISORY_WORKER_FIRST, guidance.WORKER_DELIVERY_OWNER):
        worker = role_guidance['W']
        assert 'When repeated consecutive calls under the same mechanism stop producing new discriminating evidence or stop narrowing the primary gap' in worker
        assert 'consider consulting an independent reviewer (A) for critique or H for a competing mechanism' in worker
        assert 'concrete scientific question or independent evidence check that can change the decision' in worker
        assert 'do not run a separate whole-package pre-audit before final delivery' in worker
        assert 'leave time for independent pre-delivery review' not in worker


def test_role_guidance_headroom():
    for role_guidance in (guidance.ADVISORY_WORKER_FIRST, guidance.WORKER_DELIVERY_OWNER):
        checked = guidance.policy(role_guidance)
        assert sum(len(text.encode('utf-8')) for text in checked.values()) <= guidance.MAX_BYTES - 1024


def test_worker_delivery_checks_are_scoped_to_the_primary_objectives():
    checks = next(clause for clause in prompts.load('role_w', 'delivery_validation').split('. ')
        if clause.startswith('Where applicable to the original primary objectives'))
    assert checks.startswith('Where applicable to the original primary objectives, prioritize decision-changing checks')
    assert all(check in checks for check in ('holdout and worst-slice generalization',
        'borderline ambiguities', 'single-pass recall', 'full-workload reproducibility', 'within permissions'))
    for guidance_by_role in (guidance.ADVISORY_WORKER_FIRST, guidance.WORKER_DELIVERY_OWNER):
        assert checks in guidance_by_role['W']


def test_pyproject_packages_markdown_prompt_data():
    data = tomllib.loads((REPO_ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    package_data = data['tool']['setuptools']['package-data']
    assert '*.md' in package_data['scidiscovery.research_loop.prompts']
