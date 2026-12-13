import asyncio
import json

import pytest

from loom.core import Observation, ok
from loom.llm.api import LlmResponse, LlmToolCall, TokenUsage
from loom.llm.managed_step import ManagedStep
from loom.runtime import create, create_runtime_registry, step
from loom.runtime.checkpoints import decode, encode
from loom.runtime.planning import PlanningRuntime
from loom.tasks.request import TaskRequest
from loom.tasks.runner import make_task_context, make_task_loop


def final(report="done"):
    return LlmResponse(json.dumps({"reasoning": "verified", "action": {"kind": "none", "description": "Complete", "input": {"report": report}}}))


def test_unlimited_task_tokens_do_not_wrap_up_before_shared_daily_admission(tmp_path):
    from dataclasses import replace

    async def scenario():
        response = replace(final(), usage=TokenUsage(200_000_000, 10, 200_000_010))
        result = await run_managed(tmp_path, Provider([response]), Execution(), limits=dict(max_tokens=None))
        assert result.ok and result.value.control.kind == 'completed'
    asyncio.run(scenario())


class Provider:
    model = "fake"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.tool_choices = []

    async def chat(self, messages, tools=None, cancellation=None, tool_choice=None):
        self.calls.append(list(messages))
        self.tool_choices.append(tool_choice)
        return ok(self.responses.pop(0))


class Execution:
    def __init__(self):
        self.checkpoint = None
        self.operations = []
        self.pause_after_tool = False
        self.inputs = []
        self.answer = None

    def boundary(self, checkpoint):
        self.checkpoint = decode(encode(checkpoint))
        control = {"kind": "paused", "reason": "pause"} if self.pause_after_tool and self.operations else None
        inputs, self.inputs = self.inputs, []
        return {"control": control, "inputs": inputs, "input_answer": self.answer}

    def operation_start(self, call):
        return None

    def operation_finish(self, call, result):
        self.operations.append(call.id)

    def request_input(self, call, question):
        return {"id": "question-1", "question": question["question"]}


async def run_managed(tmp_path, provider, execution, tools=None, planning=None, limits=None, context=None):
    request = TaskRequest("Maintain", workspace=tmp_path)
    context = context or make_task_context(request, plan_mode="off").unwrap()
    managed = ManagedStep(provider, execution, planning=planning, limits=limits)
    definition = make_task_loop(request, provider)
    from dataclasses import replace

    definition = replace(definition, step=managed)
    if planning:
        definition = planning.wrap_loop(definition)
        tools = planning.wrap_tools(tools or {})
    handle = create(definition, registry=create_runtime_registry(tools=tools or {})).unwrap()
    result = await step(handle, context, trace_id=(execution.checkpoint or {}).get("trace_id"))
    return result


def test_direct_completion_cannot_bypass_unfinished_plan(tmp_path):
    async def scenario():
        planning = PlanningRuntime('force')
        planning.controller.submit('Required verification', ('Run tests',)).unwrap()
        provider = Provider([final('Claimed done'), final('Still claimed done')])
        result = await run_managed(tmp_path, provider, Execution(), planning=planning)
        assert result.ok and result.value.control.kind == 'paused'
        assert 'unfinished' in result.value.control.reason
        assert planning.controller.state.items[0].status.value == 'pending'
        assert len(provider.calls) == 2
    asyncio.run(scenario())


def test_structured_plan_block_stops_remaining_tool_batch(tmp_path):
    async def scenario():
        planning = PlanningRuntime('force')
        planning.controller.submit('Required verification', ('Run tests',)).unwrap()
        item = planning.controller.state.items[0]
        calls = []
        async def effect(value, _options):
            calls.append(value)
            return ok(Observation('o', 'shell_execute', {}, 'now'))
        update = dict(explanation='Missing execution capability', items=[dict(id=item.id, content=item.content,
            status='blocked', blocker=dict(code='TOOLS_UNAVAILABLE', tool_ids=['process_execute']))])
        provider = Provider([LlmResponse('', (LlmToolCall('block', 'update_plan', json.dumps(update)),
                                               LlmToolCall('later', 'shell_execute', '{"command":"echo later"}')))])
        result = await run_managed(tmp_path, provider, Execution(), {'shell_execute': effect}, planning=planning)
        assert result.ok and result.value.control.kind == 'paused'
        assert not calls
        assert planning.execution_blockers()[0]['code'] == 'TOOLS_UNAVAILABLE'
    asyncio.run(scenario())


