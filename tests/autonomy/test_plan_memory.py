import json

from loom.memory.lexical import refresh
from tests.autonomy.test_unified_planning import proposal, unified  # noqa: F401
from tests.memory.helpers import fact, seed


def enable(fixture):
    service, facade, aid, workspace = fixture
    root = service.store.directory
    (root / "memory-retrieval.json").write_text(json.dumps(dict(mode="lexical", planner_enabled=True)))
    sid = seed(service.store, workspace, records=[{**fact(), "title": "设计与实现一致"}])
    refresh(service.store.path)
    return service, facade, aid, sid


def test_planning_has_separate_version_refs(unified):  # noqa: F811
    service, facade, aid, _ = enable(unified)
    inputs = []

    def plan(_, payload):
        inputs.append(payload)
        item = payload["memory_context"]["records"][0]
        assert item["version_id"] not in json.dumps(payload["evidence"])
        return {**proposal(), "memory_refs": [{k: item[k] for k in ("memory_id", "version_id")}]}

    service.agent_plan_provider = plan
    facade.supervisor.scheduler.advance(aid, manual=True)
    assert len(inputs) == 1
    snapshot = facade.store.snapshot(aid)
    assert snapshot["plan_revisions"][0]["proposal"]["memory_refs"]
    assert snapshot["plan_revisions"][0]["proposal"]["source_refs"] == []
    result = facade.dispatch("GET", [aid, "memory", "library"], {})
    assert result["retrieval"]["agent_events"]["planner_reference"] == 1
    assert result["retrieval"]["ready"]
    from loom.memory.feedback import publish

    with service.store.read() as db:
        use_id = db.execute("SELECT id FROM agent_memory_uses WHERE json_extract(body,'$.kind')='planner_reference'").fetchone()[0]
    labels = [dict(use_id=use_id, origin="human", label="helpful", reason="Reviewed planning decision")]
    key = publish(service.store.path, inputs[0]["memory_context"]["namespace_id"], labels)
    assert key.startswith("feedback:")


def test_withdrawal_before_commit_retries_without_packet(unified):  # noqa: F811
    service, facade, aid, sid = enable(unified)
    inputs = []

    def plan(_, payload):
        inputs.append(payload)
        if len(inputs) == 1:
            item = payload["memory_context"]["records"][0]
            service.delete(sid)
            return {**proposal(), "memory_refs": [{k: item[k] for k in ("memory_id", "version_id")}]}
        return proposal()

    service.agent_plan_provider = plan
    facade.supervisor.scheduler.advance(aid, manual=True)
    assert not facade.store.snapshot(aid)["plan_revisions"]
    facade.supervisor.scheduler.advance(aid, manual=True)
    assert len(inputs) == 2 and "memory_context" not in inputs[-1]
    assert facade.store.snapshot(aid)["plan_revisions"]


def test_forged_plan_reference_cannot_publish(unified):  # noqa: F811
    service, facade, aid, _ = enable(unified)
    service.agent_plan_provider = lambda *_: {**proposal(), "memory_refs": [{"memory_id": "foreign", "version_id": "invented"}]}
    facade.supervisor.scheduler.advance(aid, manual=True)
    assert not facade.store.snapshot(aid)["plan_revisions"]


def test_reported_version_must_be_exposed_and_links_to_feedback(unified):  # noqa: F811
    import pytest

    from loom.autonomy.context import record_use
    from loom.autonomy.method_feedback import report
    from loom.memory.feedback import publish, weights_for
    from loom.memory.store import MemoryStore
    from loom.service.contracts import ServiceError
    from tests.autonomy.test_execution_flow import until

    service, facade, aid, _ = enable(unified)
    workspace = unified[-1]
    seed(service.store, workspace, evaluation="work-memory", records=[{**fact(), "title": "implementation facts"}])
    refresh(service.store.path)
    facade.supervisor.scheduler.advance(aid, manual=True)
    work = facade.store.snapshot(aid)["work_packages"][0]
    facade.supervisor.dispatcher.dispatch(aid, work["id"])
    service.start()
    saved = until(lambda: facade.store.snapshot(aid), lambda v: v["work_packages"][0]["state"] == "succeeded")
    run = saved["work_packages"][0]["run_ids"][0]
    with service.store.read() as db:
        row = db.execute("SELECT body FROM agent_memory_uses WHERE run_id=? AND json_extract(body,'$.kind')='exposed'", (run,)).fetchone()
        exposure = json.loads(row[0])
    source = exposure["sources"][0]
    binding = dict(agent_id=aid, work_package_id=work["id"])
    payload = dict(memory_id=source["memory_id"], version_id=source["version_id"], tool_call_ids=["read"], explanation="checked")
    with pytest.raises(ServiceError, match="unambiguous"):
        record_use(facade.store, binding, run, {**payload, "version_id": "never-offered"})
    usage = record_use(facade.store, binding, run, payload)
    assert usage["references"]["record_id"] == source["record_id"]
    item = next(row for row in report(facade.store, aid)["records"] if row["reference_id"] == source["version_id"])
    assert item["state"] == "used"
    # This synthetic report arrived after completion. Attach the receipt as the terminal hook does.
    with service.store.transaction() as db:
        db.execute(
            "UPDATE agent_memory_uses SET body=json_set(body,'$.outcome',json(?)) WHERE id=?", (json.dumps(saved["work_packages"][0]["outcome"]), usage["id"])
        )
    ns = MemoryStore(service.store.path, workspace=workspace).query_service().ns
    labels = [dict(origin="human", use_id=usage["id"], label="helpful", reason="confirmed by review")]
    key = publish(service.store.path, ns, labels)
    with service.store.read() as db:
        assert weights_for(db, ns, key, "execute")[source["version_id"]] == 0
        assert not weights_for(db, ns, key, "recover")
