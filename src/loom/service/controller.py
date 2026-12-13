"""Single-writer supervisor for durable sessions and bounded worker execution."""

from __future__ import annotations

import base64
import fcntl
import json
import sqlite3
import threading
import time
import traceback
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from loom.core import Observation, now_iso
from loom.runtime.checkpoints import decode, encode, plain
from loom.service.contracts import ServiceError, canonical, new_id, stream_key, validate_command
from loom.service.scheduler import ready_sessions
from loom.service.store import SessionStore
from loom.service.worker_transport import BATCH_BYTES, BATCH_EVENTS, DELTA_TYPES
from loom.service.workers import process_identity, reap_group, spawn_attempt
from loom.tasks.runner import _report_from_run_result


def _time_budget_exceeded(state):
    run = state["run"]
    elapsed = run["active_seconds"] - run.get("time_budget_start_seconds", 0)
    return elapsed > state["task"]["limits"]["max_duration_seconds"]


# Advisory records answer a query or attach bookkeeping; their domain
# rejections fail only that request. Every other record is execution
# provenance: a lost trace write must stop the worker before the next tool.
_ADVISORY_RECORDS = frozenset({
    "agent_context", "agent_record_use", "poll_control", "check_control", "status",
    "request_input", "publish_artifact", "read_artifact", "read_artifact_chunk",
    "artifact_upload_start", "artifact_upload_chunk", "artifact_upload_finish",
})


def _record_error_response(record, exc):
    fatal = not isinstance(exc, ServiceError) or record.get("type") not in _ADVISORY_RECORDS
    return {"error": str(exc), "fatal": fatal}


