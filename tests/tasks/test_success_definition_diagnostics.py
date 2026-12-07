import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from loom.tasks.acceptance import AcceptanceBlocked
from loom.tasks.acceptance_protocols import draft_protocol
from loom.tasks.assembly import TaskAssembly
from loom.tasks.request import TaskRequest
from loom.tasks.runner import make_task_context
from loom.tasks.success_contract import DefinitionError, intent_record, review_protocol, validate_review
from loom.tasks.workspace_probe import digest
from tests.acceptance_fakes import method, requirement, response
from tests.tasks.test_acceptance import Judge, Sink, prepare, setup_gate


def five_requirements(intent):
    return dict(requirements=[requirement(intent['sources'][0], f'R{i}') for i in range(1, 6)],
                methods=[{**method('M1'), 'requirement_ids': [f'R{i}' for i in range(1, 6)]}],
                excluded=[], blockers=[], method_notes=[], probe_paths=[])


def test_draft_reports_bad_sources_missing_coverage_and_unavailable_tools_together(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    gate = assembly.acceptance
    value = five_requirements(gate.intent)
    value['requirements'][0]['origin']['refs'] = ['user:objective: "quoted text"']
    value['methods'][0]['requirement_ids'].remove('R5')
    value['methods'][0]['required_tools'] = ['invented_runner']
    before = deepcopy(value)
    with pytest.raises(DefinitionError) as caught:
        gate.validate_draft(value)
    errors = {i['path']: i['message'] for i in caught.value.issues}
    assert 'exact source IDs' in errors['/requirements/0/origin/refs']
    assert "['R5']" in errors['/methods']
    assert 'invented_runner' in errors['/methods/0/required_tools']
    assert 'frozen' not in str(caught.value)
    assert value == before and gate.data['contract'] is None


def test_one_correction_receives_both_source_and_coverage_diagnostics(tmp_path):
    judge = Judge()
    definitions = []
    def transform(prompt, payload, value):
        if not prompt.startswith('Define the minimum'):
            return value
        definitions.append(payload)
        value = five_requirements(payload['intent'])
        if len(definitions) == 1:
            value['requirements'][0]['origin']['refs'] = ['scope: copied prose']
            value['methods'][0]['requirement_ids'].remove('R5')
        return value
    judge.transform = transform
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    assert len(definitions) == 2
    issues = definitions[1]['repair']['issues']
    assert any(i['path'] == '/requirements/0/origin/refs' and 'exact source IDs' in i['message'] for i in issues)
    assert any(i['path'] == '/methods' and 'R5' in i['message'] for i in issues)
    gate = assembly.acceptance
    assert gate.data['lifecycle'] == 'frozen'
    assert [r['id'] for r in gate.data['contract']['requirements']] == [f'R{i}' for i in range(1, 6)]
    assert gate.data['plan']['methods'][0]['requirement_ids'] == [f'R{i}' for i in range(1, 6)]
    assert len(judge.calls) == 3  # Two drafts, then independent review.


def test_definition_schema_names_only_actual_sources_and_evidence_tools(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    schema = draft_protocol(assembly).schema
    assert 'uniqueItems' not in schema['properties']['requirements']['items']['properties']['origin']['properties']['refs']
    validator = Draft202012Validator(schema)
    value = five_requirements(assembly.acceptance.intent)
    assert not list(validator.iter_errors(value))
    value['requirements'][0]['origin']['quotes'] = ['Translated or generated instruction']
    assert list(validator.iter_errors(value))
    value['requirements'][0]['origin']['quotes'] = [assembly.acceptance.intent['sources'][0]['text']]
    value['requirements'][0]['origin']['refs'] = ['scope']
    assert list(validator.iter_errors(value))
    value['requirements'][0]['origin']['refs'] = ['user:objective']
    value['methods'][0]['required_tools'] = ['finish']
    assert list(validator.iter_errors(value))  # A control tool cannot provide evidence.
    value['methods'][0]['required_tools'] = ['invented_runner']
    assert list(validator.iter_errors(value))


def test_protocol_failure_does_not_consume_semantic_calibration_rounds_or_repeat_calls(tmp_path):
    judge = Judge()
    def omit_mapping(prompt, payload, value):
        if prompt.startswith('Define the minimum'):
            value = five_requirements(payload['intent'])
            value['methods'][0]['requirement_ids'].remove('R5')
        return value
    judge.transform = omit_mapping
    assembly, context, runtime = setup_gate(tmp_path, judge)
    for _ in range(2):
        with pytest.raises(AcceptanceBlocked, match='R5'):
            prepare(assembly, context, runtime)
    assert assembly.acceptance.data['definition_rounds'] == 0
    assert assembly.acceptance.data['contract'] is None
    assert len(judge.calls) == 2  # Cached protocol failure cannot create a paid retry loop.


def test_recovery_reconciles_allocated_rounds_without_a_valid_draft(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    assembly.acceptance.data.update(definition_rounds=2, state='verifier_error')
    prepare(assembly, context, runtime)
    assert assembly.acceptance.data['definition_rounds'] == 1
    assert assembly.acceptance.data['lifecycle'] == 'frozen'
    assert len(assembly.acceptance_provider.calls) == 2


def test_probe_allowance_matches_the_remaining_budget(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, probe_max_calls=2)
    prepare(assembly, context, runtime)
    payload = json.loads(assembly.acceptance_provider.calls[0][1].content)
    assert payload['discovery_budget']['remaining_calls'] == 1
    assert payload['response_contract']['schema']['properties']['probe_paths']['maxItems'] == 1


def test_directory_discovery_lists_bounded_names_without_reading_contents(tmp_path):
    scene = tmp_path / 'scene'
    scene.mkdir()
    (scene / 'TransitionOverlay.tsx').write_text('PRIVATE CONTENT')
    (scene / '.env').write_text('SECRET')
    (scene / 'secrets').mkdir()
    (scene / 'linked').symlink_to(tmp_path)
    assembly, _, _ = setup_gate(tmp_path)
    assembly.acceptance.inspect_paths(['scene'])
    observed = assembly.acceptance.data['probe']['observations'][0]
    assert observed == dict(path='scene', exists=True, kind='directory', entries=['TransitionOverlay.tsx'], truncated=False)
    assert assembly.acceptance.data['probe']['bytes'] == len('TransitionOverlay.tsx')
    for i in range(220):
        (scene / f'{i}.tsx').touch()
    limited, _, _ = setup_gate(tmp_path, probe_max_bytes=20)
    limited.acceptance.inspect_paths(['scene'])
    assert limited.acceptance.data['probe']['bytes'] <= 20
    assert limited.acceptance.data['probe']['observations'][0]['truncated']


def test_exhausted_pending_discovery_recalibrates_without_resetting_its_budget(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, probe_max_calls=2)
    gate = assembly.acceptance
    pending = five_requirements(gate.intent)
    pending['probe_paths'] = ['remaining.txt']
    gate.data.update(pending_draft=pending, draft=pending, definition_rounds=1, profile={})
    gate.data['probe'].update(calls=2, observations=[dict(path='already.txt', exists=False)])
    prepare(assembly, context, runtime)
    payload = json.loads(assembly.acceptance_provider.calls[0][1].content)
    assert payload['discovery_budget']['remaining_calls'] == 0
    assert 'discovery exhausted' in payload['discovery_issue']
    assert payload['discovery'] == [dict(path='already.txt', exists=False)]
    assert gate.data['probe']['calls'] == 2
    assert gate.data['definition_rounds'] == 2
    assert gate.data['lifecycle'] == 'frozen'


def test_review_schema_distinguishes_uncovered_source_from_empty_success_claim(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    contract = assembly.acceptance.data['contract']
    review = deepcopy(contract['review'])
    validator = Draft202012Validator(review_protocol(contract['requirements'], contract['intent']).schema)
    review['coverage'][0]['requirement_ids'] = []
    assert list(validator.iter_errors(review))
    review['coverage'][0]['sufficient'] = False
    assert not list(validator.iter_errors(review))


def test_review_correction_can_report_semantic_gap_instead_of_inventing_coverage(tmp_path):
    judge, reviews = Judge(), []
    def review_gap(prompt, payload, value):
        if prompt.startswith('Independently review'):
            reviews.append(payload)
            value['coverage'][0].update(requirement_ids=[], sufficient=len(reviews) == 1,
                                        reason='This package cannot prove the original runtime outcome')
        return value
    judge.transform = review_gap
    assembly, context, runtime = setup_gate(tmp_path, judge, definition_max_rounds=1)
    with pytest.raises(DefinitionError, match='cannot prove the original runtime outcome'):
        prepare(assembly, context, runtime)
    issues = reviews[1]['repair']['issues']
    assert any(i['path'] == '/coverage/0/requirement_ids' and 'user:objective' in i['message'] for i in issues)
    assert assembly.acceptance.data['lifecycle'] == 'definition_blocked'
    assert assembly.acceptance.data['contract'] is None
    assert len(judge.calls) == 3


def test_generated_definition_context_excludes_sibling_execution_instructions(tmp_path):
    intent = intent_record(TaskRequest('Assess navigation behavior', constraints=('Do not modify source files',)))
    intent['scope'] = 'Inspect the transition controller and report observed gaps'
    intent['digest'] = digest({k: v for k, v in intent.items() if k != 'digest'})
    request = TaskRequest('Inspect controller. SIBLING TASK: write docs/new-report.md and run all tests', workspace=tmp_path,
                          metadata=dict(autonomy=dict(intent=intent, suggestions=['SIBLING TASK: execute shell tests three times'])))
    assembly = TaskAssembly(request, plan_mode='off')
    judge = Judge()
    assembly.configure_acceptance(judge)
    context = make_task_context(request, assembly=assembly, plan_mode='off').unwrap()
    runtime = SimpleNamespace(run_id='run', loop_id='loop', trace_id='trace', trace_sink=Sink(), cancellation=None)
    try:
        prepare(assembly, context, runtime)
        payload = json.loads(judge.calls[0][1].content)
        assert 'execution_context' not in payload and 'planner_suggestions' not in payload
        assert 'SIBLING TASK' not in json.dumps(payload)
        assert payload['intent'] == intent
        asyncio.run(assembly.acceptance.verify(context, runtime, 'Observed navigation findings with honest unknowns'))
        decisions = [json.loads(messages[1].content) for messages in judge.calls if messages[0].content.startswith('Assess only')]
        assert decisions and all('SIBLING TASK' not in json.dumps(value) for value in decisions)
    finally:
        asyncio.run(assembly.close())


def test_missing_method_never_removes_frozen_requirement_or_adds_a_default(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    before = deepcopy(gate.snapshot())
    with pytest.raises(DefinitionError, match='missing requirement IDs'):
        asyncio.run(gate.revise(dict(base_contract_digest=gate.data['contract']['digest'],
                                    base_method_revision=gate.data['revision'], reason='Change proof method', methods=[]), runtime))
    assert gate.snapshot() == before


def test_method_notes_reach_execution_without_another_calibration_or_business_condition(tmp_path):
    judge = Judge()
    notes = ['Resolve controller paths by following imports', 'Optional prior report may not exist',
             'Read only relevant design sections']
    def annotate(prompt, payload, value):
        if prompt.startswith('Define the minimum'):
            value['method_notes'] = notes[:2]
        elif prompt.startswith('Independently review'):
            assert payload['draft']['method_notes'] == notes[:2]
            value['method_notes'] = notes[1:]
        return value
    judge.transform = annotate
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    assert gate.data['definition_rounds'] == 1 and len(judge.calls) == 2
    assert gate.data['lifecycle'] == 'frozen'
    assert gate.data['plan']['method_notes'] == notes
    assert [r['description'] for r in gate.data['contract']['requirements']] == [assembly.request.objective]
    projected = assembly.project_acceptance(context)
    text = next(c.description for c in projected.identity.constraints if c.id == 'acceptance')
    assert all(note in text for note in notes)
    assert 'non-binding advice' in text
    asyncio.run(gate.verify(context, runtime, 'Answer based on fresh evidence'))
    assert gate.data['state'] == 'passed'


def test_independent_review_can_reject_a_defect_hidden_in_method_notes(tmp_path):
    judge = Judge()
    def hidden_defect(prompt, payload, value):
        if prompt.startswith('Define the minimum'):
            value['method_notes'] = ['Required production logs cannot be accessed']
        elif prompt.startswith('Independently review'):
            value['blockers'] = ['Required production logs cannot be accessed']
        return value
    judge.transform = hidden_defect
    assembly, context, runtime = setup_gate(tmp_path, judge)
    with pytest.raises(DefinitionError, match='logs cannot be accessed'):
        prepare(assembly, context, runtime)
    assert assembly.acceptance.data['contract'] is None
    assert assembly.acceptance.data['definition_rounds'] == 2


def test_unclassified_definition_feedback_requires_protocol_correction(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    draft = five_requirements(assembly.acceptance.intent)
    draft.pop('blockers')
    draft.pop('method_notes')
    draft['issues'] = ['non-blocking: resolve the path']
    with pytest.raises(DefinitionError) as caught:
        assembly.acceptance.validate_draft(draft)
    assert any(i['message'] == 'Schema required constraint failed' for i in caught.value.issues)
    assert assembly.acceptance.data['contract'] is None


def test_review_reports_all_defects_in_one_rejection(tmp_path):
    assembly = TaskAssembly(TaskRequest('Deliver the report', constraints=('Keep it short',),
                                        expected_outputs=('The report file',), workspace=tmp_path), plan_mode='off')
    assembly.configure_acceptance(Judge())
    gate = assembly.acceptance
    draft = response('Define the minimum', dict(intent=gate.intent))
    requirements = draft['requirements']
    assert len(requirements) == len(gate.intent['sources']) == 3
    review = dict(
        reviews=[dict(requirement_id=requirements[0]['id'], accepted=True, reason='ok')],  # 缺其余 requirement
        coverage=[dict(source_id=gate.intent['sources'][0]['id'], requirement_ids=[], sufficient=True, reason='no refs')],  # sufficient 无引用
        blockers=[], method_notes=[])
    with pytest.raises(DefinitionError) as caught:
        validate_review(review, requirements, gate.intent)
    text = str(caught.value)
    assert 'exactly once' in text and 'every original user source' in text and 'no requirement references' in text


def test_review_aggregation_survives_schema_garbage(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    gate = assembly.acceptance
    draft = response('Define the minimum', dict(intent=gate.intent))
    with pytest.raises(DefinitionError):
        validate_review(['not', 'a', 'dict'], draft['requirements'], gate.intent)
