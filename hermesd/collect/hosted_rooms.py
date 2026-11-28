"""Hosted-room coordination, read from the ROOT-scoped ``shared-state.db``.

``gateway/hosted_rooms.py:398-414`` (``default_db_path``) resolves the
hosted-room database to ``<root>/shared-state.db`` **even for a profile
gateway**, and its docstring is explicit about why: hosted-room coordination is
the only thing that module owns, and pointing profile gateways at the master
``state.db`` makes every profile process a long-lived writer on the session
store — the multi-writer corruption vector upstream pinned with its own test
(``tests/gateway/test_hosted_rooms.py:1344-1364``). So this reader is
``shared_path("shared-state.db")`` and never ``profile_path``, and never
``state.db``.

That last point is not hypothetical: the live ``~/.hermes/state.db`` still
carries ``hosted_rooms``, ``hosted_room_events`` and every sibling table with
zero rows and no DDL in ``hermes_state_common.py``. They are legacy leftovers,
and reading them would be reading a dead table.

**Content-free by construction.** The columns this module must never select are
``hosted_room_links.grant``/``catalog_json``/``target_url`` (a target URL may
embed credentials), ``hosted_room_events.payload_json``/``actor_json``,
``hosted_room_revoked_grants.scope_key``, and anything at all from the
``hosted_room_policy_transcript*`` tables, which are conversation content. What
does leave the file: counts, ``room_id``, ``name``, timestamps, epochs,
revisions, ``event_bytes``, the length of ``members_json`` (never its contents),
and a histogram over the closed ``kind`` vocabulary.

Every list here is bounded, every count is a whole-table aggregate, and read
errors propagate so the ``hosted_rooms`` source falls back to its last-good
value instead of reporting a false zero.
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


@dataclass(frozen=True, slots=True)
class _HostedRoomsRaw:
    """Raw WA-19 hosted-room rows and aggregates read from ``state.db`` once per change."""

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
    driver_task_status_counts: Mapping[str, int] = field(default_factory=dict)
    driver_lease_expiries: tuple[float, ...] = ()
    owed_revoke_count: int = 0
    owed_revoke_held_count: int = 0
    attachment_count: int = 0
    attachment_blob_bytes: int = 0
    replica_count: int = 0
    replica_lag_events: int = 0


def _has_hosted_room_data(conn: sqlite3.Connection) -> bool:
    """True when the database has any rows in ``hosted_rooms`` or ``hosted_room_events``."""
    if _table_exists(conn, "hosted_rooms") and _table_count(conn, "hosted_rooms") > 0:
        return True
    return (
        _table_exists(conn, "hosted_room_events") and _table_count(conn, "hosted_room_events") > 0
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
            raise RuntimeError("hosted_rooms has no room_id column")
        rows = _query_rows(
            conn,
            f"SELECT {', '.join(selected)} FROM hosted_rooms "
            "ORDER BY COALESCE(updated_at, 0) DESC, room_id ASC LIMIT ?",
            (MAX_HOSTED_ROOM_LIST + 1,),
        )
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
    raw: _HostedRoomsRaw, *, now: float, db_size_bytes: int
) -> HostedRoomState:
    """Materialize a ``HostedRoomState`` from cached ``state.db`` rows at ``now``."""
    live_peers = sum(1 for exp in raw.non_revoked_peer_expiries if exp > now)
    expired_peers = max(0, raw.non_revoked_peer_total - live_peers)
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
    )


def _read_hosted_rooms(
    conn: sqlite3.Connection,
    *,
    now: float,
    db_size_bytes: int,
    exclude_handoffs: bool = False,
) -> HostedRoomState:
    """Every hosted-room number hermesd is allowed to know, from one open."""
    excluded_where, excluded_ids = (
        _handoff_exclusion(conn) if exclude_handoffs else ("", frozenset())
    )
    return HostedRoomState(
        db_present=True,
        db_size_bytes=db_size_bytes,
        **_room_fields(conn, now=now, excluded_where=excluded_where),
        **_event_fields(conn, now=now, excluded_ids=excluded_ids),
        **_side_table_fields(conn, now=now),
        **_peer_reservation_fields(conn, now=now),
        **_deep_hosted_room_fields(conn, now=now),
    )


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


def _deep_hosted_room_raw_fields(conn: sqlite3.Connection) -> dict[str, Any]:
    """Content-free aggregates over v0.23 deep Hosted Rooms tables.

    Strictly never selects ``payload_json``, ``result_json``, ``grant``,
    ``target_url``, ``name``, or ``catalog_name``.
    """
    driver_tasks: dict[str, int] = {}
    if _table_exists(conn, "hosted_room_driver_tasks"):
        ph = ", ".join("?" * len(_DRIVER_TASK_STATUSES))
        driver_tasks = _count_by(
            conn,
            f"SELECT status, COUNT(*) FROM hosted_room_driver_tasks WHERE status IN ({ph}) GROUP BY status",
            _DRIVER_TASK_STATUSES,
        )
    lease_expiries: list[float] = []
    if _table_exists(conn, "hosted_room_driver_leases"):
        for row in _query_rows(
            conn,
            "SELECT expires_at FROM hosted_room_driver_leases "
            "WHERE released_at IS NULL AND typeof(expires_at) IN ('integer', 'real') LIMIT 1000",
        ):
            exp = _optional_epoch(row.get("expires_at"))
            if exp is not None:
                lease_expiries.append(exp)
    owed_revoke_count = _table_count_or_zero(conn, "hosted_room_owed_revokes")
    owed_revoke_held_count = 0
    if owed_revoke_count > 0 and "held" in _table_columns(conn, "hosted_room_owed_revokes"):
        owed_revoke_held_count = _count_rows(
            conn, "SELECT COUNT(*) FROM hosted_room_owed_revokes WHERE COALESCE(held, 0) != 0"
        )
    attachment_count = _table_count_or_zero(conn, "hosted_room_attachments")
    attachment_blob_bytes = 0
    if _table_exists(conn, "hosted_room_attachment_blobs"):
        attachment_blob_bytes = _count_rows(
            conn, "SELECT COALESCE(SUM(size), 0) FROM hosted_room_attachment_blobs"
        )
    replica_count = _table_count_or_zero(conn, "hosted_room_replicas")
    replica_lag_events = 0
    if replica_count > 0:
        cols = _table_columns(conn, "hosted_room_replicas")
        if {"last_seq", "latest_seq"}.issubset(cols):
            replica_lag_events = _count_rows(
                conn,
                "SELECT COALESCE(SUM(CASE WHEN latest_seq > last_seq "
                "THEN latest_seq - last_seq ELSE 0 END), 0) FROM hosted_room_replicas",
            )
    return {
        "driver_task_status_counts": driver_tasks,
        "driver_lease_expiries": tuple(lease_expiries),
        "owed_revoke_count": owed_revoke_count,
        "owed_revoke_held_count": owed_revoke_held_count,
        "attachment_count": attachment_count,
        "attachment_blob_bytes": attachment_blob_bytes,
        "replica_count": replica_count,
        "replica_lag_events": replica_lag_events,
    }


def _deep_hosted_room_fields(conn: sqlite3.Connection, *, now: float) -> dict[str, Any]:
    raw = _deep_hosted_room_raw_fields(conn)
    expiries = raw.pop("driver_lease_expiries")
    raw["driver_active_lease_count"] = sum(1 for exp in expiries if exp > now)
    return raw


def _handoff_exclusion(conn: sqlite3.Connection) -> tuple[str, frozenset[str]]:
    """Build SQL filter + excluded room IDs for WA-19 handed-off / fenced standalone rooms."""
    if not _table_exists(conn, "hosted_rooms"):
        return "", frozenset()
    columns = _table_columns(conn, "hosted_rooms")
    clauses: list[str] = []
    excluded_ids: set[str] = set()
    if _table_exists(conn, "hosted_room_gateway_handoffs"):
        clauses.append("room_id NOT IN (SELECT room_id FROM hosted_room_gateway_handoffs)")
        for row in _query_rows(conn, "SELECT room_id FROM hosted_room_gateway_handoffs"):
            rid = str(row.get("room_id") or "")
            if rid:
                excluded_ids.add(rid)
    if "authority_gateway_id" in columns:
        clauses.append("COALESCE(authority_gateway_id, '') NOT LIKE '%:gateway-store'")
        for row in _query_rows(
            conn,
            "SELECT room_id FROM hosted_rooms WHERE COALESCE(authority_gateway_id, '') LIKE '%:gateway-store'",
        ):
            rid = str(row.get("room_id") or "")
            if rid:
                excluded_ids.add(rid)
    return " AND ".join(clauses), frozenset(excluded_ids)


def _room_fields(
    conn: sqlite3.Connection, *, now: float, excluded_where: str = ""
) -> dict[str, Any]:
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
    rows = _query_rows(
        conn,
        f"SELECT {', '.join(selected)} FROM hosted_rooms{where_clause} "
        "ORDER BY COALESCE(updated_at, 0) DESC, room_id ASC LIMIT ?",
        (MAX_HOSTED_ROOM_LIST + 1,),
    )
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
        "rooms": [_room_summary(row, now=now) for row in rows[:MAX_HOSTED_ROOM_LIST]],
        "rooms_truncated": len(rows) > MAX_HOSTED_ROOM_LIST,
    }


def _room_summary(row: dict[str, Any], *, now: float) -> HostedRoomSummary:
    return HostedRoomSummary(
        room_id=_printable_capped(row.get("room_id"), MAX_HOSTED_ROOM_TEXT_CHARS),
        name=_excerpt(row.get("name") or "", MAX_HOSTED_ROOM_TEXT_CHARS),
        member_count=_member_count(row.get("members_json")),
        authority_epoch=_coerce_int(row.get("authority_epoch")),
        next_seq=_coerce_int(row.get("next_seq")),
        event_bytes=_coerce_int(row.get("event_bytes")),
        revision=_coerce_int(row.get("revision")),
        created_at_age_seconds=_age_seconds(_optional_epoch(row.get("created_at")), now),
        updated_at_age_seconds=_age_seconds(_optional_epoch(row.get("updated_at")), now),
        disbanded_at_age_seconds=_age_seconds(_optional_epoch(row.get("disbanded_at")), now),
    )


def _event_fields(
    conn: sqlite3.Connection,
    *,
    now: float,
    excluded_ids: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if not _table_exists(conn, "hosted_room_events"):
        return {}
    placeholders = ", ".join("?" * len(KNOWN_HOSTED_ROOM_EVENT_KINDS))
    if excluded_ids:
        sorted_ex = tuple(sorted(excluded_ids))
        ex_ph = ", ".join("?" * len(sorted_ex))
        event_count = _count_rows(
            conn,
            f"SELECT COUNT(*) FROM hosted_room_events WHERE room_id NOT IN ({ex_ph})",
            sorted_ex,
        )
        kind_counts = _count_by(
            conn,
            "SELECT kind, COUNT(*) FROM hosted_room_events "
            f"WHERE kind IN ({placeholders}) AND room_id NOT IN ({ex_ph}) GROUP BY kind",
            KNOWN_HOSTED_ROOM_EVENT_KINDS + sorted_ex,
        )
        cur = conn.execute(
            f"SELECT MAX(created_at) FROM hosted_room_events WHERE room_id NOT IN ({ex_ph})",
            sorted_ex,
        )
        row = cur.fetchone()
        newest_epoch = _optional_epoch(row[0]) if row is not None else None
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
        "newest_event_age_seconds": _age_seconds(newest_epoch, now),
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
    )


def _side_table_fields(conn: sqlite3.Connection, *, now: float) -> dict[str, Any]:
    """Counts for the four tables whose every non-key column is off-limits.

    ``hosted_room_links`` is the sharpest case: target_url may embed a
    credential, ``grant`` is one, and ``catalog_json`` is a tool listing. Only
    the row count is read. ``hosted_room_revoked_grants`` is counted for the
    same reason — its primary key *is* the scope key.
    """
    fields: dict[str, Any] = {
        "retired_id_count": _table_count_or_zero(conn, "hosted_room_retired_ids"),
        "link_count": _table_count_or_zero(conn, "hosted_room_links"),
        "remote_run_count": _table_count_or_zero(conn, "hosted_room_remote_runs"),
        "revoked_grant_count": _table_count_or_zero(conn, "hosted_room_revoked_grants"),
    }
    if _table_exists(conn, "hosted_room_retired_ids"):
        fields["newest_retired_id_age_seconds"] = _age_seconds(
            _scalar_epoch(conn, "SELECT MAX(retired_at) FROM hosted_room_retired_ids"), now
        )
    if _table_exists(conn, "hosted_room_remote_runs"):
        fields["newest_remote_run_age_seconds"] = _age_seconds(
            _scalar_epoch(conn, "SELECT MAX(updated_at) FROM hosted_room_remote_runs"), now
        )
    return fields


def _peer_reservation_fields(conn: sqlite3.Connection, *, now: float) -> dict[str, Any]:
    """Live vs expired vs revoked peer reservations.

    ``expires_at``/``revoked_at`` are base-DDL columns with no upstream
    migration, so they are not gated on PRAGMA: a database missing one is not
    degraded to a false zero, it fails the source to its last-good value.
    Revoked wins over expired, so the three buckets partition the table and
    ``HostedRoomState.peer_reservation_count`` can be derived from them.
    """
    if not _table_exists(conn, "hosted_room_peer_reservations"):
        return {}
    live = (
        "SELECT COUNT(*) FROM hosted_room_peer_reservations "
        "WHERE NOT (typeof(revoked_at) IN ('integer', 'real') AND revoked_at > 0) "
        "AND typeof(expires_at) IN ('integer', 'real') AND expires_at > ?"
    )
    expired = (
        "SELECT COUNT(*) FROM hosted_room_peer_reservations "
        "WHERE NOT (typeof(revoked_at) IN ('integer', 'real') AND revoked_at > 0) "
        "AND NOT (typeof(expires_at) IN ('integer', 'real') AND expires_at > ?)"
    )
    return {
        "live_peer_reservation_count": _count_rows(conn, live, (now,)),
        "expired_peer_reservation_count": _count_rows(conn, expired, (now,)),
        "revoked_peer_reservation_count": _count_rows(
            conn,
            "SELECT COUNT(*) FROM hosted_room_peer_reservations "
            "WHERE typeof(revoked_at) IN ('integer', 'real') AND revoked_at > 0",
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