class LoomService:
    def __init__(self, directory, *, config_path=None, max_active_runs=2, provider_factory=None, plugin_registry_factory=None,
                 autonomy_enabled=False, agent_planner=None, evaluation_provider_factory=None, agent_stage_planner=None,
                 setup_recommender=None, agent_plan_provider=None, agent_planning_engine=None, worker_stall_timeout=3600.0):
        if isinstance(max_active_runs, bool) or not isinstance(max_active_runs, int) or max_active_runs < 1:
            raise ServiceError("max_active_runs must be positive")
        self.store = SessionStore(directory, plugin_registry_factory=plugin_registry_factory)
        self.plugin_registry_factory = plugin_registry_factory
        self.owner = (self.store.directory / "supervisor.lock").open("a+")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.owner.close()
            raise ServiceError("Another supervisor owns this data directory", 409) from exc
        from loom.memory.schema import require_ready

        try:
            with self.store.read() as db:
                require_ready(db)
        except Exception:
            self.owner.close()
            raise
        self.config_path = str(Path(config_path).resolve()) if config_path else None
        self.store.knowledge.config_path = self.config_path
        self.capacity = max_active_runs
        self.provider_factory = provider_factory
        # Backstop for live-but-frozen workers: a "running" run that exchanges no
        # records for this long can never finish on its own (all worker RPCs are
        # answered promptly by design; streaming emits a constant trickle).
        self.worker_stall_timeout = float(worker_stall_timeout)
        self.active = {}
        self.shared_active = lambda: {}
        self.shared_capacity = self.capacity
        self.operation_limit = None
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None
        self.closed = False
        self._background = None
        self._memory_index = None
        self.autonomy_enabled = autonomy_enabled
        self.agent_planner = agent_planner
        self.agent_stage_planner = agent_stage_planner
        self.agent_plan_provider = agent_plan_provider
        # Injected legacy planners retain their protocol unless explicitly opted in.
        self.agent_planning_engine = agent_planning_engine if agent_planning_engine is not None else (1 if agent_planner or agent_stage_planner else 2)
        if type(self.agent_planning_engine) is not int or self.agent_planning_engine not in {1, 2}:
            raise ServiceError("Unknown Agent planning engine")
        self.evaluation_provider_factory = evaluation_provider_factory
        self.setup_recommender = setup_recommender
        self.cleanup_checked = 0
        for state in self.store.list_sessions(running_only=True):
            if state["run"] and state["run"]["state"] == "running":
                self.recover(state["session_id"], "Supervisor restarted")

    @property
    def background(self):
        with self.lock:
            if self.closed:
                raise ServiceError("Service is closed", 409)
            if self._background is None:
                from loom.service.background import ServiceBackground

                self._background = ServiceBackground(self)
            return self._background

    def start(self):
        if self.autonomy_enabled:
            self.background.autonomy.start()
        if self.thread is None:
            from loom.memory.lexical import IndexWorker, policy

            if policy(self.store.path).mode != "legacy":
                self._memory_index = IndexWorker(self.store.path)
            self.thread = threading.Thread(target=self._schedule, daemon=True, name="loom-supervisor")
            self.thread.start()
        return self

    def create(self, command_id, payload):
        return self.store.create(command_id, payload)

    def delete(self, sid):
        with self.lock:
            if sid in self.active:
                raise ServiceError("Wait for the session worker to exit before deleting", 409)
            return self.store.delete(sid)

    def snapshot(self, sid):
        state = self.store.snapshot(sid, messages_limit=200, context=False)
        counters = decode((state["run"] or {}).get("counters", encode({})))
        used = getattr(counters.get("usage"), "total_tokens", 0)
        limit = state["task"]["limits"]["max_tokens"]
        state["token_budget"] = {"limit": limit, "used": used, "remaining": max(0, limit - used) if limit is not None else None}
        # Checkpoints/model prompts are internal. Artifacts remain separately accessible.
        state.pop("context", None)
        state.pop("control", None)
        state.pop("epoch", None)
        if state["run"]:
            state["run"]["llm_calls"] = counters.get("llm_calls", 0)
            state["streams"] = state["run"].pop("streams", {})
            state["stream_origins"] = state["run"].pop("stream_origins", {})
            for key in ("checkpoint", "process", "attempt_id", "counters", "stream_offsets", "current_operation", "retry_requested"):
                state["run"].pop(key, None)
        state["messages"] = state["messages"][-200:]
        return state

    def events(self, sid, after=0, limit=200):
        return self.store.events(sid, after, limit)

    def submit(self, sid, command):
        command = validate_command(command)
        with self.lock:
            state = self.store.snapshot(sid)
            request = state.get("input_request")
            if command.get("type") == "answer_input" and request and request["kind"] == "recovery" and command["payload"]["request_id"] == request["id"]:
                try:
                    answer = json.loads(command["payload"]["answer"])
                    if (
                        answer["resolution"] not in {"completed", "not_applied", "stop"}
                        or not isinstance(answer["evidence"], str)
                        or not answer["evidence"].strip()
                    ):
                        raise ValueError
                except (KeyError, TypeError, ValueError) as exc:
                    raise ServiceError("Recovery answer requires JSON resolution (completed/not_applied/stop) and evidence") from exc
            else:
                answer = None

            def after(state, emit, db):
                binding = state.get('autonomy') or {}
                if binding.get('engine_version') == 2 and command['type'] in {
                        'resume', 'restart_task', 'revise_task', 'submit_message', 'set_external_tools', 'set_knowledge_bases'}:
                    link = db.execute('SELECT taken_over FROM agent_sessions WHERE session_id=?', (sid,)).fetchone()
                    if not (link and link[0]):
                        row = db.execute('SELECT body FROM agent_work_packages WHERE id=?', (binding['work_package_id'],)).fetchone()
                        work = json.loads(row[0]) if row else {}
                        if (not work or work.get('state') == 'skipped' or work.get('superseded_contract')
                                or work.get('contract_digest') != binding.get('contract_digest')):
                            raise ServiceError('This execution contract was superseded; use the current stage plan', 409)
                        if command['type'] != 'resume':
                            raise ServiceError('Revise the stage plan or take over the Session before changing its execution contract', 409)
                if command['type'] in {'set_external_tools', 'set_knowledge_bases'} and sid in self.active:
                    raise ServiceError('Wait for the paused worker to exit before changing tools', 409)
                if command['type'] in {'restart_task', 'revise_task'} and sid in self.active:
                    raise ServiceError('Wait for the previous worker to exit before restarting', 409)
                if command['type'] in {'restart_task', 'revise_task'} and self.config_path and not self.provider_factory:
                    from loom.tasks.config import load_task_config

                    configured = load_task_config(self.config_path)
                    if not configured.ok:
                        raise ServiceError("Could not load model configuration for restart", 422)
                    model = configured.value.resolve_model_name(state["task"]["model"] or configured.value.default_model)
                    if model not in configured.value.models:
                        raise ServiceError(f"Model {model!r} is not configured; select an available model", 422)
                if answer:
                    self._reconcile(state, emit, db, answer)
                if command["type"] in {"stop_run", "complete_task"} and (sid not in self.active or not state["run"] or state["run"]["state"] != "running"):
                    self._end_suspended(state, emit, db)

            return self.store.submit(sid, command, after=after)

    def _checkpoint_value(self, state):
        ref = (state.get("run") or {}).get("checkpoint")
        return decode(json.loads(self.store.artifacts.read(ref["sha256"]))) if ref else None

    def _end_suspended(self, state, emit, db):
        if state["input_request"] and state["input_request"]["state"] == "pending":
            state["input_request"]["state"] = "cancelled"
            emit("input.cancelled", state["input_request"])
        cp = self._checkpoint_value(state)
        context = cp["context"] if cp else decode(state.get("context"))
        if context:
            observations = list(context.state.observations) + (list(cp["observations"]) if cp else [])
            seen = {o.id for o in observations}
            run = state.get("run")
            for row in db.execute("SELECT id,body FROM operations WHERE session_id=? ORDER BY rowid", (state["session_id"],)):
                op = json.loads(row[1])
                if not run or not row[0].startswith(run["id"] + ":") or op["status"] not in {"completed", "reconciled"}:
                    continue
                result = decode(op["result"])
                if result["ok"]:
                    observation = result["value"]
                    if not isinstance(observation, Observation):
                        observation = Observation(f"{op['call']['id']}-observation", op["call"]["name"], observation, op["at"])
                else:
                    from loom.llm.api import _tool_failure_observation

                    observation = _tool_failure_observation(
                        result["error"], observation_id=f"{op['call']['id']}-failure", source=op["call"]["name"], at=op["at"]
                    ).unwrap()
                if observation.id not in seen:
                    observations.append(observation)
                    seen.add(observation.id)
            scratch = dict(context.state.scratch or {})
            if run and state.get("plan_run_id") == run["id"]:
                for source, target in (("plan", "plan"), ("workflow_route", "workflowRoute")):
                    if source in state:
                        scratch[target] = state[source]
            context = replace(context, state=replace(context.state, observations=tuple(observations), scratch=scratch))
            state["context"] = encode(context)
        if state["run"] and state['run']['state'] != 'completed':
            state["run"]["checkpoint"] = None
            state["run"]["state"] = "stopped"
            emit("run.stopped", {"reason": "User ended suspended execution"})

    def prepare_attempt(self, sid):
        def prepare(state, emit, db):
            if state.get('autonomy'):
                state['task']['limits']['max_tokens'] = None
            if state.get("workspace_blocked"):
                raise ServiceError("Previous processes have not exited", 409)
            old = state["run"]
            restarting = state.pop('restart_pending', False)
            from loom.service.restoration import prepare_restore

            if old and old["state"] == "failed" and not restarting:
                for row in db.execute("SELECT body FROM operations WHERE session_id=?", (sid,)):
                    operation = json.loads(row[0])
                    if operation["status"] == "started" and operation["effect_kind"] == "side_effecting":
                        raise ServiceError("Uncertain operation requires recovery before replacing the run", 409)
            intent = prepare_restore(state, self._checkpoint_value(state), restarting=restarting)
            if not old or old["state"] in {"completed", "stopped", "failed"}:
                state["run"] = {"id": new_id("run"), "state": "queued", "steps": 0, "checkpoint": None, "active_seconds": 0, "counters": encode({})}
                state["run"]["reset_planning"] = intent.mode in {"new_task", "restart"}
                if old and intent.mode == "same_task":
                    for key in ("steps", "active_seconds", "counters", "time_budget_start_seconds", "task_event_ids",
                                "assembly_update_pending", "tool_extension_pending"):
                        if key in old:
                            state["run"][key] = old[key]
                state['run']['restart_from_scratch'] = restarting
            if not state["run"].get("task_episode_id"):
                state["run"]["task_episode_id"] = state.pop('restart_episode_id', None) or (old.get("task_episode_id") if old and old["state"] != "completed"
                                                   and not state["run"].get("reset_planning") else None) or new_id("episode")
            state["run"]["restore_intent"] = intent.snapshot()
            state["epoch"] += 1
            state["run"].update(state="running", attempt_id=new_id("attempt"), process=None)
            state["run"].pop("reason", None)
            state["task"]["state"] = "running"
            state["task"]["revision"] += 1
            task_contract = {k: state['task'].get(k) for k in ('objective', 'task_spec', 'goal_revision')}
            fresh_goal = (not state['run']['checkpoint'] and not state['run']['steps']
                          and (not state.get('context') or state['run'].get('reset_planning', False)))
            pending_goals = [m['content'] for m in state['messages'] if m['role'] == 'user' and m['seq'] > state['input_cursor']]
            if fresh_goal and pending_goals:
                task_contract['objective'] = '\n\n'.join(pending_goals)
            emit("run.started", {"epoch": state["epoch"], "task_episode_id": state["run"]["task_episode_id"],
                                 "task_contract": task_contract,
                                 "attempt_id": state["run"]["attempt_id"]})
            emit("task.state.changed", {"state": "running", "revision": state["task"]["revision"]})
            descriptor = json.loads(canonical(state))
            descriptor["checkpoint_value"] = encode(self._checkpoint_value(state))
            descriptor["knowledge_directory"] = str(self.store.knowledge.directory)
            descriptor["external_tools_directory"] = str(self.store.external_tools.directory)
            descriptor["memory_database"] = str(self.store.path)
            return descriptor

        return self.store.update(sid, prepare)

    def _operation(self, db, state, call):
        call = plain(call)
        oid = f"{state['run']['id']}:{call['id']}"
        row = db.execute("SELECT body FROM operations WHERE id=?", (oid,)).fetchone()
        if state.get('autonomy') and not row:
            agent_row = db.execute('SELECT body FROM agents WHERE id=?', (state['autonomy']['agent_id'],)).fetchone()
            role = json.loads(agent_row[0])['role'] if agent_row else {}
            if (not agent_row or not set(state['task'].get('knowledge_base_ids', [])) <= set(role.get('knowledge_base_ids', []))
                    or not set(state['task'].get('external_tool_ids', [])) <= set(role.get('external_tool_ids', []))):
                raise ServiceError('Agent source access was revoked; replan before starting a new tool operation', 409)
        return oid, json.loads(row[0]) if row else None

    def _save_operation(self, db, sid, oid, op):
        db.execute("INSERT OR REPLACE INTO operations VALUES(?,?,?)", (oid, sid, canonical(op)))

    def _worker_event(self, state, emit, db, value, prepared_events=None):
        run, sid = state["run"], state["session_id"]
        event = plain(value)
        if event.get("event_id"):
            delivered = run.setdefault("task_event_ids", [])
            if event["event_id"] in delivered:
                return
            delivered.append(event["event_id"])
        if state.get('autonomy') and event['type'] == 'context.updated':
            binding = state['autonomy']
            row = db.execute('SELECT body FROM agent_contexts WHERE id=? AND agent_id=?',
                             (event.get('snapshot_id'), binding['agent_id'])).fetchone()
            if not row or json.loads(row[0])['run_id'] != run['id']:
                raise ServiceError('Context snapshot does not belong to this run', 409)
            snapshot = json.loads(row[0])
            workrow = db.execute('SELECT body FROM agent_work_packages WHERE id=?', (binding['work_package_id'],)).fetchone()
            if workrow:
                work = json.loads(workrow[0])
                work['latest_context'] = {k: snapshot.get(k) for k in ('id', 'run_id', 'created_at', 'memory_refs', 'completed_learning_ids', 'guidance_ids')}
                db.execute('UPDATE agent_work_packages SET body=? WHERE id=?', (canonical(work), work['id']))
            for gid in json.loads(row[0]).get('guidance_ids', []):
                guidance = db.execute('SELECT body FROM agent_guidance WHERE id=? AND agent_id=?', (gid, binding['agent_id'])).fetchone()
                if guidance:
                    item = json.loads(guidance[0])
                    item['applied_run_ids'] = list(dict.fromkeys([*item.get('applied_run_ids', []), run['id']]))
                    db.execute('UPDATE agent_guidance SET body=? WHERE id=?', (canonical(item), gid))
        if state.get('autonomy') and event['type'] == 'llm.requested':
            from loom.autonomy.store import digest
            from loom.memory.feedback import exposures

            sources = exposures(event.get("messages", ()))
            if sources:
                usage = dict(kind="exposed", sources=sources, run_id=run["id"], request_id=event.get("llm_call_id"),
                             work_package_id=state["autonomy"]["work_package_id"])
                db.execute("INSERT OR IGNORE INTO agent_memory_uses VALUES(?,?,?,?)",
                           ("use_" + digest(usage), state["autonomy"]["agent_id"], run["id"], canonical(usage)))
        if state.get('autonomy') and event['type'] == 'memory.retrieved':
            from loom.autonomy.store import digest

            usage = dict(kind='retrieved', sources=event.get('sources', []), run_id=run['id'],
                         work_package_id=state['autonomy']['work_package_id'])
            db.execute('INSERT OR IGNORE INTO agent_memory_uses VALUES(?,?,?,?)',
                       ('use_' + digest(usage), state['autonomy']['agent_id'], run['id'], canonical(usage)))
        if event["type"].endswith(".delta") and isinstance(event.get("delta"), str):
            offsets = run.setdefault("stream_offsets", {})
            key = stream_key(event)
            event["offset"] = offsets.get(key, 0)
            offsets[key] = event["offset"] + len(event["delta"])
            streams = run.setdefault("streams", {})
            origins = run.setdefault("stream_origins", {})
            text = streams.get(key, "") + event["delta"]
            dropped = max(0, len(text) - state["task"]["limits"]["max_window_chars"])
            streams[key] = text[dropped:]
            origins[key] = origins.get(key, 0) + dropped
        if event["type"] == "run.wrapping_up":
            run["reason"] = "Wrapping up: " + event["reason"]
        if event["type"] == "llm.completed":
            prefix = f"{event['llm_call_id']}:"
            for field in ("streams", "stream_origins", "stream_offsets"):
                run[field] = {k: v for k, v in run.get(field, {}).items() if not k.startswith(prefix)}
        if event["type"].startswith(("plan.", "workflow.")):
            state["plan_run_id"] = run["id"]
            state["task"]["plan_revision"] += 1
            state["plan_event"] = event
            for key in ("plan", "workflow_route", "workflow"):
                if key in event:
                    state[key] = event[key]
            oid = run.get("current_operation")
            if oid:
                row = db.execute("SELECT body FROM operations WHERE id=?", (oid,)).fetchone()
                op = json.loads(row[0])
                terminal_event = {
                    "enter_plan": "plan.entered",
                    "submit_plan": "plan.submitted",
                    "update_plan": "plan.updated",
                    "continue_react": "workflow.route.selected",
                    "revise_workflow": "workflow.revised",
                    "complete_node": "workflow.node.completed",
                    "finish": "workflow.node.completed",
                }.get(op["call"]["name"])
                if event["type"] == terminal_event:
                    cp = self._checkpoint_value(state)
                    participant = (cp or {}).get("planning", {})
                    observation = Observation(
                        new_id("obs"),
                        op["call"]["name"],
                        {
                            "accepted": True,
                            "plan": state.get("plan", participant.get("plan")),
                            "route": state.get("workflow_route", participant.get("route")),
                            **({"workflow": state["workflow"]} if "workflow" in state else {}),
                            **({"completed": True, "report": json.loads(op["call"]["arguments"]).get("report", "")} if op["call"]["name"] == "finish" else {}),
                        },
                        now_iso(),
                        metadata={"controlFlow": {"stepBoundary": True, "reason": "recovered_transition"}},
                    )
                    op.update(status="reconciled", result=encode({"ok": True, "value": observation}))
                    self._save_operation(db, sid, oid, op)
        if len(canonical(event).encode()) > 32768:
            prepared = (prepared_events or {}).get(canonical(event))
            ref = (self.store.register_artifact(db, sid, prepared) if prepared else
                   self.store.artifact_in_transaction(db, sid, event, "event_detail"))
            event = {
                **{k: event[k] for k in ("type", "trace_id", "llm_call_id", "tool_call_id", "tool_id", "at") if k in event},
                "artifact": ref,
                "summary": "Large execution detail; open artifact to read the full content",
            }
        emit(event["type"], event)

    def worker_record(self, sid, record):
        kind = record.get('type')
        if kind not in {'boundary', 'publish_artifact', 'artifact_upload_finish', 'event', 'event_batch'}:
            return self._worker_record(sid, record)
        value = decode(record['payload'])
        candidates = ([value] if kind == 'event' else value if kind == 'event_batch' else
                      value.get('task_events', []) if kind == 'boundary' else [])
        if kind in {'event', 'event_batch'} and (not isinstance(candidates, list) or any(not isinstance(e, dict) for e in candidates)
                or all(len(canonical(plain(e)).encode()) < 32000 for e in candidates)):
            return self._worker_record(sid, record)
        # Validate and replay before doing potentially large filesystem work.
        # The write transaction repeats validation against concurrent control changes.
        with self.store.read() as db:
            state = self.store._load(db, sid, lazy=True)
            run = state['run']
            if not run or record['epoch'] != state['epoch'] or record['attempt_id'] != run['attempt_id']:
                raise ServiceError('Stale executor epoch', 409)
            previous = db.execute('SELECT response FROM worker_records WHERE attempt_id=? AND record_id=?',
                                  (record['attempt_id'], record['record_id'])).fetchone()
            if previous:
                return decode(json.loads(previous[0]))
            if run['state'] != 'running':
                raise ServiceError('Executor already suspended or completed', 409)
            offsets = dict(run.get('stream_offsets', {})) if candidates else {}
        with ExitStack() as stack:
            prepared, events = None, {}
            if kind == 'boundary':
                prepared = stack.enter_context(self.store.artifacts.prepare(encode(value), 'execution_checkpoint'))
            elif kind == 'publish_artifact':
                prepared = stack.enter_context(self.store.artifacts.prepare(value['value'], value['kind']))
            elif kind == 'artifact_upload_finish':
                prepared = stack.enter_context(self.store.artifacts.prepare_upload(record['attempt_id'], value['upload_id']))
            for candidate in candidates:
                event = plain(candidate)
                if event.get('type', '').endswith('.delta') and isinstance(event.get('delta'), str):
                    key = stream_key(event)
                    event['offset'] = offsets.get(key, 0)
                    offsets[key] = event['offset'] + len(event['delta'])
                elif event.get('type') == 'llm.completed':
                    prefix = f"{event['llm_call_id']}:"
                    offsets = {k: v for k, v in offsets.items() if not k.startswith(prefix)}
                raw = canonical(event)
                if len(raw.encode()) > 32768:
                    events[raw] = stack.enter_context(self.store.artifacts.prepare(event, 'event_detail'))
            return self._worker_record(sid, record, prepared=prepared, prepared_events=events)

    def _worker_record(self, sid, record, *, prepared=None, prepared_events=None):
        with self.lock:
            return self._apply_worker_record(sid, record, prepared=prepared, prepared_events=prepared_events)

    def _apply_worker_record(self, sid, record, *, prepared=None, prepared_events=None):
        if record.get('type') in {'read_artifact', 'poll_control', 'check_control', 'status'}:
            # Immutable evidence reads must not rewrite session state or journal
            # another full copy of the artifact as a worker response. Acceptance
            # inspects many receipts; those writes used to serialize all readers.
            value = decode(record['payload'])
            with self.store.read() as db:
                state = self.store._load(db, sid, lazy=True)
                run = state['run']
                if not run or record['epoch'] != state['epoch'] or record['attempt_id'] != run['attempt_id']:
                    raise ServiceError('Stale executor epoch', 409)
                if run['state'] != 'running':
                    raise ServiceError('Executor already suspended or completed', 409)
                if record['type'] != 'read_artifact':
                    # Include time since the last durable write without moving
                    # accounted: the next mutation still charges all that time.
                    attempt = self.active.get(sid)
                    if attempt:
                        run['active_seconds'] += max(0, time.monotonic() - attempt.accounted)
                    if record['type'] == 'status':
                        return {'input_cursor': state['input_cursor']}
                    control = state['control']
                    if record['type'] == 'check_control':
                        return bool(control and control['kind'] == 'stopped') or _time_budget_exceeded(state)
                    return control or ({'kind': 'paused', 'reason': 'Active time budget exceeded', 'code': 'ACTIVE_TIME_BUDGET_EXCEEDED'}
                                       if _time_budget_exceeded(state) else None)
                row = db.execute('SELECT ref FROM artifacts WHERE session_id=? AND digest=?', (sid, value['digest'])).fetchone()
                if not row:
                    raise ServiceError('Artifact does not belong to this session. Use knowledge_read with knowledge_base_id and document_id '
                                       'for knowledge documents; their checksums are not artifact IDs.', 404)
                media_type = json.loads(row[0]).get('media_type')
                if media_type:
                    raise ServiceError(f'Artifact is binary ({media_type}); read_artifact reads text/json artifacts only', 400)
            return json.loads(self.store.artifacts.read(value['digest']))
        if record.get('type') in {'agent_context', 'agent_record_use'}:
            from loom.autonomy.context import build_snapshot, record_use

            state = self.store.snapshot(sid)
            run = state.get('run')
            if (not state.get('autonomy') or not run or record['epoch'] != state['epoch']
                    or record['attempt_id'] != run['attempt_id']):
                raise ServiceError('Stale executor or missing Agent binding', 409)
            if record['type'] == 'agent_record_use':
                return record_use(self.background.autonomy.store, state['autonomy'], run['id'], decode(record['payload']))
            return build_snapshot(self.background.autonomy.store, state['autonomy']['agent_id'], binding=state['autonomy'],
                                  session_id=sid, run_id=run['id'], hint=decode(record['payload']).get("recovery_hint"))

        def handle(state, emit, db):
            run = state["run"]
            if not run or record["epoch"] != state["epoch"] or record["attempt_id"] != run["attempt_id"]:
                raise ServiceError("Stale executor epoch", 409)
            previous = db.execute(
                "SELECT response FROM worker_records WHERE attempt_id=? AND record_id=?", (record["attempt_id"], record["record_id"])
            ).fetchone()
            if previous:
                return decode(json.loads(previous[0]))
            if run["state"] != "running":
                raise ServiceError("Executor already suspended or completed", 409)
            attempt = self.active.get(sid)
            if attempt:
                current = time.monotonic()
                run["active_seconds"] += current - attempt.accounted
                attempt.accounted = current
            value = decode(record["payload"])
            kind = record["type"]
            response = None
            if kind in {"event", "event_batch"}:
                if kind == "event_batch":
                    if (
                        not isinstance(value, list)
                        or not 1 <= len(value) <= BATCH_EVENTS
                        or any(not isinstance(e, dict) or e.get("type") not in DELTA_TYPES or not isinstance(e.get("delta"), str) for e in value)
                        or len(canonical(value).encode()) > BATCH_BYTES * 4
                    ):
                        raise ServiceError("Invalid worker delta batch")
                    for event in value:
                        self._worker_event(state, emit, db, event, prepared_events)
                else:
                    self._worker_event(state, emit, db, value, prepared_events)
            elif kind == "boundary":
                previous = decode(run.get("counters", encode({})))
                used = getattr(previous.get("usage"), "total_tokens", 0)
                superseded = (run.get("checkpoint") or {}).get("sha256")
                run["checkpoint"] = self.store.register_artifact(db, sid, prepared)
                if superseded and superseded != run["checkpoint"]["sha256"]:
                    # Only the newest checkpoint is ever read back on resume; rotate.
                    self.store.unreference_artifact(db, sid, superseded)
                for event in value.get("task_events", []):
                    self._worker_event(state, emit, db, event, prepared_events)
                if run.get("assembly_update_pending") == value.get("assembly_revision"):
                    run.pop("assembly_update_pending", None)
                    run.pop("tool_extension_pending", None)
                run["counters"] = encode({"llm_calls": value["llm_calls"], "usage": value["usage"]})
                if value["usage"].total_tokens != used:
                    emit("run.usage.changed", {"total_tokens": value["usage"].total_tokens})
                cursor = value["input_cursor"]
                if cursor > state["input_cursor"]:
                    state["task"]["goal_revision"] += 1
                    state["task"]["objective"] = value["context"].goal.objective
                    state["task"]["revision"] += 1
                    applied_inputs = [m for m in self.store.pending_messages(db, state, after=state['input_cursor']) if m['seq'] <= cursor]
                    state["input_cursor"] = cursor
                    emit("task.goal.revised", {"objective": state["task"]["objective"], "goal_revision": state["task"]["goal_revision"],
                                              "input_cursor": cursor, "applied_command_ids": [m["command_id"] for m in applied_inputs],
                                              "task_episode_id": run.get("task_episode_id")})
                    for message in self.store.pending_messages(db, state, accepted=True):
                        if message['seq'] <= cursor:
                            self.store.applied(db, state, message['command_id'])
                request = state["input_request"]
                recovery_command = request.get("command_id") if request and request["kind"] == "recovery" else None
                inputs = [m for m in self.store.pending_messages(db, state, after=cursor) if m['command_id'] != recovery_command]
                answer = None
                if request and request["state"] in {"answered", "superseded"} and request["kind"] == "clarification":
                    answer = {"request_id": request["id"], "answer": request["answer"], "superseded": request["state"] == "superseded"}
                control = state["control"]
                if not control and _time_budget_exceeded(state):
                    control = {"kind": "paused", "reason": "Active time budget exceeded", "code": "ACTIVE_TIME_BUDGET_EXCEEDED"}
                response = {"control": control, "inputs": inputs, "input_answer": answer, "goal_revision": state["task"]["goal_revision"],
                            "active_seconds": run["active_seconds"] - run.get("time_budget_start_seconds", 0), "run_steps": run["steps"]}
            elif kind == "operation_start":
                effect_kind = value.get("effect_kind") if isinstance(value, dict) else None
                value = value["call"] if isinstance(value, dict) and "call" in value else value
                oid, op = self._operation(db, state, value)
                if op and op["call"] != plain(value):
                    raise ServiceError("Tool call ID reused with different arguments", 409)
                if op and op["status"] in {"completed", "reconciled"}:
                    response = decode(op["result"])
                elif op and op["status"] == "started" and op["effect_kind"] == "side_effecting":
                    raise ServiceError("Uncertain operation requires recovery", 409)
                elif state["control"] or bool(self.store.pending_messages(db, state, after=state['input_cursor'], accepted=True)):
                    response = {"defer": True}
                elif self.operation_limit and (
                    db.execute("SELECT COUNT(*) FROM operations WHERE session_id=?", (sid,)).fetchone()[0] >= self.operation_limit(state)
                ):
                    state["control"] = {"kind": "paused", "reason": "Diagnosis tool-call budget exhausted", "command_id": None}
                    emit("diagnosis.budget.exhausted", {"kind": "tool_calls"})
                    response = {"defer": True}
                else:
                    call = plain(value)
                    effect = effect_kind or (
                        "service_control"
                        if call["name"] in {"enter_plan", "submit_plan", "update_plan", "continue_react"}
                        else ("read_only" if call["name"] in {"read_file", "finish"} else "side_effecting")
                    )
                    if effect not in {"read_only", "side_effecting", "service_control"}:
                        raise ServiceError("Invalid operation effect declaration")
                    op = {"call": call, "status": "started", "effect_kind": effect, "at": now_iso()}
                    self._save_operation(db, sid, oid, op)
                    run["current_operation"] = oid
                    emit("operation.started", op)
            elif kind == "operation_finish":
                oid, op = self._operation(db, state, value["call"])
                op = op or {"call": plain(value["call"]), "effect_kind": "service_control"}
                result = value["result"]
                if not result["ok"] and result["error"].code == "EXECUTION_UNKNOWN":
                    op.update(status="started", uncertainty=encode(result["error"]))
                    self._save_operation(db, sid, oid, op)
                    run["state"] = "suspended"
                    state["task"]["state"] = "recovering"
                    state["input_request"] = {
                        "id": new_id("input"),
                        "kind": "recovery",
                        "state": "pending",
                        "operations": [oid],
                        "question": "Tool termination or effects are uncertain. Verify them, then answer with JSON resolution "
                        "(completed/not_applied/stop) and evidence.",
                    }
                    emit("operation.uncertain", {"operation_id": oid})
                    emit("input.requested", state["input_request"])
                    emit("run.recovery.required", {"reason": "Tool execution is uncertain", "operations": [oid]})
                    emit("task.state.changed", {"state": "recovering"})
                    db.execute("INSERT INTO worker_records VALUES(?,?,?)", (record["attempt_id"], record["record_id"], "null"))
                    return None
                op.update(status="completed", result=encode(value["result"]))
                self._save_operation(db, sid, oid, op)
                run["current_operation"] = None
                emit("operation.completed", {"operation_id": oid})
            elif kind == "artifact_upload_start":
                response = self.store.artifacts.begin_upload(record["attempt_id"], value["sha256"], value["byte_size"], value["media_type"], value["kind"])
            elif kind in {"artifact_upload_chunk", "artifact_upload_finish"}:
                response = (self.store.register_artifact(db, sid, prepared) if kind == 'artifact_upload_finish' else
                            self.store.artifacts.upload(record['attempt_id'], value['upload_id'], offset=value.get('offset'), data=value.get('data')))
                if kind == "artifact_upload_finish":
                    db.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?,?)", (sid, response["sha256"], canonical(response)))
                    emit("artifact.created", {"artifact": response})
            elif kind == "read_artifact_chunk":
                row = db.execute("SELECT ref FROM artifacts WHERE session_id=? AND digest=?", (sid, value["digest"])).fetchone()
                if not row or json.loads(row[0]).get("media_type") != "image/png":
                    raise ServiceError("Image does not belong to this session", 404)
                raw = self.store.artifacts.read(value["digest"])
                offset = value["offset"]
                if type(offset) is not int or not 0 <= offset <= len(raw) or len(raw) > 4_000_000:
                    raise ServiceError("Invalid image read size or offset")
                response = {"byte_size": len(raw), "data": base64.b64encode(raw[offset:offset + 49152]).decode()}
            elif kind == "publish_artifact":
                response = self.store.register_artifact(db, sid, prepared)
                emit("artifact.created", {"artifact": response})
            elif kind == "request_input":
                existing = state["input_request"]
                call = plain(value["call"])
                if existing and existing.get("tool_call_id") == call["id"] and existing.get("run_id") == run["id"]:
                    response = existing
                else:
                    response = {
                        "id": new_id("input"),
                        "kind": "clarification",
                        "state": "pending",
                        "run_id": run["id"],
                        "tool_call_id": call["id"],
                        **value["question"],
                    }
                    state["input_request"] = response
                    emit("input.requested", response)
            elif kind == "process_started":
                oid = run.get("current_operation")
                if oid:
                    op = json.loads(db.execute("SELECT body FROM operations WHERE id=?", (oid,)).fetchone()[0])
                    op["process"] = {"pid": value["pid"], "identity": process_identity(value["pid"])}
                    self._save_operation(db, sid, oid, op)
            elif kind == "result":
                run.pop("failure", None)
                state["context"] = encode(value.context)
                outputs = (value.context.state.scratch or {}).get("output_artifacts")
                if outputs:
                    state["output_artifacts"] = plain(outputs)
                    emit("task.outputs.changed", {"artifacts": state["output_artifacts"]})
                control = value.control
                pending_control = state["control"]
                if pending_control and control.kind in {"continue", "completed", "waiting_input", "paused"}:
                    control = replace(control, kind=pending_control["kind"], reason=pending_control.get("reason", ""),
                                      reason_code=pending_control.get("code"))
                    cp = self._checkpoint_value(state)
                    if cp:
                        base = cp["context"]
                        state["context"] = encode(
                            replace(
                                base,
                                state=replace(base.state, observations=(*base.state.observations, *cp["observations"]), scratch=value.context.state.scratch),
                            )
                        )
                if control.kind in {"continue", "completed"}:
                    run["steps"] += 1
                    consumed = (run.get("checkpoint") or {}).get("sha256")
                    run["checkpoint"] = None
                    if consumed:
                        # The step result supersedes the checkpoint it was consumed from.
                        self.store.unreference_artifact(db, sid, consumed)
                if control.kind == "continue" and run["steps"] >= state["task"]["limits"]["max_steps"]:
                    control = replace(control, kind="paused", reason="Step budget exceeded", reason_code="STEP_BUDGET_EXCEEDED")
                if control.kind == "completed":
                    run["state"] = "completed"
                    state["task"]["state"] = "queued" if bool(self.store.pending_messages(db, state, accepted=True)) else "idle"
                    self.store._message(db, state, None, _report_from_run_result(value), role="assistant", status="applied")
                elif control.kind != "continue":
                    if control.kind == "paused" and value.output and (value.context.state.scratch or {}).get("partial_report"):
                        self.store._message(db, state, None, str(value.output), role="assistant", status="applied")
                    run["state"] = "stopped" if control.kind == "stopped" else "suspended"
                    if control.kind == "stopped":
                        self._end_suspended(state, emit, db)
                    request = state["input_request"]
                    state["task"]["state"] = (
                        ("queued" if request and request["state"] != "pending" else "awaiting_input") if control.kind == "waiting_input" else "paused"
                    )
                    if state["control"]:
                        for cid in state["control"].get("command_ids", [state["control"].get("command_id")]):
                            self.store.applied(db, state, cid)
                    if control.kind == "stopped" and request and request["state"] == "pending":
                        request["state"] = "cancelled"
                        emit("input.cancelled", request)
                run["reason"] = control.reason
                run["stop_code"] = control.reason_code
                emit("run.state.changed", {"state": run["state"], "reason": control.reason, "code": control.reason_code,
                                           "llm_calls": decode(run["counters"]).get("llm_calls", 0)})
                state["task"]["revision"] += 1
                emit("task.state.changed", {"state": state["task"]["state"], "revision": state["task"]["revision"]})
                response = {"continue": control.kind == "continue"}
            elif kind == "failure":
                state["task"]["state"] = "failed"
                run["failure"] = value
                emit("run.failed", value)
            else:
                raise ServiceError("Unknown worker record")
            db.execute("INSERT INTO worker_records VALUES(?,?,?)", (record["attempt_id"], record["record_id"], canonical(encode(response))))
            return response

        return self.store.update(sid, handle)

    def recover(self, sid, reason):
        def recovering(state, emit, db):
            run = state["run"]
            if not run:
                return
            operations = []
            for row in db.execute("SELECT id,body FROM operations WHERE session_id=?", (sid,)):
                op = json.loads(row[1])
                if row[0].startswith(run["id"] + ":") and op["status"] == "started" and op["effect_kind"] == "side_effecting":
                    operations.append(row[0])
            self._cleanup_groups(state, emit, db)
            state["epoch"] += 1
            run["state"] = "suspended"
            retry_requested = run.pop("retry_requested", None)
            if operations:
                state["task"]["state"] = "recovering"
                state["input_request"] = {
                    "id": new_id("input"),
                    "kind": "recovery",
                    "state": "pending",
                    "operations": operations,
                    "question": "An operation may have changed the workspace. Verify effects, then answer with JSON "
                    "resolution (completed/not_applied/stop) and evidence.",
                }
                emit("input.requested", state["input_request"])
            elif state["input_request"] and state["input_request"]["state"] == "pending":
                state["task"]["state"] = "awaiting_input"
            elif retry_requested and not state.get("workspace_blocked") and not state["control"]:
                self.store.queue_resume(db, state, retry_requested)
            else:
                state["task"]["state"] = "paused" if state["control"] else "failed"
                if state.get('autonomy') and not state['control'] and run.get('failure') and not state.get('workspace_blocked'):
                    run['state'] = 'failed'
            emit("run.recovery.required", {"reason": reason, "operations": operations})
            state["task"]["revision"] += 1
            emit("task.state.changed", {"state": state["task"]["state"], "revision": state["task"]["revision"]})

        self.store.update(sid, recovering)

    def _cleanup_groups(self, state, emit, db):
        run = state["run"]
        processes = [run.get("process")]
        for row in db.execute("SELECT id,body FROM operations WHERE session_id=?", (state["session_id"],)):
            if row[0].startswith(run["id"] + ":"):
                processes.append(json.loads(row[1]).get("process"))
        state["workspace_blocked"] = [p for p in processes if p and not reap_group(p["pid"], p["identity"])]
        if state["workspace_blocked"]:
            emit("workspace.blocked", {"reason": "Previous processes have not exited"})

    def _reconcile(self, state, emit, db, answer):
        sid = state["session_id"]

        def reconcile():
            request = state["input_request"]
            if request.get("reconciled"):
                return
            for oid in request["operations"]:
                op = json.loads(db.execute("SELECT body FROM operations WHERE id=?", (oid,)).fetchone()[0])
                if answer["resolution"] == "completed":
                    observation = Observation(new_id("obs"), op["call"]["name"], {"reconciled": True, "evidence": answer["evidence"]}, now_iso())
                    op.update(status="reconciled", result=encode({"ok": True, "value": observation}))
                else:
                    op["status"] = "not_applied" if answer["resolution"] == "not_applied" else "abandoned"
                self._save_operation(db, sid, oid, op)
                emit("tool.reconciled", {"operation_id": oid, **answer})
            request["reconciled"] = True
            self.store.applied(db, state, request["command_id"])
            if answer["resolution"] == "stop":
                self._end_suspended(state, emit, db)
                state["task"]["state"] = "paused"
            else:
                state["task"]["state"] = "queued"

        reconcile()

    def _schedule(self):
        while not self.stopping.wait(0.02):
            try:
                self._tick()
            except Exception:
                # A transient store error (e.g. a held database lock) must not
                # kill the supervisor; without it no session is ever scheduled.
                traceback.print_exc()
                self.stopping.wait(1)

    def _tick(self):
        with self.lock:
            attempts = list(self.active.items())
        # Filesystem preparation in worker_record must not hold the controller
        # lock; control commands can proceed while checkpoints are staged.
        for sid, attempt in attempts:
            try:
                while attempt.connection.poll():
                    record = attempt.connection.recv()
                    attempt.last_record_at = time.monotonic()
                    try:
                        result = self.worker_record(sid, record)
                    except (EOFError, BrokenPipeError):
                        raise
                    except (ServiceError, sqlite3.Error) as exc:
                        reply = _record_error_response(record, exc)
                    except Exception as exc:
                        # Includes OSError from failed persistence (e.g. ENOSPC on
                        # artifact writes). An unanswered record freezes the worker
                        # on future.result() forever; handler failures owe it a reply.
                        traceback.print_exc()
                        reply = {"error": f"Internal service error: {exc}"}
                    else:
                        reply = {"value": encode(result)}
                    attempt.connection.send(reply)
            except (EOFError, BrokenPipeError, OSError):
                pass
        with self.lock:
            if self.stopping.is_set():
                return
            if time.monotonic() - self.cleanup_checked >= 1:
                self.cleanup_checked = time.monotonic()
                for state in self.store.scheduling_sessions():
                    if state.get("workspace_blocked"):

                        def cleanup(state, emit, db):
                            state["workspace_blocked"] = [p for p in state["workspace_blocked"] if not reap_group(p["pid"], p["identity"])]
                            if not state["workspace_blocked"]:
                                emit("workspace.released", {})

                        self.store.update(state["session_id"], cleanup)
            for sid, attempt in list(self.active.items()):
                state = self.store.status(sid)
                if attempt.process.is_alive() and state["run"]["state"] != "running":
                    attempt.terminal_since = attempt.terminal_since or time.monotonic()
                    if time.monotonic() - attempt.terminal_since > 2:
                        attempt.process.kill()
                if attempt.process.is_alive() and state["run"]["state"] == "running":
                    # A running worker that goes silent is frozen (e.g. blocked on an
                    # RPC the reply path never answered). Killing it routes through
                    # the regular dead-worker recovery, which resumes from checkpoint.
                    last_seen = getattr(attempt, "last_record_at", None) or time.monotonic()
                    if time.monotonic() - last_seen > self.worker_stall_timeout:
                        attempt.process.kill()
                if not attempt.process.is_alive():
                    attempt.process.join()
                    attempt.connection.close()
                    state = self.store.status(sid)
                    if state["run"]["state"] == "running":
                        self.recover(sid, f"Worker exited ({attempt.process.exitcode})")
                    else:
                        self.store.update(sid, self._cleanup_groups)
                    self.active.pop(sid)
            if self.closed:
                return
            shared = self.shared_active()
            available = min(self.capacity - len(self.active), self.shared_capacity - len(self.active) - len(shared))
            occupied = {**shared, **self.active}
            candidates = self.store.scheduling_sessions()
            if not self.autonomy_enabled:
                candidates = [state for state in candidates if not state.get('autonomy')]
            for sid in ready_sessions(candidates, occupied, len(occupied) + max(0, available)):
                try:
                    descriptor = self.prepare_attempt(sid)
                    attempt = spawn_attempt(descriptor, self.config_path, self.provider_factory, self.plugin_registry_factory)
                    self.active[sid] = attempt
                    process = {"pid": attempt.process.pid, "identity": process_identity(attempt.process.pid)}
                    self.store.update(sid, lambda state, emit, db, process=process: state["run"].update(process=process))
                except Exception as exc:
                    self.recover(sid, str(exc))

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self._memory_index is not None:
            self._memory_index.close()
        if self._background is not None:
            self._background.close()
        if self.thread:
            with self.lock:
                for sid in self.active:

                    def pause(state, emit, db):
                        if state["run"]["state"] == "running" and not state["control"]:
                            state["control"] = {"kind": "paused", "reason": "Service shutdown", "command_id": None}

                    self.store.update(sid, pause)
            deadline = time.monotonic() + 2
            while self.active and time.monotonic() < deadline:
                time.sleep(0.02)
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=3)
        with self.lock:
            for sid, attempt in list(self.active.items()):
                if attempt.process.is_alive():
                    attempt.process.terminate()
                attempt.process.join(timeout=1)
                if attempt.process.is_alive():
                    attempt.process.kill()
                    attempt.process.join(timeout=1)
                attempt.connection.close()
                state = self.store.status(sid)
                if state["run"]["state"] == "running":
                    self.recover(sid, "Service shut down")
                else:
                    self.store.update(sid, self._cleanup_groups)
            self.active.clear()
        fcntl.flock(self.owner, fcntl.LOCK_UN)
        self.owner.close()
