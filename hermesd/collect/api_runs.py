"""Retained API run reservations, read from ``runs_idempotency.db``.

``gateway/platforms/api_server_run_idempotency.py:67`` resolves the store as
``get_hermes_home()/"runs_idempotency.db"``, so it is PROFILE-scoped — the
opposite of the ROOT-scoped ``shared-state.db`` the hosted-room reader uses.

**This table is a replay window, not an activity ledger.** ``reserve`` and
``lookup`` each call ``_prune_stale_terminal_locked`` (``:168-186``), which
deletes an aged row *only once its stored run status is terminal*
(``TERMINAL_STATUSES``, ``:17``), and long room runs push ``retention_until``
out (``extend_retention``, ``:205-214``; ``api_server_runs.py:56-61,222-232``).
Zero rows therefore says nothing about whether the API was used.

**The file may not be the store in use.** When it cannot be opened, upstream
logs "Run idempotency storage is unavailable; falling back to process memory,
so replay will not survive a restart" and connects ``":memory:"``, setting
``_db_path = None`` so ``durable`` is False (``:63-84``). That capability is
advertised only over HTTP (``api_server.py:2276``), never written to disk, so
hermesd cannot detect the fallback: an absent or stale file is reported as
absent or stale and nothing stronger.

**Content-free by construction.** ``fingerprint``, ``idempotency_key`` and
``scope`` are never selected — the tenant scope appears only as
``COUNT(DISTINCT scope)``. ``status_json`` holds "fingerprints and public run
status … never request bodies or credentials" per the class docstring
(``:52-55``), and hermesd parses it no further than one allowlisted status word.
"""

from __future__ import annotations

import math
import sqlite3
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from hermesd.collect.common import (
    _age_seconds,
    _coerce_int,
    _coerce_pid,
    _json_object_capped,
    _optional_epoch,
    _printable_capped,
)
from hermesd.collect.sqlite_util import (
    _count_rows,
    _query_rows,
    _scalar_epoch,
    _select_columns,
    _table_columns,
    _table_count,
    _table_exists,
)
from hermesd.collect.system import (
    _fingerprint_start_epoch,
    _observed_process_start_times,
    _worker_identity,
)
from hermesd.models import ApiRunReservation, ApiRunReservationsState, ApiRunStatus, WorkerIdentity

# Display cap on the reservation list. Every count beside it is a whole-table
# aggregate, so capping the list never changes a number.
MAX_API_RUN_LIST = 8
# Upstream run ids are short opaque strings; a longer value in an untrusted file
# is truncated rather than rendered.
MAX_API_RUN_TEXT_CHARS = 128
# status_json carries a fingerprint and public run status, so it is small. A row
# over this cap is not parsed at all and its status reads as unknown.
_STATUS_JSON_MAX_BYTES = 16 * 1024
_RETENTION_CACHE_LIMIT = 4096

# Selected by name and only when present: owner_pid, owner_started,
# retention_until and acknowledged_at were all added by _MIGRATIONS
# (api_server_run_idempotency.py:29-34), so a first-schema database lacks them.
# scope, idempotency_key and fingerprint are deliberately absent from this list.
_RUN_COLUMNS = (
    "run_id",
    "status_json",
    "owner_pid",
    "owner_started",
    "retention_until",
    "acknowledged_at",
    "created_at",
    "updated_at",
)

_RECOGNIZED_STATUSES = frozenset(
    status.value for status in ApiRunStatus if status is not ApiRunStatus.UNKNOWN
)


@dataclass(frozen=True, slots=True)
class _ReservationReadout:
    reservation: ApiRunReservation
    created_at: float | None
    updated_at: float | None
    retention_until: float | None
    owner_started: int

    def at(
        self,
        now: float,
        pid_exists: Callable[[int], bool],
        observed: Mapping[int, float],
    ) -> ApiRunReservation:
        owner = _worker_identity(
            self.reservation.owner_pid,
            _fingerprint_start_epoch(str(self.owner_started)) if self.owner_started else None,
            observed,
            pid_exists,
            legacy=not self.owner_started,
        )
        return self.reservation.model_copy(
            update={
                "created_at_age_seconds": _age_seconds(self.created_at, now),
                "updated_at_age_seconds": _age_seconds(self.updated_at, now),
                "retention_remaining_seconds": (
                    self.retention_until - now if self.retention_until is not None else None
                ),
                "owner_alive": owner in {WorkerIdentity.LIVE, WorkerIdentity.LEGACY},
            }
        )


