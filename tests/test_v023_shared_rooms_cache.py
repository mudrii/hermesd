"""Unchanged shared Hosted Room content retains current deadlines and ownership."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import hermesd.collect.hosted_rooms as hosted_rooms
import hermesd.collector as collector_module
from hermesd.collector import Collector
from tests.test_collector_hosted_rooms import (
    create_shared_state_db,
    insert_hosted_room,
    insert_hosted_room_event,
    insert_peer_reservation,
)
from tests.test_v023_hosted_room_store_resilience import _seed_room

_NOW = 1_800_000_000.0


def _track_shared_opens(monkeypatch: pytest.MonkeyPatch, shared: Path) -> list[Path]:
    opens: list[Path] = []
    original = collector_module._connect_readonly_sqlite

    def record(path: Path, **kwargs):
        if path == shared:
            opens.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(collector_module, "_connect_readonly_sqlite", record)
    return opens


def test_warm_shared_rooms_reage_and_refresh_ownership_on_wal_commit(
    profiled_hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = profiled_hermes_home / "shared-state.db"
    opens = _track_shared_opens(monkeypatch, shared)
    now = _NOW
    with (
        closing(sqlite3.connect(shared)) as writer,
        closing(
            Collector(profiled_hermes_home, profile_name="coding", clock=lambda: now)
        ) as reader,
    ):
        create_shared_state_db(writer, journal_mode="WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            insert_hosted_room(writer, "moving", name="standalone", updated_at=now - 2)
            insert_hosted_room_event(writer, "moving", 1, "room.created", created_at=now - 3)
            insert_peer_reservation(writer, "moving", "expiring", expires_at=now + 1)
            insert_peer_reservation(writer, "moving", "revoked", expires_at=now + 5, revoked_at=now)
            writer.execute(
                "CREATE TABLE hosted_room_driver_leases "
                "(room_id TEXT, expires_at REAL, released_at REAL)"
            )
            writer.execute(
                "INSERT INTO hosted_room_driver_leases VALUES ('moving', ?, NULL)", (now + 2,)
            )

        initial = reader.collect().operations.hosted_rooms
        assert initial.live_peer_reservation_count == 1
        assert initial.revoked_peer_reservation_count == 1
        assert initial.driver_active_lease_count == 1
        assert initial.rooms[0].updated_at_age_seconds == 2
        assert initial.newest_event_age_seconds == 3

        now += 1
        warm = reader.collect().operations.hosted_rooms
        assert warm.live_peer_reservation_count == 0
        assert warm.expired_peer_reservation_count == 1
        assert warm.revoked_peer_reservation_count == 1
        assert warm.rooms[0].updated_at_age_seconds == 3
        assert warm.newest_event_age_seconds == 4
        assert opens == [shared]

        default_db = profiled_hermes_home / "state.db"
        _seed_room(default_db, "moving", initialize=True)
        with closing(sqlite3.connect(default_db)) as target, target:
            insert_peer_reservation(target, "moving", "expiring", expires_at=now)
            insert_peer_reservation(
                target, "moving", "revoked", expires_at=now + 4, revoked_at=now - 1
            )
        db_mtime = shared.stat().st_mtime_ns
        with writer:
            writer.execute(
                "CREATE TABLE hosted_room_gateway_handoffs "
                "(room_id TEXT PRIMARY KEY, handed_at REAL NOT NULL)"
            )
            writer.execute(
                "INSERT INTO hosted_room_gateway_handoffs VALUES (?, ?)", ("moving", now)
            )
        assert shared.stat().st_mtime_ns == db_mtime

        transferred = reader.collect().operations.hosted_rooms
        assert [(room.room_id, room.name) for room in transferred.rooms] == [("moving", "room")]
        assert transferred.active_room_count == 1
        assert transferred.event_count == 1
        assert transferred.expired_peer_reservation_count == 1
        assert transferred.revoked_peer_reservation_count == 1
        assert transferred.driver_active_lease_count == 1
        assert opens == [shared, shared]

        now += 1
        after_transfer = reader.collect().operations.hosted_rooms
        assert after_transfer.driver_active_lease_count == 0
        assert after_transfer.active_room_count == 1
        assert opens == [shared, shared]


def test_shared_peer_cache_overflow_keeps_exact_counts(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = hermes_home / "shared-state.db"
    opens = _track_shared_opens(monkeypatch, shared)
    monkeypatch.setattr(hosted_rooms, "_PEER_EXPIRY_ROW_LIMIT", 1)
    now = _NOW
    _seed_room(shared, "room", initialize=True)
    with closing(sqlite3.connect(shared)) as writer, writer:
        insert_peer_reservation(writer, "room", "first", expires_at=now + 1)
        insert_peer_reservation(writer, "room", "second", expires_at=now + 2)

    with closing(Collector(hermes_home, clock=lambda: now)) as reader:
        assert reader.collect().operations.hosted_rooms.live_peer_reservation_count == 2
        now += 1
        boundary = reader.collect().operations.hosted_rooms

    assert boundary.live_peer_reservation_count == 1
    assert boundary.expired_peer_reservation_count == 1
    assert opens == [shared, shared]


def test_unreadable_shared_signature_preserves_only_shared_last_good(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = hermes_home / "shared-state.db"
    journal = hermes_home / "shared-state.db-journal"
    primary = hermes_home / "state.db"
    _seed_room(shared, "shared", initialize=True)
    _seed_room(primary, "primary", initialize=True)
    initial_lstat = Path.lstat

    def unreadable(path: Path, *args, **kwargs):
        if path == journal:
            raise PermissionError("shared journal is unreadable")
        return initial_lstat(path, *args, **kwargs)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as reader:
        initial = reader.collect()
        assert initial.operations.hosted_rooms.active_room_count == 2
        monkeypatch.setattr(Path, "lstat", unreadable)
        _seed_room(primary, "new-primary")
        degraded = reader.collect()

    assert "hosted_rooms" in degraded.health.failed_sources
    assert {row.room_id for row in degraded.operations.hosted_rooms.rooms} == {
        "shared",
        "primary",
        "new-primary",
    }
