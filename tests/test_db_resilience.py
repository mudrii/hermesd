"""DB error paths: every test injects a failure and asserts the last-good data survives it."""

from __future__ import annotations

import sqlite3
import stat
from contextlib import closing

import pytest

from hermesd.collect.sqlite_util import _connect_readonly_sqlite
from hermesd.collector import Collector
from hermesd.db import _RECONNECT_ERROR_THRESHOLD, HermesDB
from tests.conftest import (
    _skip_if_root,
    _unreadable,
    create_state_db_tables,
    create_state_db_with_session,
    insert_model_usage,
)


def test_db_file_deleted_marks_all_cached_reads_stale(tmp_path):
    """Losing the DB file flags every cached read surface stale while preserving data."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    sessions = db.read_sessions()
    count = db.read_session_count()
    stats = db.read_tool_stats()
    found = db.search_session_ids_by_message("used a tool")
    assert sessions and count == 1 and stats and found == {"s1"}

    db._conn.close()
    db._conn = None
    db_path.unlink()

    assert db.read_sessions() == sessions
    assert db.read_session_count() == count
    assert db.read_tool_stats() == stats
    assert db.search_session_ids_by_message("used a tool") == found
    assert db.last_read_sessions_stale is True
    assert db.last_read_session_count_stale is True
    assert db.last_read_tool_stats_stale is True
    assert db.last_message_search_stale is True
    # A different query has no cached answer: empty, not stale garbage.
    assert db.search_session_ids_by_message("never seen") == set()
    db.close()


def test_open_connection_marks_cached_sessions_stale_when_source_file_disappears(tmp_path):
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    sessions = db.read_sessions()

    db_path.unlink()

    assert db.read_sessions() == sessions
    assert db.last_read_sessions_stale is True
    db.close()


def test_externally_closed_connection_recovers(tmp_path):
    """If the handle dies under us, reads serve cache, then reconnect restores live data."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    sessions = db.read_sessions()
    assert len(sessions) == 1

    db._conn.close()  # simulate the handle dying without our knowledge

    # Errors on the dead handle serve cached data; reaching the threshold
    # triggers a reconnect on the next read.
    for _ in range(_RECONNECT_ERROR_THRESHOLD):
        assert db.read_sessions() == sessions
    assert db.read_sessions() == sessions
    assert db.last_read_sessions_stale is False
    db.close()


def test_exclusive_writer_lock_never_blanks_cached_sessions(tmp_path):
    """A writer holding BEGIN EXCLUSIVE must never turn a populated read into an empty one."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    sessions = db.read_sessions()
    assert len(sessions) == 1

    writer = sqlite3.connect(str(db_path), timeout=2, isolation_level=None)
    writer.execute("BEGIN EXCLUSIVE")
    try:
        # Either the read wins outright or it serves the last-good rows; it must
        # not blank the display and must not raise.
        assert db.read_sessions() == sessions
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    # Once the lock is released the reader is healthy again.
    assert db.read_sessions() == sessions
    assert db.last_read_sessions_stale is False
    db.close()


@pytest.mark.parametrize(("journal_mode", "synchronous"), [("DELETE", "FULL"), ("PERSIST", "OFF")])
def test_rollback_database_never_shows_uncommitted_pages(tmp_path, journal_mode, synchronous):
    """Given a writer spilling rollback-journal changes, readers only see committed data."""
    db_path = tmp_path / "state.db"
    with closing(sqlite3.connect(db_path)) as writer:
        writer.execute(f"PRAGMA journal_mode={journal_mode}")
        writer.execute(f"PRAGMA synchronous={synchronous}")
        writer.executescript("""
            PRAGMA cache_size=2;
            PRAGMA cache_spill=ON;
            CREATE TABLE sessions (id TEXT, started_at INTEGER, title TEXT);
        """)
        writer.executemany(
            "INSERT INTO sessions VALUES (?, 1, 'committed')",
            [("x" * 950 + str(index),) for index in range(200)],
        )
        writer.commit()

        with closing(HermesDB(db_path)) as reader:
            assert {row["title"] for row in reader.read_sessions()} == {"committed"}
            writer.execute("UPDATE sessions SET title = 'new-title'")
            assert (tmp_path / "state.db-journal").exists()

            assert {row["title"] for row in reader.read_sessions()} == {"committed"}
            assert reader.last_read_sessions_stale
            with (
                pytest.raises(OSError, match="rollback journal is active"),
                _connect_readonly_sqlite(db_path) as conn,
            ):
                conn.execute("SELECT DISTINCT title FROM sessions").fetchall()

            writer.commit()
            for _ in range(4):
                sessions = reader.read_sessions()
            assert {row["title"] for row in sessions} == {"new-title"}
            assert not reader.last_read_sessions_stale
            expected_files = ["state.db"]
            if journal_mode == "PERSIST":
                expected_files.append("state.db-journal")
            assert sorted(path.name for path in tmp_path.iterdir()) == expected_files


@pytest.mark.parametrize(
    ("label", "payload"),
    [("zero_byte", b""), ("corrupt_header", b"garbage" * 100)],
)
def test_damaged_db_file_preserves_last_good_sessions(tmp_path, label, payload):
    """Truncating or corrupting state.db keeps the last-good rows and flags them stale."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    sessions = db.read_sessions()
    assert len(sessions) == 1

    db_path.write_bytes(payload)

    assert db.read_sessions() == sessions
    assert db.last_read_sessions_stale is True
    db.close()


