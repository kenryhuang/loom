"""Independent deterministic business verifier for runtime fixtures."""

import json
from copy import deepcopy

from loom.core import ok
from loom.llm import LlmResponse


def requirement(source, identifier='answer'):
    return dict(id=identifier, description=source['text'],
                origin=dict(kind='user_explicit', refs=[source['id']], quotes=[source['text']]),
                necessity='Explicit user outcome', acceptance_basis='Original user request',
                satisfaction='The requested result is present and correct', counterexample='Requested result is missing or incorrect',
                evidence_standard='Relevant observable evidence and the actual answer', feasibility='Observable in the candidate and tools')


def method(identifier='answer', **changes):
    return dict(id=identifier, description='Inspect the required result', requirement_ids=[identifier],
                verifier='semantic', check={}, scope=[], required_tools=[], rationale='Directly compare to the user outcome', **changes)


def response(prompt, payload, methods=(), passed=True):
    if prompt.startswith('Classify authenticated'):
        return dict(changes_success=False, reason='Fixture continuation guidance')
    if prompt.startswith('Define the minimum'):
        intent = payload['intent']
        reqs = [requirement(source, f'req-{i}') for i, source in enumerate(intent['sources'])]
        values = deepcopy(list(methods)) if methods else [method(r['id']) for r in reqs]
        if methods:
            for value in values:
                value.pop('required', None)
                value.update(requirement_ids=[r['id'] for r in reqs], rationale='Fixture observed evidence strategy')
                value.setdefault('required_tools', [])
                value.setdefault('scope', [])
                if value['verifier'] == 'tool_call':
                    value['check'].setdefault('min_calls', 1)
                if value['verifier'] == 'artifact':
                    value['check'].setdefault('nonempty', True)
                    value['check'].setdefault('contains', [])
        return dict(requirements=reqs, methods=values, excluded=[], blockers=[], method_notes=[], probe_paths=[])
    if prompt.startswith('Independently review a success'):
        reqs = payload['draft']['requirements']
        return dict(reviews=[dict(requirement_id=r['id'], accepted=True, reason='Faithful and observable fixture requirement') for r in reqs],
                    coverage=[dict(source_id=s['id'], requirement_ids=[r['id'] for r in reqs], sufficient=True,
                                   reason='Source covered') for s in payload['intent']['sources']], blockers=[], method_notes=[])
    if prompt.startswith('Review a proposed evidence'):
        return dict(accepted=True, reason='Same business requirement and evidence strength')
    if prompt.startswith('Assess only the supplied'):
        reqs = payload['contract']['requirements']
        return dict(results=[dict(requirement_id=r['id'], status='satisfied' if passed else 'violated',
                                 reason='Controlled fixture oracle', evidence_ids=[payload['evidence'][0]['id']]) for r in reqs],
                    issues=[] if passed else [dict(kind='business_violation', requirement_ids=[r['id'] for r in reqs],
                        reason='Demonstrated incorrect result', required_fact='Correct result', suggested_action='Repair result', targets=[])],
                    verified_sources=[s['id'] for s in payload['contract']['intent']['sources']] if passed else [])
    if prompt.startswith('Inspect this bounded evidence'):
        return dict(observations=['Fixture observed page'], limitations=['Partial view'], evidence_ids=[payload['evidence'][0]['id']])
    return None


class FixtureVerifier:
    model = 'fixture-independent-verifier'

    async def chat(self, messages, tools=None, cancellation=None, **kwargs):
        payload = json.loads(messages[1].content)
        value = response(messages[0].content, payload)
        if value is None:
            raise AssertionError('Unexpected verification request: ' + messages[0].content[:80])
        return ok(LlmResponse(content=json.dumps(value)))


def freeze_for_tools(assembly):
    """Plugin unit fixture: explicit reviewed precondition, without invoking a solver."""
    from loom.tasks.success_contract import freeze

    gate = assembly.acceptance
    draft = response('Define the minimum', dict(intent=gate.intent))
    review = response('Independently review a success', dict(intent=gate.intent, draft=draft))
    gate.data.update(contract=freeze(gate.intent, draft, review), draft=draft, lifecycle='frozen',
                     plan=dict(methods=draft['methods']), revision=1)
    return assembly


def prepared_assembly(*args, **kwargs):
    from loom.tasks.assembly import TaskAssembly

    return freeze_for_tools(TaskAssembly(*args, **kwargs))
