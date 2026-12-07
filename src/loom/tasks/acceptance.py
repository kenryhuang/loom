"""Success definition lifecycle and host-owned completion orchestration."""

from __future__ import annotations

import json
import os
import time
from copy import deepcopy

from jsonschema import Draft202012Validator, ValidationError

from loom.core import now_iso, thaw_json
from loom.llm.context_budget import estimate_message_tokens, model_context_window
from loom.llm.request_options import materialize_request_options
from loom.tasks.acceptance_contract import require_evidence_tool
from loom.tasks.success_contract import DefinitionError, assert_frozen, intent_record
from loom.tasks.workspace_probe import IGNORE, ManifestUnavailable, bound_path, digest, manifest, probe

DEFAULTS = {
    "max_methods": 16, "max_model_calls": 24, "max_seconds": 600, "model_timeout_seconds": 120,
    "max_repairs": 2, "max_prompt_chars": None, "context_window_percent": 60,
    "max_output_tokens": 512 * 1024, "command_timeout_seconds": 60,
    "evidence_view_tokens": 24000, "max_evidence_pages": 16,
    "max_work_attempts": 2, "page_max_output_tokens": 8192,
    "review_max_output_tokens": 8192, "probe_max_calls": 6, "probe_max_seconds": 60,
    "probe_max_bytes": 131072, "definition_max_rounds": 2,
}

class AcceptanceBlocked(ValueError):
    def __init__(self, message, code="ACCEPTANCE_BLOCKED"):
        super().__init__(message)
        self.code = code


def _directory_deliverable(path, check):
    """A directory deliverable passes when it holds content; contains assertions
    may be satisfied by any bounded file inside. Symlinks stay out of scope."""
    entries, pending, visited = [], [path], 0
    while pending:
        for child in pending.pop().iterdir():
            visited += 1
            if visited > 200:
                return {'status': 'blocked', 'reason': 'Directory evidence exceeds the bounded view'}, {}
            if child.is_symlink():
                continue
            if child.is_dir():
                pending.append(child)
            elif child.is_file():
                entries.append(child)
    entries.sort()
    if not entries:
        return {"status": "failed", "reason": f"Deliverable directory is empty: {check['path']}"}, {}
    remaining = list(check.get("contains", []))
    for entry in entries[:200]:
        if not remaining:
            break
        if entry.stat().st_size > 100000:
            continue
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        remaining = [value for value in remaining if value not in text]
    if remaining:
        return {"status": "failed", "reason": f"Deliverable directory content lacks expected assertions: {check['path']}"}, {}
    return {"status": "passed", "reason": "Artifact directory checked"}, {
        "path": check["path"], "files": [str(p.relative_to(path)) for p in entries[:100]]}


class AcceptanceResponseInvalid(AcceptanceBlocked):
    """The provider returned an invalid structured response, eligible for bounded repair."""