def test_pause_after_tool_resume_preserves_results_without_replaying(tmp_path):
    async def scenario():
        calls = []

        async def read(value, _options):
            calls.append(value)
            return ok(Observation("read-1", "read_file", {"content": "evidence"}, "now"))

        provider = Provider([LlmResponse("", (LlmToolCall("call-1", "read_file", '{"path":"a"}'),)), final()])
        execution = Execution()
        execution.pause_after_tool = True
        first = await run_managed(tmp_path, provider, execution, {"read_file": read})
        assert first.ok and first.value.control.kind == "paused"
        assert len(first.value.context.state.observations) == 1
        execution.pause_after_tool = False
        resumed = await run_managed(tmp_path, provider, execution, {"read_file": read})
        assert resumed.ok and resumed.value.control.kind == "completed"
        assert len(calls) == 1
        assert len(provider.calls) == 2
        assert any(m.role == "tool" and m.tool_call_id == "call-1" for m in provider.calls[-1])

    asyncio.run(scenario())


def test_human_answer_completes_pending_tool_exactly_once(tmp_path):
    async def scenario():
        provider = Provider([LlmResponse("", (LlmToolCall("ask-1", "request_input", '{"question":"Which module?"}'),)), final()])
        execution = Execution()
        first = await run_managed(tmp_path, provider, execution)
        assert first.ok and first.value.control.kind == "waiting_input"
        assert first.value.control.request_id == "question-1"
        execution.answer = {"request_id": "question-1", "answer": "Payments", "superseded": False}
        resumed = await run_managed(tmp_path, provider, execution)
        assert resumed.ok and resumed.value.control.kind == "completed"
        assert execution.operations == ["ask-1"]
        assert any(m.tool_call_id == "ask-1" and "Payments" in m.content for m in provider.calls[-1])

    asyncio.run(scenario())


@pytest.mark.parametrize("latest", [
    "Do not read the second file",
    "yakDB在分析导入文档的时候，如何建立的索引？用的什么技术，也没有使用embedding?",
])
def test_steering_interrupts_unexecuted_native_tool_batch(tmp_path, latest):
    async def scenario():
        execution = Execution()
        calls = []

        async def read(value, _options):
            calls.append(value["path"])
            execution.inputs = [{"seq": 10, "content": latest}]
            return ok(Observation("o", "read_file", {}, "now"))

        provider = Provider(
            [
                LlmResponse("", (LlmToolCall("one", "read_file", '{"path":"one"}'), LlmToolCall("two", "read_file", '{"path":"two"}'))),
                final(),
            ]
        )
        result = await run_managed(tmp_path, provider, execution, {"read_file": read})
        assert result.ok
        assert calls == ["one"]
        messages = provider.calls[-1]
        assert {m.tool_call_id for m in messages if m.role == "tool"} == {"one", "two"}
        assert any(m.role == "user" and latest in m.content for m in messages)
        assert f"- Objective: {latest}\n" in messages[0].content
        assert result.value.context.goal.objective == latest
        assert "If it adds a constraint" in messages[0].content
        assert "do not combine it with earlier objectives" in messages[0].content
        assert "Earlier requests in this interrupted round" in messages[0].content
        assert "Maintain" in messages[0].content

    asyncio.run(scenario())


def test_json_tool_actions_and_recoverable_failures(tmp_path):
    async def scenario():
        from loom.core import err, make_loom_error

        async def read(_value, _options):
            return err(make_loom_error("TOOL_FAILED", "missing", retryable=False))

        content = json.dumps({"action": {"kind": "tool", "target": "read_file", "description": "Read", "input": {"path": "missing"}}})
        result = await run_managed(tmp_path, Provider([LlmResponse(content), final()]), Execution(), {"read_file": read})
        assert result.ok
        assert result.value.context.state.observations[0].value["ok"] is False

    asyncio.run(scenario())


def test_window_and_token_limits_suspend_instead_of_passing(tmp_path):
    async def scenario():
        result = await run_managed(tmp_path, Provider([final()]), Execution(), limits={"max_window_chars": 10})
        assert result.ok and result.value.control.kind == "paused"
        response = final()
        provider = Provider([LlmResponse(response.content, usage=TokenUsage(5, 5, 10))])
        result = await run_managed(tmp_path, provider, Execution(), limits={"max_tokens": 5})
        assert result.ok and result.value.control.kind == "paused"

    asyncio.run(scenario())


def test_input_after_response_prevents_dispatching_old_tools(tmp_path):
    async def scenario():
        class SteeringExecution(Execution):
            def boundary(self, cp):
                if cp["phase"] == "after_llm" and cp["response"].tool_calls:
                    self.inputs = [{"seq": 5, "content": "Cancel this read"}]
                return super().boundary(cp)

        calls = []

        async def read(value, _options):
            calls.append(value)
            return ok(Observation("o", "read_file", {}, "now"))

        provider = Provider([LlmResponse("", (LlmToolCall("old", "read_file", '{"path":"old"}'),)), final()])
        result = await run_managed(tmp_path, provider, SteeringExecution(), {"read_file": read})
        assert result.ok
        assert calls == []
        assert any(m.tool_call_id == "old" and "interrupted" in m.content for m in provider.calls[-1])

    asyncio.run(scenario())


