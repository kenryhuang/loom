"""Deterministic execution coverage for planning input.

The host computes what is not executed and not covered; the planner decides
whether later stages schedule it. Reports and receipts stay citations, never
planner-written conclusions.
"""


def coverage_digest(objective, stage, goals, works, evidence_rows):
    """Summarize unfinished work and unproven criteria for one objective."""
    covered = {
        ref["criterion_id"]
        for row in evidence_rows
        if isinstance(row, dict) and row.get("passed")
        for ref in row.get("verified_criteria", [])
        if isinstance(ref, dict) and ref.get("criterion_id")
    }

    def uncovered(criteria):
        return [
            dict(criterion_id=c["id"], criterion_revision=c.get("revision", 1), text=c["text"])
            for c in criteria or []
            if c.get("id") not in covered
        ]

    scoped_goals = [g for g in goals if not stage or g.get("stage_id") == stage["id"]]
    goal_ids = {g["id"] for g in goals}
    return dict(
        incomplete_works=[
            dict(work_package_id=w["id"], objective=w["objective"], state=w["state"], reason=w.get("blocked_reason"))
            for w in works
            if w.get("goal_id") in goal_ids
            and not w.get("superseded_contract")
            and w["state"] not in {"succeeded", "skipped", "cancelled"}
        ],
        unfinished_goals=[
            dict(goal_id=g["id"], objective=g["objective"], state=g["state"])
            for g in scoped_goals
            if g["state"] != "completed"
        ],
        uncovered_stage_criteria=uncovered((stage or {}).get("acceptance_criteria")),
        uncovered_objective_criteria=uncovered(objective.get("acceptance_criteria")),
    )
