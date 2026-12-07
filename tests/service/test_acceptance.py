"""Acceptance through the durable worker, model counters and operation journal."""

import json
import sys

from loom.service.controller import LoomService
from tests.service.fakes import FakeProvider
from tests.service.test_controller import command, wait_state
from tests.tasks.test_acceptance import Judge


def evidence_resume_provider(state):
    from pathlib import Path

    from loom.core import err, make_loom_error, ok
    from loom.llm import LlmResponse, LlmToolCall

    class Provider:
        model = 'evidence-resume-fixture'
        verification_provider = Judge([{'id': 'source-read', 'description': 'Read the source file',
            'verifier': 'tool_call', 'scope': ['source.txt'], 'check': {'tool_id': 'read_file'}}])

        async def chat(self, messages, tools=None, cancellation=None, **kwargs):
            if (Path(state['task']['workspace']) / 'resume-ready').exists():
                return ok(LlmResponse('', (LlmToolCall('finish', 'finish', '{"report":"Read source evidence"}'),)))
            if any(m.role == 'tool' for m in messages):
                return err(make_loom_error('FIXTURE_FAILURE', 'Fail after reading source', retryable=False))
            return ok(LlmResponse('', (LlmToolCall('read', 'read_file', '{"path":"source.txt"}'),)))

    return Provider()


def test_failed_run_resume_preserves_tool_evidence_for_same_goal(tmp_path):
    (tmp_path / 'source.txt').write_text('Observed source facts')
    service = LoomService(tmp_path / 'data', provider_factory=evidence_resume_provider).start()
    try:
        sid = service.create('evidence', {'objective': 'Read source and report', 'workspace': str(tmp_path), 'plan_mode': 'off'})['session_id']
        first = wait_state(service, sid, 'failed')
        import time
        deadline = time.monotonic() + 5
        while service.store.snapshot(sid)['run']['state'] == 'running' and time.monotonic() < deadline:
            time.sleep(0.02)
        # Agent failures become terminal and get a new run on Resume, unlike
        # ordinary sessions which retain the suspended run's checkpoint.
        service.store.update(sid, lambda state, emit, db: state['run'].update(state='failed'))
        (tmp_path / 'resume-ready').touch()
        command(service, sid, 'resume')
        result = wait_state(service, sid, 'idle')
        assert result['run']['id'] != first['run']['id']
        assert result['acceptance']['state'] == 'passed'
        events = service.events(sid, limit=1000)
        assert sum(e['type'] == 'tool.completed' and e['payload'].get('tool_id') == 'read_file' for e in events) == 1
        assert sum(e['type'] == 'acceptance.contract.frozen' for e in events) == 1
    finally:
        service.close()


def provider_factory(state):
    provider = FakeProvider(state)
    criterion = {
        "id": "regression",
        "description": "Recorded project check",
        "verifier": "command",
        "scope": ["check.txt"],
        "check": {
            "tool_id": "process_execute",
            "input": {"argv": [sys.executable, "-c", "from pathlib import Path; assert Path('check.txt').read_text() == 'pass'"]},
        },
    }
    provider.verification_provider = Judge([criterion])
    def business_oracle(prompt, payload, value):
        if prompt.startswith('Assess only'):
            from tests.acceptance_fakes import response
            observed = next(e['observation'] for e in payload['evidence'] if e['id'] == 'method:regression')
            # This fixture's requested regression is defined by check.txt == pass.
            value = response(prompt, payload, passed=observed['detail'].get('exit_code') == 0)
        return value
    provider.verification_provider.transform = business_oracle
    return provider


def interrupted_unscoped_provider(state):
    from pathlib import Path

    provider = provider_factory(state)
    criteria = provider.verification_provider.criteria
    criteria[0]['scope'] = []  # External command state must be checked again.

    class InterruptedJudge(Judge):
        async def chat(self, messages, *args, **kwargs):
            if messages[0].content.startswith('Assess only the supplied') and not (Path(state['task']['workspace']) / 'verify-ready').exists():
                raise TimeoutError()
            return await super().chat(messages, *args, **kwargs)

    provider.verification_provider = InterruptedJudge(criteria)
    return provider


def test_resume_unscoped_command_rechecks_execution_without_rewording_candidate(tmp_path):
    (tmp_path / 'check.txt').write_text('pass')
    service = LoomService(tmp_path / 'data', provider_factory=interrupted_unscoped_provider).start()
    try:
        sid = service.create('pending', {'objective': 'Maintain', 'workspace': str(tmp_path), 'plan_mode': 'off'})['session_id']
        paused = wait_state(service, sid, 'paused', timeout=30)
        assert paused['acceptance']['cause_code'] == 'ACCEPTANCE_TIMEOUT'
        events = service.events(sid, limit=1000)
        solver_calls = sum(e['type'] == 'llm.requested' and e['payload'].get('usage_role') != 'verification' for e in events)
        (tmp_path / 'verify-ready').touch()
        command(service, sid, 'resume')
        done = wait_state(service, sid, 'idle', timeout=30)
        assert done['acceptance']['state'] == 'passed'
        events = service.events(sid, limit=1000)
        assert sum(e['type'] == 'llm.requested' and e['payload'].get('usage_role') != 'verification' for e in events) == solver_calls
        assert sum(e['type'] == 'tool.started' and e['payload'].get('tool_id') == 'process_execute' for e in events) == 2
    finally:
        service.close()