def test_workflow_boundary_and_call_budget_are_explicit_controls(tmp_path):
    async def scenario():
        planning = PlanningRuntime("auto")
        provider = Provider([LlmResponse("", (LlmToolCall("route", "continue_react", '{"reason":"direct"}'),))])
        result = await run_managed(tmp_path, provider, Execution(), planning=planning)
        assert result.ok and result.value.control.kind == "continue"
        assert planning.route.state.phase.value == "react"
        provider = Provider([LlmResponse("", (LlmToolCall("read", "read_file", '{"path":"a"}'),))])

        async def read(value, _options):
            return ok(Observation("o", "read_file", value, "now"))

        result = await run_managed(tmp_path, provider, Execution(), {"read_file": read}, limits={"max_llm_calls": 1})
        assert result.ok and result.value.control.kind == "paused"

    asyncio.run(scenario())


def test_committed_final_checkpoint_finishes_without_another_model_call(tmp_path):
    async def scenario():
        provider = Provider([final("saved report")])
        execution = Execution()
        first = await run_managed(tmp_path, provider, execution)
        assert first.ok
        restored = await run_managed(tmp_path, provider, execution)
        assert restored.ok and restored.value.output == first.value.output
        assert len(provider.calls) == 1

    asyncio.run(scenario())


def test_native_finish_stops_batch_and_resume_without_another_call(tmp_path):
    async def scenario():
        from loom.tasks.tools import make_task_tools

        provider = Provider(
            [
                LlmResponse(
                    "",
                    (
                        LlmToolCall("finish", "finish", '{"report":"Committed answer"}'),
                        LlmToolCall("stale", "shell_execute", '{"command":"touch stale"}'),
                    ),
                ),
            ]
        )
        execution = Execution()
        tools = make_task_tools(TaskRequest("Answer", workspace=tmp_path))

        async def finish(_value, _options):
            # Custom native tools need not know Loom's step-boundary metadata.
            return ok(Observation("finished", "finish", {"completed": True, "report": "Committed answer"}, "now"))

        tools["finish"] = finish
        first = await run_managed(tmp_path, provider, execution, tools)
        assert first.ok and first.value.control.kind == "completed"
        assert first.value.output == "Committed answer"
        assert not (tmp_path / "stale").exists()
        restored = await run_managed(tmp_path, provider, execution)
        assert restored.ok and restored.value.output == "Committed answer"
        assert execution.operations == ["finish"] and len(provider.calls) == 1
        execution.checkpoint.pop("terminal")
        execution.checkpoint["phase"] = "before_llm"
        legacy = await run_managed(tmp_path, provider, execution)
        assert legacy.ok and legacy.value.output == "Committed answer" and len(provider.calls) == 1

    asyncio.run(scenario())


def test_managed_progress_review_can_finish_from_committed_evidence(tmp_path):
    async def scenario():
        from loom.runtime.workflow_routing import WorkflowRoutePolicy
        from loom.tasks.tools import make_task_tools

        (tmp_path / "evidence").write_text("Already up to date; verified changes")
        planning = PlanningRuntime("auto", route_policy=WorkflowRoutePolicy(tool_call_threshold=1))
        planning.route.select_react("Inspect and summarize").unwrap()
        provider = Provider(
            [
                LlmResponse("", (LlmToolCall("read", "read_file", '{"path":"evidence"}'),)),
                LlmResponse("", (LlmToolCall("finish", "finish", '{"report":"Verified changes"}'),)),
            ]
        )
        execution = Execution()
        tools = make_task_tools(TaskRequest("Summarize changes", workspace=tmp_path))
        first = await run_managed(tmp_path, provider, execution, tools, planning)
        assert first.ok and first.value.control.kind == "continue"
        assert planning.route.state.phase.value == "reviewing"
        # The service commits this completed step before starting the next one.
        execution.checkpoint = None
        second = await run_managed(tmp_path, provider, execution, tools, planning, context=first.value.context)
        assert second.ok and second.value.control.kind == "completed"
        assert second.value.output == "Verified changes"
        assert "Already up to date" in str(provider.calls[-1])
        assert planning.route.state.phase.value == "completed" and len(provider.calls) == 2

    asyncio.run(scenario())