@dataclass(frozen=True, slots=True)
class _ApiRunReadout:
    summary: ApiRunReservationsState
    reservations: tuple[_ReservationReadout, ...] = ()
    newest_epoch: float | None = None
    oldest_epoch: float | None = None
    retention_epochs: tuple[int | float, ...] | None = ()

    def at(
        self,
        now: float,
        pid_exists: Callable[[int], bool],
        process_start_times: Callable[[Sequence[int]], Mapping[int, float]],
        *,
        source_failed: bool = False,
    ) -> ApiRunReservationsState:
        pids = sorted(
            {
                item.reservation.owner_pid
                for item in self.reservations
                if item.owner_started and item.reservation.owner_pid
            }
        )
        observed = process_start_times(pids) if pids else {}
        return self.summary.model_copy(
            update={
                "reservations": [item.at(now, pid_exists, observed) for item in self.reservations],
                "retention_expired_count": (
                    bisect_right(self.retention_epochs, now)
                    if self.retention_epochs is not None
                    else self.summary.retention_expired_count
                ),
                "retention_expired_count_stale": source_failed and self.retention_epochs is None,
                "newest_age_seconds": _age_seconds(self.newest_epoch, now),
                "oldest_age_seconds": _age_seconds(self.oldest_epoch, now),
            }
        )


def _read_api_runs(
    conn: sqlite3.Connection,
    *,
    now: float,
    db_size_bytes: int,
    pid_exists: Callable[[int], bool],
) -> ApiRunReservationsState:
    return _read_api_run_readout(conn, now=now, db_size_bytes=db_size_bytes).at(
        now, pid_exists, _observed_process_start_times
    )


def _read_api_run_readout(
    conn: sqlite3.Connection, *, now: float, db_size_bytes: int
) -> _ApiRunReadout:
    """Read content-derived aggregates and sanitize the bounded reservation list."""
    if not _table_exists(conn, "run_idempotency"):
        return _ApiRunReadout(ApiRunReservationsState(db_present=True, db_size_bytes=db_size_bytes))
    columns = _table_columns(conn, "run_idempotency")
    has_fp = "fingerprint" in columns
    # Synthetic tombstones (fingerprint = 'closed', written by find_or_close in
    # v0.23) are counted separately and excluded from live reservation stats.
    # fingerprint is never selected out of SQL.
    live_where = " WHERE COALESCE(fingerprint, '') <> 'closed'" if has_fp else ""
    live_and = " AND COALESCE(fingerprint, '') <> 'closed'" if has_fp else ""
    closed_count = (
        _count_rows(conn, "SELECT COUNT(*) FROM run_idempotency WHERE fingerprint = 'closed'")
        if has_fp
        else 0
    )
    reservation_count = (
        _count_rows(conn, f"SELECT COUNT(*) FROM run_idempotency{live_where}")
        if has_fp
        else _table_count(conn, "run_idempotency")
    )
    rows = _reservation_rows(conn, columns, live_where=live_where)
    retention_epochs, expired_count = _retention_readout(conn, columns, live_and, now)
    summary = ApiRunReservationsState(
        db_present=True,
        db_size_bytes=db_size_bytes,
        reservation_count=reservation_count,
        closed_tombstone_count=closed_count,
        # The tenant scope is counted, never carried.
        scope_count=(
            _count_rows(conn, f"SELECT COUNT(DISTINCT scope) FROM run_idempotency{live_where}")
            if "scope" in columns
            else 0
        ),
        reservations_truncated=len(rows) > MAX_API_RUN_LIST,
        acknowledged_count=_gated_count(
            conn,
            columns,
            "acknowledged_at",
            f"SELECT COUNT(*) FROM run_idempotency WHERE COALESCE(acknowledged_at, 0) > 0{live_and}",
        ),
        owner_recorded_count=_gated_count(
            conn,
            columns,
            "owner_pid",
            f"SELECT COUNT(*) FROM run_idempotency WHERE COALESCE(owner_pid, 0) > 0{live_and}",
        ),
        retention_expired_count=expired_count,
    )
    return _ApiRunReadout(
        summary=summary,
        reservations=tuple(_reservation_readout(row) for row in rows[:MAX_API_RUN_LIST]),
        newest_epoch=_scalar_epoch(
            conn, f"SELECT MAX(updated_at) FROM run_idempotency{live_where}"
        ),
        oldest_epoch=_scalar_epoch(
            conn,
            "SELECT MIN(created_at) FROM run_idempotency "
            f"WHERE typeof(created_at) IN ('integer', 'real') AND created_at > 0{live_and}",
        ),
        retention_epochs=retention_epochs,
    )


