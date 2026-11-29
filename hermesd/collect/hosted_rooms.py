"""Hosted rooms across the WA-19 gateway and standalone stores.

Each gateway owns rooms in its profile's ``state.db``. The default gateway
also imports rooms from ``shared-state.db``. Those rooms remain visible in
named profiles alongside their gateway rooms and rooms still hosted by the
standalone backend.

**Content-free by construction.** The columns this module must never select are
``hosted_room_links.grant``/``catalog_json``/``target_url`` (a target URL may
embed credentials), ``hosted_room_events.payload_json``/``actor_json``,
``hosted_room_revoked_grants.scope_key``, and anything at all from the
``hosted_room_policy_transcript*`` tables, which are conversation content. What
does leave the file: counts, ``room_id``, ``name``, timestamps, epochs,
revisions, ``event_bytes``, the length of ``members_json`` (never its contents),
and a histogram over the closed ``kind`` vocabulary.

Display lists are bounded, counts are whole-table aggregates, and read errors
propagate so a failed store keeps its last-good metadata.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from hermesd.collect.common import (
    _age_seconds,
    _coerce_int,
    _excerpt,
    _optional_epoch,
    _printable_capped,
)
from hermesd.collect.sqlite_util import (
    _count_by,
    _count_rows,
    _query_rows,
    _scalar_epoch,
    _select_columns,
    _table_columns,
    _table_count,
    _table_count_or_zero,
    _table_exists,
)
from hermesd.models import (
    KNOWN_HOSTED_ROOM_EVENT_KINDS,
    HostedRoomState,
    HostedRoomSummary,
)

# Display cap on the per-room list. The counts beside it are whole-table
# aggregates, so capping the list never changes a number.
MAX_HOSTED_ROOM_LIST = 8
# Upstream's own ceilings on the two strings it stores in hosted_rooms
# (MAX_ROOM_NAME_CHARS, MAX_ACTOR_ID_CHARS — gateway/hosted_rooms.py:25-29).
MAX_HOSTED_ROOM_TEXT_CHARS = 200
# MAX_MEMBERS_JSON_BYTES (gateway/hosted_rooms.py:31): past this the column is
# not parsed at all, so a runaway blob costs a length check and nothing more.
_MEMBERS_JSON_MAX_BYTES = 128 * 1024

# Selected by name, in this order, and only when PRAGMA says the column exists:
# authority_epoch and event_bytes were added by _LEGACY_COLUMN_DDL
# (gateway/hosted_rooms.py:340-348), so a draft-build database lacks them.
_ROOM_COLUMNS = (
    "room_id",
    "name",
    "members_json",
    "authority_epoch",
    "next_seq",
    "event_bytes",
    "revision",
    "created_at",
    "updated_at",
    "disbanded_at",
)


_PEER_EXPIRY_ROW_LIMIT = 10_000
_WORK_RECORD_TYPES = ("source", "target", "pending", "invalid")
# Upstream allows 256 active rooms, 512 tombstones, and 128 characters per ID.
_STANDALONE_ROOM_ID_LIMIT = 1024
_HANDOFF_ROOM_ID_LIMIT = 1024
_ROOM_ID_BYTES_LIMIT = 512
_FENCED_AUTHORITY_SQL = "authority_gateway_id LIKE '%:gateway-store'"


@dataclass(frozen=True, slots=True)
class _RoomFilter:
    predicate: str = ""
    imported_only: bool = False

    def for_table(self, conn: sqlite3.Connection, table: str, *, copied: bool = True) -> str:
        if self.predicate and (self.imported_only or copied):
            if "room_id" in _table_columns(conn, table):
                return self.predicate
            if self.imported_only:
                return "0"
        return ""


@dataclass(frozen=True, slots=True)
class _PendingRoomHandoffs:
    room_ids: frozenset[str] = frozenset()
    lease_expiries: tuple[tuple[str, float], ...] = ()
    room_labels: tuple[tuple[str, HostedRoomSummary], ...] = ()


def _room_where(*conditions: str) -> str:
    predicates = " AND ".join(condition for condition in conditions if condition)
    return f" WHERE {predicates}" if predicates else ""


def _room_table_count(conn: sqlite3.Connection, table: str, room_filter: _RoomFilter) -> int:
    if not _table_exists(conn, table):
        return 0
    where = _room_where(room_filter.for_table(conn, table))
    return _count_rows(conn, f"SELECT COUNT(*) FROM {table}{where}")


@dataclass(frozen=True, slots=True)
class _HostedRoomsRaw:
    """Room aggregates and the bounded clock inputs needed to render them."""

    active_room_count: int = 0
    disbanded_room_count: int = 0
    accounted_event_bytes: int = 0
    room_rows: tuple[dict[str, Any], ...] = ()
    rooms_truncated: bool = False
    event_count: int = 0
    event_kind_counts: Mapping[str, int] = field(default_factory=dict)
    newest_event_epoch: float | None = None
    retired_id_count: int = 0
    newest_retired_id_epoch: float | None = None
    link_count: int = 0
    remote_run_count: int = 0
    newest_remote_run_epoch: float | None = None
    revoked_grant_count: int = 0
    revoked_peer_reservation_count: int = 0
    non_revoked_peer_total: int = 0
    non_revoked_peer_expiries: tuple[float, ...] = ()
    peer_counts_at_read: tuple[int, int] | None = None
    driver_task_status_counts: Mapping[str, int] = field(default_factory=dict)
    driver_lease_expiries: tuple[float, ...] = ()
    owed_revoke_count: int = 0
    owed_revoke_held_count: int = 0
    attachment_count: int = 0
    attachment_blob_bytes: int = 0
    replica_count: int = 0
    replica_lag_events: int = 0
    work_record_counts: Mapping[str, int] = field(default_factory=dict)


def _has_hosted_room_data(conn: sqlite3.Connection) -> bool:
    return any(
        _table_exists(conn, table)
        and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
        for table in (
            "hosted_rooms",
            "hosted_room_events",
            "hosted_room_retired_ids",
            "hosted_room_links",
            "hosted_room_remote_runs",
            "hosted_room_revoked_grants",
            "hosted_room_peer_reservations",
            "hosted_room_driver_tasks",
            "hosted_room_driver_leases",
            "hosted_room_attachments",
            "hosted_room_attachment_blobs",
            "hosted_room_replicas",
            "hosted_room_owed_revokes",
            *(f"hosted_room_work_records_{kind}" for kind in _WORK_RECORD_TYPES),
        )
    )


def _read_hosted_rooms_raw(conn: sqlite3.Connection) -> _HostedRoomsRaw | None:
    """Read clock-independent WA-19 hosted-room rows from ``state.db``; None when empty."""
    if not _has_hosted_room_data(conn):
        return None
    active_room_count = 0
    disbanded_room_count = 0
    accounted_event_bytes = 0
    room_rows: tuple[dict[str, Any], ...] = ()
    rooms_truncated = False
    if _table_exists(conn, "hosted_rooms"):
        columns = _table_columns(conn, "hosted_rooms")
        selected = _select_columns(columns, _ROOM_COLUMNS)
        if "room_id" not in selected:
            raise sqlite3.OperationalError("hosted_rooms has no room_id column")
        rows = _read_room_rows(conn, selected)
        active_room_count = _count_rows(
            conn,
            "SELECT COUNT(*) FROM hosted_rooms "
            "WHERE NOT (typeof(disbanded_at) IN ('integer', 'real') AND disbanded_at > 0)",
        )
        disbanded_room_count = _count_rows(
            conn,
            "SELECT COUNT(*) FROM hosted_rooms "
            "WHERE typeof(disbanded_at) IN ('integer', 'real') AND disbanded_at > 0",
        )
        if "event_bytes" in columns:
            accounted_event_bytes = _count_rows(
                conn, "SELECT COALESCE(SUM(event_bytes), 0) FROM hosted_rooms"
            )
        room_rows = tuple(rows[:MAX_HOSTED_ROOM_LIST])
        rooms_truncated = len(rows) > MAX_HOSTED_ROOM_LIST

    event_count = 0
    event_kind_counts: dict[str, int] = {}
    newest_event_epoch: float | None = None
    if _table_exists(conn, "hosted_room_events"):
        placeholders = ", ".join("?" * len(KNOWN_HOSTED_ROOM_EVENT_KINDS))
        event_count = _table_count(conn, "hosted_room_events")
        event_kind_counts = _count_by(
            conn,
            "SELECT kind, COUNT(*) FROM hosted_room_events "
            f"WHERE kind IN ({placeholders}) GROUP BY kind",
            KNOWN_HOSTED_ROOM_EVENT_KINDS,
        )
        newest_event_epoch = _scalar_epoch(conn, "SELECT MAX(created_at) FROM hosted_room_events")

    retired_id_count = _table_count_or_zero(conn, "hosted_room_retired_ids")
    newest_retired_id_epoch = (
        _scalar_epoch(conn, "SELECT MAX(retired_at) FROM hosted_room_retired_ids")
        if _table_exists(conn, "hosted_room_retired_ids")
        else None
    )
    link_count = _table_count_or_zero(conn, "hosted_room_links")
    remote_run_count = _table_count_or_zero(conn, "hosted_room_remote_runs")
    newest_remote_run_epoch = (
        _scalar_epoch(conn, "SELECT MAX(updated_at) FROM hosted_room_remote_runs")
        if _table_exists(conn, "hosted_room_remote_runs")
        else None
    )
    revoked_grant_count = _table_count_or_zero(conn, "hosted_room_revoked_grants")

    revoked_peers = 0
    non_revoked_total = 0
    peer_expiries: list[float] = []
    if _table_exists(conn, "hosted_room_peer_reservations"):
        revoked_peers = _count_rows(
            conn,
            "SELECT COUNT(*) FROM hosted_room_peer_reservations "
            "WHERE typeof(revoked_at) IN ('integer', 'real') AND revoked_at > 0",
        )
        non_revoked_total = _count_rows(
            conn,
            "SELECT COUNT(*) FROM hosted_room_peer_reservations "
            "WHERE NOT (typeof(revoked_at) IN ('integer', 'real') AND revoked_at > 0)",
        )
        expiry_rows = _query_rows(
            conn,
            "SELECT expires_at FROM hosted_room_peer_reservations "
            "WHERE NOT (typeof(revoked_at) IN ('integer', 'real') AND revoked_at > 0) "
            "AND typeof(expires_at) IN ('integer', 'real') LIMIT ?",
            (_PEER_EXPIRY_ROW_LIMIT,),
        )
        for row in expiry_rows:
            exp = _optional_epoch(row.get("expires_at"))
            if exp is not None:
                peer_expiries.append(exp)

    return _HostedRoomsRaw(
        active_room_count=active_room_count,
        disbanded_room_count=disbanded_room_count,
        accounted_event_bytes=accounted_event_bytes,
        room_rows=room_rows,
        rooms_truncated=rooms_truncated,
        event_count=event_count,
        event_kind_counts=event_kind_counts,
        newest_event_epoch=newest_event_epoch,
        retired_id_count=retired_id_count,
        newest_retired_id_epoch=newest_retired_id_epoch,
        link_count=link_count,
        remote_run_count=remote_run_count,
        newest_remote_run_epoch=newest_remote_run_epoch,
        revoked_grant_count=revoked_grant_count,
        revoked_peer_reservation_count=revoked_peers,
        non_revoked_peer_total=non_revoked_total,
        non_revoked_peer_expiries=tuple(peer_expiries),
        **_deep_hosted_room_raw_fields(conn),
    )


def _hosted_rooms_from_raw(
    raw: _HostedRoomsRaw, *, now: float, db_size_bytes: int = 0
) -> HostedRoomState:
    """Materialize a ``HostedRoomState`` from room rows at ``now``."""
    if raw.peer_counts_at_read is None:
        live_peers = sum(1 for exp in raw.non_revoked_peer_expiries if exp > now)
        expired_peers = max(0, raw.non_revoked_peer_total - live_peers)
    else:
        live_peers, expired_peers = raw.peer_counts_at_read
    active_leases = sum(1 for exp in raw.driver_lease_expiries if exp > now)
    return HostedRoomState(
        db_present=True,
        db_size_bytes=db_size_bytes,
        active_room_count=raw.active_room_count,
        disbanded_room_count=raw.disbanded_room_count,
        accounted_event_bytes=raw.accounted_event_bytes,
        rooms=[_room_summary(row, now=now) for row in raw.room_rows],
        rooms_truncated=raw.rooms_truncated,
        event_count=raw.event_count,
        event_kind_counts=dict(raw.event_kind_counts),
        newest_event_age_seconds=_age_seconds(raw.newest_event_epoch, now),
        retired_id_count=raw.retired_id_count,
        newest_retired_id_age_seconds=_age_seconds(raw.newest_retired_id_epoch, now),
        link_count=raw.link_count,
        remote_run_count=raw.remote_run_count,
        newest_remote_run_age_seconds=_age_seconds(raw.newest_remote_run_epoch, now),
        revoked_grant_count=raw.revoked_grant_count,
        live_peer_reservation_count=live_peers,
        expired_peer_reservation_count=expired_peers,
        revoked_peer_reservation_count=raw.revoked_peer_reservation_count,
        driver_task_status_counts=dict(raw.driver_task_status_counts),
        driver_active_lease_count=active_leases,
        owed_revoke_count=raw.owed_revoke_count,
        owed_revoke_held_count=raw.owed_revoke_held_count,
        attachment_count=raw.attachment_count,
        attachment_blob_bytes=raw.attachment_blob_bytes,
        replica_count=raw.replica_count,
        replica_lag_events=raw.replica_lag_events,
        work_record_counts=dict(raw.work_record_counts),
    )


def _read_hosted_rooms(
    conn: sqlite3.Connection,
    *,
    now: float,
    db_size_bytes: int,
    exclude_handoffs: bool = False,
    imported_room_ids: frozenset[str] | None = None,
    exclude_room_ids: frozenset[str] = frozenset(),
) -> HostedRoomState:
    """Every hosted-room number hermesd is allowed to know, from one open."""
    raw = _read_hosted_rooms_readout(
        conn,
        now=now,
        exclude_handoffs=exclude_handoffs,
        imported_room_ids=imported_room_ids,
        exclude_room_ids=exclude_room_ids,
    )
    return _hosted_rooms_from_raw(raw, now=now, db_size_bytes=db_size_bytes)


def _read_hosted_rooms_readout(
    conn: sqlite3.Connection,
    *,
    now: float,
    exclude_handoffs: bool = False,
    imported_room_ids: frozenset[str] | None = None,
    exclude_room_ids: frozenset[str] = frozenset(),
    retain_peer_expiries: bool = False,
) -> _HostedRoomsRaw:
    room_filter = _RoomFilter()
    membership: tuple[str, frozenset[str]] | None = None
    if imported_room_ids is not None:
        # The two stores use separate read-only snapshots. Membership stays
        # local to this connection and does not depend on SQLite's bind limit.
        membership = ("is_imported_room", imported_room_ids)
        room_filter = _RoomFilter("is_imported_room(room_id)", imported_only=True)
    elif exclude_handoffs and (handoffs := _handoff_room_selection(conn)):
        room_filter = _RoomFilter(f"(room_id IS NULL OR room_id NOT IN ({handoffs}))")
    elif exclude_room_ids:
        membership = ("is_standalone_room", exclude_room_ids)
        room_filter = _RoomFilter("NOT is_standalone_room(room_id)")
    if membership is not None:
        conn.create_function(membership[0], 1, membership[1].__contains__, deterministic=True)
    try:
        return _HostedRoomsRaw(
            **_room_fields(conn, excluded_where=room_filter.predicate),
            **_event_fields(conn, excluded_where=room_filter.predicate),
            **_side_table_fields(conn, room_filter=room_filter),
            **_peer_reservation_fields(
                conn, now=now, room_filter=room_filter, retain_expiries=retain_peer_expiries
            ),
            **_deep_hosted_room_raw_fields(conn, room_filter=room_filter),
        )
    finally:
        if membership is not None:
            conn.create_function(membership[0], 1, None)


_DRIVER_TASK_STATUSES = (
    "queued",
    "running",
    "settled",
    "failed",
    "cancelled",
    "indeterminate",
    "deferred",
    "stopping",
)


def _driver_lease_authority_where(conn: sqlite3.Connection, lease_columns: frozenset[str]) -> str:
    if not {"room_id", "gateway_id", "authority_epoch"} <= lease_columns:
        return ""
    room_columns = _table_columns(conn, "hosted_rooms")
    if not {"room_id", "authority_gateway_id", "authority_epoch"} <= room_columns:
        return ""
    active = "AND room.disbanded_at IS NULL " if "disbanded_at" in room_columns else ""
    return (
        "EXISTS (SELECT 1 FROM hosted_rooms AS room "
        "WHERE room.room_id = hosted_room_driver_leases.room_id "
        "AND room.authority_gateway_id = hosted_room_driver_leases.gateway_id "
        "AND room.authority_epoch = hosted_room_driver_leases.authority_epoch "
        f"{active})"
    )


def _deep_hosted_room_raw_fields(
    conn: sqlite3.Connection, room_filter: _RoomFilter = _RoomFilter()
) -> dict[str, Any]:
    """Content-free aggregates over v0.23 deep Hosted Rooms tables.

    Strictly never selects ``payload_json``, ``result_json``, ``grant``,
    ``target_url``, ``name``, or ``catalog_name``.
    """
    driver_tasks: dict[str, int] = {}
    if _table_exists(conn, "hosted_room_driver_tasks") and "status" in _table_columns(
        conn, "hosted_room_driver_tasks"
    ):
        ph = ", ".join("?" * len(_DRIVER_TASK_STATUSES))
        where = _room_where(
            f"status IN ({ph})", room_filter.for_table(conn, "hosted_room_driver_tasks")
        )
        driver_tasks = _count_by(
            conn,
            f"SELECT status, COUNT(*) FROM hosted_room_driver_tasks{where} GROUP BY status",
            _DRIVER_TASK_STATUSES,
        )
    lease_expiries: list[float] = []
    if _table_exists(conn, "hosted_room_driver_leases"):
        lease_cols = _table_columns(conn, "hosted_room_driver_leases")
        if {"expires_at", "released_at"}.issubset(lease_cols):
            # WA-19 leaves liveness rows in their original stores.
            where = _room_where(
                "released_at IS NULL AND typeof(expires_at) IN ('integer', 'real')",
                room_filter.for_table(conn, "hosted_room_driver_leases", copied=False),
                _driver_lease_authority_where(conn, lease_cols),
            )
            for row in _query_rows(
                conn,
                f"SELECT expires_at FROM hosted_room_driver_leases{where} LIMIT 1000",
            ):
                exp = _optional_epoch(row.get("expires_at"))
                if exp is not None:
                    lease_expiries.append(exp)
    owed_revoke_count = _room_table_count(conn, "hosted_room_owed_revokes", room_filter)
    owed_revoke_held_count = 0
    if owed_revoke_count > 0 and "held" in _table_columns(conn, "hosted_room_owed_revokes"):
        where = _room_where(
            "COALESCE(held, 0) != 0", room_filter.for_table(conn, "hosted_room_owed_revokes")
        )
        owed_revoke_held_count = _count_rows(
            conn, f"SELECT COUNT(*) FROM hosted_room_owed_revokes{where}"
        )
    attachment_count = _room_table_count(conn, "hosted_room_attachments", room_filter)
    attachment_blob_bytes = 0
    if (
        not room_filter.imported_only
        and _table_exists(conn, "hosted_room_attachment_blobs")
        and "size" in _table_columns(conn, "hosted_room_attachment_blobs")
    ):
        attachment_blob_bytes = _count_rows(
            conn, "SELECT COALESCE(SUM(size), 0) FROM hosted_room_attachment_blobs"
        )
    replica_count = _room_table_count(conn, "hosted_room_replicas", room_filter)
    replica_lag_events = 0
    if replica_count > 0:
        cols = _table_columns(conn, "hosted_room_replicas")
        if {"last_seq", "latest_seq"}.issubset(cols):
            where = _room_where(room_filter.for_table(conn, "hosted_room_replicas"))
            replica_lag_events = _count_rows(
                conn,
                "SELECT COALESCE(SUM(CASE WHEN latest_seq > last_seq "
                f"THEN latest_seq - last_seq ELSE 0 END), 0) FROM hosted_room_replicas{where}",
            )
    work_records = {
        kind: count
        for kind in _WORK_RECORD_TYPES
        if (count := _room_table_count(conn, f"hosted_room_work_records_{kind}", room_filter))
    }
    return {
        "driver_task_status_counts": driver_tasks,
        "driver_lease_expiries": tuple(lease_expiries),
        "owed_revoke_count": owed_revoke_count,
        "owed_revoke_held_count": owed_revoke_held_count,
        "attachment_count": attachment_count,
        "attachment_blob_bytes": attachment_blob_bytes,
        "replica_count": replica_count,
        "replica_lag_events": replica_lag_events,
        "work_record_counts": work_records,
    }


def _handoff_room_selection(conn: sqlite3.Connection) -> str:
    """SQL selecting both completed and fenced WA-19 room IDs from the shared store."""
    queries: list[str] = []
    if _table_exists(conn, "hosted_room_gateway_handoffs"):
        queries.append("SELECT room_id FROM hosted_room_gateway_handoffs WHERE room_id IS NOT NULL")
    if _table_exists(conn, "hosted_rooms") and {"room_id", "authority_gateway_id"}.issubset(
        _table_columns(conn, "hosted_rooms")
    ):
        queries.append(
            "SELECT room_id FROM hosted_rooms "
            f"WHERE room_id IS NOT NULL AND {_FENCED_AUTHORITY_SQL}"
        )
    return " UNION ".join(queries)


def _read_handoff_room_ids(conn: sqlite3.Connection) -> frozenset[str]:
    sql = _handoff_room_selection(conn)
    return _bounded_handoff_ids(conn, sql) if sql else frozenset()


def _bounded_handoff_ids(conn: sqlite3.Connection, sql: str) -> frozenset[str]:
    rows = conn.execute(
        "SELECT CASE WHEN typeof(room_id) = 'text' AND length(CAST(room_id AS BLOB)) <= ? "
        f"THEN room_id END FROM ({sql}) LIMIT ?",
        (_ROOM_ID_BYTES_LIMIT, _HANDOFF_ROOM_ID_LIMIT + 1),
    ).fetchall()
    if len(rows) > _HANDOFF_ROOM_ID_LIMIT or any(row[0] is None for row in rows):
        raise RuntimeError("hosted room handoff IDs exceed the safe read limit")
    return frozenset(room_id for (room_id,) in rows)


def _read_pending_room_handoffs(conn: sqlite3.Connection) -> _PendingRoomHandoffs:
    columns = _table_columns(conn, "hosted_rooms")
    if not {"room_id", "authority_gateway_id"} <= columns:
        return _PendingRoomHandoffs()
    conditions = ["room_id IS NOT NULL", _FENCED_AUTHORITY_SQL]
    if "disbanded_at" in columns:
        conditions.append("disbanded_at IS NULL")
    if _table_exists(conn, "hosted_room_gateway_handoffs"):
        conditions.append(
            "NOT EXISTS (SELECT 1 FROM hosted_room_gateway_handoffs AS completed "
            "WHERE completed.room_id = hosted_rooms.room_id)"
        )
    room_ids = _bounded_handoff_ids(
        conn, "SELECT room_id FROM hosted_rooms" + _room_where(*conditions)
    )
    if not room_ids:
        return _PendingRoomHandoffs()
    candidates = json.dumps(sorted(room_ids))
    name_sql = (
        f"substr(room.name, 1, {MAX_HOSTED_ROOM_TEXT_CHARS})" if "name" in columns else "NULL"
    )
    room_labels = tuple(
        (
            room_id,
            HostedRoomSummary(
                room_id=_printable_capped(room_id, MAX_HOSTED_ROOM_TEXT_CHARS),
                name=_excerpt(name or "", MAX_HOSTED_ROOM_TEXT_CHARS),
            ),
        )
        for room_id, name in conn.execute(
            f"SELECT room.room_id, {name_sql} "
            "FROM json_each(?) AS pending JOIN hosted_rooms AS room "
            "ON room.room_id = pending.value ORDER BY room.room_id LIMIT ?",
            (candidates, _HANDOFF_ROOM_ID_LIMIT),
        )
    )
    lease_columns = _table_columns(conn, "hosted_room_driver_leases")
    if not {
        "room_id",
        "expires_at",
        "released_at",
    } <= lease_columns or _driver_lease_authority_where(conn, lease_columns):
        return _PendingRoomHandoffs(room_ids, room_labels=room_labels)
    # Legacy lease rows lack an authority stamp. Hide them while their room is fenced
    # and pending, then keep the original shared-store inventory once resolved.
    rows = conn.execute(
        "SELECT lease.room_id, lease.expires_at "
        "FROM json_each(?) AS pending JOIN hosted_room_driver_leases AS lease "
        "ON lease.room_id = pending.value "
        "WHERE lease.released_at IS NULL AND typeof(lease.expires_at) IN ('integer', 'real') "
        "LIMIT ?",
        (candidates, _HANDOFF_ROOM_ID_LIMIT + 1),
    ).fetchall()
    if len(rows) > _HANDOFF_ROOM_ID_LIMIT:
        raise RuntimeError("hosted room handoff leases exceed the safe read limit")
    return _PendingRoomHandoffs(
        room_ids, tuple((room_id, expiry) for room_id, expiry in rows), room_labels
    )


def _known_room_handoff_ids(conn: sqlite3.Connection, room_ids: frozenset[str]) -> frozenset[str]:
    """Check pending IDs against both current rooms and retired IDs at the target."""
    if not room_ids:
        return frozenset()
    candidates = json.dumps(sorted(room_ids))
    return frozenset(
        row[0]
        for table in ("hosted_rooms", "hosted_room_retired_ids")
        if "room_id" in _table_columns(conn, table)
        for row in conn.execute(
            "SELECT pending.value FROM json_each(?) AS pending "
            f"WHERE EXISTS (SELECT 1 FROM {table} AS known WHERE known.room_id = pending.value)",
            (candidates,),
        )
    )


def _read_standalone_room_ids(conn: sqlite3.Connection) -> frozenset[str] | None:
    """Return all standalone IDs or None when their projection cannot be bounded."""
    if not _table_exists(conn, "hosted_rooms"):
        return frozenset()
    handoffs = _handoff_room_selection(conn)
    where = _room_where(f"(room_id IS NULL OR room_id NOT IN ({handoffs}))" if handoffs else "")
    rows = conn.execute(
        "SELECT CASE WHEN typeof(room_id) = 'text' AND length(CAST(room_id AS BLOB)) <= ? "
        f"THEN room_id END FROM hosted_rooms{where} LIMIT ?",
        (_ROOM_ID_BYTES_LIMIT, _STANDALONE_ROOM_ID_LIMIT + 1),
    ).fetchall()
    if len(rows) > _STANDALONE_ROOM_ID_LIMIT or any(row[0] is None for row in rows):
        return None
    return frozenset(room_id for (room_id,) in rows)


def _room_fields(conn: sqlite3.Connection, *, excluded_where: str = "") -> dict[str, Any]:
    if not _table_exists(conn, "hosted_rooms"):
        return {}
    columns = _table_columns(conn, "hosted_rooms")
    selected = _select_columns(columns, _ROOM_COLUMNS)
    if "room_id" not in selected:
        # A hosted_rooms table without its primary key is not a table hermesd
        # can summarise. Raise rather than report an empty room list beside a
        # non-zero count: the source keeps its last-good value instead.
        raise RuntimeError("hosted_rooms has no room_id column")
    where_clause = f" WHERE {excluded_where}" if excluded_where else ""
    and_clause = f" AND {excluded_where}" if excluded_where else ""
    rows = _read_room_rows(conn, selected, where_clause)
    return {
        # Upstream's active-room predicate is `disbanded_at IS NULL`
        # (gateway/hosted_rooms.py:867). Guard against SQLite TEXT-in-numeric
        # ordering (`'' > 0` is true in SQLite) by checking typeof().
        "active_room_count": _count_rows(
            conn,
            "SELECT COUNT(*) FROM hosted_rooms "
            "WHERE NOT (typeof(disbanded_at) IN ('integer', 'real') AND disbanded_at > 0)"
            f"{and_clause}",
        ),
        "disbanded_room_count": _count_rows(
            conn,
            "SELECT COUNT(*) FROM hosted_rooms "
            "WHERE typeof(disbanded_at) IN ('integer', 'real') AND disbanded_at > 0"
            f"{and_clause}",
        ),
        "accounted_event_bytes": (
            _count_rows(
                conn, f"SELECT COALESCE(SUM(event_bytes), 0) FROM hosted_rooms{where_clause}"
            )
            if "event_bytes" in columns
            else 0
        ),
        "room_rows": tuple(rows[:MAX_HOSTED_ROOM_LIST]),
        "rooms_truncated": len(rows) > MAX_HOSTED_ROOM_LIST,
    }


def _read_room_rows(
    conn: sqlite3.Connection, columns: tuple[str, ...], where: str = ""
) -> list[dict[str, Any]]:
    rows = _query_rows(
        conn,
        f"SELECT {', '.join(columns)} FROM hosted_rooms{where} "
        "ORDER BY COALESCE(updated_at, 0) DESC, room_id ASC LIMIT ?",
        (MAX_HOSTED_ROOM_LIST + 1,),
    )
    for row in rows:
        row["room_id"] = _printable_capped(row.get("room_id"), MAX_HOSTED_ROOM_TEXT_CHARS)
        row["name"] = _excerpt(row.get("name") or "", MAX_HOSTED_ROOM_TEXT_CHARS)
        row["member_count"] = _member_count(row.pop("members_json", None))
        for column in ("authority_epoch", "next_seq", "event_bytes", "revision"):
            row[column] = _coerce_int(row.get(column))
        for column in ("created_at", "updated_at", "disbanded_at"):
            row[column] = _optional_epoch(row.get(column))
    return rows


def _room_summary(row: dict[str, Any], *, now: float) -> HostedRoomSummary:
    return HostedRoomSummary(
        room_id=row["room_id"],
        name=row["name"],
        member_count=row["member_count"],
        authority_epoch=row["authority_epoch"],
        next_seq=row["next_seq"],
        event_bytes=row["event_bytes"],
        revision=row["revision"],
        created_at_age_seconds=_age_seconds(row["created_at"], now),
        updated_at_age_seconds=_age_seconds(row["updated_at"], now),
        disbanded_at_age_seconds=_age_seconds(row["disbanded_at"], now),
    )


def _event_fields(
    conn: sqlite3.Connection,
    *,
    excluded_where: str = "",
) -> dict[str, Any]:
    if not _table_exists(conn, "hosted_room_events"):
        return {}
    placeholders = ", ".join("?" * len(KNOWN_HOSTED_ROOM_EVENT_KINDS))
    if excluded_where:
        event_count = _count_rows(
            conn,
            f"SELECT COUNT(*) FROM hosted_room_events WHERE {excluded_where}",
        )
        kind_counts = _count_by(
            conn,
            "SELECT kind, COUNT(*) FROM hosted_room_events "
            f"WHERE kind IN ({placeholders}) AND {excluded_where} GROUP BY kind",
            KNOWN_HOSTED_ROOM_EVENT_KINDS,
        )
        newest_epoch = _scalar_epoch(
            conn,
            f"SELECT MAX(created_at) FROM hosted_room_events WHERE {excluded_where}",
        )
    else:
        event_count = _table_count(conn, "hosted_room_events")
        kind_counts = _count_by(
            conn,
            "SELECT kind, COUNT(*) FROM hosted_room_events "
            f"WHERE kind IN ({placeholders}) GROUP BY kind",
            KNOWN_HOSTED_ROOM_EVENT_KINDS,
        )
        newest_epoch = _scalar_epoch(conn, "SELECT MAX(created_at) FROM hosted_room_events")
    return {
        "event_count": event_count,
        # Bounded to the closed vocabulary by the WHERE clause, so no unrecognized
        # string is ever selected. The complement is derived on the model.
        "event_kind_counts": kind_counts,
        "newest_event_epoch": newest_epoch,
    }


def _min_age(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _merge_hosted_rooms(
    primary: HostedRoomState | None,
    standalone: HostedRoomState | None,
) -> HostedRoomState:
    """Merge WA-19 gateway rooms (``state.db``) and standalone rooms (``shared-state.db``)."""
    if primary is None and standalone is None:
        return HostedRoomState()
    if primary is None:
        assert standalone is not None
        return standalone
    if standalone is None:
        return primary
    seen: dict[str, HostedRoomSummary] = {}
    for room in primary.rooms:
        seen[room.room_id] = room
    for room in standalone.rooms:
        seen.setdefault(room.room_id, room)
    merged_rooms = sorted(
        seen.values(),
        key=lambda r: (
            r.updated_at_age_seconds is None,
            r.updated_at_age_seconds if r.updated_at_age_seconds is not None else 0.0,
            r.room_id,
        ),
    )
    merged_kinds: dict[str, int] = dict(primary.event_kind_counts)
    for kind, count in standalone.event_kind_counts.items():
        merged_kinds[kind] = merged_kinds.get(kind, 0) + count
    merged_driver: dict[str, int] = dict(primary.driver_task_status_counts)
    for status, count in standalone.driver_task_status_counts.items():
        merged_driver[status] = merged_driver.get(status, 0) + count
    total_active = primary.active_room_count + standalone.active_room_count
    total_disbanded = primary.disbanded_room_count + standalone.disbanded_room_count
    return HostedRoomState(
        db_present=True,
        db_size_bytes=primary.db_size_bytes + standalone.db_size_bytes,
        active_room_count=total_active,
        disbanded_room_count=total_disbanded,
        rooms=merged_rooms[:MAX_HOSTED_ROOM_LIST],
        rooms_truncated=(
            primary.rooms_truncated
            or standalone.rooms_truncated
            or len(merged_rooms) > MAX_HOSTED_ROOM_LIST
        ),
        event_count=primary.event_count + standalone.event_count,
        event_kind_counts=merged_kinds,
        newest_event_age_seconds=_min_age(
            primary.newest_event_age_seconds, standalone.newest_event_age_seconds
        ),
        accounted_event_bytes=primary.accounted_event_bytes + standalone.accounted_event_bytes,
        retired_id_count=primary.retired_id_count + standalone.retired_id_count,
        newest_retired_id_age_seconds=_min_age(
            primary.newest_retired_id_age_seconds, standalone.newest_retired_id_age_seconds
        ),
        link_count=primary.link_count + standalone.link_count,
        remote_run_count=primary.remote_run_count + standalone.remote_run_count,
        newest_remote_run_age_seconds=_min_age(
            primary.newest_remote_run_age_seconds, standalone.newest_remote_run_age_seconds
        ),
        revoked_grant_count=primary.revoked_grant_count + standalone.revoked_grant_count,
        live_peer_reservation_count=(
            primary.live_peer_reservation_count + standalone.live_peer_reservation_count
        ),
        expired_peer_reservation_count=(
            primary.expired_peer_reservation_count + standalone.expired_peer_reservation_count
        ),
        revoked_peer_reservation_count=(
            primary.revoked_peer_reservation_count + standalone.revoked_peer_reservation_count
        ),
        driver_task_status_counts=merged_driver,
        driver_active_lease_count=(
            primary.driver_active_lease_count + standalone.driver_active_lease_count
        ),
        owed_revoke_count=primary.owed_revoke_count + standalone.owed_revoke_count,
        owed_revoke_held_count=primary.owed_revoke_held_count + standalone.owed_revoke_held_count,
        attachment_count=primary.attachment_count + standalone.attachment_count,
        attachment_blob_bytes=primary.attachment_blob_bytes + standalone.attachment_blob_bytes,
        replica_count=primary.replica_count + standalone.replica_count,
        replica_lag_events=primary.replica_lag_events + standalone.replica_lag_events,
        work_record_counts={
            kind: primary.work_record_counts.get(kind, 0)
            + standalone.work_record_counts.get(kind, 0)
            for kind in primary.work_record_counts.keys() | standalone.work_record_counts.keys()
        },
    )


def _side_table_fields(conn: sqlite3.Connection, *, room_filter: _RoomFilter) -> dict[str, Any]:
    """Counts for the four tables whose every non-key column is off-limits.

    ``hosted_room_links`` is the sharpest case: target_url may embed a
    credential, ``grant`` is one, and ``catalog_json`` is a tool listing. Only
    the row count is read. ``hosted_room_revoked_grants`` is counted for the
    same reason — its primary key *is* the scope key.
    """
    fields: dict[str, Any] = {
        "retired_id_count": _room_table_count(conn, "hosted_room_retired_ids", room_filter),
        "link_count": _room_table_count(conn, "hosted_room_links", room_filter),
        "remote_run_count": _room_table_count(conn, "hosted_room_remote_runs", room_filter),
        "revoked_grant_count": (
            0
            if room_filter.imported_only
            else _table_count_or_zero(conn, "hosted_room_revoked_grants")
        ),
    }
    if _table_exists(conn, "hosted_room_retired_ids"):
        where = _room_where(room_filter.for_table(conn, "hosted_room_retired_ids"))
        fields["newest_retired_id_epoch"] = _scalar_epoch(
            conn, f"SELECT MAX(retired_at) FROM hosted_room_retired_ids{where}"
        )
    if _table_exists(conn, "hosted_room_remote_runs"):
        where = _room_where(room_filter.for_table(conn, "hosted_room_remote_runs"))
        fields["newest_remote_run_epoch"] = _scalar_epoch(
            conn, f"SELECT MAX(updated_at) FROM hosted_room_remote_runs{where}"
        )
    return fields


def _peer_reservation_fields(
    conn: sqlite3.Connection, *, now: float, room_filter: _RoomFilter, retain_expiries: bool
) -> dict[str, Any]:
    """Retain bounded peer deadlines or fall back to exact counts at ``now``.

    ``expires_at``/``revoked_at`` are base-DDL columns with no upstream
    migration, so they are not gated on PRAGMA: a database missing one is not
    degraded to a false zero, it fails the source to its last-good value.
    Revoked wins over expired, so the three buckets partition the table and
    ``HostedRoomState.peer_reservation_count`` can be derived from them.
    """
    if not _table_exists(conn, "hosted_room_peer_reservations"):
        return {}
    scoped = room_filter.for_table(conn, "hosted_room_peer_reservations")
    base = "SELECT COUNT(*) FROM hosted_room_peer_reservations"
    revoked = "typeof(revoked_at) IN ('integer', 'real') AND revoked_at > 0"
    unrevoked = f"NOT ({revoked})"
    numeric = "typeof(expires_at) IN ('integer', 'real')"
    revoked_count = _count_rows(conn, base + _room_where(scoped, revoked))
    if retain_expiries:
        rows = conn.execute(
            "SELECT expires_at FROM hosted_room_peer_reservations"
            + _room_where(scoped, unrevoked, numeric)
            + " LIMIT ?",
            (_PEER_EXPIRY_ROW_LIMIT + 1,),
        ).fetchall()
        if len(rows) <= _PEER_EXPIRY_ROW_LIMIT:
            return {
                "revoked_peer_reservation_count": revoked_count,
                "non_revoked_peer_total": _count_rows(conn, base + _room_where(scoped, unrevoked)),
                "non_revoked_peer_expiries": tuple(row[0] for row in rows),
            }
    live = f"{numeric} AND expires_at > ?"
    return {
        "revoked_peer_reservation_count": revoked_count,
        "peer_counts_at_read": (
            _count_rows(conn, base + _room_where(scoped, unrevoked, live), (now,)),
            _count_rows(conn, base + _room_where(scoped, unrevoked, f"NOT ({live})"), (now,)),
        ),
    }


def _member_count(raw: object) -> int:
    """The *length* of ``members_json``; its contents never leave this function.

    Refuses the column outright past upstream's own byte ceiling rather than
    parsing a runaway blob, and returns 0 for anything that is not a JSON
    list/object — an unparseable member list is reported as "no members
    counted", never as a guess.
    """
    if not isinstance(raw, str) or not raw:
        return 0
    if len(raw.encode("utf-8", errors="replace")) > _MEMBERS_JSON_MAX_BYTES:
        return 0
    with contextlib.suppress(json.JSONDecodeError, ValueError, RecursionError):
        decoded = json.loads(raw)
        if isinstance(decoded, list | dict):
            return len(decoded)
    return 0
