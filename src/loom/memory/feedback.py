"""Version-specific exposure and offline, independently reviewed ranking signals."""

import json
from collections import defaultdict
from types import SimpleNamespace

from loom.memory.repository import Repository, digest, now
from loom.memory.store import serialized

KEYS = ("memory_id", "version_id", "evaluation_id", "record_id", "content_digest")


def exposures(messages):
    """Extract only memory actually present after prompt compaction."""
    results = {}
    for message in messages:
        if isinstance(message, dict):
            message = SimpleNamespace(**{k: message.get(k) for k in ("name", "role", "content")})
        if message.name not in {"deep_eval_memory", "memory_search", "memory_read"} or message.role not in {"tool", "user"}:
            continue
        try:
            content = message.content
            if not isinstance(content, str):
                continue
            data = json.loads(content.split("\n", 1)[1] if message.name == "deep_eval_memory" else content)
        except (ValueError, IndexError):
            continue
        if not isinstance(data, dict):
            continue
        info = data.get("retrieval", {})
        items = [data] if message.name == "memory_read" else data.get("records", [])
        if not isinstance(items, list) or not isinstance(info, dict):
            continue
        purpose = info.get("purpose", "execute") if message.name == "deep_eval_memory" else "manual"
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("source"), dict):
                continue
            source = item["source"]
            if isinstance(source.get("version_id"), str) and isinstance(source.get("memory_id"), str):
                results[source["version_id"]] = {**{k: source.get(k) for k in KEYS}, "purpose": purpose}
    return list(results.values())


def resolve(db, agent_id, run_id, payload):
    """Legacy references can resolve only to a unique, exposed version."""
    from loom.service.contracts import ServiceError

    rows = db.execute(
        "SELECT body FROM agent_memory_uses WHERE agent_id=? AND run_id=? AND json_extract(body,'$.kind')='exposed' ORDER BY rowid", (agent_id, run_id)
    )
    matches = {}
    for (body,) in rows:
        exposure = json.loads(body)
        for source in exposure["sources"]:
            if all(payload.get(k) is None or source.get(k) == payload[k] for k in KEYS):
                matches[source["version_id"]] = {**source, "request_id": exposure.get("request_id")}
    if len(matches) != 1:
        raise ServiceError("Use one unambiguous memory version shown in this run")
    return {**payload, **next(iter(matches.values()))}


def utility(labels):
    """One vote per task root. Conflicting or unknown labels contribute nothing."""
    grouped = defaultdict(set)
    for root, label in labels:
        grouped[root].add(label)
    h = sum(values == {"helpful"} for values in grouped.values())
    d = sum(values == {"harmful"} for values in grouped.values())
    return 0.05 * (h - d) / (20 + h + d) if h + d >= 10 else 0.0


def publish(database, namespace, labels):
    """Explicit offline publication. The input is a replacement set of human reviews."""
    if not isinstance(labels, list) or not labels:
        raise ValueError("Provide a list of reviews")
    votes = defaultdict(list)
    with Repository(database).connect(write=True) as db:
        for label in labels:
            if (
                label.get("origin") != "human"
                or label.get("label") not in {"helpful", "harmful", "unknown"}
                or not isinstance(label.get("reason"), str)
                or not label["reason"].strip()
            ):
                raise ValueError("Each label requires a human review and a reason")
            row = db.execute("SELECT body FROM agent_memory_uses WHERE id=?", (label["use_id"],)).fetchone()
            use = json.loads(row[0]) if row else {}
            ref = use.get("references", {})
            if use.get("kind") == "planner_reference":
                plan = db.execute("SELECT body FROM agent_runs WHERE id=?", (use["run_id"],)).fetchone()
                saved = json.loads(plan[0]) if plan else {}
                pair = {k: ref[k] for k in ("memory_id", "version_id")}
                if saved.get("state") != "committed" or pair not in saved["decision"].get("memory_refs", []):
                    raise ValueError("Review requires a committed plan citation")
                root = saved["objective_id"]
            elif (
                use.get("kind") != "model_reported_use"
                or not use.get("action_refs_validated")
                or not use.get("outcome")
                or not ref.get("tool_call_ids")
                or ref.get("disposition", "adopted") != "adopted"
                or not ref.get("purpose")
            ):
                raise ValueError("Review requires an exposed, action-linked report and completed outcome")
            version = ref["version_id"]
            if not db.execute(
                "SELECT 1 FROM memory_projection WHERE namespace_id=? AND memory_id=? AND version_id=?", (namespace, ref["memory_id"], version)
            ).fetchone():
                raise ValueError("Version outside namespace")
            if use["kind"] == "model_reported_use":
                work = db.execute("SELECT body FROM agent_work_packages WHERE id=?", (use["work_package_id"],)).fetchone()
                root = json.loads(work[0])["goal_id"]
            votes[(ref["purpose"], version)].append((root, label["label"]))
        weights = defaultdict(dict)
        for (purpose, version), values in votes.items():
            weights[purpose][version] = utility(values)
        body = dict(labels=labels, weights=weights)
        key = "feedback:" + digest([namespace, body])
        db.execute("INSERT OR IGNORE INTO memory_events VALUES(?,?,?,?,?)", (key, namespace, "RETRIEVAL_POLICY", serialized(body), now()))
        return key


def weights_for(db, ns, key, purpose):
    row = db.execute("SELECT body FROM memory_events WHERE id=? AND namespace_id=? AND operation='RETRIEVAL_POLICY'", (key, ns)).fetchone()
    if not row:
        return {}
    body = json.loads(row[0])
    if "feedback:" + digest([ns, body]) != key:
        return {}
    return body["weights"].get(purpose, {})