def test_truncated_wal_sidecar_preserves_last_good_sessions(tmp_path):
    """A half-written -wal sidecar must not raise or blank the session list."""
    db_path = tmp_path / "state.db"
    writer = sqlite3.connect(str(db_path))
    writer.execute("PRAGMA journal_mode=WAL")
    create_state_db_tables(writer, include_schema_version=False)
    writer.execute("INSERT INTO sessions (id, source, started_at) VALUES ('s1', 'cli', 1.0)")
    writer.commit()
    # Checkpoint so the row lives in the main db; the sidecar stays in place.
    writer.execute("PRAGMA wal_checkpoint(FULL)")
    wal_path = db_path.with_name("state.db-wal")
    assert wal_path.exists()

    db = HermesDB(db_path)
    sessions = db.read_sessions()
    assert [row["id"] for row in sessions] == ["s1"]

    with wal_path.open("r+b") as handle:
        handle.truncate(10)

    assert db.read_sessions() == sessions
    db.close()
    writer.close()


def test_message_search_error_serves_last_good_and_flags_stale(tmp_path):
    """A failed search returns the last-good result set and marks the read stale."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)

    found = db.search_session_ids_by_message("used a tool")
    assert found == {"s1"}
    assert db.last_message_search_stale is False

    # Kill the live handle so the next query raises mid-search; the data_version
    # probe also fails, so we fall through to the query and into the error path.
    db._conn.close()

    after_error = db.search_session_ids_by_message("used a tool")
    assert after_error == found  # cache preserved, not blanked
    assert db.last_message_search_stale is True
    db.close()


def test_message_search_error_for_different_query_returns_empty_not_previous_result(tmp_path):
    """A failed search must not reuse a cached result for a different query."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)

    found = db.search_session_ids_by_message("used a tool")
    assert found == {"s1"}
    assert db.last_message_search_stale is False

    db._conn.close()

    after_error = db.search_session_ids_by_message("never seen")
    assert after_error == set()
    assert db.last_message_search_stale is True
    db.close()


def test_message_search_reconnect_failure_resets_error_count(tmp_path):
    """Three consecutive search errors trigger a reconnect; a failed one resets the count."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)

    found = db.search_session_ids_by_message("used a tool")
    assert found == {"s1"}

    # Kill the handle so search errors accumulate against the unchanged source.
    db._conn.close()

    # Each call serves cache while counting errors. Remove the source before the
    # third call so the reconnect attempt fails and resets the error count.
    for _ in range(2):
        assert db.search_session_ids_by_message("used a tool") == found
    assert db._consecutive_errors == 2
    db_path.unlink()
    assert db.search_session_ids_by_message("used a tool") == found
    assert db._conn is None
    assert db._consecutive_errors == 0
    assert db.last_message_search_stale is True
    db.close()


def test_model_usage_corruption_after_good_read_keeps_last_good(tmp_path):
    """A corrupt DB after a good model-usage read still serves the last-good rows."""
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    create_state_db_tables(conn, include_schema_version=False, include_v021_columns=True)
    now = 1_800_000_000.0
    insert_model_usage(conn, "s1", "gpt-5.4", input_tokens=100, last_seen=now)
    conn.commit()
    conn.close()

    db = HermesDB(db_path)
    try:
        good = db.read_model_usage(now)
        assert [row["model"] for row in good["all"]] == ["gpt-5.4"]

        db_path.write_bytes(b"not a database at all")
        # A later "now" moves the window cutoffs, so the cache cannot answer.
        degraded = db.read_model_usage(now + 7200)

        assert [row["model"] for row in degraded["all"]] == ["gpt-5.4"]
        assert db.last_read_model_usage_stale is True
    finally:
        db.close()


@_skip_if_root
def test_unreadable_state_db_directory_fails_the_source_instead_of_emptying_it(tmp_path):
    """Python 3.14's Path.exists() returns False on EACCES; that must not read as "no db"."""
    home = tmp_path / ".hermes"
    home.mkdir()
    create_state_db_with_session(home / "state.db")

    collector = Collector(home)
    try:
        first = collector.collect()
        assert [session.session_id for session in first.sessions] == ["s1"]

        original_mode = stat.S_IMODE(home.stat().st_mode)
        home.chmod(0o000)
        try:
            if not _unreadable(home / "state.db"):
                pytest.skip("filesystem does not enforce directory permissions")
            second = collector.collect()
        finally:
            home.chmod(original_mode)
    finally:
        collector.close()

    assert second.sessions == first.sessions
    assert "sessions" in second.health.failed_sources
    # The denial itself is reported, not a generic "cached rows" note that a
    # silently-absent database would also produce.
    assert "PermissionError" in second.health.errors["sessions"]