def test_terminal_checkpoint_honors_late_pause_then_reuses_final_response(tmp_path):
    async def scenario():
        class LatePause(Execution):
            pause = True

            def boundary(self, cp):
                directive = super().boundary(cp)
                if cp["phase"] == "step_done" and self.pause:
                    directive["control"] = {"kind": "paused", "reason": "late pause"}
                return directive

        execution = LatePause()
        provider = Provider([final("cached")])
        first = await run_managed(tmp_path, provider, execution)
        assert first.ok and first.value.control.kind == "paused"
        execution.pause = False
        resumed = await run_managed(tmp_path, provider, execution)
        assert resumed.ok and resumed.value.control.kind == "completed"
        assert len(provider.calls) == 1

    asyncio.run(scenario())


def test_request_reservation_honors_pause_before_calling_model(tmp_path):
    async def scenario():
        class PauseReservation(Execution):
            def boundary(self, cp):
                directive = super().boundary(cp)
                if cp["llm_calls"]:
                    directive["control"] = {"kind": "paused", "reason": "reserved"}
                return directive

        provider = Provider([final()])
        result = await run_managed(tmp_path, provider, PauseReservation())
        assert result.ok and result.value.control.kind == "paused"
        assert provider.calls == []

    asyncio.run(scenario())


def test_pause_at_question_checkpoint_preserves_pending_request(tmp_path):
    async def scenario():
        class PauseQuestion(Execution):
            pause = True

            def boundary(self, cp):
                directive = super().boundary(cp)
                if cp.get("pending_input") and self.pause:
                    directive["control"] = {"kind": "paused"}
                return directive

        provider = Provider([LlmResponse("", (LlmToolCall("ask", "request_input", '{"question":"Which?"}'),)), final()])
        execution = PauseQuestion()
        first = await run_managed(tmp_path, provider, execution)
        assert first.value.control.kind == "paused"
        assert execution.checkpoint["pending_input"]["request_id"] == "question-1"
        execution.pause = False
        execution.answer = {"request_id": "question-1", "answer": "Payments"}
        resumed = await run_managed(tmp_path, provider, execution)
        assert resumed.value.control.kind == "completed"
        assert execution.operations == ["ask"]

    asyncio.run(scenario())


@pytest.mark.parametrize("finish_reason", ["length", "stop"])
def test_progress_review_recovers_incomplete_report_with_complete_native_finish(tmp_path, finish_reason):
    async def scenario():
        from loom.tasks.tools import make_task_tools

        planning = PlanningRuntime("auto")
        planning.route.select_react("Inspect changes").unwrap()
        planning.route.mark_task_execution_started()
        planning.request_route_review("tool_budget", "12 task tool calls").unwrap()
        incomplete = LlmResponse('{"action":{"kind":"tool","target":"finish","input":{"report":"unfinished',
                                 finish_reason=finish_reason)
        provider = Provider([incomplete, LlmResponse("", (LlmToolCall("finish", "finish", '{"report":"Concise complete report"}'),))])
        execution = Execution()
        tools = make_task_tools(TaskRequest("Summarize changes", workspace=tmp_path))
        result = await run_managed(tmp_path, provider, execution, tools, planning)
        assert result.ok and result.value.control.kind == "completed"
        assert result.value.output == "Concise complete report"
        assert execution.operations == ["finish"]
        assert provider.tool_choices == ["required", "required"]
        feedback = provider.calls[1][-1].content
        assert "complete native tool call" in feedback and "Preserve all required outcomes" in feedback
        if finish_reason == "length":
            assert "truncated at the output token limit" in feedback

    asyncio.run(scenario())


@pytest.mark.parametrize("finish_reason", ["length", "max_tokens"])
def test_exhausted_truncated_workflow_reports_preserve_failure_details(tmp_path, finish_reason):
    async def scenario():
        invalid = LlmResponse('{"action":', finish_reason=finish_reason, usage=TokenUsage(1, 8192, 8193))
        execution = Execution()
        result = await run_managed(tmp_path, Provider([invalid] * 3), execution, planning=PlanningRuntime("auto"))
        assert result.ok and result.value.control.kind == "paused"
        assert result.value.control.reason_code == "MODEL_OUTPUT_LIMIT"
        assert execution.checkpoint["response_recovery"]["finish_reason"] == finish_reason
        assert execution.checkpoint["response_recovery"]["completion_tokens"] == 8192
        assert "truncated at the output token limit" in result.value.control.reason
        assert not execution.operations

    asyncio.run(scenario())