def _retention_readout(
    conn: sqlite3.Connection, columns: frozenset[str], live_and: str, now: float
) -> tuple[tuple[int | float, ...] | None, int]:
    if "retention_until" not in columns:
        return (), 0
    selected = f"FROM run_idempotency WHERE COALESCE(retention_until, 0) > 0{live_and}"
    rows = conn.execute(
        "SELECT CASE WHEN typeof(retention_until) IN ('integer', 'real') THEN retention_until END "
        f"{selected} LIMIT ?",
        (_RETENTION_CACHE_LIMIT + 1,),
    ).fetchall()
    if len(rows) <= _RETENTION_CACHE_LIMIT:
        epochs: list[int | float] = []
        for (epoch,) in rows:
            if not isinstance(epoch, int | float):
                break
            if math.isfinite(epoch):
                epochs.append(epoch)
        else:
            return tuple(sorted(epochs)), 0
    # Legacy TEXT affinity and over-capacity stores keep the exact SQL
    # comparison. A caller must compute it again on the next refresh.
    return None, _count_rows(conn, f"SELECT COUNT(*) {selected} AND retention_until <= ?", (now,))


def _reservation_rows(
    conn: sqlite3.Connection, columns: frozenset[str], *, live_where: str = ""
) -> list[dict[str, Any]]:
    """The newest rows, one past the display cap so truncation is detectable."""
    selected = _select_columns(columns, _RUN_COLUMNS)
    if "run_id" not in selected:
        return []
    return _query_rows(
        conn,
        f"SELECT {', '.join(selected)} FROM run_idempotency{live_where} "
        "ORDER BY COALESCE(updated_at, 0) DESC, run_id ASC LIMIT ?",
        (MAX_API_RUN_LIST + 1,),
    )


def _reservation_readout(row: dict[str, Any]) -> _ReservationReadout:
    owner_started = max(0, _coerce_int(row.get("owner_started")))
    return _ReservationReadout(
        reservation=ApiRunReservation(
            run_id=_printable_capped(row.get("run_id"), MAX_API_RUN_TEXT_CHARS),
            status=_allowlisted_status(row.get("status_json")),
            acknowledged=_optional_epoch(row.get("acknowledged_at")) is not None,
            owner_pid=_coerce_pid(row.get("owner_pid")),
            owner_started_recorded=owner_started > 0,
        ),
        created_at=_optional_epoch(row.get("created_at")),
        updated_at=_optional_epoch(row.get("updated_at")),
        retention_until=_optional_epoch(row.get("retention_until")),
        owner_started=owner_started,
    )


def _allowlisted_status(raw: object) -> ApiRunStatus:
    """The one word taken out of ``status_json``.

    An unrecognized status is reported as ``UNKNOWN`` rather than dropped or
    guessed: the store outlives this enumeration, and silently hiding a row
    would understate what the gateway is holding.
    """
    data = _json_object_capped(raw, _STATUS_JSON_MAX_BYTES)
    if data is None:
        return ApiRunStatus.UNKNOWN
    status = data.get("status")
    if isinstance(status, str) and status in _RECOGNIZED_STATUSES:
        return ApiRunStatus(status)
    return ApiRunStatus.UNKNOWN


def _gated_count(
    conn: sqlite3.Connection,
    columns: frozenset[str],
    column: str,
    sql: str,
    params: tuple[Any, ...] = (),
) -> int:
    """A count over a column added by migration, 0 when the column is absent."""
    if column not in columns:
        return 0
    return _count_rows(conn, sql, params)
