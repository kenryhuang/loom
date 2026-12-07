import asyncio

import pytest

from loom.tasks.acceptance_feedback import decide
from tests.tasks.test_acceptance import Judge, prepare, setup_gate


@pytest.mark.parametrize('kind,code', [
    ('definition_issue', 'ACCEPTANCE_DEFINITION'), ('method_issue', 'ACCEPTANCE_METHOD'),
    ('evidence_gap', 'ACCEPTANCE_EVIDENCE_VIEW'), ('evidence_unavailable', 'ACCEPTANCE_EVIDENCE_UNAVAILABLE'),
])
def test_nonbusiness_problems_never_instruct_solver_to_modify_deliverable(tmp_path, kind, code):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    gate.data.update(state='awaiting_evidence', candidate='answer', reason='Need observation',
        results=[dict(requirement_id='req-0', status='undetermined')],
        issues=[dict(kind=kind, requirement_ids=['req-0'], reason='Need observation', required_fact='Evidence',
                     suggested_action='Inspect', targets=[])])
    decision = decide(gate)
    assert decision.outcome == 'pause' and decision.reason_code == code
    assert gate.data['repair_rounds'] == 0 and gate.data['feedback'] is None


def test_business_counterexample_is_actionable_feedback(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, Judge(passed=False))
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    assert not asyncio.run(gate.verify(context, runtime, 'wrong answer'))
    decision = decide(gate)
    assert decision.outcome == 'repair'
    assert gate.data['feedback']['contract_digest'] == gate.data['contract']['digest']
    assert gate.data['feedback']['gaps'][0]['kind'] == 'business_violation'


def test_protocol_error_does_not_erase_a_known_business_counterexample(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, Judge(passed=False))
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    asyncio.run(gate.verify(context, runtime, 'wrong answer'))
    gate.data.update(cause_code='ACCEPTANCE_PROTOCOL', state='verifier_error')
    decision = decide(gate)
    assert decision.outcome == 'pause' and decision.reason_code == 'ACCEPTANCE_PROTOCOL'
    assert decision.blockers[0]['status'] == 'violated'
    assert gate.data['failed_attempts'] == 1
