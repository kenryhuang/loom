import asyncio
from copy import deepcopy

import pytest

from loom.tasks.acceptance_protocols import validate_assessment
from loom.tasks.success_contract import DefinitionError
from tests.tasks.test_acceptance import Judge, prepare, setup_gate


def result(status='satisfied'):
    return dict(results=[dict(requirement_id='r', status=status, reason='Observation', evidence_ids=['candidate'])],
                issues=[], verified_sources=[])


def test_forged_or_metadata_only_citations_are_not_business_evidence():
    value = result()
    value['results'][0]['evidence_ids'] = ['forged']
    with pytest.raises(ValueError, match='unregistered'):
        validate_assessment(value, [dict(id='r')], [dict(id='candidate')])
    value['results'][0]['evidence_ids'] = ['candidate']
    with pytest.raises(ValueError, match='inspected evidence'):
        validate_assessment(value, [dict(id='r')], [dict(id='candidate', directory_only=True)])


@pytest.mark.parametrize('status', ['violated', 'undetermined', 'not_evaluated'])
def test_nonpassing_business_status_needs_explanation_not_implicit_false(status):
    with pytest.raises(ValueError):
        validate_assessment(result(status), [dict(id='r')], [dict(id='candidate')])


def test_definition_issue_does_not_create_an_extra_failed_requirement(tmp_path):
    judge = Judge()
    def gap(prompt, payload, value):
        if prompt.startswith('Assess only'):
            value['verified_sources'] = []
            value['issues'] = [dict(kind='definition_issue', requirement_ids=[], reason='Original restriction omitted',
                                   required_fact='Faithful contract', suggested_action='Request definition revision', targets=[])]
        return value
    judge.transform = gap
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    before = deepcopy(assembly.acceptance.data['contract'])
    assert not asyncio.run(assembly.acceptance.verify(context, runtime, 'answer'))
    assert assembly.acceptance.data['contract'] == before
    assert assembly.acceptance.data['state'] == 'definition_blocked'
    assert assembly.acceptance.data['results'][0]['status'] == 'satisfied'
    assert assembly.acceptance.data['failed_attempts'] == 0


def test_success_definition_cannot_be_mutated_through_methods(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    with pytest.raises(DefinitionError, match='business success fields'):
        asyncio.run(gate.revise(dict(base_contract_digest=gate.data['contract']['digest'], base_method_revision=1,
            reason='Make it easier', methods=gate.data['plan']['methods'], requirements=[]), runtime))
