from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import hermesd.collector as collector_module
from hermesd.collector import Collector
from hermesd.panels.operations import render_operations
from hermesd.theme import Theme
from tests.conftest import render_to_str
from tests.test_collector_api_runs import create_runs_db, insert_reservation

_NOW = 1_800_000_000.0


def test_api_run_cache_refreshes_ages_retention_and_pid_without_sqlite_reopen(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = hermes_home / "runs_idempotency.db"
    wal = path.with_name("runs_idempotency.db-wal")
    original_connect = collector_module._connect_readonly_sqlite
    lstat = Path.lstat
    opens: list[Path] = []
    live = {4242}
    now = _NOW

    def track_connect(db_path: Path, **options):
        if db_path == path:
            opens.append(db_path)
        return original_connect(db_path, **options)

    def deny_wal_stat(candidate: Path):
        if candidate == wal:
            raise PermissionError("fixture sidecar denied")
        return lstat(candidate)

    monkeypatch.setattr(collector_module, "_connect_readonly_sqlite", track_connect)
    with (
        closing(sqlite3.connect(path)) as writer,
        closing(
            Collector(
                hermes_home,
                clock=lambda: now,
                pid_exists=live.__contains__,
                process_start_times=lambda pids: dict.fromkeys(pids, _NOW - 30),
            )
        ) as collector,
    ):
        create_runs_db(writer)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        insert_reservation(
            writer,
            "fixture",
            created_at=now - 20,
            updated_at=now - 10,
            retention_until=now + 2,
            owner_pid=4242,
            owner_started=int(_NOW - 30) * 100,
        )
        insert_reservation(
            writer, "closed", fingerprint="closed", idempotency_key="closed", retention_until=now
        )
        writer.commit()

        first = collector.collect().operations.api_runs
        assert first.reservation_count == 1
        assert first.closed_tombstone_count == 1
        assert first.retention_expired_count == 0
        assert first.reservations[0].owner_alive
        assert first.reservations[0].retention_remaining_seconds == 2

        live.clear()
        now += 2
        current = collector.collect().operations.api_runs
        assert current.retention_expired_count == 1
        assert current.oldest_age_seconds == 22
        assert current.newest_age_seconds == 12
        assert current.reservations[0].retention_remaining_seconds == 0
        assert not current.reservations[0].owner_alive
        assert opens == [path]

        with monkeypatch.context() as failed:
            failed.setattr(Path, "lstat", deny_wal_stat)
            stale = collector.collect()
        assert stale.operations.api_runs == current
        assert "api_runs" in stale.health.failed_sources
        assert opens == [path]

        main_mtime = path.stat().st_mtime_ns
        writer.execute(
            "UPDATE run_idempotency SET retention_until = ? WHERE run_id = 'fixture'", (now + 60,)
        )
        writer.commit()
        assert path.stat().st_mtime_ns == main_mtime
        refreshed = collector.collect()
        assert "api_runs" not in refreshed.health.failed_sources
        assert refreshed.operations.api_runs.retention_expired_count == 0
        assert refreshed.operations.api_runs.reservations[0].retention_remaining_seconds == 60
        assert opens == [path, path]


def test_oversized_run_retention_set_counts_every_expired_row(hermes_home: Path) -> None:
    path = hermes_home / "runs_idempotency.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute(
            "CREATE TABLE run_idempotency (run_id TEXT, created_at REAL, updated_at REAL, retention_until REAL)"
        )
        writer.executemany(
            "INSERT INTO run_idempotency VALUES (?, 1, 2, ?)",
            [(f"run-{index}", _NOW + 1) for index in range(4097)],
        )
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        assert collector.collect().operations.api_runs.retention_expired_count == 0
        now += 1
        assert collector.collect().operations.api_runs.retention_expired_count == 4097


