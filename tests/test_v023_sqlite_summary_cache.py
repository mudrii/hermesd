from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import hermesd.collector as collector_module
from hermesd.collect import cron as cron_module
from hermesd.collector import Collector
from hermesd.db import HermesDB


def test_response_summary_refreshes_after_an_in_place_update_preserves_mtime(
    hermes_home: Path,
) -> None:
    source = hermes_home / "response_store.db"
    with closing(sqlite3.connect(source)) as writer, closing(Collector(hermes_home)) as collector:
        writer.execute("CREATE TABLE responses (response_id TEXT)")
        writer.execute("INSERT INTO responses VALUES ('first')")
        writer.commit()
        before = source.stat()
        assert collector.collect().operations.response_count == 1

        writer.execute("INSERT INTO responses VALUES ('second')")
        writer.commit()
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = source.stat()
        assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        )
        assert after.st_ctime_ns != before.st_ctime_ns

        current = collector.collect()
        assert "operations" not in current.health.failed_sources
        assert current.operations.response_count == 2
        assert collector.collect().operations.response_count == 2


@pytest.mark.parametrize(
    ("relative", "schema", "insert", "panel", "field", "source"),
    [
        (
            "cron/notepad.db",
            "CREATE TABLE cron_notepad (job_id TEXT, key TEXT, value TEXT)",
            "INSERT INTO cron_notepad VALUES ('job-1', 'key', 'value')",
            "cron",
            "notepad_key_count",
            "cron_notepad",
        ),
        (
            "response_store.db",
            "CREATE TABLE responses (response_id TEXT)",
            "INSERT INTO responses VALUES ('response-1')",
            "operations",
            "response_count",
            "operations",
        ),
    ],
)
def test_sqlite_aggregate_reuses_only_a_verified_unchanged_db(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: str,
    schema: str,
    insert: str,
    panel: str,
    field: str,
    source: str,
) -> None:
    db_path = hermes_home / relative
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    owner = cron_module if panel == "cron" else collector_module
    original_connect = owner._connect_readonly_sqlite
    original_lstat = Path.lstat
    reads = []

    def track_connect(path: Path, **kwargs: object):
        if path == db_path:
            reads.append(path)
        return original_connect(path, **kwargs)

    def denied_wal_stat(path: Path):
        if path == wal_path:
            raise PermissionError("fixture WAL stat denied")
        return original_lstat(path)

    monkeypatch.setattr(owner, "_connect_readonly_sqlite", track_connect)
    with closing(sqlite3.connect(db_path)) as writer, closing(Collector(hermes_home)) as collector:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(schema)
        writer.execute(insert)
        writer.commit()
        assert getattr(getattr(collector.collect(), panel), field) == 1
        assert getattr(getattr(collector.collect(), panel), field) == 1
        assert reads == [db_path]

        # A WAL commit changes the projection even before the main file changes.
        main_mtime = db_path.stat().st_mtime_ns
        writer.execute(insert)
        writer.commit()
        assert db_path.stat().st_mtime_ns == main_mtime
        assert getattr(getattr(collector.collect(), panel), field) == 2
        assert reads == [db_path, db_path]

        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", denied_wal_stat)
            stale = collector.collect()
        assert source in stale.health.failed_sources
        assert getattr(getattr(stale, panel), field) == 2
        assert reads == [db_path, db_path]
        assert source not in collector.collect().health.failed_sources


def test_yolo_projection_skips_plain_unrelated_json_and_matches_sqlite(tmp_path: Path) -> None:
    fixtures = {
        "plain": '{"provider":"fixture","setting":true}',
        "empty": None,
        "boolean": '{"yolo_mode":true}',
        "number": '{"yolo_mode":1}',
        "string": '{"yolo_mode":"1"}',
        "false": '{"yolo_mode":false}',
        "malformed": '{"yolo_mode":',
        "escaped": r'{"\u0079olo_mode":true}',
        "blob": b'{"yolo_mode":true}',
    }
    with (
        closing(sqlite3.connect(":memory:")) as connection,
        closing(sqlite3.connect(":memory:")) as verifier,
        closing(HermesDB(tmp_path / "state.db")) as db,
    ):
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE sessions (id TEXT, started_at REAL, model_config TEXT)")
        connection.executemany("INSERT INTO sessions VALUES (?, 0, ?)", fixtures.items())
        expected = dict(
            connection.execute(
                "SELECT id, CASE WHEN json_valid(model_config) "
                "THEN COALESCE(json_extract(model_config, '$.yolo_mode') = 1, 0) ELSE 0 END "
                "FROM sessions"
            ).fetchall()
        )
        checked = []

        def observe_json_valid(value: object) -> int | None:
            checked.append(value)
            verdict = verifier.execute("SELECT json_valid(?)", (value,)).fetchone()[0]
            return int(verdict) if verdict is not None else None

        connection.create_function("json_valid", 1, observe_json_valid)
        rows = db._read_all_sessions(connection)

    assert {row["id"]: row["yolo_mode"] for row in rows} == expected
    assert all("model_config" not in row for row in rows)
    assert fixtures["plain"] not in checked
    assert None not in checked