def external_acceptance_provider(state):
    from tests.service.test_external_tools import ExternalProvider

    provider = ExternalProvider(state)
    provider.verification_provider = Judge([{
        "id": "external-used", "description": "Use the attached external tool", "verifier": "tool_call", "scope": [],
        "check": {"tool_id": state["task"]["external_tool_ids"][0]},
    }])
    return provider


def test_durable_external_call_acceptance_uses_recorded_artifact(tmp_path):
    from tests.external_tools.test_external_tools import cli_config

    service = LoomService(tmp_path / "data", provider_factory=external_acceptance_provider).start()
    try:
        connection = service.store.external_tools.save(cli_config())
        tid = connection["tools"][0]["id"]
        sid = service.create("external-verified", {"objective": "Use Echo to return hello", "external_tool_ids": [tid],
                                                  "plan_mode": "off", "task_spec": {"tools": {"collections": ["task_control"]}}})["session_id"]
        state = wait_state(service, sid, "idle")
        assert state["acceptance"]["state"] == "passed"
        result = state["acceptance"]["results"][0]
        assert result["status"] == "satisfied"
        receipt = json.loads(service.store.read_artifact(sid, result["artifact"]["sha256"]))
        observation = next(e["observation"] for e in receipt["evidence"] if e["id"] == "method:external-used")
        assert observation["detail"]["successful"] == 1
        ref = observation["detail"]["evidence"][0]["artifact"]
        output = json.loads(service.store.read_artifact(sid, ref["sha256"]))
        assert json.loads(output["result"]["stdout"]) == {"message": "hello"}
    finally:
        service.close()


def test_durable_command_acceptance_counts_calls_and_journals_checks(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "check.txt").write_text("pass")
    service = LoomService(tmp_path / "data", provider_factory=provider_factory).start()
    try:
        sid = service.create("verified", {"objective": "Maintain", "workspace": str(workspace), "plan_mode": "off"})["session_id"]
        # Source discovery and each review commit durable artifacts/checkpoints.
        state = wait_state(service, sid, "idle", timeout=30)
        assert state["acceptance"]["state"] == "passed"
        assert state["token_budget"]["used"] == 45
        events = service.events(sid, limit=1000)
        assert sum(e["type"] == "llm.requested" for e in events) == 4
        with service.store.transaction() as db:
            operations = [json.loads(row[0]) for row in db.execute("SELECT body FROM operations WHERE session_id=?", (sid,))]
        checks = [op for op in operations if op["call"]["name"] == "process_execute"]
        assert len(checks) == 1 and checks[0]["status"] == "completed"
        assert checks[0]["call"]["id"].startswith("acceptance:")
        row = state["acceptance"]["results"][0]
        receipt = json.loads(service.store.read_artifact(sid, row["artifact"]["sha256"]))
        observation = next(e["observation"] for e in receipt["evidence"] if e["id"] == "method:regression")
        assert observation["detail"]["exit_code"] == 0
        assert receipt["binding"]["files"]["check.txt"]
    finally:
        service.close()


def test_durable_failed_check_suspends_and_never_commits_success(tmp_path):
    (tmp_path / "check.txt").write_text("fail")
    service = LoomService(tmp_path / "data", provider_factory=provider_factory).start()
    try:
        sid = service.create("failed", {"objective": "Maintain", "workspace": str(tmp_path), "plan_mode": "off"})["session_id"]
        state = wait_state(service, sid, "paused")
        assert state["run"]["state"] == "suspended"
        assert state["acceptance"]["attempts"] == 1
        assert state["acceptance"]["decision"]["reason_code"] == "ACCEPTANCE_NO_PROGRESS"
        assert any(row["status"] == "violated" for row in state["acceptance"]["results"])
        assert not any(e["type"] == "run.completed" for e in service.events(sid, limit=1000))
    finally:
        service.close()


