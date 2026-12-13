"""Compile a whole stage before publishing any executable work.

The compiler has no database writes and never calls a model. Both planning and
dispatch resolve capabilities through the same real TaskAssembly bindings.
"""

from copy import deepcopy

from jsonschema import Draft202012Validator

from loom.autonomy.acceptance import planning_requirements, refs
from loom.autonomy.binding import validated_assembly
from loom.autonomy.contracts import goal_contract
from loom.autonomy.dispatch import task_payload
from loom.autonomy.stage_planner import SCHEMA, TEXT, TEXTS, obj, validate, validate_evidence_refs
from loom.autonomy.store import digest
from loom.core import thaw_json
from loom.service.contracts import ServiceError


class CompileError(ServiceError):
    def __init__(self, message, path="/", *, code="CONTRACT_INVALID"):
        super().__init__(message, 409, code=code)
        self.details = dict(issues=[dict(path=path, message=message)])


def environments(service, agent):
    result = {}
    for mode in ("inspect", "workspace"):
        payload = task_payload(agent, dict(objective="Plan environment", acceptance=[], read_only=mode == "inspect"))
        validated, assembly = validated_assembly(service, payload)
        result[mode] = dict(payload=payload, validated=validated, assembly=assembly)
    return result


def binding_fingerprint(assembly):
    return digest(dict(spec=assembly.spec, external_bindings=assembly.request.metadata.get("external_tool_bindings", []),
                        tools=[dict(id=b.ref.id, schema=thaw_json(b.ref.input_schema),
                        effect=b.effect_kind, provider=b.id, version=b.version, entrypoint=b.entrypoint_id,
                        resources=b.resource_refs)
                        for b in assembly.bindings.values()]))


def capabilities(envs):
    return {mode: dict(fingerprint=binding_fingerprint(env["assembly"]),
                      resources=env["validated"]["task_spec"]["session_environment"].get("resources", []),
                      tools=[dict(id=b.ref.id, description=b.ref.description, input_schema=thaw_json(b.ref.input_schema),
                                  effect=b.effect_kind) for b in env["assembly"].bindings.values()])
            for mode, env in envs.items()}


def schema(envs, payload=None):
    value = deepcopy(SCHEMA)
    # The model must see action-dependent requirements before generating a draft.
    value['allOf'] = [
        {'if': {'properties': {'action': {'const': action}}}, 'then': {'required': required}}
        for action, required in [('propose_stage', ['stage', 'baseline']),
                                 ('request_input', ['question']), ('review_stage', ['result']),
                                 ('complete_objective', ['checks'])]
    ]
    if payload is not None:
        from loom.autonomy.plan_evidence import reference_schema

        offered = [dict(memory_id=r["memory_id"], version_id=r["version_id"])
                   for r in payload.get("memory_context", {}).get("records", [])]
        if offered:
            value["properties"]["memory_refs"] = {"type": "array", "uniqueItems": True, "maxItems": len(offered),
                                                    "items": {"enum": offered}}
        value["properties"]["source_refs"] = reference_schema(payload)
        value["properties"]["checks"]["items"]["properties"]["source_refs"] = reference_schema(payload)
        requirements = planning_requirements(payload)['available']
        reference_items = {'oneOf': [{'const': ref} for ref in refs(requirements)]} if requirements else {'not': {}}
        value['properties']['stage']['properties']['covers']['items'] = reference_items
    value["properties"]["action"]["enum"] = ["propose_stage", "review_stage", "wait", "request_input", "complete_objective"]
    if payload and payload.get("revision_requested"):
        value["properties"]["action"]["enum"].remove("review_stage")
    if payload and payload.get("stage"):
        value["properties"]["action"]["enum"].remove("complete_objective")
    stage = value["properties"]["stage"]
    stage["properties"]["kind"] = {"enum": ["discovery", "delivery"]}
    stage["required"].append("kind")
    goal = stage["properties"]["goals"]["items"]
    for key in ("reuse_goal_id", "reuse_contract_revision"):
        goal["properties"].pop(key)
    variants = []
    for mode in envs:
        variants.append(obj(dict(key=TEXT, objective={**TEXT, 'description': (
            'Describe the requested outcome or investigation question and its scope. State what is needed, not how to execute it. '
            'Do not prescribe tools, commands, read counts, file-by-file steps, algorithms or report templates. '
            'Keep process constraints only when explicitly required by an original user source.')},
            reason={**TEXT, "description": "Business rationale for this specific work package: the goal gap it addresses and how its output "
                    "contributes to the parent Goal. Exclude planning retries, schema corrections and framework diagnostics."},
            environment={"enum": [mode]}, execution_tools={**TEXTS, 'description': (
                'Capability admission metadata only, never mandatory calls or acceptance conditions. The executor chooses methods.')},
            requirement_refs=({**TEXTS, 'items': {'enum': [c['id'] for c in requirements]} if requirements else {'not': {}}}
                              if payload is not None else TEXTS),
            estimated_seconds={"type": "integer", "minimum": 30, "maximum": 14400}),
            ["key", "objective", "reason", "environment", "execution_tools", "requirement_refs", "estimated_seconds"]))
    goal["properties"]["work_packages"] = dict(type="array", minItems=1, maxItems=3, items={"anyOf": variants})
    goal["required"].append("work_packages")
    # Repair is expressed as another complete proposal, not a second planner.
    value["properties"]["result"]["enum"] = ["completed", "blocked"]
    return value


