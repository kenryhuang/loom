import asyncio
from copy import deepcopy

from loom.tasks.acceptance_evidence import current_calls
from tests.tasks.test_acceptance import prepare, setup_gate


def test_tool_receipt_survives_restore_without_becoming_business_success(tmp_path):
    (tmp_path / 'source.txt').write_text('observed fact')
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    read = assembly.handlers()['read_file']
    async def exercise():
        assert (await read(dict(path='source.txt'), dict(metadata=dict(tool_call_id='read-once')))).ok
    asyncio.run(exercise())
    gate = assembly.acceptance
    receipt = deepcopy(current_calls(assembly))
    snapshot = assembly.snapshot()
    assembly.restore(snapshot)
    assert current_calls(assembly) == receipt
    evidence = assembly.acceptance_evidence()
    assert 'observed fact' in next(e for e in evidence if e.get('tool') == 'read_file')['output']
    assert gate.data['state'] != 'passed' and gate.data['results'] == []


def test_changed_source_is_marked_stale_and_not_supplied_as_current_fact(tmp_path):
    (tmp_path / 'source.txt').write_text('old fact')
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    asyncio.run(assembly.handlers()['read_file'](dict(path='source.txt')))
    (tmp_path / 'source.txt').write_text('new fact')
    row = next(e for e in assembly.acceptance_evidence() if e.get('tool') == 'read_file')
    assert row['stale'] and row['output'] is None


def test_receipts_do_not_mutate_business_candidate(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    before = assembly.acceptance.fingerprint('answer')
    assembly.publish_artifact(dict(check='observed'), 'business_assessment')
    assert assembly.acceptance.fingerprint('answer') == before


def test_evidence_gap_acquires_only_named_workspace_file_and_preserves_contract(tmp_path):
    from copy import deepcopy

    from tests.tasks.test_acceptance import Judge, prepare, setup_gate

    (tmp_path / 'facts.txt').write_text('The measured value is 42')
    judge = Judge()
    def assess(prompt, payload, value):
        if prompt.startswith('Assess only') and not any(e['id'].startswith('targeted:') for e in payload['evidence']):
            value['results'][0].update(status='undetermined', evidence_ids=[])
            value['verified_sources'] = []
            value['issues'] = [dict(kind='evidence_gap', requirement_ids=['req-0'], reason='Measurement not observed',
                required_fact='Actual measurement', suggested_action='Read facts.txt',
                targets=[dict(kind='workspace_path', value='facts.txt')])]
        return value
    judge.transform = assess
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    before = deepcopy(assembly.acceptance.data['contract'])
    assert asyncio.run(assembly.acceptance.verify(context, runtime, 'The value is 42'))
    assert assembly.acceptance.data['contract'] == before
    assert assembly.acceptance.applicable('The value is 42')
    (tmp_path / 'facts.txt').write_text('The measured value is 41')
    assert not assembly.acceptance.applicable('The value is 42')
