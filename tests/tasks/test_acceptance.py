"""The completion lifecycle: original intent, freeze, evidence and business verdicts."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from loom.core import Observation, now_iso, ok
from loom.llm import LlmResponse, LlmToolCall, TokenUsage
from loom.tasks.acceptance import AcceptanceBlocked
from loom.tasks.assembly import TaskAssembly
from loom.tasks.request import TaskRequest, TaskRunOptions
from loom.tasks.runner import make_task_context, run_generic_task
from loom.tasks.success_contract import DefinitionError
from tests.acceptance_fakes import response


class Sink:
    def __init__(self):
        self.events = []

    async def emit(self, event):
        self.events.append(event)
        return ok(None)


class Judge:
    model = 'acceptance-fixture'

    def __init__(self, criteria=(), passed=True, finish=False):
        self.criteria, self.passed, self.finish = list(criteria), passed, finish
        self.calls = []
        self.transform = None

    async def chat(self, messages, tools=None, cancellation=None, **kwargs):
        self.calls.append(messages)
        try:
            payload = json.loads(messages[1].content)
        except (IndexError, ValueError):
            payload = {}
        value = response(messages[0].content, payload, self.criteria, self.passed)
        if value is not None:
            if self.transform:
                value = self.transform(messages[0].content, payload, value)
            return ok(LlmResponse(content=json.dumps(value), usage=TokenUsage(10, 5, 15)))
        if self.finish:
            return ok(LlmResponse(tool_calls=(LlmToolCall('finish', 'finish', '{"report":"answer"}'),)))
        return ok(LlmResponse(content=json.dumps(dict(reasoning='done', action=dict(
            kind='none', description='answer', input=dict(report='answer'))))))


def setup_gate(tmp_path, judge=None, **limits):
    assembly = TaskAssembly(TaskRequest('Answer the specified question', workspace=tmp_path), plan_mode='off')
    assembly.configure_acceptance(judge or Judge())
    assembly.acceptance._configured_limits.update(limits)
    context = make_task_context(assembly.request, assembly=assembly, plan_mode='off').unwrap()
    runtime = SimpleNamespace(run_id='run', loop_id='loop', trace_id='trace', trace_sink=Sink(), cancellation=None)
    assembly.context, assembly._task_runtime = context, runtime
    return assembly, context, runtime


def prepare(assembly, context, runtime):
    asyncio.run(assembly.acceptance.prepare(context, runtime))


@pytest.mark.parametrize('finish', [False, True])
def test_freeze_precedes_execution_and_completion(finish, tmp_path):
    judge, sink = Judge(finish=finish), Sink()
    result = asyncio.run(run_generic_task(TaskRequest('Answer', workspace=tmp_path), provider=judge,
        options=TaskRunOptions(plan_mode='off', max_steps=3), trace_sink=sink)).unwrap()
    snapshot = result.run_result.context.state.scratch['acceptance']
    assert snapshot['state'] == 'passed'
    assert snapshot['lifecycle'] == 'frozen'
    assert [r['status'] for r in snapshot['results']] == ['satisfied']
    assert all(r['id'] != 'goal' for r in snapshot['contract']['requirements'])
    kinds = [e['type'] for e in sink.events]
    assert kinds.index('acceptance.contract.frozen') < kinds.index('acceptance.verifying') < kinds.index('acceptance.gate.passed')
    assert len([m for m in judge.calls if m[0].content.startswith('Independently review')]) == 1


def test_finish_cannot_create_a_contract(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    with pytest.raises(DefinitionError, match='before execution'):
        asyncio.run(assembly.acceptance.verify(context, runtime, 'already finished'))
    assert not assembly.acceptance_provider.calls
    assert assembly.acceptance.data['contract'] is None


def test_raw_tool_calls_cannot_bypass_freeze(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    result = asyncio.run(assembly.handlers()['write_file'](dict(path='bypass.txt', content='bad')))
    assert not result.ok and result.error.code == 'ACCEPTANCE_DEFINITION'
    assert not (tmp_path / 'bypass.txt').exists()


def test_additional_skill_handlers_cannot_bypass_freeze(tmp_path):
    assembly, _, _ = setup_gate(tmp_path)
    calls = []

    async def extra_handler(value, options=None):
        calls.append(value)
        return ok(None)

    assembly.skills = SimpleNamespace(handlers=lambda: {'extra_skill_action': extra_handler})
    result = asyncio.run(assembly.handlers()['extra_skill_action']({}))
    assert not result.ok and result.error.code == 'ACCEPTANCE_DEFINITION'
    assert calls == []


def test_generated_context_does_not_change_user_intent(tmp_path):
    from dataclasses import replace

    assembly, context, runtime = setup_gate(tmp_path)
    context = replace(context, goal=replace(context.goal, objective='Add unit_id and run tests three times'))
    prepare(assembly, context, runtime)
    requirement = assembly.acceptance.data['contract']['requirements'][0]
    assert requirement['description'] == assembly.request.objective
    assert 'unit_id' not in json.dumps(assembly.acceptance.data['contract'])


def test_definition_rejection_is_bounded_and_never_executes(tmp_path):
    judge = Judge()
    def reject(prompt, payload, value):
        if prompt.startswith('Independently review'):
            value['blockers'] = ['The planner invented a requirement']
        return value
    judge.transform = reject
    assembly, context, runtime = setup_gate(tmp_path, judge)
    for _ in range(2):
        with pytest.raises(DefinitionError):
            prepare(assembly, context, runtime)
    assert assembly.acceptance.data['definition_rounds'] == 2
    assert assembly.acceptance.data['contract'] is None
    assert assembly.acceptance.data['lifecycle'] == 'definition_blocked'
    assert len(judge.calls) <= 4


def test_probe_is_bounded_and_records_missing_facts_before_freeze(tmp_path):
    judge = Judge()
    def probe(prompt, payload, value):
        if prompt.startswith('Define the minimum'):
            value['probe_paths'] = ['missing.txt', 'notes.txt']
        return value
    judge.transform = probe
    (tmp_path / 'notes.txt').write_text('observed')
    assembly, context, runtime = setup_gate(tmp_path, judge, probe_max_calls=2)
    with pytest.raises(AcceptanceBlocked, match='1 calls remaining'):
        prepare(assembly, context, runtime)
    assert assembly.acceptance.data['probe']['observations'] == []
    assert assembly.acceptance.data['contract'] is None


def test_candidate_never_reaches_definition_or_method_review(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    asyncio.run(gate.verify(context, runtime, 'PRIVATE_CANDIDATE_MARKER'))
    asyncio.run(gate.revise(dict(base_contract_digest=gate.data['contract']['digest'], base_method_revision=1,
                                reason='Same evidence with changed cache scope', methods=gate.data['plan']['methods']), runtime))
    for messages in assembly.acceptance_provider.calls:
        if not messages[0].content.startswith('Assess only'):
            assert 'PRIVATE_CANDIDATE_MARKER' not in messages[1].content


def test_restoring_does_not_redefine_success_or_renew_budget(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    before = gate.snapshot()
    gate.restore(before)
    prepare(assembly, context, runtime)
    assert gate.snapshot() == before
    assert len(assembly.acceptance_provider.calls) == 2
    with pytest.raises(DefinitionError, match='Old verify'):
        gate.restore(dict(schema_version=1, plan={}))


def test_tampered_frozen_definition_cannot_be_accepted(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    gate.data['contract']['requirements'][0]['satisfaction'] = 'Anything passes'
    with pytest.raises(DefinitionError, match='modified'):
        asyncio.run(gate.verify(context, runtime, 'answer'))


def test_identical_finish_reuses_assessment_without_new_model_work(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    assert asyncio.run(gate.verify(context, runtime, 'answer'))
    calls = gate.data['model_calls']
    gate.restore(gate.snapshot())
    assert asyncio.run(gate.verify(context, runtime, 'answer'))
    assert gate.data['model_calls'] == calls


def test_business_violation_is_distinct_from_protocol_failure(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path, Judge(passed=False))
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    assert not asyncio.run(gate.verify(context, runtime, 'wrong answer'))
    assert gate.data['results'][0]['status'] == 'violated'
    assert gate.data['failed_attempts'] == 1
    assert gate.data['issues'][0]['kind'] == 'business_violation'


def test_protocol_exhaustion_never_changes_business_results_or_retries_forever(tmp_path):
    judge = Judge()
    assembly, context, runtime = setup_gate(tmp_path, judge)
    prepare(assembly, context, runtime)
    def corrupt(prompt, payload, value):
        return {'nonsense': True} if prompt.startswith('Assess only') else value
    judge.transform = corrupt
    gate = assembly.acceptance
    with pytest.raises(AcceptanceBlocked, match='protocol'):
        asyncio.run(gate.verify(context, runtime, 'answer'))
    calls = gate.data['model_calls']
    with pytest.raises(AcceptanceBlocked):
        asyncio.run(gate.verify(context, runtime, 'answer'))
    assert gate.data['model_calls'] == calls
    assert gate.data['failed_attempts'] == gate.data['repair_rounds'] == 0
    assert gate.data['results'] == []


def test_changed_candidate_does_not_reuse_verdict(tmp_path):
    assembly, context, runtime = setup_gate(tmp_path)
    prepare(assembly, context, runtime)
    gate = assembly.acceptance
    assert asyncio.run(gate.verify(context, runtime, 'first'))
    assembly.acceptance_provider.passed = False
    assert not asyncio.run(gate.verify(context, runtime, 'second'))
    assert gate.data['results'][0]['status'] == 'violated'


def test_command_failure_is_observation_not_automatic_business_failure(tmp_path):
    check = dict(id='check', description='Observe behavior', verifier='command', scope=[],
                 check=dict(tool_id='shell_execute', input=dict(command='missing-test-entry')))
    judge = Judge([check])
    def classify(prompt, payload, value):
        if prompt.startswith('Assess only'):
            observation = next(e for e in payload['evidence'] if e['id'] == 'method:check')['observation']
            assert observation['detail']['exit_code'] == 127
            value['results'][0]['status'] = 'undetermined'
            value['issues'] = [dict(kind='method_issue', requirement_ids=['req-0'], reason='Test entry unavailable',
                                   required_fact='Observed behavior', suggested_action='Choose available test entry', targets=[])]
            value['verified_sources'] = []
        return value
    judge.transform = classify
    assembly, context, runtime = setup_gate(tmp_path, judge)
    async def call_tool(*args, **kwargs):
        return ok(Observation('command', 'shell_execute', dict(exit_code=127, stderr='not found'), now_iso()))
    runtime.call_tool = call_tool
    prepare(assembly, context, runtime)
    assert not asyncio.run(assembly.acceptance.verify(context, runtime, 'answer'))
    assert assembly.acceptance.data['failed_attempts'] == 0
    assert assembly.acceptance.data['state'] == 'awaiting_evidence'
