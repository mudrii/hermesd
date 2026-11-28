"""Critical-rule guard: the collector must never write to ~/.hermes/.

These tests snapshot a recursive manifest of every entry under a populated
~/.hermes (relative path, type, link target, size, mtime), exercise the
collector's full read paths, then re-snapshot and assert the manifest is
byte-for-byte identical. Any entry added, removed, or modified by a read would
fail the read-only invariant.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

from hermesd.app import DashboardApp
from hermesd.collector import Collector


def _manifest(root: Path) -> dict[str, tuple[str, str, int, int, str]]:
    """Map entries to kind, link target, size, mtime, and regular-file digest."""
    manifest: dict[str, tuple[str, str, int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        stat = path.lstat()
        if path.is_symlink():
            kind = "symlink"
            link_target = str(path.readlink())
        elif path.is_dir():
            kind = "dir"
            link_target = ""
        elif path.is_file():
            kind = "file"
            link_target = ""
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            kind = "other"
            link_target = ""
        if kind != "file":
            digest = ""
        manifest[str(path.relative_to(root))] = (
            kind,
            link_target,
            stat.st_size,
            stat.st_mtime_ns,
            digest,
        )
    return manifest


def test_manifest_detects_same_size_content_change_with_restored_mtime(tmp_path: Path):
    path = tmp_path / "state.txt"
    path.write_bytes(b"before")
    stat = path.stat()
    before = _manifest(tmp_path)

    path.write_bytes(b"after!")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert _manifest(tmp_path) != before


def test_collector_does_not_write_to_hermes_home(forensic_hermes_home: Path):
    before = _manifest(forensic_hermes_home)

    c = Collector(forensic_hermes_home, pid_exists=lambda pid: pid == 12345)
    c.collect()
    c.collect()  # a second poll must not mutate anything either
    c.close()

    assert _manifest(forensic_hermes_home) == before


def test_collect_does_not_mutate_hermes_home(forensic_hermes_home: Path):
    before = _file_mtimes(forensic_hermes_home)
    c = Collector(forensic_hermes_home, pid_exists=lambda pid: pid == 12345)

    try:
        for _ in range(3):
            c.collect()
    finally:
        c.close()

    assert _file_mtimes(forensic_hermes_home) == before


def _file_mtimes(root: Path) -> dict[Path, int]:
    return {
        path.relative_to(root): path.stat().st_mtime_ns
        for path in root.rglob("*")
        if path.is_file()
    }


def test_snapshot_read_paths_do_not_write_to_hermes_home(forensic_hermes_home: Path):
    before = _manifest(forensic_hermes_home)

    app = DashboardApp(forensic_hermes_home, refresh_rate=5, no_color=True)
    app.render_snapshot_text()
    app.render_snapshot_text(10)
    app.render_snapshot_json()
    app.close()

    assert _manifest(forensic_hermes_home) == before


def test_response_store_read_paths_do_not_write_to_hermes_home(hermes_home: Path):
    db_path = hermes_home / "response_store.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE conversations (id TEXT PRIMARY KEY);"
        "CREATE TABLE responses (id TEXT PRIMARY KEY);"
        "INSERT INTO conversations VALUES ('c1');"
        "INSERT INTO responses VALUES ('r1');"
    )
    conn.commit()
    conn.close()
    before = _manifest(hermes_home)

    c = Collector(hermes_home)
    c.collect()
    c.close()
    app = DashboardApp(hermes_home, refresh_rate=5, no_color=True)
    app.render_snapshot_text(12)
    app.close()

    assert _manifest(hermes_home) == before


def _open_live_wal_db(db_path: Path, ddl_and_dml: str) -> sqlite3.Connection:
    """Create a WAL-mode SQLite DB and keep the writer open so -wal/-shm stay live."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript(ddl_and_dml)
    conn.commit()
    return conn


