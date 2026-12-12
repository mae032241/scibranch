"""Tests for Markdown prompt templates and the importlib.resources loader."""
from __future__ import annotations

from importlib import resources
from pathlib import Path
import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib

from scidiscovery.research_loop import backends, contracts, delivery_review, guidance, prompts
from scidiscovery.research_loop.output_repair import OutputRepairRequired
from test_result_schema import rendered_contract

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_template_names_and_markdown_hygiene():
    names = prompts.template_names()
    assert names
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
            slots = {key: key for key in prompts._SLOT_RE.findall(resolved)}
            rendered = prompts.render(name, section, **slots)
            assert rendered.strip() and '{{' not in rendered and '}}' not in rendered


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


def test_rendered_prompts_have_no_unresolved_markers():
    req = {'question': 'Does X hold?', 'change_criterion': 'Metric > 0.9'}
    rendered_samples = [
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

    # Exercise all delivery-correction owner/subagent combinations.
    for owner in (False, True):
        for subagents in (False, True):
            job = dict(role='W', step=3, evidence_return=delivery_review.make('delivery_correction', 2, 1),
                worker_delivery_owner=owner, native_subagents=subagents)
            rendered = guidance.role_contract(job)
            assert rendered.strip()
            rendered_samples.append(rendered)

    for text in rendered_samples:
        assert '{{' not in text and '}}' not in text, f'Unresolved marker in: {text!r}'


@pytest.mark.parametrize('delivery_owner,review_enabled,role_guidance,section,background', [
    (False, True, guidance.ADVISORY_WORKER_FIRST, 'instruction', 'background'),
    (True, True, guidance.WORKER_DELIVERY_OWNER, 'delivery_owner_instruction', 'worker_delivery_owner_background'),
    (False, False, guidance.ADVISORY_WORKER_FIRST_NO_REVIEW, 'instruction_no_review', 'background_no_review'),
    (True, False, guidance.WORKER_DELIVERY_OWNER_NO_REVIEW, 'delivery_owner_no_review_instruction', 'worker_delivery_owner_no_review_background'),
])
def test_worker_guidance_composes_role_and_review_boundaries(
        delivery_owner, review_enabled, role_guidance, section, background):
    worker = guidance.role_instruction(dict(role='W', worker_delivery_owner=delivery_owner,
        worker_review_consultation=review_enabled))
    assert worker == role_guidance['W'] == prompts.load('role_w', section)
    assert guidance.is_builtin_worker_instruction(worker)
    suffix = '' if review_enabled else '_no_review'
    for template, included in (
        ('shared', background),
        ('shared', 'background_scope'),
        ('role_w', 'research_guidance_lead'),
        ('role_w', 'research_guidance_tail'),
        ('role_w', 'stall_breakout_core'),
        ('role_w', 'research_consultation_advice' + suffix),
        ('role_w', 'delivery_validation_core'),
        ('role_w', 'delivery_validation' + suffix),
        ('role_w', ('delivery_owner_handoff' if delivery_owner else 'delivery_control') + suffix),
        ('role_w', 'delivery_keep_working'),
        ('role_w', 'delivery_candidate_comparison'),
    ):
        assert worker.count(prompts.load(template, included)) == 1, included
    other_suffix = '_no_review' if review_enabled else ''
    for excluded in ('research_consultation_advice', 'delivery_validation'):
        assert prompts.load('role_w', excluded + other_suffix) not in worker
    other_delivery = ('delivery_control' if delivery_owner else 'delivery_owner_handoff') + suffix
    assert prompts.load('role_w', other_delivery) not in worker
    for role in ('H', 'A', 'E'):
        assert role_guidance[role] == guidance.ADVISORY_WORKER_FIRST[role]
        assert guidance.role_instruction(dict(role=role, worker_delivery_owner=delivery_owner,
            worker_review_consultation=review_enabled)) == role_guidance[role]


@pytest.mark.parametrize('section', ['contract_delivery_review_open', 'contract_delivery_review_closed'])
def test_assessor_delivery_review_includes_shared_sections_once(section):
    if section == 'contract_delivery_review_open':
        rendered = prompts.render('role_a', section, phase='PHASE_SENTINEL',
            return_routing=prompts.load('role_a', 'delivery_return_routing_full'))
    else:
        rendered = prompts.load('role_a', section)
    for included in ('delivery_review_strategy', 'delivery_candidate_comparison'):
        assert rendered.count(prompts.load('role_a', included)) == 1
    assert '{{' not in rendered and '}}' not in rendered


def test_assessor_delivery_review_propagates_phase_and_routing_once():
    rendered = prompts.render('role_a', 'contract_delivery_review_open',
        phase='PHASE_SENTINEL', return_routing='ROUTING_SENTINEL')
    assert rendered.count('PHASE_SENTINEL') == 1
    assert rendered.count('ROUTING_SENTINEL') == 1


@pytest.mark.parametrize('section', [
    'delivery_return_routing_full',
    'delivery_return_routing_correction_only',
    'delivery_return_routing_resume_only',
])
def test_assessor_return_routing_includes_shared_priority_once(section):
    text = prompts.load('role_a', section)
    assert text.count(prompts.load('role_a', 'delivery_return_priority')) == 1


@pytest.mark.parametrize('backend_name', ['codex', 'protocol'])
@pytest.mark.parametrize('enabled_fields', [False, True])
@pytest.mark.parametrize('phase', ['initial', 'reassessment', 'unknown'])
@pytest.mark.parametrize('remaining,used,resumes', [
    (900., 0, 0),
    (300., 0, 0),
    (900., 1, 0),
    (900., 0, 2),
])
def test_delivery_review_contracts_and_fixed_responses_fit_frozen_byte_bounds(
        tmp_path, backend_name, enabled_fields, phase, remaining, used, resumes):
    job = dict(step=3, role='A', handoff_protocol=contracts.HANDOFF_PROTOCOL,
        formal_review_version=1, native_role_instruction=guidance.ADVISORY_WORKER_FIRST['A'],
        evidence_return=delivery_review.make('delivery_review', 2, used),
        delivery_review_state=dict(version=1, lineage_known=True, resume_research_used=resumes,
            max_resume_research=2, window=dict(seconds_remaining=remaining,
                total_seconds=3600., rework_seconds=600.)))
    if enabled_fields:
        job['scientific_response_fields'] = contracts.response_fields(job, {})
    rendered = job['role_purpose_instruction'] = guidance.role_contract(job, review_phase=phase)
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
@pytest.mark.parametrize('remaining,used,stateful,resumes,section', [
    (300., 0, True, 0, 'delivery_return_routing_correction_only'),
    (600., 0, True, 0, 'delivery_return_routing_full'),
    (600., 1, True, 0, 'delivery_return_routing_resume_only'),
    (900., 0, False, 0, 'delivery_return_routing_full'),
    (900., 1, False, 0, 'delivery_return_routing_resume_only'),
    (900., 0, True, 2, 'contract_delivery_review_closed'),
])
def test_delivery_review_contract_selects_available_return_routing(phase, remaining, used, stateful, resumes, section):
    job = dict(step=3, role='A', evidence_return=delivery_review.make('delivery_review', 2, used))
    if stateful:
        job['delivery_review_state'] = dict(version=1, lineage_known=True, resume_research_used=resumes,
            max_resume_research=2, window=dict(seconds_remaining=remaining,
                total_seconds=3600., rework_seconds=600.))
    rendered = guidance.role_contract(job, review_phase=phase)
    expected_actions = {'deliver', 'finish'}
    if section == 'contract_delivery_review_closed':
        expected_phase = None
        assert rendered == prompts.load('role_a', section)
        for action in ('continue_w', 'resume_research', 'decision_request'):
            assert action not in rendered
    else:
        expected_phase = (guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE if phase == 'unknown'
            else guidance.DELIVERY_REASSESSMENT_CONVERGENCE if phase == 'reassessment' or used
            else guidance.DELIVERY_HIGH_LEVERAGE_GAPS)
        assert rendered == prompts.render('role_a', 'contract_delivery_review_open',
            phase=expected_phase, return_routing=prompts.load('role_a', section))
        if section != 'delivery_return_routing_correction_only':
            expected_actions.add('resume_research')
        if section != 'delivery_return_routing_resume_only':
            expected_actions.add('continue_w')
        if section == 'delivery_return_routing_correction_only':
            # Only the selected route may discuss the unavailable action.
            assert 'resume_research' not in rendered.replace(prompts.load('role_a', section), '')
        for routing in ('delivery_return_routing_full', 'delivery_return_routing_correction_only',
                'delivery_return_routing_resume_only'):
            assert rendered.count(prompts.load('role_a', routing)) == (routing == section)
    for advice in (guidance.DELIVERY_HIGH_LEVERAGE_GAPS,
            guidance.DELIVERY_REASSESSMENT_CONVERGENCE, guidance.DELIVERY_REVIEW_CURRENT_EVIDENCE):
        assert rendered.count(advice) == (advice == expected_phase)
    schema = contracts.result_schema('A', **contracts.response_options(job))
    assert set(schema['properties']['next_action']['enum']) == expected_actions


@pytest.mark.parametrize('section', ['contract_protected_closeout', 'contract_closeout'])
def test_closeout_contracts_require_full_candidate_result_evidence(section):
    text = prompts.load('role_a', section)
    for included in ('closeout_result_evidence', 'delivery_judgment', 'delivery_candidate_comparison'):
        assert text.count(prompts.load('role_a', included)) == 1


def test_role_guidance_headroom():
    for role_guidance in (
        guidance.ADVISORY_WORKER_FIRST,
        guidance.WORKER_DELIVERY_OWNER,
        guidance.ADVISORY_WORKER_FIRST_NO_REVIEW,
        guidance.WORKER_DELIVERY_OWNER_NO_REVIEW,
    ):
        checked = guidance.policy(role_guidance)
        assert sum(len(text.encode('utf-8')) for text in checked.values()) <= guidance.MAX_BYTES - 1024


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
    schema = contracts.result_schema('W', **contracts.response_options(job))
    assert 'scientific_result' in schema['required']
    assert contracts.RESEARCH_MEMORY_RULE in stage
    assert 'consultation_question' in schema['properties']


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
    assert stage.count(contracts.W_IMPLEMENTATION_REUSE) == 1
    assert stage.count(contracts.IMPLEMENTATION_REUSE) == 1
    assert job==original


def test_worker_input_selection_prompt_change_preserves_correction_and_consultation_contracts():
    correction=dict(role='W',step=3,evidence_return=delivery_review.make('delivery_correction',2,1))
    stage=contracts.response_instructions(correction)['stage_response']
    assert stage.endswith(contracts.IMPLEMENTATION_REUSE)
    schema = contracts.result_schema('W', **contracts.response_options(correction))
    assert schema['properties']['search_plan'] == {'type': 'null'}
    assert set(schema['properties']['stage_intent']['enum']) == {'continue', 'handoff', 'decision'}
    assert contracts.W_IMPLEMENTATION_REUSE not in stage
    consultation_reuse = {
        contracts.response_instructions(dict(role=role,purpose='worker_consultation'))['implementation_reuse']
        for role in ('H', 'A', 'E')
    }
    assert len(consultation_reuse) == 1
    assert contracts.IMPLEMENTATION_REUSE not in consultation_reuse
    for role in ('H','E'):
        response=contracts.response_instructions(dict(role=role))
        assert response['implementation_reuse']==contracts.IMPLEMENTATION_REUSE
