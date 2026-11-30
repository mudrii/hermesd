"""A failed Hosted Rooms database keeps only its own last-good projection."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import hermesd.collect.hosted_rooms as hosted_rooms
import hermesd.collector as collector_module
from hermesd.collector import Collector
from hermesd.panels import render_panel
from hermesd.theme import Theme
from tests.conftest import create_state_db_tables, render_to_str
from tests.test_collector_hosted_rooms import (
    create_shared_state_db,
    insert_hosted_room,
    insert_hosted_room_event,
    insert_peer_reservation,
)

_NOW = 1_800_000_000.0


def _seed_room(
    db: Path, room_id: str, *, initialize: bool = False, handed_off: bool = False
) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        if initialize:
            create_shared_state_db(conn)
        insert_hosted_room(conn, room_id)
        insert_hosted_room_event(conn, room_id, 1, "room.created")
        if handed_off:
            conn.execute(
                "UPDATE hosted_rooms SET authority_gateway_id = 'install:gateway-store' WHERE room_id = ?",
                (room_id,),
            )


@pytest.mark.parametrize("failed_store", ("shared", "profile", "imported"))
def test_healthy_room_stores_refresh_while_the_failed_component_stays_last_good(
    profiled_hermes_home: Path, failed_store: str
) -> None:
    root = profiled_hermes_home
    stores = {
        "shared": root / "shared-state.db",
        "profile": root / "profiles" / "coding" / "state.db",
        "imported": root / "state.db",
    }
    _seed_room(stores["shared"], "standalone", initialize=True)
    _seed_room(stores["shared"], "handed-off", handed_off=True)
    _seed_room(stores["profile"], "in-profile", initialize=True)
    _seed_room(stores["imported"], "handed-off", initialize=True)

    with closing(Collector(root, profile_name="coding", clock=lambda: _NOW)) as collector:
        first = collector.collect()
        assert first.operations.hosted_rooms.active_room_count == 3
        stores[failed_store].write_bytes(b"unreadable SQLite fixture")
        if failed_store != "profile":
            _seed_room(stores["profile"], "new-profile-room")
        if failed_store != "shared":
            _seed_room(stores["shared"], "new-standalone-room")

        current = collector.collect()

    rooms = current.operations.hosted_rooms
    expected = {"standalone", "handed-off", "in-profile"}
    if failed_store != "profile":
        expected.add("new-profile-room")
    if failed_store != "shared":
        expected.add("new-standalone-room")
    assert {room.room_id for room in rooms.rooms} == expected
    assert rooms.active_room_count == len(expected)
    assert rooms.event_count == len(expected)
    assert "hosted_rooms" in current.health.failed_sources


@pytest.mark.parametrize(
    "exact_peer_counts", [False, True], ids=["retained-epochs", "exact-overflow"]
)
def test_degraded_shared_rooms_advances_only_covered_clock_fields(
    hermes_home: Path, exact_peer_counts: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = hermes_home / "shared-state.db"
    _seed_room(shared, "standalone", initialize=True)
    if exact_peer_counts:
        monkeypatch.setattr(hosted_rooms, "_PEER_EXPIRY_ROW_LIMIT", 1)
    with closing(sqlite3.connect(shared)) as db, db:
        db.execute(
            "CREATE TABLE hosted_room_driver_leases "
            "(room_id TEXT PRIMARY KEY, expires_at REAL, released_at REAL)"
        )
        db.execute(
            "INSERT INTO hosted_room_driver_leases VALUES ('standalone', ?, NULL)", (_NOW + 5,)
        )
        for peer in ("peer1", "peer2"):
            insert_peer_reservation(db, "standalone", peer, expires_at=_NOW + 5)
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        initial = collector.collect().operations.hosted_rooms
        assert initial.driver_active_lease_count == 1
        assert initial.live_peer_reservation_count == 2
        shared.write_bytes(b"unreadable SQLite fixture")
        now += 5
        stale = collector.collect()

    assert "hosted_rooms" in stale.health.failed_sources
    rooms = stale.operations.hosted_rooms
    assert rooms.active_room_count == 1
    assert rooms.driver_active_lease_count == 0
    assert rooms.live_peer_reservation_count == (2 if exact_peer_counts else 0)


def test_raced_shared_rooms_read_still_advances_ages_during_a_later_failure(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = hermes_home / "shared-state.db"
    _seed_room(shared, "standalone", initialize=True)
    with closing(sqlite3.connect(shared)) as db, db:
        db.execute(
            "CREATE TABLE hosted_room_driver_leases "
            "(room_id TEXT PRIMARY KEY, expires_at REAL, released_at REAL)"
        )
        db.execute(
            "INSERT INTO hosted_room_driver_leases VALUES ('standalone', ?, NULL)", (_NOW + 5,)
        )
    real = collector_module._read_db_source_signature
    calls = 0

    def raced(target: Path) -> object:
        nonlocal calls
        signature = real(target)
        if target == shared:
            calls += 1
            if calls == 2:
                return (signature, "written during the read")
        return signature

    monkeypatch.setattr(collector_module, "_read_db_source_signature", raced)
    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        assert collector.collect().operations.hosted_rooms.driver_active_lease_count == 1
        shared.write_bytes(b"unreadable SQLite fixture")
        now += 5
        stale = collector.collect()

    assert "hosted_rooms" in stale.health.failed_sources
    rooms = stale.operations.hosted_rooms
    assert rooms.active_room_count == 1
    assert rooms.driver_active_lease_count == 0


def test_a_new_handoff_cannot_double_count_a_stale_standalone_room(hermes_home: Path) -> None:
    shared = hermes_home / "shared-state.db"
    primary = hermes_home / "state.db"
    _seed_room(shared, "moving-room", initialize=True)
    _seed_room(primary, "original-primary", initialize=True)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        assert collector.collect().operations.hosted_rooms.active_room_count == 2
        _seed_room(primary, "moving-room")
        _seed_room(primary, "new-primary")
        shared.write_bytes(b"unreadable SQLite fixture")
        current = collector.collect()

    rooms = current.operations.hosted_rooms
    assert {room.room_id for room in rooms.rooms} == {
        "moving-room",
        "original-primary",
        "new-primary",
    }
    assert rooms.active_room_count == 3
    assert rooms.event_count == 3
    assert "hosted_rooms" in current.health.failed_sources


@pytest.mark.parametrize("profile", [None, "coding"], ids=["root", "named-profile"])
def test_degraded_shared_store_reconciles_pending_handoffs_from_the_target(
    profiled_hermes_home: Path, profile: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(collector_module, "MAX_HOSTED_ROOM_LIST", 1)
    shared = profiled_hermes_home / "shared-state.db"
    target = profiled_hermes_home / "state.db"
    _seed_room(shared, "standalone", initialize=True)
    for room_id in ("a-pending", "b-copied", "c-retired"):
        _seed_room(shared, room_id, handed_off=True)
    with closing(sqlite3.connect(target)) as conn, conn:
        create_shared_state_db(conn)

    with closing(
        Collector(profiled_hermes_home, profile_name=profile, clock=lambda: _NOW)
    ) as collector:
        initial = collector.collect()
        rooms = initial.operations.hosted_rooms
        assert rooms.active_room_count == 1
        assert rooms.pending_handoff_count == 3
        assert [room.room_id for room in rooms.pending_handoff_rooms] == ["a-pending"]
        assert "hosted_rooms" not in initial.health.failed_sources

        original_shared = shared.read_bytes()
        shared.write_bytes(b"unreadable SQLite fixture")
        _seed_room(target, "b-copied")
        # The cached standalone copy must keep counting at most once as well.
        _seed_room(target, "standalone")
        with closing(sqlite3.connect(target)) as conn, conn:
            conn.execute(
                "INSERT INTO hosted_room_retired_ids (room_id, retired_at) VALUES ('c-retired', ?)",
                (_NOW - 1,),
            )

        degraded = collector.collect()
        rooms = degraded.operations.hosted_rooms
        assert rooms.active_room_count == 2
        assert rooms.event_count == 2
        assert rooms.pending_handoff_count == 1
        assert [room.room_id for room in rooms.pending_handoff_rooms] == ["a-pending"]
        assert "hosted_rooms" in degraded.health.failed_sources

        original_target = target.read_bytes()
        target.write_bytes(b"unreadable SQLite fixture")
        stale = collector.collect()
        assert stale.operations.hosted_rooms == rooms
        assert "hosted_rooms" in stale.health.failed_sources

        target.write_bytes(original_target)
        shared.write_bytes(original_shared)
        with closing(sqlite3.connect(shared)) as conn, conn:
            conn.execute("UPDATE hosted_rooms SET authority_gateway_id = 'install:gateway-store'")
        recovered = collector.collect()
        assert recovered.operations.hosted_rooms == rooms
        assert "hosted_rooms" not in recovered.health.failed_sources


@pytest.mark.parametrize("shared_fails", [False, True], ids=["healthy-shared", "degraded-shared"])
def test_retirement_only_target_resolves_pending_room(
    hermes_home: Path, shared_fails: bool
) -> None:
    shared = hermes_home / "shared-state.db"
    target = hermes_home / "state.db"
    _seed_room(shared, "retiring", initialize=True, handed_off=True)
    with closing(sqlite3.connect(target)) as conn, conn:
        create_shared_state_db(conn)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        assert collector.collect().operations.hosted_rooms.pending_handoff_count == 1
        if shared_fails:
            shared.write_bytes(b"unreadable SQLite fixture")
        with closing(sqlite3.connect(target)) as conn, conn:
            conn.execute(
                "INSERT INTO hosted_room_retired_ids (room_id, retired_at) VALUES ('retiring', ?)",
                (_NOW - 1,),
            )

        retired = collector.collect()
        assert retired.operations.hosted_rooms.active_room_count == 0
        assert retired.operations.hosted_rooms.pending_handoff_count == 0
        assert ("hosted_rooms" in retired.health.failed_sources) == shared_fails

        target.unlink()
        target.symlink_to(hermes_home / "missing.db")
        for _ in range(2):
            stale = collector.collect()
            assert stale.operations.hosted_rooms.pending_handoff_count == 0
            assert "hosted_rooms" in stale.health.failed_sources


@pytest.mark.parametrize("profile", [None, "coding"])
def test_retirement_only_primary_store_keeps_retirement_totals(
    profiled_hermes_home: Path, profile: str | None
) -> None:
    home = profiled_hermes_home
    primary_home = home if profile is None else home / "profiles" / profile
    target = primary_home / "state.db"
    with closing(sqlite3.connect(target)) as conn, conn:
        create_shared_state_db(conn)

    with closing(Collector(home, profile_name=profile, clock=lambda: _NOW)) as collector:
        empty = collector.collect()
        assert not empty.operations.hosted_rooms.db_present

        with closing(sqlite3.connect(target)) as conn, conn:
            conn.execute(
                "INSERT INTO hosted_room_retired_ids (room_id, retired_at) VALUES ('retired', ?)",
                (_NOW - 45,),
            )
        retired = collector.collect()

    assert retired.operations.hosted_rooms.db_present
    assert retired.operations.hosted_rooms.active_room_count == 0
    assert retired.operations.hosted_rooms.retired_id_count == 1
    assert retired.operations.hosted_rooms.newest_retired_id_age_seconds == 45
    assert "hosted_rooms" not in retired.health.failed_sources


def test_primary_retirement_count_survives_shared_handoff_cleanup(hermes_home: Path) -> None:
    shared = hermes_home / "shared-state.db"
    target = hermes_home / "state.db"
    _seed_room(shared, "retired", initialize=True, handed_off=True)
    with closing(sqlite3.connect(target)) as conn, conn:
        create_shared_state_db(conn)
        conn.execute(
            "INSERT INTO hosted_room_retired_ids (room_id, retired_at) VALUES ('retired', ?)",
            (_NOW - 45,),
        )

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        before = collector.collect()
        assert before.operations.hosted_rooms.retired_id_count == 1
        assert before.operations.hosted_rooms.pending_handoff_count == 0

        with closing(sqlite3.connect(shared)) as conn, conn:
            conn.execute("DELETE FROM hosted_room_events WHERE room_id = 'retired'")
            conn.execute("DELETE FROM hosted_rooms WHERE room_id = 'retired'")
        after = collector.collect()

    assert after.operations.hosted_rooms.retired_id_count == 1
    assert after.operations.hosted_rooms.pending_handoff_count == 0
    assert "hosted_rooms" not in after.health.failed_sources


def test_default_rooms_remain_visible_when_both_stores_fail_at_once(hermes_home: Path) -> None:
    shared = hermes_home / "shared-state.db"
    primary = hermes_home / "state.db"
    _seed_room(shared, "standalone", initialize=True)
    _seed_room(primary, "default-room", initialize=True)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        initial = collector.collect().operations.hosted_rooms
        primary.write_bytes(b"unreadable SQLite fixture")
        shared.write_bytes(b"unreadable SQLite fixture")
        current = collector.collect()

    assert current.operations.hosted_rooms == initial
    assert "hosted_rooms" in current.health.failed_sources


@pytest.mark.parametrize("profile", [None, "coding"])
@pytest.mark.parametrize("target_exists", [False, True])
def test_fenced_room_is_visible_as_pending_until_default_store_knows_it(
    profiled_hermes_home: Path, profile: str | None, target_exists: bool
) -> None:
    shared = profiled_hermes_home / "shared-state.db"
    target = profiled_hermes_home / "state.db"
    if not target_exists:
        target.unlink()
    _seed_room(shared, "moving", initialize=True)
    with closing(sqlite3.connect(shared)) as conn, conn:
        conn.execute("UPDATE hosted_rooms SET name = 'Pending fixture room'")
        conn.execute(
            "CREATE TABLE hosted_room_driver_leases "
            "(room_id TEXT PRIMARY KEY, expires_at REAL, released_at REAL)"
        )
        conn.execute(
            "INSERT INTO hosted_room_driver_leases VALUES ('moving', ?, NULL)", (_NOW + 60,)
        )

    with closing(
        Collector(profiled_hermes_home, profile_name=profile, clock=lambda: _NOW)
    ) as collector:
        initial = collector.collect().operations.hosted_rooms
        assert initial.active_room_count == 1
        assert initial.driver_active_lease_count == 1
        with closing(sqlite3.connect(shared)) as conn, conn:
            conn.execute(
                "UPDATE hosted_rooms SET authority_gateway_id = 'install:gateway-store' "
                "WHERE room_id = 'moving'"
            )
            conn.execute(
                "CREATE TABLE hosted_room_gateway_handoffs "
                "(room_id TEXT PRIMARY KEY, handed_at REAL NOT NULL)"
            )

        fenced = collector.collect()
        text = render_to_str(
            render_panel(12, fenced, Theme(), detail=True), width=160, no_color=True
        )
        assert "Pending Handoffs" in text
        assert "Pending fixture room" in text
        assert fenced.operations.hosted_rooms.pending_handoff_count == 1
        assert [
            (room.room_id, room.name)
            for room in fenced.operations.hosted_rooms.pending_handoff_rooms
        ] == [("moving", "Pending fixture room")]
        assert fenced.operations.hosted_rooms.active_room_count == 0
        assert fenced.operations.hosted_rooms.driver_active_lease_count == 0
        assert "hosted_rooms" not in fenced.health.failed_sources

        if not target_exists:
            with closing(sqlite3.connect(target)) as conn, conn:
                create_state_db_tables(conn)
        _seed_room(target, "moving", initialize=True)
        copied = collector.collect().operations.hosted_rooms
        assert copied.pending_handoff_count == 0
        assert copied.pending_handoff_rooms == []
        assert copied.active_room_count == 1
        assert [room.room_id for room in copied.rooms] == ["moving"]
        assert copied.event_count == 1

        with closing(sqlite3.connect(shared)) as conn, conn:
            conn.execute("INSERT INTO hosted_room_gateway_handoffs VALUES ('moving', ?)", (_NOW,))
        completed = collector.collect().operations.hosted_rooms
        assert completed == copied


def test_fenced_room_already_retired_at_target_is_not_pending(profiled_hermes_home: Path) -> None:
    shared = profiled_hermes_home / "shared-state.db"
    target = profiled_hermes_home / "state.db"
    _seed_room(shared, "retired", initialize=True, handed_off=True)
    with closing(sqlite3.connect(target)) as conn, conn:
        create_shared_state_db(conn)
        conn.execute(
            "INSERT INTO hosted_room_retired_ids (room_id, retired_at) VALUES ('retired', ?)",
            (_NOW - 1,),
        )
    with closing(
        Collector(profiled_hermes_home, profile_name="coding", clock=lambda: _NOW)
    ) as collector:
        current = collector.collect()

    assert current.operations.hosted_rooms.pending_handoff_count == 0
    assert current.operations.hosted_rooms.active_room_count == 0
    assert "hosted_rooms" not in current.health.failed_sources


def test_writer_shaped_lease_counts_only_current_room_authority(hermes_home: Path) -> None:
    shared = hermes_home / "shared-state.db"
    target = hermes_home / "state.db"
    _seed_room(shared, "moving", initialize=True, handed_off=True)
    _seed_room(target, "moving", initialize=True)
    for path, epoch_offset in ((shared, -1), (target, 0)):
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE hosted_room_driver_leases (room_id TEXT PRIMARY KEY, "
                "gateway_id TEXT, authority_epoch INTEGER, expires_at REAL, released_at REAL)"
            )
            conn.execute(
                "INSERT INTO hosted_room_driver_leases "
                "SELECT room_id, authority_gateway_id, authority_epoch + ?, ?, NULL "
                "FROM hosted_rooms",
                (epoch_offset, _NOW + 60),
            )
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        copied = collector.collect().operations.hosted_rooms
        assert copied.pending_handoff_count == 0
        assert copied.driver_active_lease_count == 1
        with closing(sqlite3.connect(shared)) as conn, conn:
            conn.execute(
                "CREATE TABLE hosted_room_gateway_handoffs "
                "(room_id TEXT PRIMARY KEY, handed_at REAL NOT NULL)"
            )
            conn.execute("INSERT INTO hosted_room_gateway_handoffs VALUES ('moving', ?)", (_NOW,))
        complete = collector.collect().operations.hosted_rooms
        assert complete.driver_active_lease_count == 1


def test_named_profile_only_reads_handoff_ids(
    profiled_hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = profiled_hermes_home
    _seed_room(root / "shared-state.db", "imported", initialize=True, handed_off=True)
    _seed_room(root / "state.db", "imported", initialize=True)

    def unexpected_lookup(*_args: object) -> None:
        raise AssertionError("unused standalone ID scan")

    monkeypatch.setattr(collector_module, "_read_standalone_room_ids", unexpected_lookup)
    with closing(Collector(root, profile_name="coding", clock=lambda: _NOW)) as collector:
        state = collector.collect()

    assert [room.room_id for room in state.operations.hosted_rooms.rooms] == ["imported"]
    assert "hosted_rooms" not in state.health.failed_sources


@pytest.mark.parametrize("oversized_id", [False, True], ids=["entry-limit", "byte-limit"])
def test_invalid_handoff_inventory_keeps_named_profile_last_good(
    profiled_hermes_home: Path, monkeypatch: pytest.MonkeyPatch, oversized_id: bool
) -> None:
    root = profiled_hermes_home
    monkeypatch.setattr(hosted_rooms, "_HANDOFF_ROOM_ID_LIMIT", 1)
    shared = root / "shared-state.db"
    imported = root / "state.db"
    _seed_room(shared, "imported", initialize=True, handed_off=True)
    _seed_room(imported, "imported", initialize=True)
    with closing(Collector(root, profile_name="coding", clock=lambda: _NOW)) as collector:
        assert collector.collect().operations.hosted_rooms.active_room_count == 1
        if oversized_id:
            with closing(sqlite3.connect(shared)) as conn, conn:
                conn.execute("UPDATE hosted_rooms SET room_id = ?", ("a" * 513,))
        else:
            _seed_room(shared, "next-import", handed_off=True)
        current = collector.collect()
    assert "hosted_rooms" in current.health.failed_sources
    assert [room.room_id for room in current.operations.hosted_rooms.rooms] == ["imported"]


def test_room_membership_filter_is_released_on_shared_connection() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        create_shared_state_db(conn)
        hosted_rooms._read_hosted_rooms(
            conn, now=_NOW, db_size_bytes=0, exclude_room_ids=frozenset({"sample"})
        )
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("SELECT is_standalone_room('sample')").fetchone()


def test_capped_standalone_ids_only_hold_the_default_projection_during_an_outage(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosted_rooms, "_STANDALONE_ROOM_ID_LIMIT", 1)
    shared = hermes_home / "shared-state.db"
    primary = hermes_home / "state.db"
    _seed_room(shared, "standalone", initialize=True)
    _seed_room(shared, "moving-room")
    _seed_room(primary, "default-room", initialize=True)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        assert collector.collect().operations.hosted_rooms.active_room_count == 3
        _seed_room(primary, "healthy-refresh")
        healthy = collector.collect()
        assert healthy.operations.hosted_rooms.active_room_count == 4
        assert "hosted_rooms" not in healthy.health.failed_sources

        _seed_room(primary, "moving-room")
        _seed_room(primary, "outage-refresh")
        shared.write_bytes(b"unreadable SQLite fixture")
        stale = collector.collect()
        assert stale.operations.hosted_rooms == healthy.operations.hosted_rooms
        assert "hosted_rooms" in stale.health.failed_sources

        shared.unlink()
        _seed_room(shared, "standalone", initialize=True)
        _seed_room(shared, "moving-room", handed_off=True)
        recovered = collector.collect()

        _seed_room(primary, "second-outage-refresh")
        shared.write_bytes(b"unreadable SQLite fixture")
        within_limit = collector.collect()

    assert recovered.operations.hosted_rooms.active_room_count == 5
    assert recovered.operations.hosted_rooms.event_count == 5
    assert "hosted_rooms" not in recovered.health.failed_sources
    assert within_limit.operations.hosted_rooms.active_room_count == 6
    assert within_limit.operations.hosted_rooms.event_count == 6
    assert "hosted_rooms" in within_limit.health.failed_sources