class AcceptanceController:
    def __init__(self, assembly, config=None):
        self.assembly = assembly
        self._configured_limits = dict(config or {})
        self.intent = intent_record(assembly.request)
        self.data = dict(
            lifecycle="draft", intent=deepcopy(self.intent), contract=None, draft=None, definition_rounds=0,
            probe=dict(calls=0, bytes=0, seconds=0, observations=[]),
            goal_digest=self.intent["digest"], goal=deepcopy(self.intent), profile=None,
            plan=None, history=[], results=[], issues=[], state="not_ready", reason="Success is not yet defined",
            revision=0, model_calls=0, elapsed_seconds=0, attempts=0, failed_attempts=0, repair_rounds=0,
            feedback=None, feedback_history=[], write_epoch=0, candidate=None, pending_operations={},
            protocol_requests={}, counters=dict(protocol_recovery=0, evidence=0, business_repair=0),
        )
        self.verifying = False
        self._completion_receipt = None
        self._verification_binding = None

    @property
    def root(self):
        return self.assembly.tool_request.workspace

    @property
    def config(self):
        provider = getattr(self.assembly, 'acceptance_provider', None)
        from loom.llm.request_options import materialize_request_options

        options = materialize_request_options(getattr(provider, 'request_options', {}))
        thinking = options.get('enable_thinking') is True or options.get('reasoning_effort') not in {None, 'none'}
        defaults = {**DEFAULTS, 'model_timeout_seconds': 180} if thinking else DEFAULTS
        return {**defaults, **self._configured_limits}

    def can_repair(self):
        return self.data['repair_rounds'] < self.config['max_repairs']

    def repair_limit_reason(self):
        return 'Business repair budget exhausted; frozen requirements remain unmet'

    def require_model_budget(self, calls=1):
        remaining = self.config['max_seconds'] - self.data['elapsed_seconds']
        if self.data['model_calls'] + calls > self.config['max_model_calls'] or remaining <= 0:
            raise AcceptanceBlocked('Verification allocation exhausted; explicit Resume may grant resources without changing success',
                                    code='ACCEPTANCE_BUDGET_EXHAUSTED')
        return remaining

    def snapshot(self):
        return deepcopy(self.data)

    def restore(self, value):
        if 'lifecycle' not in value or 'contract' not in value:
            raise DefinitionError('Old verify checkpoints cannot be resumed')
        if value.get('intent') != self.intent:
            raise DefinitionError('Restored intent differs; use an explicit user task revision')
        if value['contract']:
            assert_frozen(value['contract'], self.intent)
        self.data = deepcopy(value)
        self._completion_receipt = None
        self._verification_binding = None

    def goal(self, context):
        # Generated context and solver messages cannot rewrite the entry-point intent.
        if self.data['intent'] != self.intent:
            raise DefinitionError('Original intent was modified')
        return self.data['goal_digest']

    async def apply_user_inputs(self, inputs, runtime):
        """Only the host's authenticated input boundary calls this; no model tool exposes it."""
        from dataclasses import replace

        from loom.llm.structured import StructuredProtocol
        from loom.tasks.success_contract import TEXT, obj

        seen = set(self.data.get('user_input_ids', []))
        fresh = [i for i in inputs if i['command_id'] not in seen]
        if not fresh:
            return
        result = await self.structured(runtime, 'user_success_revision',
            'Classify authenticated user guidance against the frozen success definition. Does the user explicitly change '
            'the required outcome, restriction, mandatory nature or evidence strength? Continue, retry, status questions '
            'and method suggestions do not change success. Return changes_success and a concrete reason citing the user text. '
            'Do not infer authorization from the executor or from a candidate; none is supplied.',
            dict(intent=self.intent, contract=self.data['contract'], user_inputs=fresh),
            StructuredProtocol('user_success_revision', 1, obj(dict(changes_success=dict(type='boolean'), reason=TEXT))), lambda v: v)
        if result['changes_success'] and self.data['pending_operations']:
            raise DefinitionError('Reconcile interrupted operations before applying the user success revision')
        self.data.setdefault('user_input_ids', []).extend(i['command_id'] for i in fresh)
        self.data['history'].append(dict(user_inputs=deepcopy(fresh), classification=result,
                                         previous_contract=deepcopy(self.data['contract'])))
        if not result['changes_success']:
            return
        revised = deepcopy(self.intent)
        revised['sources'].extend(dict(id='user:message:' + i['command_id'], text=i['content'], kind='objective') for i in fresh)
        revised['scope'] += '\nUser revision: ' + '\n'.join(i['content'] for i in fresh)
        revised['digest'] = digest({k: v for k, v in revised.items() if k != 'digest'})
        self.intent = revised
        self.assembly.request = replace(self.assembly.request, metadata={**self.assembly.request.metadata, 'success_intent': revised})
        for row in self.assembly._acceptance_calls:
            row['goal_digest'] = revised['digest']  # Raw observations can be rejudged; no old verdict is reused.
        self.data.update(intent=deepcopy(revised), goal=deepcopy(revised), goal_digest=revised['digest'],
                         contract=None, draft=None, plan=None, results=[], issues=[], candidate=None, lifecycle='draft',
                         definition_rounds=0, state='not_ready', reason='User authorized a success revision',
                         probe=dict(calls=0, bytes=0, seconds=0, observations=[]), profile=None, feedback=None)
        for key in ('binding', 'assessed_progress', 'pending_draft', 'cause_code', 'definition_review', 'decision', 'definition_proposal'):
            self.data.pop(key, None)
        self._completion_receipt = None
        await self.emit(runtime, 'acceptance.intent.revised', authority='user', changes=result['reason'])

    def require_frozen(self):
        assert_frozen(self.data['contract'], self.intent)
        if self.data.get('definition_proposal'):
            raise DefinitionError('A success definition proposal awaits user authority')
        if self.data['lifecycle'] != 'frozen':
            raise DefinitionError('Success definition is not frozen')

    def invalidate(self, reason):
        invalidated = self.data['state'] == 'passed'
        self._completion_receipt = None
        self.data['write_epoch'] += 1
        self.data.update(state='not_ready', reason=reason)
        self.data.pop('decision', None)
        return invalidated

    async def emit(self, runtime, kind, **fields):
        from loom.tasks.acceptance_ledger import record_activity

        record_activity(self, kind, fields)
        event = {
            "type": kind,
            "run_id": runtime.run_id,
            "loop_id": runtime.loop_id,
            "trace_id": runtime.trace_id,
            "at": now_iso(),
            "goal_digest": self.data["goal_digest"],
            "goal_revision": getattr(self.assembly.execution, "goal_revision", 0),
            "acceptance": self.public(),
            **fields,
        }
        if kind.startswith("acceptance.feedback."):
            event["event_id"] = f"{fields.get('feedback_id')}:{kind}"
            cp = self.assembly._acceptance_cp
            if self.assembly.execution and cp:
                cp["task_events"] = [event]
            self.assembly.persist_acceptance()
        # State is durable before event delivery; UI failure cannot erase work.
        self.assembly.persist_acceptance()
        (await runtime.trace_sink.emit(event)).unwrap()
        self.assembly.persist_acceptance()

    def public(self):
        from loom.tasks.acceptance_budget import public_budget
        from loom.tasks.acceptance_ledger import public_progress
        return {**{k: deepcopy(self.data[k]) for k in (
            'lifecycle', 'intent', 'contract', 'draft', 'plan', 'results', 'issues', 'state', 'reason',
            'revision', 'attempts', 'elapsed_seconds', 'goal_digest', 'feedback', 'counters')},
            'budget': public_budget(self), 'task_budget': self.assembly.acceptance_task_budget(),
            'verification_progress': public_progress(self),
            **{k: deepcopy(self.data.get(k)) for k in ('decision', 'protocol', 'cause_code', 'candidate_ref',
                                                       'input_budget', 'cache', 'verification_sequence', 'definition_proposal')}}

    def input_budget(self, prompt="", content="", *, provider=None, images=()):
        provider = provider or self.assembly.acceptance_provider
        from loom.llm.images import image_tokens

        window, source = model_context_window(provider)
        input_tokens = window * self.config["context_window_percent"] // 100
        output_tokens = min(self.config["max_output_tokens"], getattr(provider, "max_completion_tokens", None) or self.config["max_output_tokens"],
                            window - input_tokens)
        return {"model": getattr(provider, "model", None), "context_window_tokens": window, "context_source": source,
                "context_window_percent": self.config["context_window_percent"], "max_input_tokens": input_tokens,
                "estimated_input_tokens": estimate_message_tokens(prompt, content) + image_tokens(images, provider), "max_output_tokens": output_tokens,
                "max_prompt_chars": self.config["max_prompt_chars"], "input_chars": len(prompt) + len(content),
                "token_count_basis": "estimate_ascii_3_non_ascii_utf8"}

    async def model(self, runtime, stage, prompt, payload, *, protocol=None, mode="text", raw_response=False, provider=None, images=()):
        from loom.host_environment import format_execution_environment
        from loom.llm.structured import ProtocolError, native_schema, parse_response

        prompt += "\n\n" + format_execution_environment(self.assembly.execution_environment())
        self.assembly.require_acceptance_model_budget()
        remaining = self.require_model_budget()
        text = json.dumps(payload, ensure_ascii=False)
        schema_text = json.dumps(native_schema(protocol.schema), ensure_ascii=False) if protocol and mode == "json_schema" else ""
        budget = self.input_budget(prompt, text + schema_text, provider=provider, images=images)
        self.data["input_budget"] = budget
        if self.config["max_prompt_chars"] is not None and budget["input_chars"] > self.config["max_prompt_chars"]:
            raise AcceptanceBlocked(
                f"Acceptance input has {budget['input_chars']} characters; explicit task max_prompt_chars is {self.config['max_prompt_chars']}",
                code="ACCEPTANCE_INPUT_BUDGET",
            )
        if budget["estimated_input_tokens"] > budget["max_input_tokens"]:
            raise AcceptanceBlocked(
                f"Acceptance input is estimated at {budget['estimated_input_tokens']} tokens; limit is {budget['max_input_tokens']} "
                f"({budget['context_window_percent']}% of {budget['context_window_tokens']} context tokens, {budget['context_source']}). "
                "Reduce verification evidence or configure the verification model's context_window_tokens; do not modify deliverables to bypass this limit.",
                code="ACCEPTANCE_INPUT_BUDGET",
            )
        if self.assembly.execution and (poll := getattr(self.assembly.execution, 'poll_control', None)) and (directive := poll()):
            raise AcceptanceBlocked(directive.get('reason', 'Task interrupted'), code=directive.get('code') or 'ACCEPTANCE_INTERRUPTED')
        self.data["model_calls"] += 1
        started = time.monotonic()
        try:
            options = {"protocol": protocol, "mode": mode} if protocol else {}
            if provider is not None:
                options["provider"] = provider
            if images:
                options["images"] = images
            response = await self.assembly.acceptance_model_request(
                runtime, stage, prompt, text, min(remaining, self.config["model_timeout_seconds"]), **options,
            )
            if raw_response:
                return response
            value, _ = parse_response(response)
            if not isinstance(value, dict):
                raise AcceptanceResponseInvalid("Acceptance response must be a JSON object")
            return value
        except ProtocolError as exc:
            if raw_response:
                raise
            raise AcceptanceResponseInvalid(str(exc)) from exc
        except TimeoutError as exc:
            raise AcceptanceBlocked(f"Acceptance {stage} request timed out", code="ACCEPTANCE_TIMEOUT") from exc
        finally:
            self.data["elapsed_seconds"] += time.monotonic() - started

    async def structured(self, runtime, stage, prompt, payload, protocol, validate, *, provider=None, images=()):
        # Persist protocol exhaustion by input identity. Repeated finish cannot buy another correction.
        key = digest(dict(stage=stage, prompt=prompt, payload=payload, protocol=protocol.identity, schema=protocol.schema,
                          provider=getattr(provider or self.assembly.acceptance_provider, 'model', None)))
        saved = self.data['protocol_requests'].get(key)
        if saved:
            if 'value' in saved:
                return validate(deepcopy(saved['value']))
            raise AcceptanceBlocked(saved['error'], code='ACCEPTANCE_PROTOCOL')
        try:
            value = await self._structured(runtime, stage, prompt, payload, protocol, validate, provider=provider, images=images)
        except AcceptanceBlocked as exc:
            if exc.code in {'ACCEPTANCE_PROTOCOL', 'ACCEPTANCE_OUTPUT_BUDGET'}:
                self.data['protocol_requests'][key] = dict(error=str(exc))
                self.data['counters']['protocol_recovery'] += 1
                self.assembly.persist_acceptance()
            raise
        self.data['protocol_requests'][key] = dict(value=deepcopy(value))
        self.assembly.persist_acceptance()
        return value

    async def _structured(self, runtime, stage, prompt, payload, protocol, validate, *, provider=None, images=()):
        from loom.llm.structured import ProtocolError, ProtocolExhausted, output_mode, request_structured

        provider = provider or self.assembly.acceptance_provider
        mode_key = digest({"model": getattr(provider, "model", None), "endpoint": getattr(provider, "base_url", None),
                           "options": materialize_request_options(getattr(provider, "request_options", {}))})
        cached = self.data.get("protocol_mode", {})
        mode = cached["mode"] if cached.get("provider_digest") == mode_key else output_mode(provider)

        async def send(value, attempt, mode):
            return await self.model(runtime, stage if attempt == 1 else stage + "_repair", prompt, value,
                                    protocol=protocol, mode=mode, raw_response=True, **({"provider": provider, "images": images} if images else {}))

        async def event(kind, fields):
            if kind in {'retrying', 'fallback'}:
                self.data['counters']['protocol_recovery'] += 1
            self.data["protocol"] = {**{k: v for k, v in fields.items() if k not in {"proposal", "raw_response"}}, "stage": stage, "state": kind}
            if kind == "fallback":
                self.data["protocol_mode"] = {"provider_digest": mode_key, "mode": fields["mode"]}
            if kind == "proposed":
                if stage == "define_success":
                    await self.emit(runtime, "acceptance.definition.proposed", proposal=fields["proposal"])
                return
            if stage == "define_success" and kind == "rejected":
                await self.emit(runtime, "acceptance.definition.rejected", validation_error=fields["validation_error"],
                                proposal_attempt=fields["attempt"], protocol=fields)
            elif stage == "define_success" and kind == "retrying":
                await self.emit(runtime, "acceptance.definition.repairing", protocol=fields)
            else:
                await self.emit(runtime, "llm.protocol." + kind, protocol=fields)

        def checked(value):
            error = next(Draft202012Validator(protocol.schema).iter_errors(value), None)
            if error is not None and stage not in {'define_success', 'review_success'}:
                raise ValueError(error.message)
            try:
                return validate(value)
            except DefinitionError as exc:
                raise ProtocolError('invalid_definition', exc.issues) from exc

        try:
            result = await request_structured(protocol=protocol, payload=payload, send=send, validate=checked, event=event,
                                              mode=mode)
        except ProtocolExhausted as exc:
            label = "Success definition protocol recovery exhausted" if stage == "define_success" else "Verification protocol recovery exhausted"
            if not exc.retryable:
                label = f"Acceptance {stage} protocol {exc.code}"
            raise AcceptanceBlocked(f"{label}: {exc}", code="ACCEPTANCE_OUTPUT_BUDGET" if exc.code == "truncated" else "ACCEPTANCE_PROTOCOL") from exc
        return result.value

    def validate_methods(self, methods, requirements):
        rows = methods
        from loom.llm.structured import schema_issues
        from loom.tasks.acceptance_protocols import methods_schema

        expected = {r['id'] for r in requirements if isinstance(r, dict) and isinstance(r.get('id'), str)} if isinstance(requirements, list) else set()
        issues = []
        referenced = set()
        available = {n for n, b in self.assembly.bindings.items() if b.placement != 'control'}
        for index, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, dict):
                continue
            targets = row.get('requirement_ids', [])
            if isinstance(targets, list) and all(isinstance(r, str) for r in targets):
                referenced.update(targets)
                if set(targets) - expected:
                    issues.append(dict(path=f'/methods/{index}/requirement_ids', message=(
                        f"Method {row.get('id', index)} references unknown requirements {sorted(set(targets) - expected)}; "
                        f'copy requirement IDs from {sorted(expected)}, not original source IDs.')))
            tools = row.get('required_tools', [])
            if isinstance(tools, list) and all(isinstance(t, str) for t in tools) and set(tools) - available:
                issues.append(dict(path=f'/methods/{index}/required_tools', message=(
                    f"Method {row.get('id', index)} requires unavailable tools {sorted(set(tools) - available)}; "
                    f'available evidence tools: {sorted(available)}. Preserve evidence strength; report a real feasibility gap instead of inventing access.')))
        if expected - referenced:
            issues.append(dict(path='/methods', message=(
                f'Evidence method coverage is incomplete: missing requirement IDs {sorted(expected - referenced)}. '
                'Add an appropriate method or mapping for each; do not delete or weaken requirements to satisfy coverage.')))
        issues.extend(dict(path='/methods' + ('' if i['path'] == '/' else i['path']), message=i['message'])
                      for i in schema_issues(Draft202012Validator(methods_schema(self.assembly)), rows))
        if issues:
            raise DefinitionError('; '.join(i['message'] for i in issues), issues=issues)
        if not isinstance(rows, list) or len(rows) > self.config["max_methods"]:
            raise ValueError("Verification methods must be a bounded array")
        ids = set()
        result = []
        for row in rows:
            if not isinstance(row, dict) or set(row) - {"id", "description", "verifier", "scope", "check", "required_tools", "requirement_ids", "rationale"}:
                raise ValueError("Invalid verification method fields")
            if not isinstance(row.get("id"), str) or not row["id"] or row["id"] in ids:
                raise ValueError("Verification method IDs must be unique")
            if row["id"] in {"candidate", "tool-call-coverage"} or row["id"].startswith(("tool:", "report:", "verification:")):
                raise DefinitionError("Verification method IDs cannot collide with host evidence IDs")
            if not isinstance(row.get("description"), str) or not row["description"].strip():
                raise ValueError("Verification methods need a description")
            kind, check, scope = row.get("verifier"), row.get("check", {}), row.get("scope", [])
            required_tools = row.get('required_tools', [])
            if not isinstance(required_tools, list) or any(not isinstance(t, str) or not t.strip() for t in required_tools):
                raise ValueError('required_tools must be runtime tool IDs')
            if kind not in {"command", "artifact", "source", "semantic", "tool_call", "visual"} or not isinstance(check, dict):
                raise ValueError("Unknown verifier or invalid check")
            if kind == "visual":
                from loom.browser.scenarios import validate_scenario

                if "browser_capture" not in self.assembly.bindings or set(check) != {"scenario"}:
                    raise ValueError("Visual checks need the browser collection and check.scenario")
                check = {"scenario": validate_scenario(check["scenario"])}
            if kind == "tool_call":
                if set(check) - {"tool_id", "min_calls"} or check.get("tool_id") not in self.assembly.bindings:
                    raise ValueError("Tool-call checks need an available check.tool_id and optional min_calls")
                require_evidence_tool(self.assembly, check["tool_id"], row["id"])
                count = check.get("min_calls", 1)
                if type(count) is not int or not 1 <= count <= 1000:
                    raise ValueError("Tool-call min_calls must be an integer between 1 and 1000")
            field = f"Criterion {row['id']}: scope"
            if not isinstance(scope, list):
                raise ValueError(f'{field} must be an array of workspace-relative paths, e.g. ["src/app.ts"] or []; '
                                 f"received {type(scope).__name__}")
            if len(scope) > 32:
                raise ValueError(f"{field} contains {len(scope)} paths; maximum is 32")
            for index, path in enumerate(scope):
                if not isinstance(path, str) or not path.strip():
                    raise ValueError(f"{field}[{index}] must be a nonempty path string; received {type(path).__name__}")
                if not self.root:
                    raise ValueError(f"{field}[{index}]: no workspace is bound")
                try:
                    bound_path(self.root, path)
                except ValueError as exc:
                    raise ValueError(f"{field}[{index}]: {exc}") from exc
            if kind == "command":
                tool = check.get("tool_id")
                if tool not in {"process_execute", "shell_execute"} or tool not in self.assembly.bindings:
                    raise ValueError("Command checks need an available execution tool")
                from loom.runtime.execution_contracts import validate_tool_input

                try:
                    validate_tool_input(self.assembly.bindings[tool].ref.input_schema, check.get("input"))
                except ValueError as exc:
                    raise ValueError(f"Criterion {row['id']}: {tool} check.input must match its input_schema. {exc}") from exc
                bound_path(self.root, check["input"].get("cwd") or ".")
            if kind == "artifact":
                if not self.root:
                    raise ValueError("Artifact checks need a bound workspace")
                bound_path(self.root, check.get("path"))
                if not isinstance(check.get("contains", []), list):
                    raise ValueError("Artifact checks need a literal contains array")
                scope = list(dict.fromkeys([*scope, check["path"]]))
                if any(not isinstance(v, str) or not v for v in check.get("contains", [])):
                    raise ValueError("Artifact contains assertions must be nonempty strings")
            if kind == "source" and (
                not isinstance(check.get("urls"), list)
                or not check["urls"]
                or any(not isinstance(u, str) or not u.startswith(("https://", "http://")) for u in check["urls"])
            ):
                raise ValueError(f"Criterion {row['id']}: source.check.urls must contain explicit HTTP(S) reference URLs. "
                                 "Source checks verify retrieved references, not source-code files. Use artifact for file assertions "
                                 "or semantic for content/research whose URLs must be discovered; do not invent URLs.")
            ids.add(row["id"])
            result.append({**row, "scope": scope, "check": check})
        return deepcopy(result)

    def validate_draft(self, value):
        from loom.llm.structured import schema_issues
        from loom.tasks.acceptance_protocols import draft_protocol
        from loom.tasks.success_contract import validate_requirements

        issues = schema_issues(Draft202012Validator(draft_protocol(self.assembly).schema), value)
        if not isinstance(value, dict):
            raise DefinitionError('Success draft must be an object', issues=issues)
        for path, check in [('/requirements', lambda: validate_requirements(value.get('requirements'), self.intent)),
                            ('/methods', lambda: self.validate_methods(value.get('methods'), value.get('requirements')))]:
            try:
                check()
            except DefinitionError as exc:
                issues.extend(dict(path=path if i['path'] == '/' else i['path'], message=i['message']) for i in exc.issues)
            except (ValueError, ValidationError) as exc:
                issues.append(dict(path=path, message=str(exc)))
        paths = value.get('probe_paths', [])
        paths = paths if isinstance(paths, list) else []
        observed = {r['path'] for r in self.data['probe']['observations']}
        requested = {p for p in paths if isinstance(p, str)} - observed
        remaining = max(0, self.config['probe_max_calls'] - self.data['probe']['calls'])
        if len(requested) > remaining:
            issues.append(dict(path='/probe_paths', message=(
                f'Discovery has {remaining} calls remaining, but {len(requested)} new paths were requested. '
                'Choose only paths needed to calibrate feasibility; full task execution belongs after freeze.')))
        for index, name in enumerate(paths):
            try:
                if not self.root:
                    raise DefinitionError('Workspace discovery requested without a workspace')
                bound_path(self.root, name)
            except ValueError as exc:
                issues.append(dict(path=f'/probe_paths/{index}', message=str(exc)))
        if issues:
            raise DefinitionError('; '.join(i['message'] for i in issues), issues=issues)
        return deepcopy(value)

    def inspect_paths(self, paths):
        allocation = self.data['probe']
        for name in paths:
            if any(r['path'] == name for r in allocation['observations']):
                continue
            if (allocation['calls'] >= self.config['probe_max_calls'] or allocation['seconds'] >= self.config['probe_max_seconds']
                    or allocation['bytes'] >= self.config['probe_max_bytes']):
                raise DefinitionError('Bounded discovery exhausted before success could be defined')
            started = time.monotonic()
            allocation['calls'] += 1
            limit = self.config['probe_max_bytes'] - allocation['bytes']
            path = bound_path(self.root, name)
            try:
                if path.is_file():
                    with path.open('rb') as stream:
                        raw = stream.read(min(limit, 24000) + 1)
                    content = raw[:min(limit, 24000)]
                    observation = dict(path=name, content=content.decode('utf-8', errors='replace'), truncated=len(raw) > len(content))
                    allocation['bytes'] += len(content)
                elif path.is_dir():
                    entries, used, truncated = [], 0, False
                    with os.scandir(path) as children:
                        for index, child in enumerate(children):
                            if index >= 200:
                                truncated = True
                                break
                            if (child.name in IGNORE or child.is_symlink() or child.name.startswith('.env')
                                    or child.name.lower() in {'credentials', 'secrets', '.ssh'}):
                                continue
                            entry = child.name + ('/' if child.is_dir(follow_symlinks=False) else '')
                            size = len(entry.encode())
                            if used + size > limit:
                                truncated = True
                                break
                            entries.append(entry)
                            used += size
                    observation = dict(path=name, exists=True, kind='directory', entries=sorted(entries), truncated=truncated)
                    allocation['bytes'] += used
                else:
                    observation = dict(path=name, exists=False)
            except OSError as exc:
                observation = dict(path=name, unavailable=str(exc))
            allocation['seconds'] += time.monotonic() - started
            allocation['observations'].append(observation)
            self.assembly.persist_acceptance()

    async def prepare(self, context, runtime):
        from loom.tasks.acceptance_budget import renew_on_resume
        from loom.tasks.acceptance_protocols import draft_protocol
        from loom.tasks.success_contract import DRAFT_PROMPT, REVIEW_PROMPT, freeze, review_protocol, validate_review

        self.goal(context)
        await renew_on_resume(self, getattr(self.assembly, 'acceptance_resume_request', None), runtime)
        if self.data['contract']:
            self.require_frozen()
            return
        if self.data['candidate'] is not None:
            raise DefinitionError('A candidate already exists; finish cannot define its own success')
        if self.data['draft'] is None and not self.data.get('pending_draft'):
            # Reconcile interrupted/failed allocations with the durable draft:
            # no valid proposal means no semantic calibration has taken place.
            self.data['definition_rounds'] = 0
        if self.data['profile'] is None:
            started = time.monotonic()
            self.data['profile'] = probe(self.root, max_bytes=min(24000, self.config['probe_max_bytes']))
            self.data['probe']['calls'] += 1
            self.data['probe']['seconds'] += time.monotonic() - started
            self.data['probe']['bytes'] += sum(len(r['excerpt'].encode()) for r in self.data['profile']['configuration'])
        while self.data.get('pending_draft') or self.data['definition_rounds'] < self.config['definition_max_rounds']:
            probe_limit = max(0, min(6, self.config['probe_max_calls'] - self.data['probe']['calls']))
            payload = dict(intent=self.intent,
                           calibration_request=self.data.get('budget_resume_request'),
                           workspace=self.data['profile'], discovery=self.data['probe']['observations'],
                           discovery_budget=dict(remaining_calls=probe_limit,
                                                 remaining_bytes=max(0, self.config['probe_max_bytes'] - self.data['probe']['bytes'])),
                           discovery_issue=self.data.get('discovery_issue'),
                           previous_review=self.data.get('definition_review'),
                           available_tools=[dict(id=n, description=b.ref.description, input_schema=thaw_json(b.ref.input_schema))
                                            for n, b in self.assembly.bindings.items() if b.placement != 'control'])
            draft = self.data.get('pending_draft')
            if draft is None:
                draft = await self.structured(runtime, 'define_success', DRAFT_PROMPT, payload,
                                              draft_protocol(self.assembly, probe_limit=probe_limit), self.validate_draft)
                # Only a valid proposal enters semantic calibration. Protocol
                # attempts are bounded separately by the request cache and model budget.
                self.data['definition_rounds'] += 1
                self.data['pending_draft'] = draft
                self.assembly.persist_acceptance()
            self.data.update(draft=draft, lifecycle='probing')
            try:
                self.inspect_paths(draft['probe_paths'])
            except DefinitionError as exc:
                # Keep observations and bounds. Recalibrate from available facts,
                # rather than replaying an impossible pending probe on every Resume.
                self.data.pop('pending_draft', None)
                self.data.update(discovery_issue=str(exc), lifecycle='definition_blocked', state='definition_blocked',
                                 reason=str(exc), cause_code='ACCEPTANCE_DEFINITION')
                self.assembly.persist_acceptance()
                continue
            self.data['lifecycle'] = 'reviewing'
            review_payload = dict(intent=self.intent, draft=draft, calibration_request=payload['calibration_request'],
                                  workspace=self.data['profile'],
                                  discovery=self.data['probe']['observations'], available_tools=payload['available_tools'])
            review = await self.structured(runtime, 'review_success', REVIEW_PROMPT, review_payload,
                review_protocol(draft['requirements'], self.intent), lambda v, draft=draft: validate_review(v, draft['requirements'], self.intent))
            self.data['definition_review'] = review
            self.data.pop('pending_draft', None)
            try:
                contract = freeze(self.intent, draft, review)
                self.require_capabilities(draft['methods'])
            except DefinitionError as exc:
                self.data.update(lifecycle='definition_blocked', state='definition_blocked', reason=str(exc),
                                 cause_code='ACCEPTANCE_DEFINITION')
                self.assembly.persist_acceptance()
                continue
            # Compare against the entry intent again at the publication boundary.
            if intent_record(self.assembly.request) != self.intent:
                raise DefinitionError('User intent changed during discovery')
            self.data.update(contract=contract, plan=dict(methods=self.validate_methods(draft['methods'], contract['requirements']),
                             method_notes=list(dict.fromkeys([*draft['method_notes'], *review['method_notes']]))),
                             lifecycle='frozen', revision=1, state='not_ready', reason='Success frozen; execution may begin')
            self.data.pop('cause_code', None)
            await self.emit(runtime, 'acceptance.contract.frozen')
            return
        raise DefinitionError(self.data.get('reason') or 'Success definition review exhausted')

    async def propose_definition_revision(self, value, runtime):
        self.require_frozen()
        if set(value) != {'base_contract_digest', 'changes', 'reason', 'source_refs'}:
            raise DefinitionError('Definition proposals need changes, reason and original source references')
        if value['base_contract_digest'] != self.data['contract']['digest']:
            raise DefinitionError('Definition proposal is stale')
        sources = {s['id'] for s in self.intent['sources']}
        if not value['source_refs'] or not set(value['source_refs']) <= sources:
            raise DefinitionError('Definition proposals must identify their original basis')
        if any(not isinstance(value[k], str) or not value[k].strip() for k in ('changes', 'reason')):
            raise DefinitionError('Definition proposals must explain the change and reason')
        self.data['definition_proposal'] = deepcopy(value)
        self.data.update(state='definition_blocked', reason='Success definition revision requires user authority',
                         cause_code='ACCEPTANCE_DEFINITION')
        self._completion_receipt = None
        self.data.pop('decision', None)
        await self.emit(runtime, 'acceptance.definition.proposed', proposal=value)

    def require_capabilities(self, methods):
        missing = {t for method in methods for t in method['required_tools']} - self.assembly.available_tool_ids()
        if missing:
            raise DefinitionError('Evidence is not obtainable with current capabilities: ' + ', '.join(sorted(missing)))

    async def revise(self, value, runtime):
        from loom.llm.structured import StructuredProtocol
        from loom.tasks.success_contract import METHOD_PROMPT, TEXT, obj

        self.require_frozen()
        if set(value) != {'base_contract_digest', 'base_method_revision', 'reason', 'methods'}:
            raise DefinitionError('Method revisions cannot change business success fields')
        if value['base_contract_digest'] != self.data['contract']['digest'] or value['base_method_revision'] != self.data['revision']:
            raise DefinitionError('Stale method revision')
        if not isinstance(value['reason'], str) or not value['reason'].strip():
            raise DefinitionError('Method revisions need a reason')
        if self.data['pending_operations']:
            raise DefinitionError('Reconcile unknown operations before changing evidence methods')
        methods = self.validate_methods(value['methods'], self.data['contract']['requirements'])
        self.require_capabilities(methods)
        result = await self.structured(runtime, 'review_methods', METHOD_PROMPT,
            dict(contract=self.data['contract'], previous=self.data['plan'], proposed=methods, reason=value['reason']),
            StructuredProtocol('method_review', 1, obj(dict(accepted=dict(type='boolean'), reason=TEXT))), lambda v: v)
        if not result['accepted']:
            raise DefinitionError('Evidence method rejected: ' + result['reason'])
        self.data['history'].append(dict(methods=self.data['plan'], reason=value['reason'], review=result))
        self.data['plan'] = dict(methods=methods)
        self.data['revision'] += 1
        self.data.pop('cause_code', None)
        self.invalidate('Evidence method changed; business success definition retained')
        await self.emit(runtime, 'acceptance.methods.revised')

    def fingerprint(self, candidate):
        scope = sorted({p for c in self.data["plan"]["methods"] for p in c["scope"]} | set(self.assembly._workspace_reports)
                       | set(self.data.get('targeted_scope', [])))
        # Validate explicit dependencies even when a large tree cannot be hashed.
        for path in scope:
            bound_path(self.root, path)
        unscoped = any(c["verifier"] == "visual" or c["verifier"] == "command" and not c["scope"] for c in self.data["plan"]["methods"])
        from loom.tasks.acceptance_evidence import current_calls

        unscoped = unscoped or any(r.get('external') or r['tool'] == 'fetch_url' for r in current_calls(self.assembly))
        reason = "Runtime/browser/external state requires fresh evidence" if unscoped else None
        try:
            files = manifest(self.root, scope) if scope else {}
        except (ManifestUnavailable, OSError) as exc:
            files, reason = None, str(exc)
        self.data["cache"] = {"reusable": reason is None, "reason": reason}
        visual_source = (digest(self.assembly.browser.source_inventory()) if self.assembly.browser and
                         any(c["verifier"] == "visual" for c in self.data["plan"]["methods"]) else None)
        from loom.tasks.acceptance_evidence import binding as evidence_binding

        return {
            "contract": self.data["contract"]["digest"],
            "visual_source": visual_source,
            "evidence": evidence_binding(self.assembly),
            "task_episode_id": self.assembly.request.metadata.get("task_episode_id"),
            "candidate": digest(candidate),
            "goal": self.data["goal_digest"],
            "plan": digest(self.data["plan"]),
            "files": files,
            "cacheable": reason is None,
            "write_epoch": self.data["write_epoch"],
            "environment": digest({"assembly": self.assembly.digest, "verification_model": getattr(self.assembly.acceptance_provider, "model", None),
                                   "visual_model": getattr(self.assembly.visual_provider, "model", None)}),
        }

    def applicable(self, candidate):
        from loom.tasks.acceptance_ledger import VerificationLedger

        if not self.data['contract'] or self.data['state'] != 'passed' or self.data['pending_operations']:
            return False
        self.require_frozen()
        binding = self.fingerprint(candidate)
        if not binding['cacheable'] or self.data.get('binding') != binding:
            return False
        VerificationLedger(self, binding).validate_sources(self.data['results'])
        return True

    async def verify(self, context, runtime, candidate, *, reuse_current=False):
        from loom.tasks.business_assessment import assess_candidate

        self.require_frozen()  # Never call prepare from finish.
        if self.data.get('definition_proposal'):
            raise DefinitionError('A definition revision awaits user authority; finish cannot approve it')
        binding = self.fingerprint(candidate)
        if self.applicable(candidate) or (reuse_current and self._completion_receipt == binding):
            from loom.tasks.acceptance_ledger import VerificationLedger

            VerificationLedger(self, binding).validate_sources(self.data['results'])
            return True
        if binding.get('cacheable') and self.data.get('assessed_progress') == binding:
            return self.data['state'] == 'passed'
        self.data.update(candidate=candidate, state='verifying', reason='Checking frozen business requirements')
        self.data['verification_sequence'] = self.data.get('verification_sequence', 0) + 1
        self.data.pop('cause_code', None)
        self.verifying = True
        self._verification_binding = binding
        self.data['pending_verification'] = dict(binding=deepcopy(binding))
        await self.emit(runtime, 'acceptance.verifying')
        try:
            assessment = await assess_candidate(self, runtime, candidate, binding)
            if self.data['pending_operations']:
                raise AcceptanceBlocked('Reconcile pending verification operations before completion', code='EXECUTION_UNKNOWN')
            self.require_frozen()
            after = self.fingerprint(candidate)
            if after != binding:
                raise AcceptanceBlocked('Candidate or evidence changed during assessment', code='ACCEPTANCE_SOURCE_CHANGED')
            self.data.update(results=assessment['results'], issues=assessment['issues'], verified_sources=assessment['verified_sources'],
                             binding=binding, assessed_progress=binding)
            self.data.pop('pending_verification', None)
            self.data['attempts'] += 1
            if any(r['status'] == 'violated' for r in assessment['results']):
                self.data['failed_attempts'] += 1
            passed = all(r['status'] == 'satisfied' for r in assessment['results']) and not assessment['issues']
            kinds = {i['kind'] for i in assessment['issues']}
            state = ('passed' if passed else 'definition_blocked' if 'definition_issue' in kinds else
                     'needs_repair' if 'business_violation' in kinds else 'awaiting_evidence')
            self.data.update(state=state, reason='Frozen business requirements satisfied' if passed else
                             '; '.join(i['reason'] for i in assessment['issues']))
            self._completion_receipt = binding if passed else None
            await self.emit(runtime, 'acceptance.gate.passed' if passed else 'acceptance.gate.blocked',
                            results=assessment['results'], issues=assessment['issues'], verified_sources=assessment['verified_sources'],
                            contract_digest=self.data['contract']['digest'])
            return passed
        finally:
            self.verifying = False
            self._verification_binding = None

    async def check(self, criterion, runtime):
        check, kind = criterion["check"], criterion["verifier"]
        if kind == "visual":
            from loom.tasks.visual_acceptance import verify_visual

            return await verify_visual(self, criterion, runtime)
        if kind == "tool_call":
            from loom.tasks.acceptance_evidence import matching_calls

            require_evidence_tool(self.assembly, check["tool_id"], criterion["id"])
            rows = matching_calls(self.assembly, check["tool_id"])
            successful = [r for r in rows if r["ok"]]
            minimum = check.get("min_calls", 1)
            passed = len(successful) >= minimum
            return {"status": "passed" if passed else "failed",
                    "reason": f"{check['tool_id']}: {len(successful)} successful recorded calls; required {minimum}"}, {
                        "tool_id": check["tool_id"], "calls": len(rows), "successful": len(successful),
                        "evidence": [{"id": r["id"], "artifact": r["artifact"]} for r in successful[:32]],
                        "assurance": "Recorded execution only; output relevance and goal completion require semantic verification",
                    }
        if kind == "command":
            from loom.tasks.acceptance_budget import command_timeout

            value = {
                **check["input"],
                "timeout_seconds": command_timeout(self.config, self._configured_limits, criterion),
            }
            identity = digest({"binding": self._verification_binding or self.fingerprint(self.data["candidate"]), "criterion": criterion,
                               "verification_sequence": self.data.get("verification_sequence", 0)})
            pending = self.data.setdefault("pending_operations", {})
            identifier = pending.setdefault(criterion["id"], f"acceptance:{identity}")
            self.assembly.persist_acceptance()
            result = await runtime.call_tool(check["tool_id"], value, metadata={"tool_call_id": identifier, "usage_role": "verification"})
            detail = thaw_json(result.value.value) if result.ok else {"error": result.error.message}
            if result.ok or result.error.code != "EXECUTION_UNKNOWN":
                pending.pop(criterion["id"], None)
            passed = result.ok and detail.get("exit_code") == 0 and not detail.get("timed_out") and not detail.get("cancelled")
            cause = None
            reason = "Command exited successfully" if passed else "Command did not pass"
            if detail.get('timed_out'):
                cause, reason = 'ACCEPTANCE_COMMAND_TIMEOUT', f"Verification command timed out after {value['timeout_seconds']}s; no test verdict available"
            elif detail.get('cancelled'):
                cause, reason = 'ACCEPTANCE_INTERRUPTED', 'Verification command was cancelled; no test verdict available'
            elif detail.get('status') == 'launch_failed':
                cause, reason = 'ACCEPTANCE_COMMAND_UNAVAILABLE', 'Verification command could not start: ' + detail.get('stderr', '')
            elif not result.ok:
                cause, reason = 'ACCEPTANCE_COMMAND_UNAVAILABLE', f"Verification command unavailable ({result.error.code}): {result.error.message}"
            return {
                "status": "blocked" if cause else ("passed" if passed else "failed"),
                "reason": reason,
                **({'cause_code': cause} if cause else {}),
                "operation_id": identifier,
            }, detail
        if kind == "artifact":
            path = bound_path(self.root, check["path"])
            if path.is_dir():
                return _directory_deliverable(path, check)
            if not path.is_file():
                return {"status": "failed", "reason": f"Missing deliverable: {check['path']}"}, {}
            if path.stat().st_size > 100000:
                return {"status": "blocked", "reason": "Deliverable exceeds bounded review size"}, {}
            text = path.read_text(encoding="utf-8")
            passed = bool(text.strip()) and all(v in text for v in check.get("contains", []))
            return {"status": "passed" if passed else "failed", "reason": "Artifact assertions checked"}, {"path": check["path"], "content": text}
        if kind == "source":
            from loom.tasks.completion import source_url

            missing = [url for url in check["urls"] if source_url(url) not in self.assembly._verified_sources]
            return {"status": "failed" if missing else "passed", "reason": "Missing source retrieval" if missing else "Source retrieval recorded"}, {
                "missing": missing
            }
        return {"status": "blocked", "reason": check.get("reason", "Trusted external acceptance is required")}, {}