def validate_proposal(value, payload, envs):
    requirements = planning_requirements(payload)
    if isinstance(value, dict) and isinstance(value.get("source_refs"), list) and all(isinstance(r, str) for r in value["source_refs"]):
        validate_evidence_refs(value["source_refs"], {e["id"] for e in payload["evidence"]}, "/source_refs")
    errors = list(Draft202012Validator(schema(envs, payload)).iter_errors(value))
    if errors:
        error = errors[0]
        raise CompileError(error.message, "/" + "/".join(map(str, error.absolute_path)), code='PLAN_SCHEMA')
    legacy = deepcopy(value)
    legacy.pop("memory_refs", None)
    if value["action"] == "propose_stage":
        legacy["stage"].pop("kind")
        for goal in legacy["stage"]["goals"]:
            packages = goal.pop("work_packages")
            goal["requirement_refs"] = sorted({r for work in packages for r in work["requirement_refs"]})
    # Existing reference, coverage, dependency and overlap rules remain authoritative.
    validate(legacy, {**payload, "planning_engine": 2})
    if value["action"] != "propose_stage":
        return
    if payload.get("stage") and any(g["state"] not in {"completed", "cancelled", "blocked", "queued", "active"}
                                   for g in payload.get("existing_goals", []) if g.get("stage_id") == payload["stage"]["id"]):
        raise CompileError("Current stage cannot be revised in this state")
    for gi, goal in enumerate(value["stage"]["goals"]):
        keys = set()
        for wi, work in enumerate(goal["work_packages"]):
            path = f"/stage/goals/{gi}/work_packages/{wi}"
            if work["key"] in keys:
                raise CompileError("Work keys must be unique", path)
            keys.add(work["key"])
            env = envs[work["environment"]]
            if (payload.get("trigger") or {}).get("kind") == "routine" and work["environment"] != "inspect":
                raise CompileError("Adopted routine checks require the inspect environment", path + "/environment")
            required = set(work["execution_tools"])
            known = {c['id'] for c in requirements['available']}
            if not set(work['requirement_refs']) <= known:
                raise CompileError('Work must reference registered user requirements, not generated acceptance text', path)
            missing = required - env["assembly"].available_tool_ids()
            if missing:
                raise CompileError("Unavailable tools in " + work["environment"] + ": " + ", ".join(sorted(missing)), path)
    covered = {r['criterion_id'] for r in value['stage'].get('covers', [])}
    covered.update(c['id'] for c in requirements['required'])
    assigned = {r for g in value['stage']['goals'] for w in g['work_packages'] for r in w['requirement_refs']}
    if not covered <= assigned:
        raise CompileError('Stage coverage must be explicitly assigned to work, never implicitly to the last package')


