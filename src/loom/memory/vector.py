"""Offline, fixed vocabulary embeddings. No downloads or implicit API requests."""

from functools import lru_cache
from pathlib import Path
from time import monotonic

from loom.memory.repository import digest


def fingerprint(filename):
    path = Path(filename)
    if not path.is_absolute():
        raise ValueError("Provide an absolute path to a local embedding vocabulary")
    stat = path.stat()
    return digest(["mean-pool-v1", str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns])


@lru_cache(maxsize=2)
def encoder(filename, key):
    import numpy as np

    if fingerprint(filename) != key:
        raise ValueError("Embedding model changed")
    with np.load(filename, allow_pickle=False) as model:
        tokens = model["tokens"]
        vectors = np.asarray(model["vectors"], dtype="<f4")
    if (
        tokens.ndim != 1
        or tokens.dtype.kind != "U"
        or vectors.ndim != 2
        or len(tokens) != len(vectors)
        or not len(tokens)
        or not 0 < vectors.shape[1] <= 8192
        or not np.isfinite(vectors).all()
    ):
        raise ValueError("Invalid embedding vocabulary")
    lookup = {word: index for index, word in enumerate(tokens.tolist())}
    if len(lookup) != len(tokens) or fingerprint(filename) != key:
        raise ValueError("Duplicate tokens or unstable model file")

    def encode(text):
        indices = [lookup[word] for word in text.split() if word in lookup]
        if not indices:
            return None
        vector = vectors[indices[:2048]].mean(axis=0, dtype=np.float64)
        norm = np.linalg.norm(vector)
        return (vector / norm).astype("<f4").tobytes() if norm and np.isfinite(norm) else None

    return encode


def nearest(db, config, key, text):
    import numpy as np

    deadline = monotonic() + config.vector_deadline_ms / 1000
    value = encoder(config.model, key)(text)
    if not value:
        return None
    query = np.frombuffer(value, dtype="<f4")
    cursor = db.execute("SELECT version_id,vector FROM docs WHERE vector IS NOT NULL")
    hits = []
    while rows := cursor.fetchmany(256):
        if any(len(row[1]) != len(value) for row in rows):
            raise ValueError("Incompatible vector dimensions")
        matrix = np.frombuffer(b"".join(row[1] for row in rows), dtype="<f4").reshape(len(rows), -1)
        scores = np.einsum("ij,j->i", matrix, query)
        if not np.isfinite(scores).all():
            raise ValueError("Non-finite vector")
        hits.extend((float(-score), row[0]) for score, row in zip(scores, rows, strict=True) if score >= config.vector_min_score)
        if len(hits) > 600:
            hits = sorted(hits)[:300]
        if monotonic() > deadline:
            raise TimeoutError("Vector search deadline")
    return [version for _, version in sorted(hits)[:300]]