def test_run_readout_reuses_the_shared_connection(tmp_path):
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    try:
        assert db.run_readout(lambda conn: conn is db._conn) is True
    finally:
        db.close()


def test_run_readout_raises_on_a_missing_database(tmp_path):
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    try:
        db.close()
        with pytest.raises(sqlite3.Error):
            db.run_readout(lambda conn: conn.execute("SELECT 1").fetchone())
    finally:
        db.close()


def test_run_readout_propagates_sqlite_errors(tmp_path):
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    try:
        with pytest.raises(sqlite3.Error):
            db.run_readout(lambda conn: conn.execute("SELECT * FROM missing_table").fetchall())
    finally:
        db.close()


@_skip_if_root
def test_unreadable_parent_directory_does_not_fail_construction(tmp_path):
    """chmod 000 on the home must not raise out of HermesDB() (snapshot traceback)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    db_path = home / "state.db"
    create_state_db_with_session(db_path)
    original_mode = stat.S_IMODE(home.stat().st_mode)
    home.chmod(0o000)
    try:
        if not _unreadable(db_path):
            pytest.skip("filesystem does not enforce directory permissions")
        db = HermesDB(db_path)
        try:
            assert db._conn is None
            # The first read retries and surfaces the denial to the caller's
            # collection boundary, which reports it as a failed source.
            with pytest.raises(PermissionError):
                db.read_sessions()
        finally:
            db.close()
    finally:
        home.chmod(original_mode)


@_skip_if_root
def test_snapshot_with_unreadable_hermes_home_exits_cleanly(tmp_path, capsys):
    from hermesd.__main__ import main

    home = tmp_path / ".hermes"
    home.mkdir()
    create_state_db_with_session(home / "state.db")
    original_mode = stat.S_IMODE(home.stat().st_mode)
    home.chmod(0o000)
    try:
        if not _unreadable(home / "state.db"):
            pytest.skip("filesystem does not enforce directory permissions")
        main(["--hermes-home", str(home), "--snapshot", "--no-color"])
    finally:
        home.chmod(original_mode)
    assert capsys.readouterr().out


def test_reconnect_after_threshold_failing_keeps_last_good_rows(tmp_path):
    """Threshold read errors reconnect; a failed reconnect resets the count, rows survive."""
    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    try:
        sessions = db.read_sessions()
        assert sessions
        db._conn.close()
        for _ in range(_RECONNECT_ERROR_THRESHOLD - 1):
            assert db.read_sessions() == sessions
        db_path.unlink()
        assert db.read_sessions() == sessions
        assert db._conn is None
        assert db._consecutive_errors == 0
        assert db.last_read_sessions_stale is True
    finally:
        db.close()


def test_same_mtime_rewrite_of_database_is_detected(tmp_path):
    """Coarse-timestamp filesystems: a same-mtime change must still reconnect."""
    import os

    db_path = tmp_path / "state.db"
    create_state_db_with_session(db_path)
    db = HermesDB(db_path)
    try:
        assert db.read_sessions()
        original = db_path.stat()
        wal_path = db_path.with_name("state.db-wal")
        wal_path.write_bytes(b"")
        os.utime(wal_path, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert db._source_changed() is True
        db._connect()
        assert db._source_changed() is False
        with wal_path.open("ab") as wal:
            wal.write(b"x")
        os.utime(wal_path, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert db._source_changed() is True
    finally:
        db.close()
