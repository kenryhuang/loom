"""Planner input carries execution coverage, prior attempt reports and outcome memory."""

import pytest

from loom.autonomy.coverage import coverage_digest
from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401


def test_coverage_digest_marks_unexecuted_work_and_unproven_criteria():
    works = [
        dict(id="w1", goal_id="g1", objective="Done part", state="succeeded"),
        dict(id="w2", goal_id="g1", objective="Missing part", state="failed", blocked_reason="provider exploded"),
        dict(id="w3", goal_id="g1", objective="Skipped part", state="skipped"),
        dict(id="w4", goal_id="g1", objective="Old contract", state="failed", superseded_contract=True),
        dict(id="w5", goal_id="other", objective="Other objective", state="failed"),
    ]
    goals = [dict(id="g1", objective="Goal", state="active", stage_id="s1")]
    stage = dict(id="s1", acceptance_criteria=[dict(id="c1", revision=1, text="covered"),
                                               dict(id="c2", revision=1, text="not covered")])
    objective = dict(acceptance_criteria=[dict(id="c1", revision=1, text="covered")])
    rows = [dict(passed=True, verified_criteria=[dict(criterion_id="c1")]),
            dict(passed=False, verified_criteria=[dict(criterion_id="c2")])]

    result = coverage_digest(objective, stage, goals, works, rows)

    assert [w["work_package_id"] for w in result["incomplete_works"]] == ["w2"]
    assert result["incomplete_works"][0]["reason"] == "provider exploded"
    assert [c["criterion_id"] for c in result["uncovered_stage_criteria"]] == ["c2"]
    assert result["uncovered_objective_criteria"] == []
    assert result["unfinished_goals"] == [dict(goal_id="g1", objective="Goal", state="active")]


def test_coverage_digest_empty_when_all_delivered():
    works = [dict(id="w1", goal_id="g1", objective="Done", state="succeeded")]
    goals = [dict(id="g1", objective="Goal", state="completed", stage_id="s1")]
    stage = dict(id="s1", acceptance_criteria=[dict(id="c1", revision=1, text="done")])
    objective = dict(acceptance_criteria=[dict(id="c1", revision=1, text="done")])
    rows = [dict(passed=True, verified_criteria=[dict(criterion_id="c1")])]

    result = coverage_digest(objective, stage, goals, works, rows)

    assert result == {"incomplete_works": [], "unfinished_goals": [],
                      "uncovered_stage_criteria": [], "uncovered_objective_criteria": []}


@pytest.mark.parametrize("with_report", [True, False])
def test_planner_input_carries_coverage_and_prior_attempt_reports(unified, with_report):  # noqa: F811
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    work = facade.store.snapshot(aid)["work_packages"][0]
    facade.supervisor.dispatcher.dispatch(aid, work["id"])
    sid = facade.snapshot(aid)["work_packages"][0]["session_id"]
    # The run fails after the executor submitted its own candidate report.
    def failed(state, emit, db):
        state["run"] = dict(id="r1", state="failed", reason="Provider exploded", active_seconds=10, steps=2)
        state["task"]["state"] = "paused"
        if with_report:
            emit("tool.started", dict(tool_id="finish", input=dict(report="Partial: documented facts, left the summary unwritten")))
    service.store.update(sid, failed)
    inputs = []

    def planner(_, payload):
        inputs.append(payload)
        return proposal()

    service.agent_plan_provider = planner
    oid = facade.snapshot(aid)["role"]["long_term_objectives"][0]["id"]
    facade.supervisor.unified.advance(aid, oid)

    payload, = inputs
    incomplete = payload["coverage"]["incomplete_works"]
    assert [w["work_package_id"] for w in incomplete] == [work["id"]]
    assert incomplete[0]["state"] == "failed"
    if with_report:
        attempt, = payload["prior_attempts"]
        assert attempt["work_package_id"] == work["id"]
        assert attempt["candidate"].startswith("Partial: documented facts")
        assert attempt["status"] == "self_reported_attempt"
    else:
        assert payload["prior_attempts"] == []


def test_terminal_run_writes_execution_outcome_memory(unified):  # noqa: F811
    service, facade, aid, _ = unified
    facade.supervisor.scheduler.advance(aid, manual=True)
    work = facade.store.snapshot(aid)["work_packages"][0]
    facade.supervisor.dispatcher.dispatch(aid, work["id"])
    service.start()
    try:
        from tests.autonomy.test_execution_flow import until

        until(lambda: facade.store.snapshot(aid),
              lambda s: s["work_packages"] and s["work_packages"][0]["state"] == "succeeded")
        from loom.memory.store import MemoryStore

        workspace = facade.snapshot(aid)["role"]["working_directory"]
        memory = MemoryStore(service.store.path, workspace=workspace)
        hits = memory.search("implementation facts")
        assert hits["records"], "execution outcome was not published to memory"
        record = hits["records"][0]
        assert record["kind"] == "facts"
        assert record["basis"] == "host_execution_record"
        assert record["review_state"] == "unreviewed"
        assert "implementation facts" in record["title"]
    finally:
        service.close()
