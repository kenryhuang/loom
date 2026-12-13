"""Two-channel retrieval: candidates are identities, never prompt content."""

import json
import logging
import sqlite3
import threading
from dataclasses import replace

from loom.memory.lexical import candidates
from loom.memory.repository import digest, now

LOG = logging.getLogger(__name__)
_SHADOW_LOCK = threading.Lock()


def shadow(service, query, config, purpose, limit, original):
    """One outstanding comparison per process. Never queue queries behind a slow encoder."""
    if not _SHADOW_LOCK.acquire(blocking=False):
        return

    def compare():
        try:
            target = replace(config, mode="hybrid" if config.model else "lexical")
            result = service.search(query, limit=limit, purpose=purpose, config=target)
            if result["epoch"] == original["epoch"]:
                LOG.info(
                    "Shadow retrieval %s %s old=%s new=%s",
                    digest(query),
                    result["retrieval"],
                    [r["version_id"] for r in original["records"]],
                    [r["version_id"] for r in result["records"]],
                )
        except (OSError, ValueError, sqlite3.Error):
            LOG.warning("Shadow retrieval unavailable")
        finally:
            _SHADOW_LOCK.release()

    try:
        threading.Thread(target=compare, daemon=True, name="loom-memory-shadow").start()
    except RuntimeError:
        _SHADOW_LOCK.release()


def rank(db, service, state, channels, config, purpose):
    from loom.memory.query import JOIN, available

    epoch, lexical, exact, semantic, checksums = channels
    if not state or state["epoch"] != epoch:
        return None
    at = now()
    where, args = service._filter(runtime=True, at=at)
    current = {}
    disputed = []
    if checksums:
        placeholders = ",".join("?" for _ in checksums)
        rows = db.execute(
            "SELECT p.*,v.record,v.conditions,v.revision AS content_revision,v.content_digest,i.latest_revision,"
            "t.lifecycle,t.freshness,t.valid_from,t.valid_to,t.revalidate_after " + JOIN + " WHERE " + where + " AND p.version_id IN (" + placeholders + ")",
            [*args, *checksums],
        )
        for row in rows:
            version = row["version_id"]
            if checksums[version] != row["content_digest"]:
                continue
            if row["lifecycle"] == "disputed":
                disputed.append(row)
            elif available(db, version, at=at):
                current[version] = row
    ranks = {}
    for channel, entries, limit in (("fts", lexical, config.lexical_candidates), ("vector", semantic or [], config.vector_candidates)):
        matched = [v for v in entries if v in current][:limit]
        for index, version in enumerate(matched, 1):
            ranks.setdefault(version, {})[channel] = index
    weights = {}
    if config.feedback_policy:
        from loom.memory.feedback import weights_for

        weights = weights_for(db, service.ns, config.feedback_policy, purpose)
    scores = {}
    for version, positions in ranks.items():
        row = current[version]
        base = sum(61 / (60 + pos) for pos in positions.values()) / (1 + int(semantic is not None))
        human = 0.08 if row["pinned"] else 0.04 if row["review_state"] in {"corrected", "confirmed"} else 0
        bonus = 0.1 if version in exact else 0
        if purpose == "recover" and version in exact and row["kind"] == "lessons":
            bonus += 0.04
        scores[version] = base * (1 + human + bonus + weights.get(version, 0))
    ordered = sorted(scores, key=lambda v: (-scores[v], -current[v]["support_count"], v))
    if purpose == "recover":
        best = next((v for v in ordered if v in exact), None)
        if best:
            ordered.insert(0, ordered.pop(ordered.index(best)))
    seen, rows = set(), []
    for version in ordered:
        row = current[version]
        identity = row["memory_id"]
        if json.loads(row["record"]).get("basis") == "host_execution_record":
            identity = json.loads(row["source"]).get("run_id") or identity
        if identity not in seen:
            seen.add(identity)
            rows.append(row)
    trace = dict(
        mode="hybrid" if semantic is not None else "lexical",
        purpose=purpose,
        epoch=epoch,
        policy=digest(vars(config)),
        lexical=len(lexical),
        semantic=len(semantic or []),
        excluded=len(checksums) - len(current),
        ranks={v: ranks[v] for v in ordered[:6]},
    )
    if config.mode == "hybrid" and semantic is None:
        trace["fallback"] = "vector_unavailable"
    return rows + sorted(disputed, key=lambda r: r["version_id"]), trace


def lookup(service, query, config):
    try:
        return candidates(service.repo.path, service.ns, query, config)
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        return None
