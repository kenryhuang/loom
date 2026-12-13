"""Optional historical planning input, kept outside delivery evidence."""

import json
import sys

from loom.autonomy.plan_planner import StalePlanInput
from loom.autonomy.stage_planner import INPUT_SOFT_LIMIT
from loom.memory.lexical import policy
from loom.memory.query import JOIN, available, packet
from loom.memory.store import MemoryError, MemoryStore


class StalePlanMemory(StalePlanInput):
    pass


def attach(store, agent, run, payload, *, skip=False):
    # Previously checkpointed proposals must retain their original citation domain.
    if run.get("decision"):
        if ref := run.get("input_snapshot_ref"):
            original = store.read_artifact(agent["id"], ref["sha256"])
            if "memory_context" in original:
                payload["memory_context"] = original["memory_context"]
        return
    workspace = agent["role"]["working_directory"]
    config = policy(store.sessions.path)
    if skip or not workspace or not config.planner_enabled or config.mode == "shadow":
        return
    objective, stage = payload["objective"], payload.get("stage") or {}
    query = "\n".join(
        str(text)
        for text in (
            objective.get("desired_outcome"),
            stage.get("title"),
            stage.get("expected_outcome"),
            *(c.get("text") for c in objective.get("acceptance_criteria", [])),
            (payload.get("previous_review") or {}).get("reason"),
        )
        if text
    )[:20000]
    try:
        memory = MemoryStore(store.sessions.path, workspace=workspace, environment={"platform": sys.platform}).search(
            query, limit=3, purpose="review" if stage else "plan"
        )
    except MemoryError:
        return
    while memory["records"] or memory["conflicts"]:
        if len(json.dumps({**payload, "memory_context": memory}, ensure_ascii=False)) <= INPUT_SOFT_LIMIT:
            payload["memory_context"] = memory
            return
        if not memory["records"]:
            return
        memory = packet({**memory, "records": memory["records"][:-1], "truncated": True})


def revalidate(db, store, agent, decision):
    refs = decision.get("memory_refs", [])
    if not refs:
        return
    service = MemoryStore(store.sessions.path, workspace=agent["role"]["working_directory"], environment={"platform": sys.platform}).query_service()
    where, args = service._filter(runtime=True)
    for ref in refs:
        match = db.execute(
            "SELECT 1 " + JOIN + " WHERE " + where + " AND p.memory_id=? AND p.version_id=?", [*args, ref["memory_id"], ref["version_id"]]
        ).fetchone()
        if not match or not available(db, ref["version_id"]):
            raise StalePlanMemory("A cited memory was withdrawn or expired. Retry without historical references.")


def record_refs(db, agent, payload, decision, run_id):
    from loom.memory.repository import digest
    from loom.memory.store import serialized

    for pair in decision.get("memory_refs", []):
        body = dict(
            kind="planner_reference",
            run_id=run_id,
            packet_id=payload["memory_context"]["packet_id"],
            references={**pair, "purpose": "review" if payload.get("stage") else "plan"},
            action=decision["action"],
            causal_effect="unknown",
        )
        db.execute("INSERT OR IGNORE INTO agent_memory_uses VALUES(?,?,?,?)", ("use_" + digest(body), agent["id"], run_id, serialized(body)))
