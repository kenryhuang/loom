"""Targeted acquisition fires for undetermined criteria, not only evidence_gap issues."""
import asyncio
import json

from tests.acceptance_fakes import method
from tests.tasks.test_acceptance import Judge, prepare, setup_gate


def test_undetermined_criterion_scope_paths_are_acquired(tmp_path):
    (tmp_path / 'notes.txt').write_text('scoped file content marker')
    judge = Judge(criteria=[{**method(), 'scope': ['notes.txt']}])
    calls = []

    def flaky(prompt, payload, value):
        if prompt.startswith('Assess only the supplied'):
            calls.append(payload)
            if len(calls) == 1:
                req = payload['contract']['requirements'][0]['id']
                return dict(results=[dict(requirement_id=req, status='undetermined', reason='Full source not in view', evidence_ids=[])],
                            issues=[dict(kind='method_issue', requirement_ids=[req], reason='Need the scoped file',
                                         required_fact='Full content of notes.txt', suggested_action='Read it', targets=[])],
                            verified_sources=[])
        return value

    judge.transform = flaky
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    assert asyncio.run(assembly.acceptance.verify(context, runtime, 'candidate report')) is True
    assert len(calls) == 2
    assert 'scoped file content marker' in json.dumps(calls[1]['evidence'], ensure_ascii=False)


def test_no_scope_no_expansion(tmp_path):
    judge = Judge()
    calls = []

    def stuck(prompt, payload, value):
        if prompt.startswith('Assess only the supplied'):
            calls.append(payload)
            req = payload['contract']['requirements'][0]['id']
            return dict(results=[dict(requirement_id=req, status='undetermined', reason='No usable evidence', evidence_ids=[])],
                        issues=[dict(kind='method_issue', requirement_ids=[req], reason='Wrong strategy',
                                     required_fact='A fact', suggested_action='Observe differently', targets=[])],
                        verified_sources=[])
        return value

    judge.transform = stuck
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    assert asyncio.run(assembly.acceptance.verify(context, runtime, 'candidate report')) is False
    assert len(calls) == 1
