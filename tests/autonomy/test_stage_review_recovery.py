"""A stage review whose input predates the delivery commit supersedes, never parks."""

import json

import pytest

from loom.autonomy import plan_planner
from loom.autonomy.planning import execution_facts
from loom.core import ok
from tests.autonomy.test_binding import prepare
from tests.autonomy.test_planner import ReplyProvider, reply
from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401


def _complete_work(service, sid, work, report="Recorded baseline facts."):
    """Commit the terminal outcome through the same store path execution uses."""

    def complete(state, emit, db):
        state["run"] = dict(id="run-final", state="completed", active_seconds=3, steps=2)
        emit("tool.completed", dict(tool_id="read_file", output=dict(value=dict(path="notes.txt", content="facts"))))
        emit("tool.completed", dict(tool_id="finish", output=dict(value=dict(completed=True, report=report))))
        state["task"]["state"] = "idle"

    service.store.update(sid, complete)
    return facade_snapshot_work(service, work["id"])


def facade_snapshot_work(service, wid):
    with service.store.read() as db:
        return json.loads(db.execute("SELECT body FROM agent_work_packages WHERE id=?", (wid,)).fetchone()[0])


def test_execution_facts_change_when_terminal_outcome_lands(agent_service):
    service, facade, aid, _ = agent_service
    work = prepare(facade, aid)
    facade.supervisor.dispatcher.dispatch(aid, work["id"])
    sid = facade.snapshot(aid)["work_packages"][0]["session_id"]
    with service.store.read() as db:
        before = execution_facts(facade.store, db, aid, work["objective_id"])
    _complete_work(service, sid, work)
    with service.store.read() as db:
        after = execution_facts(facade.store, db, aid, work["objective_id"])
    assert before != after


@pytest.mark.parametrize("case", ["singleton", "multiple", "empty", "unknown_ref"])
def test_stage_review_array_requires_one_valid_decision(unified, monkeypatch, case):  # noqa: F811
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    work, = facade.store.snapshot(aid)["work_packages"]
    facade.supervisor.dispatcher.dispatch(aid, work["id"])
    _complete_work(service, facade.snapshot(aid)["work_packages"][0]["session_id"], work)

    decision = dict(action="review_stage", result="completed", reason="Baseline recorded", source_refs=[])
    raw = {"singleton": [decision], "multiple": [decision, decision], "empty": [],
           "unknown_ref": [dict(decision, source_refs=["delivery:unknown"])]}[case]
    provider = ReplyProvider([reply(json.dumps(raw)), reply(json.dumps(decision))])
    service.agent_plan_provider = None
    service.config_path = "fixture.yaml"
    monkeypatch.setattr(plan_planner, "load_task_config", lambda _: ok(None))
    monkeypatch.setattr(plan_planner, "_create_provider", lambda *_a, **_k: ok(provider))
    facade.supervisor.scheduler.advance(aid, manual=True)

    assert len(provider.payloads) == (1 if case == "singleton" else 2)
    if case == "unknown_ref":
        assert "/source_refs" in provider.payloads[1]["repair"]["validation_error"]
    snapshot = facade.store.snapshot(aid)
    assert snapshot["stages"][0]["state"] == "completed"
    assert snapshot["stage_reviews"][0]["decision"] == decision
    if case == "singleton":
        with facade.store.sessions.read() as db:
            events = {json.loads(row[0])["type"]: json.loads(row[0])["payload"] for row in db.execute(
                "SELECT body FROM agent_events WHERE agent_id=? ORDER BY seq", (aid,))}
        assert events["plan.protocol.normalized"]["changes"][0]["rule"] == "unwrap_single_stage_decision"
        ref = events["plan.protocol.proposed"]["proposal_ref"]
        assert facade.store.read_artifact(aid, ref["sha256"]) == raw


def test_closure_rejection_on_stale_evidence_supersedes_then_replans(unified, monkeypatch):  # noqa: F811
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    work = facade.store.snapshot(aid)["work_packages"][0]
    facade.supervisor.dispatcher.dispatch(aid, work["id"])
    sid = facade.snapshot(aid)["work_packages"][0]["session_id"]
    _complete_work(service, sid, work)

    snap = facade.store.snapshot(aid)
    stage = snap["stages"][0]

    # The review pass builds its input from a stale view: no delivery rows for
    # the stage, although the store already holds the completed work.
    import loom.autonomy.planning as planning_module

    real_evidence = planning_module.evidence
    goal_ids = set(stage["goal_ids"])

    def stale_evidence(store, db, agent_id, goals):
        return [r for r in real_evidence(store, db, agent_id, goals)
                if not (isinstance(r, dict) and r.get("kind") == "delivery" and r.get("goal_id") in goal_ids)]

    monkeypatch.setattr(planning_module, "evidence", stale_evidence)
    service.agent_plan_provider = lambda *_: dict(
        action="review_stage", reason="The work reports completion", result="completed", source_refs=[], checks=[])
    facade.supervisor.scheduler.advance(aid, manual=True)

    with facade.store.sessions.read() as db:
        run = facade.store.rows(db, "agent_runs", aid)[-1]
    assert run["state"] == "superseded", run
    planning = facade.store.snapshot(aid)["objective_planning"][0]
    assert planning["state"] != "waiting" or not planning.get("blocker"), planning
    assert not planning.get("blocker")

    # The next pass sees the delivery and the same closure commits.
    monkeypatch.undo()
    facade.supervisor.scheduler.advance(aid, manual=True)
    with facade.store.sessions.read() as db:
        run = facade.store.rows(db, "agent_runs", aid)[-1]
    assert run["state"] == "committed", run
    assert facade.store.snapshot(aid)["stages"][0]["state"] == "completed"
