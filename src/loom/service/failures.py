"""Read complete failure evidence for workers predating structured run errors."""

import json

from loom.llm.progress import model_calls_reserved
from loom.runtime.checkpoints import decode
from loom.service.contracts import ServiceError


def check_resume_call_budget(state):
    """Check the persisted run before either a manual or a scheduled resume."""
    run = state.get("run") or {}
    if run.get("state") != "suspended":
        return
    # Older wrap-ups have no stop code. The counters survive every resume.
    used = decode(run["counters"]).get("llm_calls", 0) if run.get("counters") else 0
    limit = state["task"]["limits"]["max_llm_calls"]
    if model_calls_reserved(used, limit):
        error = ServiceError(
            f"Model calls used: {used}/{limit}. Set the Session model call limit to at least {used + 2} "
            "before resuming. One call is reserved for the final report.",
            409, code="MODEL_CALL_BUDGET_EXCEEDED")
        error.details = dict(used=used, limit=limit, minimum=used + 2)
        raise error


def failure_details(db, state):
    run = state.get('run') or {}
    failure = run.get('failure') or {}
    if isinstance(failure.get('retryable'), bool) or not failure.get('code'):
        return failure
    # Only the last request outcome of this run can supply missing fields. A
    # newer attempt/request or successful response invalidates the old evidence.
    row = db.execute(
        "SELECT body FROM events WHERE session_id=? AND json_extract(body,'$.run_id')=? "
        "AND json_extract(body,'$.type') IN ('llm.failed','llm.requested','llm.completed','run.started') "
        "ORDER BY seq DESC LIMIT 1", (state['session_id'], run.get('id')),
    ).fetchone()
    event = json.loads(row[0]) if row else {}
    error = event.get('payload', {}).get('error') or {}
    if event.get('type') != 'llm.failed' or error.get('code') != failure['code'] or type(error.get('retryable')) is not bool:
        return failure
    return {**error, **failure, 'retryable': error['retryable'], 'source_event_seq': event['seq']}