@pytest.mark.parametrize("oversized", [False, True])
def test_failed_api_run_read_refreshes_last_good_deadlines_and_owners(
    hermes_home: Path, oversized: bool
) -> None:
    path = hermes_home / "runs_idempotency.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        create_runs_db(writer)
        insert_reservation(
            writer,
            "owned",
            owner_pid=42,
            owner_started=int(_NOW - 10) * 100,
            retention_until=_NOW + 30,
        )
        if oversized:
            for index in range(4096):
                insert_reservation(
                    writer,
                    f"older-{index}",
                    idempotency_key=str(index),
                    updated_at=_NOW - 121,
                    retention_until=_NOW + 300,
                )

    now = _NOW
    live = {42}
    with closing(
        Collector(
            hermes_home,
            clock=lambda: now,
            pid_exists=live.__contains__,
            process_start_times=lambda pids: dict.fromkeys(pids, _NOW - 10),
        )
    ) as collector:
        first = collector.collect().operations.api_runs
        assert first.reservations[0].owner_alive
        assert first.reservations[0].retention_remaining_seconds == 30
        assert first.retention_expired_count == 0

        path.write_bytes(b"invalid database")
        now += 90
        live.clear()
        state = collector.collect()

    assert "api_runs" in state.health.failed_sources
    runs = state.operations.api_runs
    assert runs.reservation_count == first.reservation_count
    assert runs.reservations[0].run_id == "owned"
    assert not runs.reservations[0].owner_alive
    assert runs.reservations[0].retention_remaining_seconds == -60
    assert runs.newest_age_seconds == first.newest_age_seconds + 90
    # An oversized retention set preserves its last exact aggregate.
    assert runs.retention_expired_count == (0 if oversized else 1)
    text = render_to_str(render_operations(state, Theme(), detail=True), width=160, no_color=True)
    assert ("0 past retention deadline at last read" in text) is oversized
    assert not first.retention_expired_count_stale
    assert runs.retention_expired_count_stale is oversized


def test_legacy_text_retention_preserves_sqlite_comparison(hermes_home: Path) -> None:
    path = hermes_home / "runs_idempotency.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute(
            "CREATE TABLE run_idempotency (run_id TEXT, created_at REAL, updated_at REAL, retention_until TEXT)"
        )
        writer.execute("INSERT INTO run_idempotency VALUES ('first', 1, 2, '9')")
        assert (
            writer.execute(
                "SELECT COUNT(*) FROM run_idempotency WHERE COALESCE(retention_until, 0) > 0 AND retention_until <= ?",
                (_NOW,),
            ).fetchone()[0]
            == 0
        )
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        assert collector.collect().operations.api_runs.retention_expired_count == 0


def test_cached_api_run_owner_liveness_requires_a_matching_birth(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = hermes_home / "runs_idempotency.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        create_runs_db(writer)
        insert_reservation(writer, "recorded", owner_pid=41, owner_started=int(_NOW - 10) * 100)
        insert_reservation(writer, "legacy", idempotency_key="legacy", owner_pid=42)

    starts = {41: _NOW - 10}
    reads = []
    original = collector_module._read_api_run_readout

    def tracked(conn, **kwargs):
        reads.append(conn)
        return original(conn, **kwargs)

    monkeypatch.setattr(collector_module, "_read_api_run_readout", tracked)
    with closing(
        Collector(
            hermes_home,
            clock=lambda: _NOW,
            pid_exists=lambda pid: pid in {41, 42},
            process_start_times=lambda pids: {pid: starts[pid] for pid in pids if pid in starts},
        )
    ) as collector:

        def owners() -> dict[str, bool]:
            return {
                row.run_id: row.owner_alive
                for row in collector.collect().operations.api_runs.reservations
            }

        assert owners() == {"legacy": True, "recorded": True}
        starts[41] = _NOW
        assert owners() == {"legacy": True, "recorded": False}
        starts.clear()
        assert owners() == {"legacy": True, "recorded": False}
    assert len(reads) == 1
