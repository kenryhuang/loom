import fcntl
import json
import os
import sqlite3
import time

import pytest

from loom.service.maintenance import cleanup


@pytest.fixture
def directory(tmp_path):
    with sqlite3.connect(tmp_path / 'service.sqlite') as db:
        db.executescript('''
            CREATE TABLE artifacts(digest TEXT);
            CREATE TABLE agent_artifacts(digest TEXT);
            CREATE TABLE evaluation_artifacts(digest TEXT);
            CREATE TABLE session_heads(id TEXT, task_state TEXT, run_state TEXT, blocked_count INTEGER);
            CREATE TABLE events(session_id TEXT, seq INTEGER, body TEXT);
            INSERT INTO session_heads VALUES ('done','completed','completed',0),('active','running','running',0);
        ''')
    return tmp_path


def artifact(directory, char, age=2):
    path = directory / 'artifacts' / (char * 2) / (char * 64 + '.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{}')
    os.utime(path, (time.time() - age * 86400,) * 2)
    return path


def test_preview_and_apply_preserve_all_owners_and_recent_files(directory):
    orphan = artifact(directory, 'a')
    recent = artifact(directory, 'b', age=0)
    protected = []
    with sqlite3.connect(directory / 'service.sqlite') as db:
        for table, char in zip(('artifacts', 'agent_artifacts', 'evaluation_artifacts'), 'cde', strict=True):
            protected.append(artifact(directory, char))
            db.execute(f'INSERT INTO {table} VALUES (?)', (char * 64,))
    assert cleanup(directory)['orphan_files'] == 1
    assert orphan.exists()
    assert cleanup(directory, apply=True)['orphan_bytes'] == 2
    assert not orphan.exists()
    assert all(p.exists() for p in [recent, *protected])
    assert cleanup(directory, apply=True)['orphan_files'] == 0


def test_stream_retention_preserves_messages_active_sessions_and_cursor(directory):
    with sqlite3.connect(directory / 'service.sqlite') as db:
        for seq, (sid, kind, at) in enumerate([
            ('done', 'llm.content.delta', '2000-01-01T00:00:00Z'),
            ('done', 'llm.reasoning.delta', '2000-01-01T00:00:00Z'),
            ('active', 'llm.content.delta', '2000-01-01T00:00:00Z'),
            ('done', 'message.created', '2000-01-01T00:00:00Z'),
            ('done', 'llm.content.delta', '2999-01-01T00:00:00Z'),
            ('done', 'llm.content.delta', 'invalid'),
        ]):
            db.execute('INSERT INTO events VALUES (?,?,?)', (sid, seq, json.dumps(dict(type=kind, at=at))))
    assert cleanup(directory)['stream_events'] == 2
    assert cleanup(directory, apply=True)['stream_events'] == 2
    with sqlite3.connect(directory / 'service.sqlite') as db:
        assert [r[0] for r in db.execute('SELECT seq FROM events ORDER BY seq')] == [2, 3, 4, 5]


def test_backup_is_opt_in_and_age_gated(directory):
    backup = directory / 'before-plan-test.sqlite'
    backup.write_bytes(b'backup')
    os.utime(backup, (time.time() - 10 * 86400,) * 2)
    cleanup(directory, apply=True)
    assert backup.exists()
    assert cleanup(directory, backups=[backup.name])['backup_bytes'] == 6
    cleanup(directory, apply=True, backups=[backup.name])
    assert not backup.exists()
    for name in ('service.sqlite', '../before-test.sqlite', 'credential'):
        with pytest.raises(ValueError):
            cleanup(directory, apply=True, backups=[name])


def test_symlinks_and_backup_sidecars_are_not_deleted(directory, tmp_path):
    external = directory / 'outside'
    external.mkdir()
    target = external / ('a' * 64 + '.json')
    target.write_text('keep')
    (directory / 'artifacts').mkdir()
    (directory / 'artifacts' / 'aa').symlink_to(external, target_is_directory=True)
    cleanup(directory, apply=True)
    assert target.read_text() == 'keep'
    (directory / 'before-test.sqlite-wal').touch()
    with pytest.raises(ValueError, match='sidecars'):
        cleanup(directory, apply=True, backups=['before-test.sqlite'])


def test_vacuum_refuses_running_supervisor(directory):
    with (directory / 'supervisor.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match='stop the service'):
            cleanup(directory, apply=True, vacuum=True)
    assert cleanup(directory, apply=True, vacuum=True)['vacuum']


@pytest.mark.parametrize('days', [0, -1, float('nan'), float('inf')])
def test_invalid_retention(directory, days):
    with pytest.raises(ValueError):
        cleanup(directory, apply=True, event_days=days)


def test_reference_published_after_scan_is_rechecked(directory, monkeypatch):
    from loom.service import maintenance

    candidate = artifact(directory, 'f')
    original = maintenance.references
    calls = 0

    def references(db):
        nonlocal calls
        calls += 1
        if calls == 2:
            # A publisher registered this digest after the initial scan.
            db.execute('INSERT INTO artifacts VALUES (?)', ('f' * 64,))
        return original(db)

    monkeypatch.setattr(maintenance, 'references', references)
    assert cleanup(directory, apply=True)['orphan_files'] == 0
    assert candidate.exists()
