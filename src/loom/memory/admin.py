"""Inspect and rebuild derived indexes, benchmark frozen corpora and publish human feedback."""

import argparse
import json
import math
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from loom.memory.feedback import publish
from loom.memory.lexical import location, model_key, policy, refresh
from loom.memory.query import MemoryQueryService
from loom.memory.repository import Repository, digest


def status(database, ns, epoch):
    config = policy(database)
    info = dict(
        mode=config.mode,
        planner=config.planner_enabled,
        recovery=config.recovery_enabled,
        feedback=config.feedback_policy,
        epoch=epoch,
        ready=False,
        vectors=False,
    )
    if config.mode == "legacy":
        return info
    try:
        with closing(sqlite3.connect(location(database, ns).as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            scope, indexed, watermark, key = db.execute("SELECT * FROM state").fetchone()
            info.update(indexed_epoch=indexed, watermark=watermark, ready=scope == ns and indexed == epoch)
            info["vectors"] = bool(info["ready"] and key and key == model_key(config))
    except (TypeError, OSError, ValueError, sqlite3.Error):
        pass
    return info


def evaluate(reader, cases, config):
    """Use the same read-only namespace and questions for each policy."""
    if not cases:
        raise ValueError("Need labelled queries")
    report = {}
    for mode in ("legacy", "lexical", "hybrid"):
        gains, negatives, elapsed, recalls = [], [], [], []
        fallback = 0
        for case in cases:
            relevance = case["relevance"]
            if not all(type(v) is int and 0 <= v <= 3 for v in relevance.values()):
                raise ValueError("Relevance must map version IDs to grades 0-3")
            purpose = case.get("purpose", "execute")
            limit = 3 if purpose in ("plan", "review") else 6
            start = time.monotonic()
            diagnostics = {}
            value = reader.search(case["query"], purpose=purpose, limit=limit, config=replace(config, mode=mode), diagnostics=diagnostics)
            positives = {v for v, grade in relevance.items() if grade}
            if positives:
                recalls.append(len(positives.intersection(diagnostics["candidates"])) / len(positives))
            elapsed.append((time.monotonic() - start) * 1000)
            if value.get("retrieval", {}).get("mode", "legacy") != mode:
                fallback += 1
            grades = [relevance.get(row["version_id"], 0) for row in value["records"]]
            ideal = sorted(relevance.values(), reverse=True)[:limit]

            def dcg(items):
                return sum((2**grade - 1) / math.log2(i + 2) for i, grade in enumerate(items))

            if dcg(ideal):
                gains.append(dcg(grades) / dcg(ideal))
            else:
                negatives.append(bool(grades))
        report[mode] = dict(
            queries=len(cases),
            recall_at_50=sum(recalls) / len(recalls) if recalls else None,
            fallback=fallback,
            ndcg=sum(gains) / len(gains) if gains else None,
            false_positive_rate=sum(negatives) / len(negatives) if negatives else None,
            p95_ms=sorted(elapsed)[math.ceil(0.95 * len(elapsed)) - 1],
        )
    return dict(corpus_digest=digest(cases), report=report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("action", choices=("sync", "rebuild", "status", "evaluate", "publish", "reports"))
    parser.add_argument("--input", type=Path)
    parser.add_argument("--workspace")
    parser.add_argument("--session")
    args = parser.parse_args()
    database = args.database.resolve()
    if not database.is_file():
        parser.error("Supply an existing service database")
    if args.action in ("sync", "rebuild"):
        result = refresh(database, rebuild=args.action == "rebuild")
    elif args.action == "status":
        with Repository(database).connect() as db:
            result = {row[0]: status(database, row[0], row[1]) for row in db.execute("SELECT id,epoch FROM memory_namespaces")}
    else:
        if bool(args.workspace) == bool(args.session):
            parser.error("Choose one workspace or session")
        reader = MemoryQueryService(database, workspace=args.workspace, session_id=args.session)
        if args.action == "reports":
            with reader.repo.connect() as db:
                result = [
                    dict(use_id=row[0], **json.loads(row[1]))
                    for row in db.execute(
                        """
                    SELECT u.id,u.body FROM agent_memory_uses u JOIN memory_projection p
                    ON p.version_id=json_extract(u.body,'$.references.version_id')
                    WHERE p.namespace_id=? AND json_extract(u.body,'$.kind') IN ('model_reported_use','planner_reference')""",
                        (reader.ns,),
                    )
                ]
        else:
            if not args.input:
                parser.error("Specify a JSON input file")
            cases = json.loads(args.input.read_text())
            result = dict(feedback_policy=publish(database, reader.ns, cases)) if args.action == "publish" else evaluate(reader, cases, policy(database))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