@pytest.mark.parametrize("content", [
    "I will call finish next",
    '{"action":{"kind":"tool","target":[],"input":{}}}',
    '{"action":{"kind":[]}}',
    '{"action":{"kind":"none"},"alternatives":17}',
    '{"action":{"kind":"none"},"alternatives":[{"kind":[]}]}',
    '{"action":{"kind":"tool","target":"read_file","input":{"path":NaN}}}',
    '{"action":{"kind":"none","input":{"report":"partial"}},"unfinished":',
])
def test_malformed_decisions_are_corrected_without_accepting_nested_fragments(tmp_path, content):
    async def scenario():
        provider = Provider([LlmResponse(content), final("Complete corrected report")])
        execution = Execution()
        result = await run_managed(tmp_path, provider, execution)
        assert result.ok and result.value.output["action"]["input"]["report"] == "Complete corrected report"
        assert len(provider.calls) == 2 and not execution.operations
        assert "No action was executed from this response" in provider.calls[1][-1].content
    asyncio.run(scenario())


def test_format_pause_resume_preserves_completed_tools_and_usage(tmp_path):
    async def scenario():
        calls = []
        async def read(value, _options):
            calls.append(value)
            return ok(Observation("evidence", "read_file", {"content": "committed evidence"}, "now"))
        invalid = LlmResponse('{"action":', usage=TokenUsage(2, 1, 3))
        execution = Execution()
        provider = Provider([LlmResponse("", (LlmToolCall("read", "read_file", '{"path":"a"}'),)), *([invalid] * 3)])
        paused = await run_managed(tmp_path, provider, execution, {"read_file": read})
        assert paused.ok and paused.value.control.reason_code == "MODEL_RESPONSE_INVALID"
        assert execution.checkpoint["phase"] == "before_llm"
        assert len(execution.checkpoint["observations"]) == 1
        assert execution.checkpoint["usage"].total_tokens == 9
        resumed_provider = Provider([final("Evidence-backed report")])
        resumed = await run_managed(tmp_path, resumed_provider, execution, {"read_file": read})
        assert resumed.ok and resumed.value.control.kind == "completed"
        assert calls == [{"path": "a"}] and execution.operations == ["read"]
        assert any("committed evidence" in (m.content or "") for m in resumed_provider.calls[0])
        assert execution.checkpoint["usage"].total_tokens == 9
    asyncio.run(scenario())


def test_invalid_native_batch_is_corrected_before_any_side_effect(tmp_path):
    async def scenario():
        calls = []
        async def read(value, _options):
            calls.append(value)
            return ok(Observation("read", "read_file", {}, "now"))
        bad = LlmResponse("", (LlmToolCall("valid", "read_file", '{"path":"a"}'), LlmToolCall("broken", "read_file", '{')))
        provider = Provider([bad, final()])
        result = await run_managed(tmp_path, provider, Execution(), {"read_file": read})
        assert result.ok and not calls
        feedback = [m for m in provider.calls[1] if m.role == "tool"]
        assert [m.tool_call_id for m in feedback] == ["valid", "broken"]
        assert all("No action was executed" in m.content for m in feedback)
    asyncio.run(scenario())


def test_resume_exhausted_workflow_response_requests_model_again_and_preserves_usage(tmp_path):
    async def scenario():
        execution = Execution()
        invalid = LlmResponse(final("old answer").content, usage=TokenUsage(2, 1, 3))
        failed = await run_managed(tmp_path, Provider([invalid] * 3), execution, planning=PlanningRuntime("auto"))
        assert failed.ok and failed.value.control.reason_code == "MODEL_RESPONSE_INVALID"
        assert execution.checkpoint["phase"] == "before_llm"
        assert execution.checkpoint["response_repair_paused"]
        execution.inputs = [{"seq": 10, "content": "Now run the query sample"}]
        provider = Provider([LlmResponse("", (LlmToolCall("route", "continue_react", '{"reason":"Run query"}'),))])
        resumed = await run_managed(tmp_path, provider, execution, planning=PlanningRuntime("auto"))
        assert resumed.ok and resumed.value.control.kind == "continue"
        assert len(provider.calls) == 1
        assert any(message.role == "user" and "Now run the query sample" in message.content for message in provider.calls[0])
        assert execution.checkpoint["llm_calls"] == 4
        assert execution.checkpoint["usage"].total_tokens == 9
        assert execution.operations == ["route"]

    asyncio.run(scenario())


def test_resume_keeps_valid_route_response_after_a_missing_tool_retry(tmp_path):
    async def scenario():
        class PauseValidResponse(Execution):
            pause = True

            def boundary(self, checkpoint):
                directive = super().boundary(checkpoint)
                if checkpoint["phase"] == "after_llm" and checkpoint["response"].tool_calls and self.pause:
                    directive["control"] = {"kind": "paused"}
                return directive

        execution = PauseValidResponse()
        provider = Provider([final(), LlmResponse("", (LlmToolCall("route", "continue_react", '{"reason":"Direct"}'),))])
        paused = await run_managed(tmp_path, provider, execution, planning=PlanningRuntime("auto"))
        assert paused.ok and paused.value.control.kind == "paused"
        assert execution.checkpoint["response_repair_attempts"] == 1
        execution.pause = False
        resumed = await run_managed(tmp_path, provider, execution, planning=PlanningRuntime("auto"))
        assert resumed.ok and resumed.value.control.kind == "continue"
        assert len(provider.calls) == 2
        assert execution.operations == ["route"]

    asyncio.run(scenario())


