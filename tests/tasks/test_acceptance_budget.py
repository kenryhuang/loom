import asyncio
from copy import deepcopy

import pytest

from loom.tasks.acceptance import AcceptanceBlocked
from loom.tasks.acceptance_budget import renew_on_resume
from tests.tasks.test_acceptance import prepare, setup_gate


def test_resume_grants_resources_but_preserves_success_and_discovery_limits(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    frozen = gate.data['contract']['digest']
    rounds = gate.data['definition_rounds']
    gate.data.update(model_calls=gate.config['max_model_calls'], state='verifier_error')
    with pytest.raises(AcceptanceBlocked, match='allocation exhausted'):
        gate.require_model_budget()
    asyncio.run(renew_on_resume(gate, 'explicit-user-resume', runtime))
    assert gate.data['model_calls'] == 0
    assert gate.data['contract']['digest'] == frozen
    assert gate.data['definition_rounds'] == rounds
    gate.data['model_calls'] = 2
    asyncio.run(renew_on_resume(gate, 'explicit-user-resume', runtime))
    assert gate.data['model_calls'] == 2


def test_restore_or_added_methods_do_not_inflate_budget(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, max_model_calls=7)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    gate.data['plan']['methods'] *= 5
    gate.restore(gate.snapshot())
    assert gate.config['max_model_calls'] == 7
    assert gate.data['model_calls'] == 2


def test_explicit_resume_recalibrates_only_unfrozen_rejected_definition(tmp_path):
    from loom.tasks.success_contract import DefinitionError
    from tests.tasks.test_acceptance import Judge

    judge = Judge()
    def reject(prompt, payload, value):
        if prompt.startswith('Independently review'):
            value['blockers'] = ['Evidence feasibility needs review']
        return value
    judge.transform = reject
    assembly, context, runtime = setup_gate(tmp_path, judge)
    gate = assembly.acceptance
    with pytest.raises(DefinitionError):
        prepare(assembly, context, runtime)
    intent, probe = deepcopy(gate.intent), deepcopy(gate.data['probe'])
    rejected = deepcopy(gate.data['definition_review'])
    calls = len(judge.calls)
    with pytest.raises(DefinitionError):
        prepare(assembly, context, runtime)
    assert len(judge.calls) == calls  # Ordinary recovery cannot buy another calibration.
    asyncio.run(renew_on_resume(gate, 'explicit-resume', runtime))
    assert gate.data['draft'] is None and gate.data['definition_rounds'] == 0
    assert gate.data['contract'] is None and gate.intent == intent
    assert gate.data['probe'] == probe
    assert gate.data['definition_review'] == rejected
    assert gate.data['archived_model_calls'] == calls and gate.data['budget_history']
    judge.transform = None
    prepare(assembly, context, runtime)
    assert gate.data['lifecycle'] == 'frozen'
    assert gate.data['definition_rounds'] == 1
    frozen = deepcopy(gate.data['contract'])
    asyncio.run(renew_on_resume(gate, 'explicit-resume', runtime))
    assert gate.data['contract'] == frozen and gate.data['definition_rounds'] == 1
