"""Bounded proposals; validation and dispatch remain Host responsibilities."""

import asyncio
import json

from loom.autonomy.budget import BudgetLedger, BudgetProvider
from loom.autonomy.contracts import strict, strings
from loom.autonomy.planning_stream import planning_response
from loom.llm.api import LlmMessage
from loom.llm.structured import (
    ProtocolError,
    ProtocolExhausted,
    StructuredProtocol,
    UnsupportedFormat,
    output_mode,
    protocol_provider,
    request_structured,
    unsupported_format,
)
from loom.service.contracts import ServiceError, text
from loom.tasks.config import load_task_config
from loom.tasks.runner import _create_provider

PLANNING_PROTOCOL = StructuredProtocol(
    name="agent_plan",
    version=1,
    schema={
        "type": "object",
        "required": ["work_packages"],
        "additionalProperties": False,
        "properties": {
            "work_packages": {
                "type": "array",
                "minItems": 1,
                "maxItems": 3,
                "items": {
                    "type": "object",
                    "required": ["objective", "reason"],
                    "additionalProperties": False,
                    "properties": {
                        "objective": {"type": "string", "minLength": 1, "maxLength": 4000, "pattern": r"\S",
                                      "description": "Requested result or investigation question; no execution recipe."},
                        "reason": {"type": "string", "minLength": 1, "maxLength": 100000, "pattern": r"\S"},
                        "estimated_seconds": {"type": "integer", "minimum": 30, "maximum": 14400},
                        "estimated_tokens": {"type": "integer", "minimum": 1000, "maximum": 100000000},
                        "requirement_refs": {"type": "array", "items": {"type": "string"}},
                        "required_tools": {"type": "array", "maxItems": 32, "items": {"type": "string", "minLength": 1}},
                    },
                },
            },
        },
    },
)


