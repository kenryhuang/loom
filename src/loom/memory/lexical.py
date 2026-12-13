"""Namespace-local SQLite projection. Both channels commit with their watermark."""

import json
import logging
import re
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile

from loom.memory.repository import Repository, digest

LOG = logging.getLogger(__name__)
FIELDS = ("title", "summary", "scope", "trigger", "preconditions", "steps", "tags")
IGNORE = {"an", "and", "or", "the", "this", "that", "for", "from", "with", "task", "to", "of", "is", "in", "on", "it", "as"}
WORD = re.compile(r"[a-zA-Z0-9]+(?:[_.:/-][a-zA-Z0-9]+)*|[\u3400-\u9fff]+")
DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS ranked USING fts5(
 version_id UNINDEXED,title,summary,scope,trigger_text,preconditions,steps,tags,identifiers);
CREATE TABLE IF NOT EXISTS docs(
 version_id TEXT PRIMARY KEY,fts_rowid INTEGER UNIQUE,content_digest TEXT,vector BLOB);
CREATE TABLE IF NOT EXISTS state(ns TEXT,epoch INTEGER,watermark INTEGER,fingerprint TEXT);
"""


@dataclass(frozen=True)
class Policy:
    mode: str = "legacy"
    planner_enabled: bool = False
    recovery_enabled: bool = False
    vector_model: str = ""
    vector_min_score: float | None = None
    vector_deadline_ms: int = 200
    lexical_candidates: int = 50
    vector_candidates: int = 50
    feedback_policy: str = ""

    def __post_init__(self):
        if self.mode not in ("legacy", "lexical", "hybrid", "shadow"):
            raise ValueError("Invalid retrieval mode")
        for flag in (self.planner_enabled, self.recovery_enabled):
            if type(flag) is not bool:
                raise ValueError("Expected boolean flag")
        for count in (self.lexical_candidates, self.vector_candidates):
            if type(count) is not int or not 1 <= count <= 300:
                raise ValueError("Invalid candidate limit")
        if type(self.vector_deadline_ms) is not int or not 1 <= self.vector_deadline_ms <= 5000:
            raise ValueError("Invalid deadline")
        if not isinstance(self.feedback_policy, str) or not isinstance(self.vector_model, str):
            raise ValueError("Expected policy and model identifiers")
        if self.vector_min_score is not None and (type(self.vector_min_score) not in (int, float) or not 0 < self.vector_min_score <= 1):
            raise ValueError("Invalid similarity threshold")

    @property
    def model(self):
        if self.mode in ("hybrid", "shadow") and self.vector_model and self.vector_min_score is not None:
            return self.vector_model
        return ""


def policy(database):
    path = Path(database).with_name("memory-retrieval.json")
    try:
        return Policy(**json.loads(path.read_text(encoding="utf8")))
    except FileNotFoundError:
        return Policy()
    except (ValueError, TypeError, OSError):
        LOG.warning("Invalid memory-retrieval.json, using legacy retrieval")
        return Policy()


def terms(text):
    """Preserve field frequency. Encode identifiers so unicode61 cannot split them."""
    words, identifiers = [], []
    for match in WORD.finditer(text):
        word = match[0]
        if word.isascii():
            if not word.isalnum() or (word.isupper() and len(word) > 2) or any(ch.isdigit() for ch in word):
                identifiers.append("id" + word.lower()[:160].encode().hex())
            words.extend(w for w in re.split("[^a-z0-9]+", word.lower()) if len(w) > 1 and w not in IGNORE)
        else:
            for part in re.split("解决|处理|问题|如何|进行|需要|任务|我们", word):
                words.extend(part[i : i + 2] for i in range(len(part) - 1))
    return words, identifiers


def location(database, ns):
    return Path(database).parent / "memory-index" / (digest([Path(database).name, ns, "fts-v1"]) + ".sqlite")


def model_key(config):
    if not config.model:
        return ""
    from loom.memory.vector import fingerprint

    return fingerprint(config.model)


def sync(database, ns, config, *, rebuild=False):
    """Single writer per sidecar. A crash rolls back docs, FTS and cursor together."""
    path = location(database, ns)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    from loom.memory.vector import encoder

    try:
        key = model_key(config)
        model = encoder(config.model, key) if key else None
    except (OSError, ValueError, TypeError, ImportError, KeyError, EOFError, BadZipFile):
        key, model = "", None
    with closing(sqlite3.connect(path, timeout=1)) as index:
        index.execute("PRAGMA journal_mode=WAL")
        index.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in index.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"docs", "ranked", "state"} <= tables:
            rebuild = True
            for statement in DDL.split(";"):
                if statement.strip():
                    index.execute(statement)
        prior = index.execute("SELECT * FROM state").fetchone()
        with Repository(database).connect() as db:
            state = db.execute("SELECT epoch FROM memory_namespaces WHERE id=? AND mode='runtime_v2'", (ns,)).fetchone()
            if not state:
                return 0
            epoch = state[0]
            if not rebuild and prior and prior[:2] == (ns, epoch) and prior[3] == key:
                return 0
            watermark = db.execute("SELECT coalesce(max(id),0) FROM memory_outbox WHERE namespace_id=?", (ns,)).fetchone()[0]
            full = rebuild or not prior or prior[0] != ns or prior[3] != key or prior[2] >= watermark or prior[1] > epoch
            if not full:
                covered = db.execute("SELECT COUNT(DISTINCT epoch) FROM memory_outbox WHERE namespace_id=? AND id>?", (ns, prior[2])).fetchone()[0]
                full = covered != epoch - prior[1]
            if full:
                index.execute("DELETE FROM ranked")
                index.execute("DELETE FROM docs")
                ids = db.execute("SELECT version_id FROM memory_projection WHERE namespace_id=?", (ns,))
            else:
                ids = db.execute("SELECT DISTINCT version_id FROM memory_outbox WHERE namespace_id=? AND id>?", (ns, prior[2]))
            count = 0
            for (version,) in ids:
                count += 1
                if not full:
                    index.execute("DELETE FROM ranked WHERE rowid=(SELECT fts_rowid FROM docs WHERE version_id=?)", (version,))
                    index.execute("DELETE FROM docs WHERE version_id=?", (version,))
                row = db.execute(
                    """SELECT v.record,v.content_digest,p.tags FROM memory_item_versions v
                    JOIN memory_projection p ON v.id=p.version_id JOIN memory_items i ON p.memory_id=i.id
                    JOIN memory_validity t ON t.version_id=v.id AND t.recorded_until IS NULL
                    WHERE p.namespace_id=? AND v.id=? AND p.support_count>0 AND i.canonical_redirect IS NULL
                    AND t.lifecycle IN ('active','disputed') AND t.freshness!='expired'""",
                    (ns, version),
                ).fetchone()
                if not row:
                    continue
                record = json.loads(row[0])
                if record.get("runtime_blocked"):
                    continue
                record["tags"] = json.loads(row[2])
                fields = [terms(str(record.get(field, ""))[:8192]) for field in FIELDS]
                columns = [" ".join(words) for words, _ in fields]
                columns.append(" ".join(identifier for _, identifiers in fields for identifier in identifiers))
                rid = index.execute("INSERT INTO ranked VALUES(?,?,?,?,?,?,?,?,?)", (version, *columns)).lastrowid
                vector = model(" ".join(columns)) if model else None
                index.execute("INSERT INTO docs VALUES(?,?,?,?)", (version, rid, row[1], vector))
        index.execute("DELETE FROM state")
        index.execute("INSERT INTO state VALUES(?,?,?,?)", (ns, epoch, watermark, key))
        index.commit()
        return count


def candidates(database, ns, query, config):
    """Return ordered identities only. Never forward text from a derived index."""
    from loom.memory.vector import nearest

    words, identifiers = terms(query)
    identifiers = list(dict.fromkeys(identifiers))[:32]
    query_terms = list(dict.fromkeys([*identifiers, *words]))[:128]
    path = location(database, ns)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
        db.execute("BEGIN")
        scope, epoch, _, key = db.execute("SELECT * FROM state").fetchone()
        if scope != ns:
            raise ValueError("Index namespace mismatch")

        def match(values, limit):
            if not values:
                return []
            expression = " OR ".join('"' + value + '"' for value in values)
            return [
                row[0]
                for row in db.execute(
                    """SELECT version_id FROM ranked WHERE ranked MATCH ?
                ORDER BY bm25(ranked,0,5,3,1,4,3,2,2,8),version_id LIMIT ?""",
                    (expression, limit),
                )
            ]

        exact = match(identifiers, 5)
        lexical = list(dict.fromkeys([*exact, *match(query_terms, 300)]))[:300]
        semantic = None
        if config.model and key:
            try:
                if key == model_key(config):
                    semantic = nearest(db, config, key, " ".join(query_terms))
            except (ValueError, TypeError, OSError, ImportError, sqlite3.Error, KeyError, EOFError, BadZipFile):
                semantic = None
        versions = set(lexical).union(semantic or [])
        checksums = (
            dict(db.execute("SELECT version_id,content_digest FROM docs WHERE version_id IN (" + ",".join("?" for _ in versions) + ")", tuple(versions)))
            if versions
            else {}
        )
        return epoch, lexical, exact, semantic, checksums


def refresh(database, *, rebuild=False):
    config = policy(database)
    if config.mode == "legacy":
        return {}
    with Repository(database).connect() as db:
        namespaces = [row[0] for row in db.execute("SELECT id FROM memory_namespaces WHERE mode='runtime_v2'")]
    updated = {}
    for ns in namespaces:
        try:
            updated[ns] = sync(database, ns, config, rebuild=rebuild)
        except (sqlite3.Error, OSError, ValueError):
            LOG.exception("Could not refresh namespace %s", ns)
            updated[ns] = None
    return updated


class IndexWorker:
    def __init__(self, database):
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(database,), daemon=True, name="loom-memory-index")
        self.thread.start()

    def run(self, database):
        while not self.stop.is_set():
            try:
                refresh(database)
            except Exception:
                LOG.exception("Memory projection refresh failed")
            self.stop.wait(2)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)