@pytest.mark.parametrize("native", [False, True])
def test_progress_review_rejects_task_call_and_explains_required_action(tmp_path, native):
    async def scenario():
        planning = PlanningRuntime("auto")
        planning.route.select_react("Inspect changes").unwrap()
        planning.route.mark_task_execution_started()
        planning.request_route_review("tool_budget", "12 task tool calls").unwrap()
        invalid = (
            LlmResponse("", (LlmToolCall("wrong", "shell_execute", '{"command":"touch wrong"}'),))
            if native
            else LlmResponse(json.dumps({"reasoning": "Missing commit history", "action": {
                "kind": "tool", "target": "shell_execute", "input": {"command": "touch wrong"},
            }}))
        )
        selected = LlmResponse(json.dumps({"reasoning": "One history query remains", "action": {
            "kind": "tool", "target": "continue_react", "input": {
                "reason": "A read-only query closes the gap", "evidence_gap": "Three commits unidentified", "next_action": "Read full git log",
            },
        }}))
        provider = Provider([invalid, selected])
        execution = Execution()
        result = await run_managed(tmp_path, provider, execution, planning=planning)
        assert result.ok and result.value.control.kind == "continue"
        assert planning.route.state.phase.value == "react"
        assert len(execution.operations) == 1
        assert not (tmp_path / "wrong").exists()
        feedback = provider.calls[1][-1].content
        assert "shell_execute is unavailable" in feedback
        assert '"target":"continue_react"' in feedback
        assert '"input":{' in feedback
        assert "Three commits unidentified" in planning.route.state.reason
        if native:
            assert provider.calls[1][-2].tool_call_id == "wrong"
            assert "unavailable" in provider.calls[1][-2].content

    asyncio.run(scenario())


def test_yakdb_progress_review_failure_is_bounded_and_resume_corrects_field_only_response(tmp_path):
    async def scenario():
        planning = PlanningRuntime("auto")
        planning.route.select_react("Inspect changes").unwrap()
        planning.route.mark_task_execution_started()
        planning.request_route_review("tool_budget", "12 task tool calls").unwrap()
        execution = Execution()
        wrong_action = LlmResponse(json.dumps({"reasoning": "One cheap read closes the gap", "action": {
            "kind": "tool", "target": "shell_execute", "input": {"command": "git log"},
        }}), usage=TokenUsage(2, 1, 3))
        fields_only = LlmResponse(json.dumps({
            "reasoning": "Update verified, history incomplete", "evidence_gap": "Three commits unidentified", "next_action": "Read full git log",
        }), usage=TokenUsage(2, 1, 3))
        provider = Provider([wrong_action, fields_only, fields_only])
        failed = await run_managed(tmp_path, provider, execution, planning=planning)
        assert failed.ok and failed.value.control.reason_code == "MODEL_RESPONSE_INVALID"
        assert len(provider.calls) == 3 and execution.operations == []
        assert tuple(execution.checkpoint["response_recovery"]["available_tools"]) == ("enter_plan", "continue_react", "finish")
        selected = LlmResponse("", (LlmToolCall("route", "continue_react", json.dumps({
            "reason": "Read-only lookup", "evidence_gap": "Three commits unidentified", "next_action": "Read full git log",
        })),))
        retry_provider = Provider([selected])
        resumed = await run_managed(tmp_path, retry_provider, execution, planning=PlanningRuntime("auto"))
        assert resumed.ok and resumed.value.control.kind == "continue"
        assert "No executable tool call was found" in retry_provider.calls[0][-1].content
        assert execution.checkpoint["llm_calls"] == 4
        assert execution.checkpoint["usage"].total_tokens == 9
        assert execution.operations == ["route"]

    asyncio.run(scenario())


