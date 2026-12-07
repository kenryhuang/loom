from copy import deepcopy

import pytest

from loom.tasks.request import TaskRequest
from loom.tasks.success_contract import DefinitionError, assert_frozen, freeze, intent_record, validate_requirements
from tests.acceptance_fakes import method, requirement, response


def draft_contract():
    intent = intent_record(TaskRequest('Investigate whether hypothesis H holds', constraints=('Do not modify files',)))
    draft = dict(requirements=[requirement(s, f'r{i}') for i, s in enumerate(intent['sources'])],
                 methods=[method('r0'), method('r1')], excluded=['Call a tool three times: planner suggestion'], blockers=[], method_notes=[], probe_paths=[])
    review = response('Independently review a success', dict(draft=draft, intent=intent))
    return intent, draft, review


@pytest.mark.parametrize('origin', ['planner_suggestion', 'framework_requirement'])
def test_nonbusiness_origins_cannot_become_hard_conditions(origin):
    intent, draft, review = draft_contract()
    draft['requirements'][0]['origin']['kind'] = origin
    with pytest.raises(DefinitionError, match='not business'):
        freeze(intent, draft, review)


@pytest.mark.parametrize('change', ['quote', 'reference', 'empty', 'duplicate', 'goal'])
def test_hard_conditions_need_real_user_sources_and_unique_identity(change):
    intent, draft, review = draft_contract()
    if change == 'quote':
        draft['requirements'][0]['origin']['quotes'] = ['Invented requirement']
    elif change == 'reference':
        draft['requirements'][0]['origin']['refs'] = ['planner:task']
    elif change == 'empty':
        draft['requirements'] = []
    elif change == 'duplicate':
        draft['requirements'][1]['id'] = draft['requirements'][0]['id']
    else:
        draft['requirements'][0]['id'] = 'goal'
    with pytest.raises(DefinitionError):
        validate_requirements(draft['requirements'], intent)


def test_freeze_requires_bidirectional_coverage_and_no_unresolved_definition():
    intent, draft, review = draft_contract()
    review['coverage'][1]['sufficient'] = False
    review['coverage'][1]['reason'] = 'No-modification restriction missing'
    with pytest.raises(DefinitionError, match='restriction missing'):
        freeze(intent, draft, review)
    review['coverage'][1]['sufficient'] = True
    frozen = freeze(intent, draft, review)
    assert_frozen(frozen, intent)
    draft['requirements'][0]['description'] = 'Mutation after freeze'
    assert frozen['requirements'][0]['description'] == intent['sources'][0]['text']
    frozen['requirements'][0]['evidence_standard'] = 'Weaker opinion'
    with pytest.raises(DefinitionError, match='modified'):
        assert_frozen(frozen, intent)


def test_generated_task_text_never_becomes_original_user_intent():
    intent, _, _ = draft_contract()
    request = TaskRequest('Automatically invented unit_id obligations', metadata=dict(autonomy=dict(intent=intent)))
    assert intent_record(request) == intent
    with pytest.raises(DefinitionError, match='original user intent'):
        intent_record(TaskRequest('Generated task', metadata=dict(autonomy=dict(engine_version=2))))


def test_constraints_and_required_outputs_are_original_sources():
    intent = intent_record(TaskRequest('Produce report', constraints=('Read-only',), expected_outputs=('JSON for consumer',)))
    assert [r['kind'] for r in intent['sources']] == ['objective', 'constraint', 'output']
    tampered = deepcopy(intent)
    tampered['sources'][0]['text'] = 'Anything'
    with pytest.raises(DefinitionError, match='digest'):
        intent_record(TaskRequest('Generated', metadata=dict(autonomy=dict(intent=tampered))))


def test_method_notes_do_not_change_or_block_success_definition():
    intent, draft, review = draft_contract()
    original = deepcopy(draft['requirements'])
    draft['method_notes'] = ['Follow imports to resolve the controller path',
                             'Reuse prior material only if available and checked against current source']
    review['method_notes'] = ['Read relevant design sections; findings may contradict the proposed mechanism']
    frozen = freeze(intent, draft, review)
    assert frozen['requirements'] == original
    assert frozen['review']['method_notes'] == review['method_notes']
    assert_frozen(frozen, intent)


@pytest.mark.parametrize('defect', ['draft_blocker', 'review_blocker', 'rejected', 'uncovered'])
def test_method_notes_cannot_mask_a_definition_defect(defect):
    intent, draft, review = draft_contract()
    draft['method_notes'] = ['Non-blocking path resolution']
    review['method_notes'] = ['All practical notes can be handled later']
    reason = 'Missing required access; prose saying non-blocking cannot override the structured decision'
    if defect.endswith('blocker'):
        (draft if defect == 'draft_blocker' else review)['blockers'] = [reason]
    elif defect == 'rejected':
        review['reviews'][0].update(accepted=False, reason=reason)
    else:
        review['coverage'][0].update(sufficient=False, reason=reason)
    with pytest.raises(DefinitionError, match='Missing required access'):
        freeze(intent, draft, review)
