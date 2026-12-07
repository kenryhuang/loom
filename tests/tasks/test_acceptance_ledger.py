

from loom.tasks.acceptance_ledger import VerificationLedger
from tests.tasks.test_acceptance import prepare, setup_gate


def test_completed_evidence_work_is_durable_and_reused(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    binding = gate.fingerprint('answer')
    ledger = VerificationLedger(gate, binding)
    item = ledger.item('check', dict(id='m'), dict(criterion=gate.data['plan']['methods'][0]))
    ledger.start(item)
    ledger.commit(item, dict(detail='observed once'))
    gate.restore(gate.snapshot())
    restored = VerificationLedger(gate, binding)
    assert restored.result(restored.data['items'][item['id']]) == dict(detail='observed once')
    assert restored.data['items'][item['id']]['attempts'] == 1


def test_changed_candidate_discards_unscoped_judgment(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    ledger = VerificationLedger(gate, gate.fingerprint('first'))
    item = ledger.item('judgment', {}, dict(payload=dict(criteria=[])))
    ledger.start(item)
    ledger.commit(item, dict(observation='first'))
    assert not VerificationLedger(gate, gate.fingerprint('second')).data['items']


def test_unknown_dependency_is_not_claimed_as_reusable(tmp_path):
    from loom.tasks.acceptance_ledger import dependencies

    binding = dict(cacheable=False, candidate='answer', files=None)
    assert dependencies(binding, 'check', dict(criterion=dict(id='m', verifier='command', scope=[]))) == dict(binding=binding, reusable=False)


def test_unknown_command_reconciles_same_operation_before_assessment(tmp_path):
    import asyncio

    import pytest

    from loom.core import Observation, err, make_loom_error, now_iso, ok
    from loom.tasks.acceptance import AcceptanceBlocked
    from tests.tasks.test_acceptance import Judge

    method = dict(id='run-check', description='Observe behavior', verifier='command', scope=[],
                  check=dict(tool_id='shell_execute', input=dict(command='check')))
    judge = Judge([method])
    assembly, context, runtime = setup_gate(tmp_path, judge, max_work_attempts=1)
    prepare(assembly, context, runtime)
    operation_ids = []

    async def call_tool(_tool, _value, metadata):
        operation_ids.append(metadata['tool_call_id'])
        if len(operation_ids) < 3:
            return err(make_loom_error('EXECUTION_UNKNOWN', 'Journal has no confirmed result', retryable=False))
        return ok(Observation('receipt', 'shell_execute', dict(exit_code=0, stdout='observed'), now_iso()))

    runtime.call_tool = call_tool
    for _ in range(2):
        with pytest.raises(AcceptanceBlocked) as caught:
            asyncio.run(assembly.acceptance.verify(context, runtime, 'answer'))
        assert caught.value.code == 'EXECUTION_UNKNOWN'
        assert len(judge.calls) == 2  # Definition and review only; no fictional assessment.
        assembly.acceptance.restore(assembly.acceptance.snapshot())
    assert asyncio.run(assembly.acceptance.verify(context, runtime, 'answer'))
    assert len(set(operation_ids)) == 1
    assert not assembly.acceptance.data['pending_operations']