@pytest.mark.parametrize("temp_inside_home", [False, True])
def test_live_wal_databases_do_not_mutate_hermes_home(
    tmp_path: Path, monkeypatch, temp_inside_home
):
    """All SQLite stores read cleanly with live open WAL writers and zero mutations."""
    home = tmp_path / "hermes-wal"
    home.mkdir()
    if temp_inside_home:
        staging = home / "configured-tmp"
        staging.mkdir()
        monkeypatch.setenv("TMPDIR", str(staging))
        monkeypatch.setattr(tempfile, "tempdir", None)
    conns: list[sqlite3.Connection] = []
    try:
        conns.append(
            _open_live_wal_db(
                home / "state.db",
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, "
                "started_at REAL, message_count INTEGER, tool_call_count INTEGER, "
                "input_tokens INTEGER, output_tokens INTEGER);"
                "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, "
                "role TEXT, content TEXT, tool_name TEXT, timestamp REAL);"
                "INSERT INTO sessions VALUES ('s1', 'cli', 'gpt-4o', 1700000000.0, 2, 1, 10, 20);"
                "INSERT INTO messages VALUES (1, 's1', 'user', 'hello wal', NULL, 1700000000.0);",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "response_store.db",
                "CREATE TABLE conversations (id TEXT PRIMARY KEY);"
                "CREATE TABLE responses (id TEXT PRIMARY KEY);"
                "INSERT INTO conversations VALUES ('c1');"
                "INSERT INTO responses VALUES ('r1');",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "kanban.db",
                "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, "
                "assignee TEXT, updated_at INTEGER, created_at INTEGER, started_at INTEGER, "
                "last_heartbeat_at INTEGER, claim_expires INTEGER, current_run_id INTEGER, "
                "worker_pid INTEGER, consecutive_failures INTEGER, last_failure_error TEXT);"
                "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, status TEXT, "
                "profile TEXT, outcome TEXT, worker_pid INTEGER, started_at INTEGER, "
                "ended_at INTEGER, error TEXT, summary TEXT);"
                "CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, created_at INTEGER);"
                "CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT, body TEXT);"
                "INSERT INTO tasks VALUES ('t1', 'task', 'in_progress', 'bot', 100, 100, "
                "100, 100, NULL, 1, 0, 0, '');"
                "INSERT INTO task_runs VALUES (1, 't1', 'running', 'default', '', 0, 100, "
                "NULL, '', '');",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "shared-state.db",
                "CREATE TABLE hosted_rooms (room_id TEXT PRIMARY KEY, name TEXT, "
                "members_json TEXT, authority_gateway_id TEXT, authority_epoch INTEGER, "
                "next_seq INTEGER, event_bytes INTEGER, revision INTEGER, "
                "created_at REAL, updated_at REAL, disbanded_at REAL);"
                "INSERT INTO hosted_rooms VALUES ('rm1', 'room', '[]', 'gw1', 1, 1, 0, 1, "
                "1700000000.0, 1700000000.0, NULL);",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "runs_idempotency.db",
                "CREATE TABLE run_idempotency (scope TEXT, idempotency_key TEXT, "
                "fingerprint TEXT, run_id TEXT, status_json TEXT, owner_pid INTEGER, "
                "owner_started INTEGER, retention_until REAL, acknowledged_at REAL, "
                "created_at REAL, updated_at REAL, PRIMARY KEY (scope, idempotency_key));"
                "INSERT INTO run_idempotency VALUES ('s', 'k1', 'fp', 'run1', '{}', "
                "0, 0, 0.0, NULL, 1700000000.0, 1700000000.0);",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "projects.db",
                "CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT, name TEXT, "
                "board_slug TEXT, primary_path TEXT, created_at TEXT, updated_at TEXT, "
                "archived INTEGER);"
                "INSERT INTO projects VALUES ('p1', 'p1', 'proj', 'main', '/repo', "
                "'2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z', 0);",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "verification_evidence.db",
                "CREATE TABLE verification_events (id INTEGER PRIMARY KEY, created_at TEXT, "
                "session_id TEXT, root TEXT, command TEXT, canonical_command TEXT, kind TEXT, "
                "scope TEXT, status TEXT, exit_code INTEGER, output_summary TEXT);"
                "INSERT INTO verification_events VALUES (1, '2026-11-28T00:00:00Z', 's1', "
                "'/repo', 'pytest', 'pytest', 'test', 'full', 'passed', 0, 'ok');",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "cron" / "executions.db",
                "CREATE TABLE executions (id INTEGER PRIMARY KEY, execution_id TEXT, "
                "job_id TEXT, job_name TEXT, status TEXT, claimed_at TEXT, "
                "finished_at TEXT, error TEXT);"
                "INSERT INTO executions VALUES (1, 'e1', 'j1', 'daily', 'completed', "
                "'2026-11-28T00:00:00Z', '2026-11-28T00:01:00Z', NULL);",
            )
        )
        conns.append(
            _open_live_wal_db(
                home / "cron" / "deliveries.db",
                "CREATE TABLE deliveries (execution_id TEXT PRIMARY KEY, status TEXT, "
                "for_failure INTEGER, created_at TEXT, finished_at TEXT, error TEXT);"
                "INSERT INTO deliveries VALUES ('e1', 'pending', 0, "
                "'2026-11-28T00:00:00Z', NULL, NULL);",
            )
        )
        # Confirm live WAL sidecars actually exist before snapshotting the manifest.
        assert (home / "state.db-wal").exists()
        assert (home / "response_store.db-wal").exists()
        before = _manifest(home)

        collector = Collector(home)
        try:
            state = collector.collect()
            collector.collect()
            assert state.health.failed_sources == []
            assert collector.search_session_ids_by_message("hello") == {"s1"}
            assert state.operations.response_store_present is True
            assert state.operations.projects_db_present is True
            assert state.operations.hosted_rooms.db_present is True
            assert state.operations.api_runs.db_present is True
            assert state.cron_executions.db_present is True
            assert state.cron_deliveries.db_present is True
            assert _manifest(home) == before
        finally:
            collector.close()

        app = DashboardApp(home, refresh_rate=5, no_color=True)
        try:
            app.render_snapshot_json()
        finally:
            app.close()

        assert _manifest(home) == before
    finally:
        for conn in conns:
            conn.close()