def test_explicit_resume_recovers_exhausted_acceptance_budget_across_service_restart(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'check.txt').write_text('pass')
    directory = tmp_path / 'data'
    service = LoomService(directory, provider_factory=provider_factory).start()
    try:
        sid = service.create('bounded', {'objective': 'Maintain', 'workspace': str(workspace), 'plan_mode': 'off',
            'task_spec': {'acceptance': {'max_model_calls': 1}, 'workflow': {'plugin': 'dynamic'},
                'session_environment': {'plugin': 'session', 'resources': [{'id': 'workspace', 'kind': 'directory', 'uri': str(workspace)}]},
                'tools': {'collections': ['filesystem', 'shell', 'task_control']}}})['session_id']
        first = wait_state(service, sid, 'paused')
        assert first['acceptance']['state'] == 'verifier_error'
        assert first['acceptance']['cause_code'] == 'ACCEPTANCE_BUDGET_EXHAUSTED'
        original_requirements = first['acceptance']['draft']['requirements']
        original_usage = first['token_budget']['used']
    finally:
        service.close()
    service = LoomService(directory, provider_factory=provider_factory).start()
    try:
        command(service, sid, 'resume')
        partial = wait_state(service, sid, 'paused')
        assert partial['acceptance']['budget']['generation'] == 1
        assert partial['acceptance']['lifecycle'] == 'frozen'
        assert partial['acceptance']['results'] == []
        execution_calls = sum(e['type'] == 'llm.requested' and e['payload'].get('usage_role') != 'verification'
                              for e in service.events(sid, limit=1000))
        # The first Resume freezes the definition; the next assesses the candidate.
        command(service, sid, 'resume')
        state = wait_state(service, sid, 'idle')
        assert state['acceptance']['state'] == 'passed'
        assert state['acceptance']['contract']['requirements'] == original_requirements
        assert state['acceptance']['budget']['max_model_calls'] == 1
        assert state['acceptance']['budget']['generation'] == 2
        assert state['acceptance']['budget']['total_model_calls'] == 3
        assert state['token_budget']['used'] > original_usage
        events = service.events(sid, limit=1000)
        assert sum(e['type'] == 'llm.requested' and e['payload'].get('usage_role') != 'verification'
                   for e in events) == execution_calls  # Resume reuses the submitted candidate, without another solver turn.
        renewed = [e for e in events if e['type'] == 'acceptance.budget.renewed']
        assert len(renewed) == 2
        archive = json.loads(service.store.read_artifact(sid, renewed[0]['payload']['previous_budget']['sha256']))
        assert archive['budget']['model_calls'] == 1
        assert not any(r['status'] == 'satisfied' for r in archive['results'])
        assert sum(e['type'] == 'tool.started' and e['payload'].get('tool_id') == 'process_execute' for e in events) == 1
    finally:
        service.close()


def test_resume_allocation_request_survives_replacing_a_failed_run(tmp_path):
    service = LoomService(tmp_path / 'data')
    try:
        sid = service.create('new', {'objective': 'Maintain', 'plan_mode': 'off'})['session_id']
        first = service.prepare_attempt(sid)

        def failed(state, emit, db):
            state['task']['state'] = 'failed'
            state['run']['state'] = 'failed'

        service.store.update(sid, failed)
        receipt = command(service, sid, 'resume')
        second = service.prepare_attempt(sid)
        assert first['run']['id'] != second['run']['id']
        assert second['run']['acceptance_budget_request'] == receipt['command_id']
    finally:
        service.close()


def definition_notes_provider(state):
    from pathlib import Path

    provider = FakeProvider(state)
    judge = Judge()
    def review(prompt, payload, value):
        if prompt.startswith(('Define the minimum', 'Independently review')):
            value['method_notes'] = ['Follow imports to resolve the source path; prior material is optional']
        if prompt.startswith('Independently review') and not (Path(state['task']['workspace']) / 'review-ready').exists():
            value['blockers'] = ['Evidence feasibility needs clarification']
        return value
    judge.transform = review
    provider.verification_provider = judge
    return provider


def test_definition_resume_after_restart_reviews_again_and_keeps_method_notes_nonbinding(tmp_path):
    directory = tmp_path / 'data'
    service = LoomService(directory, provider_factory=definition_notes_provider).start()
    try:
        sid = service.create('definition', {'objective': 'Produce investigation findings', 'workspace': str(tmp_path), 'plan_mode': 'off'})['session_id']
        before = wait_state(service, sid, 'paused', timeout=30)
        assert before['acceptance']['state'] == 'definition_blocked'
        assert before['acceptance']['contract'] is None
        intent = before['acceptance']['intent']
    finally:
        service.close()
    (tmp_path / 'review-ready').touch()
    service = LoomService(directory, provider_factory=definition_notes_provider).start()
    try:
        command(service, sid, 'resume')
        after = wait_state(service, sid, 'idle', timeout=30)
        acceptance = after['acceptance']
        assert acceptance['state'] == 'passed' and acceptance['intent'] == intent
        assert acceptance['contract']['requirements'] == before['acceptance']['draft']['requirements']
        assert acceptance['plan']['method_notes'] == ['Follow imports to resolve the source path; prior material is optional']
        events = service.events(sid, limit=1000)
        assert sum(e['type'] == 'acceptance.contract.frozen' for e in events) == 1
        renewed = next(e for e in events if e['type'] == 'acceptance.budget.renewed')
        archive = json.loads(service.store.read_artifact(sid, renewed['payload']['previous_budget']['sha256']))
        assert archive['definition']['rounds'] == 2
        assert archive['definition']['review']['blockers'] == ['Evidence feasibility needs clarification']
    finally:
        service.close()
