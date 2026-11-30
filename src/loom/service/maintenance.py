"""Bounded service cleanup. Preview by default; pass --apply to delete candidates."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

OWNERS = ('artifacts', 'agent_artifacts', 'evaluation_artifacts')
DIGEST_FILE = re.compile(r'([0-9a-f]{64})\.(json|bin)')
# Only finished sessions: paused/queued/running sessions retain their stream.
EVENT_FILTER = """e.session_id IN (
 SELECT id FROM session_heads WHERE task_state IN ('completed','failed')
 AND COALESCE(run_state,'') NOT IN ('running','queued') AND blocked_count=0)
 AND json_extract(e.body,'$.type') IN ('llm.content.delta','llm.reasoning.delta')
 AND julianday(json_extract(e.body,'$.at')) < julianday(?)"""


def references(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'artifacts' not in tables:
        raise ValueError('Not a service database: artifacts table missing')
    return {r[0] for table in OWNERS if table in tables for r in db.execute(f'SELECT digest FROM {table}')}


def artifact_files(root):
    if root.is_symlink():
        raise ValueError('Refusing symlinked artifacts directory')
    if not root.exists():
        return
    for entry in root.iterdir():
        if entry.is_symlink():
            continue
        if entry.is_file() and DIGEST_FILE.fullmatch(entry.name):
            yield entry
        elif entry.is_dir() and re.fullmatch('[0-9a-f]{2}', entry.name):
            for file in entry.iterdir():
                if not file.is_symlink() and file.is_file() and DIGEST_FILE.fullmatch(file.name):
                    yield file


def cleanup(directory, *, apply=False, event_days=7, orphan_days=1, backups=(), backup_days=7, vacuum=False):
    for value in (event_days, orphan_days, backup_days):
        if not math.isfinite(value) or value <= 0:
            raise ValueError('Retention days must be finite and positive')
    directory = Path(directory).expanduser().resolve()
    database = directory / 'service.sqlite'
    if database.is_symlink() or not database.is_file():
        raise ValueError('Expected an existing, non-symlink service.sqlite')
    # Backup removal is explicit, limited to known migration/plan backup names.
    backup_paths = []
    for name in backups:
        if Path(name).name != name or not re.fullmatch(r'(before-[\w.-]+|service\.before-[\w.-]+)\.sqlite', name):
            raise ValueError(f'Not a recognized backup basename: {name}')
        path = directory / name
        if path.is_symlink():
            raise ValueError(f'Refusing symlinked backup: {name}')
        if any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
            raise ValueError(f'Backup has SQLite sidecars; inspect it manually: {name}')
        backup_paths.append(path)
    now = time.time()
    cutoff = datetime.fromtimestamp(now - event_days * 86400, UTC).isoformat()
    report = dict(mode='apply' if apply else 'preview', event_days=event_days,
                  orphan_files=0, orphan_bytes=0, stream_events=0, stream_body_bytes=0,
                  backups=[], backup_bytes=0, vacuum=False)
    with closing(sqlite3.connect(database.as_uri() + ('?mode=rw' if apply else '?mode=ro'), uri=True, timeout=10)) as db:
        # Preflight schema before any mutations; don't instantiate SessionStore
        # (which performs migrations and other startup writes).
        refs = references(db)
        db.execute('SELECT id,task_state,run_state,blocked_count FROM session_heads LIMIT 0')
        page_size = db.execute('PRAGMA page_size').fetchone()[0]
        report['database_bytes'] = database.stat().st_size
        report['database_free_bytes_before'] = db.execute('PRAGMA freelist_count').fetchone()[0] * page_size
        files = list(artifact_files(directory / 'artifacts'))
        report['referenced_artifact_bytes'] = sum(p.stat().st_size for p in files if p.stem in refs)
        candidates = [p for p in files if p.stem not in refs and p.stat().st_mtime < now - orphan_days * 86400]
        for offset in range(0, len(candidates), 256):
            try:
                if apply:
                    # Publication installs files and registers ownership under the
                    # same SQLite writer lock. Recheck after acquiring that lock.
                    db.execute('BEGIN IMMEDIATE')
                    refs = references(db)
                for path in candidates[offset:offset + 256]:
                    if path.is_symlink() or path.parent.is_symlink() or not path.exists() or path.stem in refs:
                        continue
                    stat = path.stat()
                    if stat.st_mtime >= now - orphan_days * 86400:
                        continue
                    if apply:
                        path.unlink()
                    report['orphan_files'] += 1
                    report['orphan_bytes'] += stat.st_size
                if apply:
                    db.commit()
            except BaseException:
                db.rollback()
                raise
        if apply:
            # Advance by rowid: don't repeatedly scan retained rows in a large DB.
            cursor = 0
            while True:
                try:
                    rows = db.execute('SELECT e.rowid,length(CAST(e.body AS BLOB)) FROM events e '
                                      f'WHERE e.rowid>? AND {EVENT_FILTER} ORDER BY e.rowid LIMIT 1000', (cursor, cutoff)).fetchall()
                    if not rows:
                        db.commit()
                        break
                    cursor = rows[-1][0]
                    db.execute('BEGIN IMMEDIATE')
                    placeholders = ','.join('?' for _ in rows)
                    rows = db.execute('SELECT e.rowid,length(CAST(e.body AS BLOB)) FROM events e '
                                      f'WHERE e.rowid IN ({placeholders}) AND {EVENT_FILTER}',
                                      (*[r[0] for r in rows], cutoff)).fetchall()
                    db.executemany('DELETE FROM events WHERE rowid=?', [(r[0],) for r in rows])
                    db.commit()
                    report['stream_events'] += len(rows)
                    report['stream_body_bytes'] += sum(r[1] for r in rows)
                except BaseException:
                    db.rollback()
                    raise
        else:
            count, size = db.execute('SELECT count(*),COALESCE(sum(length(CAST(e.body AS BLOB))),0) FROM events e '
                                     f'WHERE {EVENT_FILTER}', (cutoff,)).fetchone()
            report.update(stream_events=count, stream_body_bytes=size)
        for path in dict.fromkeys(backup_paths):
            if path.is_file() and path.stat().st_mtime < now - backup_days * 86400:
                size = path.stat().st_size
                if apply:
                    path.unlink()
                report['backups'].append(path.name)
                report['backup_bytes'] += size
        report['database_free_bytes_after'] = db.execute('PRAGMA freelist_count').fetchone()[0] * page_size
        if vacuum and apply:
            # Keep the supervisor lock throughout VACUUM; a new server cannot start.
            with (directory / 'supervisor.lock').open('a+') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ValueError('Cleanup completed; stop the service before --vacuum') from exc
                db.execute('VACUUM')
                report['vacuum'] = True
        report['database_bytes_after'] = database.stat().st_size
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', default='runs/service')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--event-days', type=float, default=7, help='retain completed-session token streams for this many days (default: 7)')
    parser.add_argument('--orphan-days', type=float, default=1)
    parser.add_argument('--backup', action='append', default=[], help='explicit backup basename to delete; repeatable')
    parser.add_argument('--backup-days', type=float, default=7)
    parser.add_argument('--vacuum', action='store_true', help='shrink DB after cleanup; requires stopped service and extra disk space')
    args = parser.parse_args()
    try:
        report = cleanup(args.data_dir, apply=args.apply, event_days=args.event_days, orphan_days=args.orphan_days,
                         backups=args.backup, backup_days=args.backup_days, vacuum=args.vacuum)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f'Cleanup failed: {exc}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