@pytest.mark.parametrize("arguments", ['{"path":"a", }', '[]', '{"path":"a"', '{}', '{"path":17}'])
def test_malformed_tool_arguments_return_feedback_without_executing_and_can_recover(tmp_path, arguments):
    async def scenario():
        calls = []

        async def read(value, _options):
            calls.append(value)
            return ok(Observation("read", "read_file", {"content": "evidence"}, "now"))

        provider = Provider([
            LlmResponse("", (LlmToolCall("bad", "read_file", arguments),)),
            LlmResponse("", (LlmToolCall("fixed", "read_file", '{"path":"a"}'),)), final(),
        ])
        execution = Execution()
        result = await run_managed(tmp_path, provider, execution, {"read_file": read})
        assert result.ok and result.value.control.kind == "completed"
        assert calls == [{"path": "a"}]
        assert execution.operations == ["fixed"]
        feedback = [m for m in provider.calls[1] if m.role == "tool" and m.tool_call_id == "bad"]
        assert len(feedback) == 1 and "No action was executed" in feedback[0].content

    asyncio.run(scenario())


def test_budget_reserves_one_tool_free_partial_report_and_stops_batch(tmp_path):
    async def scenario():
        provider = Provider([
            LlmResponse("", (LlmToolCall("first", "read_file", '{"path":"a"}'),)),
            LlmResponse("Completed: read the evidence. Remaining: verify the implementation."),
        ])
        calls = []
        async def read(value, _options):
            calls.append(value)
            return ok(Observation("o", "read_file", {"content": "evidence"}, "now"))
        execution = Execution()
        result = await run_managed(tmp_path, provider, execution, {"read_file": read}, limits={"max_llm_calls": 2})
        assert result.ok and result.value.control.kind == "paused"
        assert "Remaining:" in result.value.output
        assert not calls  # Last remaining call is synthesis, not more tool work.
        assert result.value.control.reason_code == "MODEL_CALL_BUDGET_EXCEEDED"
        assert len(provider.calls) == 2
        assert "No tools are available" in provider.calls[-1][0].content
        assert result.value.context.state.scratch["partial_report"]["reason"]
    asyncio.run(scenario())


def test_time_reserve_uses_active_execution_time_and_reports_partial_work(tmp_path):
    async def scenario():
        class TimedExecution(Execution):
            def boundary(self, checkpoint):
                return {**super().boundary(checkpoint), "active_seconds": 91}
        provider = Provider([LlmResponse("Completed: inspected sources. Remaining: validate recommendations.")])
        result = await run_managed(tmp_path, provider, TimedExecution(), limits={"max_duration_seconds": 100})
        assert result.ok and result.value.control.kind == "paused"
        assert "Time budget" in result.value.control.reason
        assert result.value.control.reason_code == "ACTIVE_TIME_BUDGET_EXCEEDED"
        assert "Remaining" in result.value.output
        assert len(provider.calls) == 1
    asyncio.run(scenario())


def test_time_reserve_in_tool_batch_keeps_recovery_code(tmp_path):
    async def scenario():
        class TimedExecution(Execution):
            def boundary(self, checkpoint):
                return {**super().boundary(checkpoint), 'active_seconds': 91 if checkpoint.get('calls') else 0}

        provider = Provider([LlmResponse('', (LlmToolCall('read', 'read_file', '{"path":"a"}'),)), LlmResponse('Partial report')])
        async def read(*args):
            pytest.fail('The reserved time must not execute another tool')
        result = await run_managed(tmp_path, provider, TimedExecution(), {'read_file': read}, limits={'max_duration_seconds': 100})
        assert result.value.control.reason_code == 'ACTIVE_TIME_BUDGET_EXCEEDED'
    asyncio.run(scenario())


def test_progress_records_repeated_workspace_reads_without_copying_source_text():
    from loom.llm.progress import guidance, record, stop_reason
    from loom.service.contracts import LIMITS

    cp = {"llm_calls": 10, "usage": TokenUsage()}
    for i in range(10):
        record(cp, "read_file", {}, Observation(str(i), "read_file", {"path": "app/page.ts", "content": "private text"}, "now"))
    assert stop_reason(cp, LIMITS) is None
    assert cp["progress"]["evidence"] == [{"source": "app/page.ts", "text": "read_file × 10"}]
    prompt = guidance(cp, LIMITS)
    assert "Repeated file reads: 9" in prompt and "private text" not in prompt


def test_retrieval_ledger_detects_rephrased_queries_without_new_evidence():
    from loom.llm.progress import record, stop_reason
    from loom.service.contracts import LIMITS
    cp = {"llm_calls": 10, "usage": TokenUsage()}
    for i in range(9):
        record(cp, "knowledge_search", {"query": f"different query {i}"},
               Observation(str(i), "knowledge_search", {"matches": [{"source_id": "book#p1", "text": "Same evidence"}]}, "now"))
    assert "no new readable evidence" in stop_reason(cp, LIMITS)
    assert len(cp["progress"]["evidence"]) == 1
    record(cp, "knowledge_read", {}, Observation("new", "knowledge_read", {"source_id": "book#p2", "text": "New page"}, "now"))
    assert stop_reason(cp, LIMITS) is None
    assert cp["progress"]["stale"] == 0


