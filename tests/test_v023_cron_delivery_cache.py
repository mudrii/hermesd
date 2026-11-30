from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

import hermesd.collector as collector_module
from hermesd.collect import cron as cron_module
from hermesd.collector import Collector

_NOW = 1_800_000_000.0
_DAY = 24 * 3600
_INSERT = "INSERT INTO deliveries VALUES (?, ?, ?, ?, ?, '{}', 'never project delivery content')"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _create_queue(db: sqlite3.Connection) -> None:
    db.executescript(
        "CREATE TABLE deliveries (execution_id TEXT PRIMARY KEY, status TEXT, "
        "created_at TEXT, finished_at TEXT, error TEXT, job_json TEXT, content TEXT);"
        "CREATE TABLE delivery_tombstones (execution_id TEXT PRIMARY KEY);"
    )


def test_delivery_queue_cache_advances_ages_and_failure_window_without_reopening(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = hermes_home / "cron" / "deliveries.db"
    wal = path.with_name("deliveries.db-wal")
    original_connect = cron_module._connect_readonly_sqlite
    lstat = Path.lstat
    now = _NOW
    opens: list[Path] = []

    def track_connect(db_path: Path, **options):
        if db_path == path:
            opens.append(db_path)
        return original_connect(db_path, **options)

    def deny_wal_signature(candidate: Path):
        if candidate == wal:
            raise PermissionError("fixture sidecar denied")
        return lstat(candidate)

    monkeypatch.setattr(cron_module, "_connect_readonly_sqlite", track_connect)
    with (
        closing(sqlite3.connect(path)) as writer,
        closing(Collector(hermes_home, clock=lambda: now)) as collector,
    ):
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_queue(writer)
        writer.executemany(
            _INSERT,
            [
                ("pending", "pending", _iso(now - 10), None, None),
                ("edge", "failed", _iso(now - _DAY - 1), _iso(now - _DAY), "fixture failure"),
                ("future", "unknown", _iso(now - 20), _iso(now + 2), "token=private-cron-value"),
            ],
        )
        writer.commit()

        first = collector.collect().cron_deliveries
        assert first.failed_24h == 1  # Inclusive lower bound.
        assert first.oldest_pending_age_seconds == 10
        assert first.recent_failures[0].finished_age_seconds == 0
        assert "private-cron-value" not in first.model_dump_json()
        assert "never project" not in first.model_dump_json()

        now += 1
        current = collector.collect().cron_deliveries
        assert current.failed_24h == 0
        assert current.oldest_pending_age_seconds == 11
        assert opens == [path]

        now += 1
        assert collector.collect().cron_deliveries.failed_24h == 1  # Inclusive upper bound.
        now += 1
        assert collector.collect().cron_deliveries.recent_failures[0].finished_age_seconds == 1
        assert opens == [path]

        with monkeypatch.context() as denied:
            denied.setattr(Path, "lstat", deny_wal_signature)
            stale = collector.collect()
        assert "cron_deliveries" in stale.health.failed_sources
        assert stale.cron_deliveries.failed_24h == 1
        assert opens == [path]

        main_mtime = path.stat().st_mtime_ns
        writer.execute(_INSERT, ("new", "failed", _iso(now), _iso(now), "failed"))
        writer.commit()
        assert path.stat().st_mtime_ns == main_mtime
        refreshed = collector.collect()
        assert refreshed.cron_deliveries.failed_24h == 2
        assert "cron_deliveries" not in refreshed.health.failed_sources
        assert opens == [path, path]


def test_oversized_delivery_queue_keeps_exact_counts_across_clock_changes(
    hermes_home: Path,
) -> None:
    path = hermes_home / "cron" / "deliveries.db"
    with closing(sqlite3.connect(path)) as db, db:
        _create_queue(db)
        db.executemany(
            _INSERT,
            [
                (f"id-{index}", "failed", _iso(_NOW - _DAY - 1), _iso(_NOW - _DAY), None)
                for index in range(1001)
            ],
        )
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        assert collector.collect().cron_deliveries.failed_24h == 1001
        now += 1
        assert collector.collect().cron_deliveries.failed_24h == 0


@pytest.mark.parametrize("failure_count", [1, 1001], ids=["retained-epochs", "exact-overflow"])
def test_degraded_delivery_queue_advances_only_covered_clock_fields(
    hermes_home: Path, failure_count: int
) -> None:
    path = hermes_home / "cron" / "deliveries.db"
    edge = _iso(_NOW - _DAY)
    with closing(sqlite3.connect(path)) as db, db:
        _create_queue(db)
        db.execute(_INSERT, ("pending", "pending", _iso(_NOW - 10), None, None))
        db.executemany(
            _INSERT,
            [(f"failed-{index}", "failed", edge, edge, None) for index in range(failure_count)],
        )
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        first = collector.collect().cron_deliveries
        assert first.failed_24h == failure_count
        assert first.oldest_pending_age_seconds == 10
        path.write_bytes(b"unreadable SQLite fixture")
        now += 2
        stale = collector.collect()

    assert "cron_deliveries" in stale.health.failed_sources
    queue = stale.cron_deliveries
    assert queue.pending_count == 1
    assert queue.oldest_pending_age_seconds == 12
    assert queue.recent_failures[0].finished_age_seconds == _DAY + 2
    assert queue.failed_24h == (0 if failure_count == 1 else failure_count)


def test_raced_delivery_read_still_advances_ages_during_a_later_failure(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read raced by a writer is not reusable, but it is still the last-good queue."""
    path = hermes_home / "cron" / "deliveries.db"
    with closing(sqlite3.connect(path)) as db, db:
        _create_queue(db)
        db.execute(_INSERT, ("pending", "pending", _iso(_NOW - 10), None, None))
    real = collector_module._read_db_source_signature
    calls = 0

    def raced(target: Path) -> object:
        nonlocal calls
        signature = real(target)
        if target == path:
            calls += 1
            if calls == 2:
                return (signature, "written during the read")
        return signature

    monkeypatch.setattr(collector_module, "_read_db_source_signature", raced)
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        assert collector.collect().cron_deliveries.oldest_pending_age_seconds == 10
        path.write_bytes(b"unreadable SQLite fixture")
        now += 600
        stale = collector.collect()

    assert "cron_deliveries" in stale.health.failed_sources
    assert stale.cron_deliveries.pending_count == 1
    assert stale.cron_deliveries.oldest_pending_age_seconds == 610


def test_historical_tombstones_do_not_prevent_cron_delivery_cache_reuse(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = hermes_home / "cron" / "deliveries.db"
    with closing(sqlite3.connect(path)) as db, db:
        _create_queue(db)
        db.execute("ALTER TABLE delivery_tombstones ADD COLUMN terminal_status TEXT")
        db.execute("ALTER TABLE delivery_tombstones ADD COLUMN finished_at TEXT")
        old = _iso(_NOW - _DAY - 60)
        db.executemany(
            "INSERT INTO delivery_tombstones VALUES (?, 'failed', ?)",
            [(f"old-{index}", old) for index in range(2000)],
        )
        db.executemany(
            "INSERT INTO delivery_tombstones VALUES (?, ?, ?)",
            [("edge", "failed", _iso(_NOW - _DAY)), ("future", "unknown", _iso(_NOW + 3))],
        )

    original_connect = cron_module._connect_readonly_sqlite
    opens: list[Path] = []

    def track_connect(db_path: Path, **options):
        if db_path == path:
            opens.append(db_path)
        return original_connect(db_path, **options)

    monkeypatch.setattr(cron_module, "_connect_readonly_sqlite", track_connect)
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        initial = collector.collect().cron_deliveries
        assert initial.tombstone_count == 2002
        assert initial.failed_24h == 1
        now += 2
        assert collector.collect().cron_deliveries.failed_24h == 0
        now += 1
        assert collector.collect().cron_deliveries.failed_24h == 1
        assert opens == [path]

        now = _NOW - 60
        assert collector.collect().cron_deliveries.failed_24h == 2001
        assert opens == [path, path]


@pytest.mark.parametrize("retained_count", [1, 1000])
def test_delivery_failure_window_counts_pruned_outcomes(
    hermes_home: Path, retained_count: int
) -> None:
    path = hermes_home / "cron" / "deliveries.db"
    edge = _iso(_NOW - _DAY)
    with closing(sqlite3.connect(path)) as db, db:
        _create_queue(db)
        db.execute("ALTER TABLE delivery_tombstones ADD COLUMN terminal_status TEXT")
        db.execute("ALTER TABLE delivery_tombstones ADD COLUMN finished_at TEXT")
        db.executemany(
            _INSERT,
            [(f"id-{index}", "failed", edge, edge, None) for index in range(retained_count)],
        )
        db.executemany(
            "INSERT INTO delivery_tombstones VALUES (?, ?, ?)",
            [("pruned", "unknown", edge), ("passed", "delivered", edge)],
        )
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        deliveries = collector.collect().cron_deliveries
        assert deliveries.failed_24h == retained_count + 1
        assert deliveries.tombstone_count == 2
        assert all(row.execution_id != "pruned" for row in deliveries.recent_failures)
        now += 1
        assert collector.collect().cron_deliveries.failed_24h == 0