def test_profiled_collector_does_not_mutate_root_or_profile_home(tmp_path: Path, monkeypatch):
    """Profile-scoped collection never writes to root or profile directories."""
    root = tmp_path / "hermes-profiled"
    profile = root / "profiles" / "coding"
    (profile / "logs").mkdir(parents=True)
    scratch = root / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    (root / "config.yaml").write_text("model:\n  default: gpt-4o\n", encoding="utf-8")
    (profile / "logs" / "agent.log").write_text(
        "2026-11-28 00:00:00 INFO agent started\n", encoding="utf-8"
    )
    conns: list[sqlite3.Connection] = []
    try:
        conns.append(
            _open_live_wal_db(
                profile / "state.db",
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, "
                "started_at REAL, message_count INTEGER, tool_call_count INTEGER);"
                "INSERT INTO sessions VALUES ('sp1', 'cli', 'gpt-4o', 1700000000.0, 1, 0);",
            )
        )
        conns.append(
            _open_live_wal_db(
                profile / "runs_idempotency.db",
                "CREATE TABLE run_idempotency (scope TEXT, idempotency_key TEXT, "
                "fingerprint TEXT, run_id TEXT, status_json TEXT, owner_pid INTEGER, "
                "owner_started INTEGER, retention_until REAL, acknowledged_at REAL, "
                "created_at REAL, updated_at REAL, PRIMARY KEY (scope, idempotency_key));"
                "INSERT INTO run_idempotency VALUES ('s', 'kp1', 'fp', 'runp1', '{}', "
                "0, 0, 0.0, NULL, 1700000000.0, 1700000000.0);",
            )
        )
        before = _manifest(root)

        collector = Collector(root, profile_name="coding")
        try:
            state = collector.collect()
            collector.collect()
            assert [s.session_id for s in state.sessions] == ["sp1"]
            assert _manifest(root) == before
        finally:
            collector.close()

        assert _manifest(root) == before
    finally:
        for conn in conns:
            conn.close()
