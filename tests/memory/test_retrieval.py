import json
from types import SimpleNamespace

import pytest

from loom.memory.lexical import refresh
from loom.memory.recovery import recovery_hint
from loom.memory.store import MemoryStore
from loom.service.store import SessionStore
from tests.memory.helpers import fact, seed


def setup(tmp_path, **overrides):
    store = SessionStore(tmp_path / "service")
    (store.directory / "memory-retrieval.json").write_text(json.dumps({"mode": "lexical", **overrides}))
    workspace = tmp_path / "root"
    return store, workspace, MemoryStore(store.path, workspace=workspace)


def test_old_strong_match_bm25_and_index_lag(tmp_path):
    store, workspace, memory = setup(tmp_path)
    old = fact("old")
    old.update(title="SQLITE_BUSY 写入超时", summary="事务与锁")
    noise = [{**fact(f"noise{i}"), "title": "写入", "summary": f"常规操作 {i}"} for i in range(250)]
    seed(store, workspace, records=[old, *noise])
    assert memory.search("写入超时")["retrieval"]["fallback"] == "index_not_ready"
    assert sum(refresh(store.path).values()) == 251
    assert sum(refresh(store.path).values()) == 0
    for query in ("写入超时", "SQLITE_BUSY", '写入超时 " OR NOT *'):
        results = memory.search(query)
        assert results["retrieval"]["mode"] == "lexical"
        assert results["records"][0]["source"]["record_id"] == "old"
    assert not memory.search("解决问题")["records"]
    assert not MemoryStore(store.path, workspace=tmp_path / "another").search("写入")["records"]


def test_semantic_only_retrieval_and_withdrawal(tmp_path):
    np = pytest.importorskip("numpy")
    path = tmp_path / "vectors.npz"
    np.savez(path, tokens=["write", "落盘", "other"], vectors=[[1, 0], [1, 0], [0, 1]])
    store, workspace, memory = setup(tmp_path, mode="hybrid", vector_model=str(path), vector_min_score=0.8)
    sid = seed(store, workspace, records=[{**fact(), "title": "落盘时长事务持锁"}])
    refresh(store.path)
    result = memory.search("write")
    assert result["retrieval"]["mode"] == "hybrid"
    assert result["records"][0]["title"] == "落盘时长事务持锁"
    assert not memory.search("other")["records"]
    store.delete(sid)
    assert not memory.search("write")["records"]
    refresh(store.path)
    assert not memory.search("write")["records"]
    path.unlink()
    assert memory.search("write")["retrieval"]["mode"] == "lexical"


def test_recovery_uses_only_bounded_failure_signatures():
    def failure(index):
        return SimpleNamespace(source="run", value={"ok": False, "error": {"code": "FAIL", "message": f"private data ERR_CODE_{index}"}})

    assert recovery_hint([failure(1), failure(1)]) == "ERR_CODE_1 FAIL run"
    assert not recovery_hint([failure(1), SimpleNamespace(source="run", value={"ok": True})])
    assert not recovery_hint([failure(i) for i in range(4)])


def test_feedback_is_bounded_and_deduplicated():
    from loom.memory.feedback import utility

    labels = [(str(i), "helpful") for i in range(10)]
    assert utility(labels[:9] * 100) == 0
    assert utility(labels + [("1", "harmful")]) == 0
    assert 0 < utility(labels * 100) == utility(labels) < 0.05
    assert -0.05 < utility([(str(i), "harmful") for i in range(100)]) < 0


def test_shadow_and_admin_benchmark(tmp_path):
    from loom.memory.admin import evaluate, status
    from loom.memory.lexical import policy

    store, workspace, memory = setup(tmp_path, mode="shadow")
    seed(store, workspace)
    before = memory.search("planets")
    refresh(store.path)
    assert memory.search("planets") == before
    query = memory.query_service()
    assert status(store.path, query.ns, before["epoch"])["ready"]
    cases = [dict(query="planets", relevance={before["records"][0]["version_id"]: 3}), dict(query="missing", relevance={})]
    result = evaluate(query, cases, policy(store.path))["report"]
    assert result["lexical"]["ndcg"] == 1
    assert result["hybrid"]["fallback"] == 2
    assert result["legacy"]["false_positive_rate"] == 0


