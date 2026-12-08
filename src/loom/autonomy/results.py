"""Terminal facts and learning outbox are committed with the Session state."""

import json
import sqlite3

from loom.autonomy.store import digest
from loom.service.contracts import canonical


def _record_execution_outcome(db, state, binding, work, run, passed):
    """Publish the finished run's own report as a host-recorded execution fact.

    The record is host-signed provenance (what actually ran and what it
    reported), never a model claim; it stays unreviewed until a human confirms.
    A memory failure must never roll back the work outcome commit.
    """
    try:
        from loom.memory.repository import Repository
        from loom.memory.repository import digest as memory_digest

        rid = run["id"]
        row = db.execute("SELECT body FROM agents WHERE id=?", (binding["agent_id"],)).fetchone()
        workspace = ((json.loads(row[0]).get("role") or {}).get("working_directory")) if row else None
        event = db.execute(
            "SELECT json_extract(body,'$.payload.output.value.report') FROM events WHERE session_id=? AND seq<=? "
            "AND json_extract(body,'$.type')='tool.completed' AND json_extract(body,'$.payload.tool_id')='finish' "
            "ORDER BY seq DESC LIMIT 1",
            (state["session_id"], state["event_cursor"]),
        ).fetchone()
        report = event[0] if event and isinstance(event[0], str) else ""
        status = run.get("state") or "unknown"
        record = dict(
            id=f"execution-outcome:{work['id']}:{rid}",
            kind="facts",
            title="Execution outcome: " + work["objective"][:120],
            summary=(work["objective"] + " — " + ("completed" if passed else status)
                     + (f": {run.get('reason')}" if run.get("reason") else ""))[:2000],
            scope=f"Agent {binding['agent_id']} objective {binding.get('objective_id')}; execution record",
            confidence="high",
            basis="host_execution_record",
            category="execution",
            run_id=rid,
            goal_ids=[work["goal_id"]],
            stage_ids=[work["stage_id"]] if work.get("stage_id") else [],
            citations=[dict(ref=rid, quote=report[:8000])] if report.strip() else [],
            evidence_refs=[dict(source_sha256=a["sha256"], field_path=a.get("kind", "report"))
                           for a in work.get("outcome", {}).get("artifacts", []) if isinstance(a, dict) and a.get("sha256")],
        )
        source = dict(
            session_id=state["session_id"],
            run_id=rid,
            analysis_id=None,
            evaluation_id=f"execution:{rid}",
            record_id=record["id"],
            source_digest=memory_digest([state["session_id"], rid, state["event_cursor"]]),
            content_digest=memory_digest(record),
            created_at=work.get("created_at"),
            evaluation_state="completed",
        )
        repo = Repository(".")
        repo.ingest(db, ns=repo.namespace(db, workspace, state["session_id"]), record=record, source=source)
    except (ValueError, KeyError, TypeError, sqlite3.Error, OSError):
        return