def compile_plan(service, agent, payload, proposal, envs, run_id, now):
    validate_proposal(proposal, payload, envs)
    if proposal["action"] != "propose_stage":
        return None
    old_stage = payload.get("stage")
    sid = old_stage["id"] if old_stage else "stage_" + digest(run_id)[:32]
    revision = old_stage["revision"] + 1 if old_stage else 1
    plan_id = "plan_" + digest([sid, run_id])[:32]
    objective = payload["objective"]
    raw = deepcopy(proposal["stage"])
    goal_proposals = raw.pop("goals")
    stage = dict(raw, id=sid, agent_id=agent["id"], objective_id=objective["id"], revision=revision,
                 state="active", engine_version=2, plan_id=plan_id, role_revision=agent["role_revision"],
                 created_at=old_stage["created_at"] if old_stage else now)
    # Only user-origin criteria are inherited. Planner acceptance is execution advice.
    requirements = planning_requirements(payload)
    original = requirements['available']
    covered = {c['criterion_id'] for c in raw.get('covers', [])}
    covered.update(c['id'] for c in requirements['required'])
    stage['user_requirements'] = requirements['local']
    stage['contract_revision'] = (old_stage or {}).get('contract_revision', 0) + 1
    stage['acceptance_criteria'] = [deepcopy(c) for c in original if c['id'] in covered]
    stage['suggestions'] = stage['acceptance']
    stage['acceptance'] = [c['text'] for c in stage['acceptance_criteria']]
    goals, works, mapping, outputs = [], [], {}, {}
    source_key = digest(payload.get("source_status", {}))
    env_keys = {mode: binding_fingerprint(env["assembly"]) for mode, env in envs.items()}
    for item in goal_proposals:
        old_goal = next((g for g in payload.get("existing_goals", []) if g.get("stage_id") == sid
                         and g.get("planning_key") == item["key"] and g["state"] == "completed"), None)
        proven = {(r["criterion_id"], r["criterion_revision"]) for e in payload.get("evidence", [])
                  if old_goal and e.get("goal_id") == old_goal["id"] and e.get("passed") for r in e.get("verified_criteria", [])}
        has_receipt = any(e.get('kind') == 'delivery' and e.get('passed') and old_goal
                          and e.get('goal_id') == old_goal['id'] for e in payload.get('evidence', []))
        if (old_goal and has_receipt and old_goal.get("proposal") == item and old_goal.get("source_key") == source_key
                and old_goal.get("environment_keys") == env_keys and old_goal.get("role_signature") == role_signature_value(agent)
                and old_goal["depends_on"] == [mapping[k] for k in item["depends_on"]]
                and {(c["id"], c["revision"]) for c in old_goal["acceptance_criteria"]} <= proven):
            goals.append(deepcopy(old_goal))
            mapping[item["key"]] = old_goal["id"]
            outputs[item["key"]] = old_goal["output_refs"]
            continue
        gid = "goal_plan_" + digest([sid, item["key"], plan_id])[:32]
        goal = dict(goal_contract(dict(objective=item["objective"], acceptance=item["acceptance"],
                    long_term_objective_id=objective["id"], depends_on=[mapping[k] for k in item["depends_on"]],
                    stop_conditions=stage["stop_conditions"], required_source_ids=stage.get("required_source_ids", [])), agent["role"]),
                    id=gid, agent_id=agent["id"], stage_id=sid, plan_id=plan_id, engine_version=2,
                    revision=1, state="active", created_at=now, producer="unified_planner",
                    planning_key=item["key"], proposal=deepcopy(item), source_key=source_key, environment_keys=env_keys,
                    role_signature=role_signature_value(agent))
        assigned = {r for w in item['work_packages'] for r in w['requirement_refs']}
        goal['acceptance_criteria'] = [deepcopy(c) for c in original if c['id'] in assigned]
        goal['suggestions'] = goal['acceptance']
        goal['acceptance'] = [c['text'] for c in goal['acceptance_criteria']]
        for wi, item_work in enumerate(item["work_packages"]):
            wid = "work_plan_" + digest([gid, item_work["key"]])[:32]
            env = envs[item_work["environment"]]
            work = dict(id=wid, agent_id=agent["id"], goal_id=gid, stage_id=sid, objective_id=objective["id"],
                        plan_id=plan_id, engine_version=2, contract_revision=1, goal_revision=1,
                        agent_run_id=run_id, role_revision=agent["role_revision"], state="pending", order=wi,
                        objective=item_work["objective"], reason=item_work["reason"],
                        created_at=now, run_ids=[], read_only=item_work["environment"] == "inspect",
                        estimated_seconds=item_work["estimated_seconds"], estimate_basis="model",
                        estimated_tokens=agent["role"]["budget"]["work_tokens"], token_estimate_basis="role_budget_fallback")
            work['acceptance_criteria'] = [deepcopy(c) for c in original if c['id'] in item_work['requirement_refs']]
            work['acceptance'] = [c['text'] for c in work['acceptance_criteria']]
            required = set(item_work['execution_tools'])
            payload_work = task_payload(agent, work)
            payload_work["task_spec"] = deepcopy(env["validated"]["task_spec"])
            from loom.tasks.request import TaskRequest
            from loom.tasks.success_contract import intent_record
            from loom.tasks.workspace_probe import digest as intent_digest

            root_text = objective.get('desired_outcome') or objective.get('objective') or objective.get('description') or objective.get('title')
            if not root_text:
                raise CompileError('Original objective text is required')
            intent = intent_record(TaskRequest(root_text,
                constraints=tuple(objective['stage_planning'].get('constraints', []))))
            intent['scope'] = work['objective']
            if agent['role'].get('role_text'):
                intent['sources'].append(dict(id='user:role', text=agent['role']['role_text'], kind='constraint'))
            trigger = payload.get('trigger') or {}
            trigger_requirements = trigger.get('contract', objective.get('iteration', {})).get('acceptance', []) if trigger else []
            intent['sources'].extend(dict(id=f"user:trigger:{i}", text=text, kind='constraint')
                                     for i, text in enumerate(trigger_requirements))
            intent['sources'].extend(dict(id=c['id'], text=c['text'], kind='output') for c in work['acceptance_criteria'])
            intent['digest'] = intent_digest({k: v for k, v in intent.items() if k != 'digest'})
            work.update(required_tools=sorted(required), compiled_payload=payload_work, intent=intent,
                        binding_fingerprint=binding_fingerprint(env['assembly']))
            if payload.get("prior_attempts"):
                work["prior_attempts"] = deepcopy(payload["prior_attempts"])
            work["input_refs"] = ([dict(kind="verified_result", work_package_id=works[-1]["id"],
                contract_digest=works[-1]["contract_digest"])] if wi else [ref for k in item["depends_on"] for ref in outputs[k]])
            work["expected_outputs"] = [dict(kind="verified_result", name="result")]
            work["contract_digest"] = digest({k: work[k] for k in ("objective", "acceptance_criteria", "compiled_payload",
                "intent", "required_tools", "binding_fingerprint", "input_refs", "expected_outputs")})
            works.append(work)
        outputs[item["key"]] = [dict(kind="verified_result", work_package_id=works[-1]["id"], contract_digest=works[-1]["contract_digest"])]
        goal["output_refs"] = outputs[item["key"]]
        goals.append(goal)
        mapping[item["key"]] = gid
    stage["goal_ids"] = [g["id"] for g in goals]
    stage["roadmap_id"] = "roadmap_" + digest(plan_id)[:32]
    for item in [*goals, *works]:
        if item.get("plan_id") == plan_id:
            item["roadmap_id"] = stage["roadmap_id"]
    roadmap = dict(id=stage["roadmap_id"], agent_id=agent["id"], objective_id=objective["id"], revision=revision,
                   stage_id=sid, baseline=proposal["baseline"], source_refs=proposal["source_refs"], future=proposal.get("future", []),
                   reason=proposal["reason"], created_at=now, input_run_id=run_id)
    return dict(id=plan_id, agent_id=agent["id"], objective_id=objective["id"], stage_id=sid, revision=revision,
                parent_revision=old_stage.get("plan_id") if old_stage else None, created_at=now,
                proposal=proposal, stage=stage, goals=goals, work_packages=works, roadmap=roadmap)


def role_signature_value(agent):
    from loom.autonomy.stages import role_signature

    return role_signature(agent["role"])