def test_token_reserve_uses_recent_request_cost():
    from loom.llm.progress import stop_reason
    from loom.service.contracts import LIMITS
    cp = {"llm_calls": 4, "usage": TokenUsage(8000, 0, 8000), "last_call_tokens": 1500}
    assert "Token budget" in stop_reason(cp, {**LIMITS, "max_tokens": 10000})


def test_repeated_search_loop_yields_report_instead_of_exhausting_budget(tmp_path):
    async def scenario():
        from dataclasses import replace

        from loom.core import ToolRef
        context = make_task_context(TaskRequest("Research a learning roadmap", workspace=tmp_path), plan_mode="off").unwrap()
        context = replace(context, affordances=replace(context.affordances, tools=(*context.affordances.tools,
                          ToolRef("knowledge_search", "Search evidence", input_schema={"type": "object"}))))
        responses = [LlmResponse("", (LlmToolCall(str(i), "knowledge_search", json.dumps({"query": f"topic {i}"})),)) for i in range(9)]
        provider = Provider([*responses, LlmResponse("Completed: found the source. Remaining: verify specific recommendations.")])
        calls = []
        async def search(value, _options):
            calls.append(value)
            return ok(Observation("o", "knowledge_search", {"matches": [{"source_id": "book#p1", "text": "The same facts"}]}, "now"))
        result = await run_managed(tmp_path, provider, Execution(), {"knowledge_search": search}, context=context)
        assert result.ok and result.value.control.kind == "paused"
        assert "no new readable evidence" in result.value.control.reason
        assert "Remaining:" in result.value.output
        assert len(calls) == 9 and len(provider.calls) == 10
        assert len(result.value.context.state.scratch["run_progress"]["ledger"]["evidence"]) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize('limit,last,threshold', [(300000, 45419, 209162), (300000, 40886, 218228), (300000, 0, 255000), (300000, 200000, 60000)])
def test_token_wrap_up_threshold_and_message_are_explicit(limit, last, threshold):
    from loom.llm.progress import stop_reason, token_budget_status
    from loom.service.contracts import LIMITS

    cp = {'llm_calls': 1, 'usage': TokenUsage(threshold - 1, 0, threshold - 1), 'last_call_tokens': last}
    limits = {**LIMITS, 'max_tokens': limit}
    assert stop_reason(cp, limits) is None
    cp['usage'] = TokenUsage(threshold, 0, threshold)
    reason = stop_reason(cp, limits)
    assert f'used {threshold:,}/{limit:,}' in reason
    assert f'wrap-up threshold {threshold:,}' in reason
    assert f'reserved {limit - threshold:,}' in reason
    assert token_budget_status(threshold, limit, last)['wrap_up_at'] == threshold


def test_paused_assembly_update_discards_pending_calls_but_keeps_completed_evidence(tmp_path):
    async def scenario():
        calls = []

        async def read(value, _options):
            calls.append(value['path'])
            return ok(Observation('read-first', 'read_file', {'content': 'evidence'}, 'now'))

        provider = Provider([LlmResponse('', (
            LlmToolCall('first', 'read_file', '{"path":"a"}'),
            LlmToolCall('stale', 'read_file', '{"path":"b"}'),
        )), final()])
        execution = Execution()
        execution.pause_after_tool = True
        paused = await run_managed(tmp_path, provider, execution, {'read_file': read})
        assert paused.value.control.kind == 'paused'
        execution.pause_after_tool = False
        execution.assembly_revision = 5
        result = await run_managed(tmp_path, provider, execution, {'read_file': read})
        assert result.ok and result.value.control.kind == 'completed'
        assert calls == ['a']
        assert any(m.tool_call_id == 'first' and 'evidence' in m.content for m in provider.calls[-1])
        assert any(m.tool_call_id == 'stale' and 'interrupted' in m.content for m in provider.calls[-1])
        assert execution.checkpoint['assembly_revision'] == 5
    asyncio.run(scenario())


def test_unavailable_json_tool_action_is_not_a_completion_candidate(tmp_path):
    async def scenario():
        provider = Provider([
            LlmResponse(json.dumps({'action': {'kind': 'tool', 'target': 'not_visible', 'input': {}}})),
            final('Actual final report'),
        ])
        execution = Execution()
        result = await run_managed(tmp_path, provider, execution)
        assert result.ok and result.value.control.kind == 'completed'
        assert len(provider.calls) == 2
        assert not execution.operations
        assert any('No action was executed from this response' in m.content for m in provider.calls[-1])
    asyncio.run(scenario())