def record_session_state(db, state):
    binding = state.get("autonomy")
    run = state.get("run")
    if not binding or not run or run.get("id") == binding.get("previous_run_id"):
        return
    aid, wid, rid = binding["agent_id"], binding["work_package_id"], run["id"]
    db.execute("INSERT OR IGNORE INTO agent_run_links VALUES(?,?,?,?)", (rid, state["session_id"], aid, wid))
    link = db.execute("SELECT work_package_id FROM agent_run_links WHERE run_id=?", (rid,)).fetchone()
    if link[0] != wid:
        raise ValueError("Execution run already belongs to a different work package")
    row = db.execute("SELECT body FROM agent_work_packages WHERE id=?", (wid,)).fetchone()
    if not row:
        return
    work = json.loads(row[0])
    if rid not in work.setdefault("run_ids", []):
        work["run_ids"].append(rid)
    status = run["state"]
    if status not in {"completed", "failed", "stopped"}:
        if work["state"] not in {"succeeded", "failed", "cancelled", "skipped"}:
            work["state"] = "running" if status == "running" else "dispatched" if status == "queued" else "blocked"
            work["blocked_reason"] = None if status in {"running", "queued"} else state["task"]["state"]
        if status == "suspended" and run.get("stop_code") == "ACCEPTANCE_CAPABILITY_UNAVAILABLE":
            _wake_capability_recovery(db, state, work)
        db.execute("UPDATE agent_work_packages SET body=? WHERE id=?", (canonical(work), wid))
        return
    identifier = "learning_" + digest([state["session_id"], rid])[:32]
    if db.execute("SELECT 1 FROM agent_learning_cycles WHERE id=?", (identifier,)).fetchone():
        return
    cursor = state["event_cursor"]
    from loom.autonomy.acceptance import verdict

    passed = status == "completed"
    work["acceptance_result"] = verdict(work, rid, state["session_id"], cursor, passed)
    work.update(
        state="skipped" if work["state"] == "skipped" else "succeeded" if passed else ("cancelled" if status == "stopped" else "failed"),
        blocked_reason=None if passed else (run.get("reason") or status),
        terminal_run_id=rid,
        outcome=dict(run_state=status, reason=run.get("reason"), acceptance="passed" if passed else "unknown", event_cursor=cursor,
                     artifacts=state.get("output_artifacts", [])),
    )
    if work["state"] == "succeeded":
        work["blocker"] = None
    if work.get("slice"):
        work["slice"]["phase"] = "finished"
    for usage in db.execute("SELECT id,body FROM agent_memory_uses WHERE run_id=?", (rid,)).fetchall():
        body = json.loads(usage["body"])
        body["outcome"] = work["outcome"]
        body["causal_effect"] = "unknown"
        db.execute("UPDATE agent_memory_uses SET body=? WHERE id=?", (canonical(body), usage["id"]))
    db.execute("UPDATE agent_work_packages SET body=? WHERE id=?", (canonical(work), wid))
    _record_execution_outcome(db, state, binding, work, run, passed)
    cycle = dict(
        id=identifier,
        agent_id=aid,
        goal_id=binding["goal_id"],
        work_package_id=wid,
        session_id=state["session_id"],
        run_id=rid,
        terminal_event_cursor=cursor,
        state="pending",
        phase="snapshot",
        coverage="none",
        memory_result={},
        created_at=work.get("created_at"),
        attempts=0,
    )
    from loom.autonomy.learning_queue import enqueue

    enqueue(db, cycle)
    db.execute("UPDATE agent_sessions SET work_package_id=NULL WHERE session_id=? AND work_package_id=?", (state["session_id"], wid))
    row = db.execute("SELECT body FROM agents WHERE id=?", (aid,)).fetchone()
    if row:
        agent = json.loads(row[0])
        agent["next_wake_at"] = ""
        if binding.get("engine_version") == 2:
            from loom.autonomy.contracts import scheduling_policy

            if scheduling_policy(agent["role"])["enabled"]:
                agent["next_schedule_at"] = ""
        db.execute("UPDATE agents SET body=? WHERE id=?", (canonical(agent), aid))
    goalrow = db.execute("SELECT body FROM agent_goals WHERE id=?", (binding["goal_id"],)).fetchone()
    if goalrow:
        goal = json.loads(goalrow[0])
        packages = [json.loads(r[0]) for r in db.execute("SELECT body FROM agent_work_packages WHERE agent_id=?", (aid,))]
        own = [w for w in packages if w["goal_id"] == goal["id"] and not w.get("superseded_contract")]
        if goal["state"] not in {"cancelled", "paused", "superseded"}:
            goal["state"] = (
                "completed"
                if all(w["state"] == "succeeded" for w in own)
                else ("blocked" if any(w["state"] in {"failed", "cancelled"} for w in own) else "active")
            )
            goal["revision"] += 1
            db.execute("UPDATE agent_goals SET body=? WHERE id=?", (canonical(goal), goal["id"]))
            db.execute("INSERT OR IGNORE INTO agent_revisions VALUES(?,?,?,?)", ("agent_goals", goal["id"], goal["revision"], canonical(goal)))
    seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM agent_events WHERE agent_id=?", (aid,)).fetchone()[0]
    db.execute(
        "INSERT INTO agent_events VALUES(?,?,?)",
        (
            aid,
            seq,
            canonical(
                dict(agent_id=aid, seq=seq, type="work.terminal", payload=dict(work_package_id=wid, learning_cycle_id=identifier, outcome=work["outcome"]))
            ),
        ),
    )


def _wake_capability_recovery(db, state, work):
    """Wake once per suspended attempt, without overriding human control/policy."""
    from loom.autonomy.contracts import scheduling_policy

    run = state["run"]
    key = digest([run["id"], run.get("attempt_id")])
    if (work.get("capability_wake") == key or (work.get("recovery") or {}).get("exhausted")
            or (state.get("control") or {}).get("command_id") or (state.get("input_request") or {}).get("state") == "pending"):
        return
    link = db.execute("SELECT taken_over FROM agent_sessions WHERE session_id=?", (state["session_id"],)).fetchone()
    row = db.execute("SELECT body FROM agents WHERE id=?", (work["agent_id"],)).fetchone()
    if not row or not link or link[0]:
        return
    agent = json.loads(row[0])
    if agent["state"] != "enabled" or not scheduling_policy(agent["role"])["enabled"]:
        return
    work["capability_wake"] = key
    agent["next_schedule_at"] = ""
    db.execute("UPDATE agents SET body=? WHERE id=?", (canonical(agent), agent["id"]))