def test_new_index_excludes_expired_wrong_environment_and_rejected(tmp_path):
    from loom.memory.operations import MemoryOperations

    store, workspace, memory = setup(tmp_path)
    conditional = {**fact("dev"), "claim": dict(subject="host", predicate="port", object={"type": "integer", "value": 1}, conditions={"environment": "dev"})}
    seed(store, workspace, records=[conditional, {**fact("old"), "summary": "expired planets", "valid_to": "2020-01-01T00:00:00Z"}])
    refresh(store.path)
    assert memory.search("planets")["records"] == []
    memory = MemoryStore(store.path, workspace=workspace, environment={"environment": "dev"})
    (item,) = memory.search("planets")["records"]
    MemoryOperations(store.path).execute(
        memory.query_service().ns,
        "RETIRE",
        dict(memory_id=item["memory_id"], version_id=item["version_id"], expected_revision=item["revision"]),
        command_id="retire",
    )
    assert not memory.search("planets")["records"]
    refresh(store.path)
    assert not memory.search("planets")["records"]


def test_recovery_prompt_refresh_and_clear(tmp_path):
    import asyncio

    from loom.tasks.assembly import TaskAssembly
    from loom.tasks.request import TaskRequest
    from loom.tasks.runner import make_task_context
    from tests.tasks.test_task_runner import RecordingTraceSink

    store, workspace, _ = setup(tmp_path, recovery_enabled=True)
    seed(store, workspace, records=[{**fact(), "title": "SQLITE_BUSY"}])
    refresh(store.path)
    request = TaskRequest("Import invoices", workspace=workspace, metadata={"memory_database": str(store.path)})
    assembly = TaskAssembly(request)
    context = make_task_context(request, assembly=assembly).unwrap()
    runtime = SimpleNamespace(trace_sink=RecordingTraceSink(), trace_id="trace")
    failure = SimpleNamespace(source="run", value=dict(ok=False, error=dict(code="TOOL_FAILED", message="private text SQLITE_BUSY")))
    success = SimpleNamespace(source="run", value=dict(ok=True))

    async def check():
        try:
            initial = await assembly.prepare_memory(context, runtime)
            assert "retrieved_memory" not in initial.metadata
            recovered = await assembly.prepare_memory(initial, runtime, observations=[failure])
            assert recovered.metadata["retrieved_memory"]["retrieval"]["purpose"] == "recover"
            assert "private text" not in str(runtime.trace_sink.events)
            cleared = await assembly.prepare_memory(recovered, runtime, observations=[failure, success])
            assert "retrieved_memory" not in cleared.metadata
        finally:
            await assembly.close()

    asyncio.run(check())


def test_stale_or_corrupted_index_never_supplies_content(tmp_path):
    import sqlite3

    from loom.memory.lexical import location

    store, workspace, memory = setup(tmp_path)
    seed(store, workspace)
    refresh(store.path)
    file = location(store.path, memory.query_service().ns)
    with sqlite3.connect(file) as db:
        db.execute("UPDATE docs SET content_digest='untrusted'")
    assert memory.search("planets")["records"] == []
    refresh(store.path, rebuild=True)
    assert memory.search("planets")["records"]
    with sqlite3.connect(file) as db:
        db.execute("DROP TABLE ranked")
    degraded = memory.search("planets")
    assert degraded["records"] and degraded["retrieval"]["fallback"] == "index_not_ready"


def test_exact_code_survives_semantic_distractors_and_vector_failure(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    path = tmp_path / "m.npz"
    np.savez(path, tokens=["latency", "queue", "other"], vectors=[[1, 0], [1, 0], [0, 1]])
    store, workspace, memory = setup(tmp_path, mode="hybrid", vector_model=str(path), vector_min_score=0.8)
    seed(
        store,
        workspace,
        records=[{**fact("code"), "title": "SQLITE_BUSY", "summary": "other"}, {**fact("semantic"), "title": "queue latency", "summary": "queue"}],
    )
    refresh(store.path)
    assert memory.search("SQLITE_BUSY latency", purpose="recover", limit=1)["records"][0]["title"] == "SQLITE_BUSY"

    def timeout(*args):
        raise TimeoutError()

    monkeypatch.setattr("loom.memory.vector.nearest", timeout)
    response = memory.search("SQLITE_BUSY")
    assert response["records"][0]["title"] == "SQLITE_BUSY"
    assert response["retrieval"]["fallback"] == "vector_unavailable"