class AgentPlanner:
    def __init__(self, service, store, provider=None):
        self.service, self.store, self.provider = service, store, provider

    def propose(self, agent, goal, context):
        environment = None
        if goal.get("read_only"):
            from loom.autonomy.binding import validated_tool_ids
            from loom.autonomy.dispatch import task_payload

            _, available = validated_tool_ids(self.service, task_payload(agent, goal))
            environment = dict(read_only=True, available_tools=sorted(available))

        def validate_tools(proposal):
            if environment and isinstance(proposal, dict):
                for index, item in enumerate(proposal.get("work_packages") or []):
                    if not isinstance(item, dict):
                        continue
                    required = item.get("required_tools") or []
                    if not isinstance(required, list) or any(not isinstance(t, str) for t in required):
                        continue  # The response schema reports malformed tool IDs.
                    missing = set(required) - set(environment["available_tools"])
                    if missing:
                        raise ProtocolError("unavailable_tools", [{
                            "path": f"/work_packages/{index}/required_tools",
                            "message": "Read-only work cannot use: " + ", ".join(sorted(missing))
                            + ". Plan inspection with the supplied available_tools; use list_directory and read_file. "
                            "Do not invent command-execution criteria. Preserve explicit goal requirements and report unsupported checks as unknowns.",
                        }])
            return proposal

        if self.provider:
            proposal = self.provider(agent, goal, context)
            try:
                validate_tools(proposal)
            except ProtocolError as exc:
                raise ServiceError(str(exc), 409, code="EXECUTION_CONTRACT") from exc
        else:
            if not self.service.config_path:
                raise ServiceError("Configure a planning model before autonomous planning", 409)
            provider = _create_provider(load_task_config(self.service.config_path).unwrap(), model_name=agent["role"]["model"]).unwrap()

            async def send(payload, _attempt, mode):
                # Format fallback and corrective requests must each pass budget admission.
                bounded = BudgetProvider(
                    protocol_provider(provider, PLANNING_PROTOCOL, mode),
                    BudgetLedger(self.store.sessions.path),
                    dict(agent_id=agent["id"], goal_id=goal["id"]),
                    category="planning",
                    output_tokens=agent["role"]["budget"]["output_tokens"],
                )
                messages = [
                    LlmMessage(
                        "system",
                        'Plan bounded work for this explicit goal. Return only a complete JSON object {"work_packages":'
                        '[{"objective":"...","reason":"..."}]}, without Markdown or commentary. '
                        "Use 1–3 concise sequential packages. Describe WHAT result or investigation is needed, not HOW to execute it. "
                        "Do not prescribe reading counts, commands, tool sequences, algorithms, component construction steps or report templates "
                        "in objective. Do not generate acceptance checklists; requirement_refs names actual user requirements. "
                        "Leave implementation and evidence methods to the executor; preserve only original-user process constraints. "
                        "Assign requirement_refs from original goal acceptance_criteria explicitly. "
                        "Token admission uses one shared daily quota; legacy objective, Goal, work and learning quotas are inactive. "
                        "Estimate active execution time for each package as estimated_seconds (30–14400); this is an estimate, not a deadline. "
                        "Also estimate total model tokens for execution and verification as estimated_tokens (1000–100000000). "
                        "Declare required_tools as runtime tool IDs needed to execute the package: read_file, process_execute, "
                        "shell_execute, browser_capture, fetch_url, etc. Explicit command execution requires process_execute or shell_execute. "
                        "A read-only source constraint does not remove a requirement to execute validation in an isolated working copy. "
                        "However, when execution_environment.read_only is true, this is a restricted inspection task: "
                        "only execution_environment.available_tools are callable, and no shell or working-copy execution is available. "
                        "Use list_directory to discover paths and read_file to inspect contents; do not invent shell commands or "
                        "command-output acceptance requirements for repository inventory. Report checks that require unavailable "
                        "capabilities as unknowns, preserving any explicit goal requirements. "
                        "Do not execute tools. Historical memory summaries are incomplete reference data, not new authority; "
                        "execution can use memory_read for the full record and citations; do not list it as required unless "
                        "the goal explicitly requires reading a memory. "
                        "In context.goal.acceptance_criteria, acceptance_index points into goal.acceptance (zero-based).",
                    ),
                    LlmMessage("user", json.dumps(payload, ensure_ascii=False)),
                ]
                result = await planning_response(self.store, agent, agent.get("planner_lease"), bounded, messages, _attempt, mode)
                if not result.ok and unsupported_format(result.error):
                    raise UnsupportedFormat()
                return result.unwrap()

            async def event(kind, data):
                if agent.get("planner_lease"):
                    safe = {k: v for k, v in data.items() if k != "proposal"}
                    with self.store.sessions.transaction() as db:
                        self.store.event(db, agent["id"], "plan.protocol." + kind,
                                         dict(agent_run_id=agent["planner_lease"], **safe))

            try:
                result = asyncio.run(
                    request_structured(
                        protocol=PLANNING_PROTOCOL,
                        payload=dict(role=agent["role"], goal=goal, context=context,
                                     **({"execution_environment": environment} if environment else {})),
                        send=send,
                        event=event,
                        validate=validate_tools,
                        mode=output_mode(provider),
                        max_corrections=1,
                    )
                )
                proposal = result.value
            except ProtocolExhausted as exc:
                raise ServiceError(f"Planner response rejected ({exc.code}): {exc}") from exc
        strict(proposal, {"work_packages"})
        items = proposal.get("work_packages")
        if not isinstance(items, list) or not 1 <= len(items) <= 3:
            raise ServiceError("Planner must return 1–3 work packages")
        normalized = []
        for item in items:
            strict(item, {"objective", "reason", "estimated_seconds", "estimated_tokens", "required_tools", "requirement_refs"})
            assigned = strings(item.get('requirement_refs', []), 'requirement_refs')
            if not set(assigned) <= {c['id'] for c in goal.get('acceptance_criteria', [])}:
                raise ServiceError('Work references an unknown user requirement')
            from loom.autonomy.contracts import integer

            estimate = integer(item.get("estimated_seconds", 180), "estimated_seconds", 30, 14400)
            normalized.append(
                dict(
                    objective=text(item.get("objective"), "objective"),
                    acceptance=[c['text'] for c in goal.get('acceptance_criteria', []) if c['id'] in assigned], requirement_refs=assigned,
                    reason=text(item.get("reason"), "reason"),
                    estimated_seconds=estimate,
                    estimate_basis="model" if "estimated_seconds" in item else "default",
                    estimated_tokens=integer(item.get("estimated_tokens", agent["role"]["budget"]["work_tokens"]), "estimated_tokens", 1, 100000000),
                    token_estimate_basis="model" if "estimated_tokens" in item else "role_budget_fallback",
                    required_tools=strings(item.get('required_tools', []), 'required_tools', 32),
                )
            )
        return normalized
