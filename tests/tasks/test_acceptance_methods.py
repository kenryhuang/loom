import asyncio
from copy import deepcopy

import pytest

from loom.tasks.success_contract import DefinitionError
from tests.tasks.test_acceptance import Judge, prepare, setup_gate


def revision(gate, methods):
    return dict(base_contract_digest=gate.data['contract']['digest'], base_method_revision=gate.data['revision'],
                reason='Alternative observation for the same business outcome', methods=methods)


def test_different_test_command_does_not_change_frozen_success(tmp_path):
    original = dict(id='test', description='Observe expected behavior', verifier='command', scope=[],
                    check=dict(tool_id='shell_execute', input=dict(command='pytest old_entry')))
    assembly, context, runtime = setup_gate(tmp_path, Judge([original]))
    prepare(assembly, context, runtime)
    gate, before = assembly.acceptance, deepcopy(assembly.acceptance.data['contract'])
    methods = deepcopy(gate.data['plan']['methods'])
    methods[0]['check']['input']['command'] = 'pytest corrected_entry'
    asyncio.run(gate.revise(revision(gate, methods), runtime))
    assert gate.data['contract'] == before
    assert gate.data['plan']['methods'][0]['check']['input']['command'] == 'pytest corrected_entry'
    assert gate.data['revision'] == 2


def test_evidence_strength_review_can_reject_a_method_without_changing_any_contract(tmp_path):
    judge = Judge()
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    before = deepcopy(gate.data['contract'])
    judge.transform = lambda prompt, payload, value: (dict(accepted=False, reason='Execution evidence cannot become prose')
        if prompt.startswith('Review a proposed') else value)
    with pytest.raises(DefinitionError, match='Execution evidence'):
        asyncio.run(gate.revise(revision(gate, gate.data['plan']['methods']), runtime))
    assert gate.data['contract'] == before and gate.data['revision'] == 1


@pytest.mark.parametrize('mutation', ['stale', 'unknown', 'pending'])
def test_method_revision_checks_identity_coverage_and_unknown_operations(tmp_path, mutation):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    value = revision(gate, deepcopy(gate.data['plan']['methods']))
    if mutation == 'stale':
        value['base_contract_digest'] = 'old'
    elif mutation == 'unknown':
        value['methods'][0]['requirement_ids'] = ['invented']
    else:
        gate.data['pending_operations']['test'] = 'unknown-operation'
    with pytest.raises(DefinitionError):
        asyncio.run(gate.revise(value, runtime))
    assert gate.data['revision'] == 1


def test_executor_definition_proposal_never_approves_itself(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    before = deepcopy(gate.data['contract'])
    asyncio.run(gate.propose_definition_revision(dict(base_contract_digest=before['digest'],
        changes='Drop a required result', reason='Cannot produce it', source_refs=['user:objective']), runtime))
    with pytest.raises(DefinitionError, match='awaits user'):
        asyncio.run(gate.verify(context, runtime, 'partial answer'))
    assert gate.data['contract'] == before


def test_authenticated_user_revision_redefines_before_execution_and_preserves_budget(tmp_path):
    judge = Judge()
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    before = deepcopy(gate.data['contract'])
    asyncio.run(gate.apply_user_inputs([dict(command_id='continue', content='Continue')], runtime))
    assert gate.data['contract'] == before
    judge.transform = lambda prompt, payload, value: (dict(changes_success=True, reason='User explicitly changes output language')
        if prompt.startswith('Classify authenticated') else value)
    usage = gate.data['model_calls']
    asyncio.run(gate.apply_user_inputs([dict(command_id='change', content='Answer in Chinese instead')], runtime))
    assert gate.data['contract'] is None and gate.data['model_calls'] > usage
    with pytest.raises(DefinitionError):
        gate.require_frozen()
    prepare(assembly, context, runtime)
    assert gate.data['contract']['digest'] != before['digest']
    assert gate.data['intent']['sources'][-1]['text'] == 'Answer in Chinese instead'
    assert any(h.get('previous_contract') == before for h in gate.data['history'])
    frozen = deepcopy(gate.data['contract'])
    asyncio.run(gate.apply_user_inputs([dict(command_id='change', content='Answer in Chinese instead')], runtime))
    assert gate.data['contract'] == frozen
