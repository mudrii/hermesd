from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from stat import S_ISREG
from typing import Any, TypeVar

from hermesd.collect.common import (
    _db_source_signature,
    _DbFileSignature,
    _DbSourceSignature,
    _exists_strict,
    _open_regular_file,
    _path_is_within,
    _read_db_source_signature,
    _resolve_path_or_oserror,
    _safe_child_path,
)
from hermesd.models import AUTHORITATIVE_COST_STATUSES

T = TypeVar("T")
_RECONNECT_ERROR_THRESHOLD = 3
_CONNECT_BACKOFF_READS = 2
# Caps the LIKE fallback result set. The scan itself is unbounded on a miss;
# this bounds what a pathological match can hand back to the UI.
_LIKE_SEARCH_LIMIT = 500
# Seconds sqlite3 waits on a locked database before raising. hermesd is a
# read-only viewer refreshing on a timer: fail fast and keep last-good data
# rather than stall the render loop behind a writer.
_SQLITE_TIMEOUT_SECONDS = 2
_MODEL_USAGE_ROW_LIMIT = 50
# SQL literal for the authoritative-cost classification, kept in sync with
# AUTHORITATIVE_COST_STATUSES (single source of truth in models.py).
_AUTHORITATIVE_COST_STATUS_SQL = ", ".join(
    f"'{status}'" for status in sorted(AUTHORITATIVE_COST_STATUSES)
)
# Window cutoffs are rounded down to this bucket so repeated reads inside the
# same bucket hit the cache instead of re-querying on every collector pass.
_MODEL_USAGE_CUTOFF_BUCKET_SECONDS = 60
# (window name, lookback seconds); None means "all time".
_MODEL_USAGE_WINDOWS: tuple[tuple[str, float | None], ...] = (
    ("all", None),
    ("24h", 86400.0),
    ("7d", 7 * 86400.0),
)


class HermesDB:
    def __init__(
        self, db_path: Path, allowed_root: Path | None = None, *, protected_home: Path | None = None
    ):
        self._path = db_path
        # Resolve the trust boundary once. Re-resolving it on open would let
        # a replaced profile directory move the boundary along with state.db.
        self._allowed_root: Path | None = None
        self._allowed_root_error: OSError | None = None
        if allowed_root is not None:
            try:
                self._allowed_root = _resolve_path_or_oserror(allowed_root)
            except OSError as exc:
                self._allowed_root_error = exc
        self._protected_home = protected_home or self._allowed_root or db_path.parent
        # Guards the SQLite connection lifecycle and serializes reads against
        # the cached last-good result/version state below.
        self._lock = threading.RLock()
        # Guards only the connection reference so interrupt() can snapshot it
        # without waiting for a long query holding _lock.
        self._connection_ref_lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._current_data_version: int | None = None
        self._cached_sessions: list[dict[str, Any]] = []
        self._cached_sessions_version: int | None = None
        self._cached_sessions_initialized = False
        self._cached_session_count = 0
        self._cached_session_count_version: int | None = None
        self._cached_session_count_initialized = False
        self._cached_tool_stats: list[dict[str, Any]] = []
        self._cached_tool_stats_version: int | None = None
        self._cached_tool_stats_initialized = False
        self._last_read_sessions_stale = False
        self._last_read_session_count_stale = False
        self._last_read_tool_stats_stale = False
        self._cached_model_usage: dict[str, list[dict[str, Any]]] = _empty_model_usage()
        self._cached_model_usage_key: tuple[int | None, tuple[float | None, ...]] | None = None
        self._cached_model_usage_initialized = False
        self._last_read_model_usage_stale = False
        self._model_usage_available: bool | None = None
        self._cached_message_search_query: str = ""
        self._cached_message_search_results: set[str] = set()
        self._cached_message_search_version: int | None = None
        self._cached_message_search_initialized = False
        self._last_message_search_stale = False
        self._uri = ""
        self._consecutive_errors = 0
        self._connect_backoff_reads = 0
        self._connected_signature: _DbSourceSignature | None = None
        self._messages_fts_supports_session_id: bool | None = None
        self._messages_fts_available: bool | None = None
        self._session_column_names: set[str] | None = None
        self._message_column_names: set[str] | None = None
        self._model_usage_column_names: set[str] | None = None
        self._snapshot_dir: tempfile.TemporaryDirectory[str] | None = None
        self._closed = False
        # An unreadable parent directory (chmod 000 home) makes the existence
        # check itself raise. Construction must not fail: the first read
        # retries the connect and surfaces the denial at the caller's
        # collection boundary as a failed source.
        with contextlib.suppress(OSError):
            self._connect()

    def _connect(self) -> None:
        if self._closed:
            return
        self._close_connection()
        # _exists_strict, not Path.exists(): on Python 3.14 an unreadable
        # parent directory would otherwise read as "no database" and blank the
        # session panel instead of failing the source.
        if not _exists_strict(self._path):
            self._connected_signature = None
            self._consecutive_errors = 0
            self._mark_cached_reads_stale()
            return
        try:
            # Capture the source signature BEFORE copying/opening so a write
            # racing the open cannot stamp the newer signature onto older data.
            source_signature = self._source_signature()
            db_path, immutable = self._open_target()
            uri = readonly_sqlite_uri(db_path, immutable=immutable)
            conn = sqlite3.connect(
                uri, uri=True, timeout=_SQLITE_TIMEOUT_SECONDS, check_same_thread=False
            )
            try:
                # Keep SQLite temp B-trees in memory so large sorts/window
                # queries never spill etilqs_* files into TMPDIR (~/.hermes).
                conn.execute("PRAGMA temp_store = MEMORY")
                # Opening SQLite is lazy: validate the schema before publishing
                # the handle, so unreadable snapshots enter the normal
                # stale-data/reconnect path immediately.
                conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
                raise
            self._uri = uri
            conn.row_factory = sqlite3.Row
            with self._connection_ref_lock:
                self._conn = conn
            self._current_data_version = None
            self._cached_sessions_version = None
            self._cached_session_count_version = None
            self._cached_tool_stats_version = None
            self._cached_message_search_version = None
            self._cached_model_usage_key = None
            self._model_usage_available = None
            self._consecutive_errors = 0
            self._connect_backoff_reads = 0
            self._connected_signature = source_signature
            self._messages_fts_supports_session_id = None
            self._messages_fts_available = None
            self._session_column_names = None
            self._message_column_names = None
            self._model_usage_column_names = None
        except (OSError, sqlite3.Error):
            self._close_connection()
            self._connected_signature = None
            self._consecutive_errors = 0
            self._connect_backoff_reads = _CONNECT_BACKOFF_READS
            self._mark_cached_reads_stale()
            # The db exists but cannot be opened at all. A fresh reader has no
            # initialized caches, so _mark_cached_reads_stale is a no-op there
            # and callers would read the empty cache as a legitimate zero
            # instead of a failed source; flag every read surface stale.
            self._last_read_sessions_stale = True
            self._last_read_session_count_stale = True
            self._last_read_tool_stats_stale = True
            self._last_message_search_stale = True
            self._last_read_model_usage_stale = True

    def _close_connection(self) -> None:
        with self._connection_ref_lock:
            conn = self._conn
            self._conn = None
        if conn:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        if self._snapshot_dir is not None:
            self._snapshot_dir.cleanup()
            self._snapshot_dir = None

    def _open_target(self) -> tuple[Path, bool]:
        """Select an immutable WAL-mode source or a private database snapshot.

        Returns the path to open and whether to open it ``immutable=1``.

        Even read-only WAL connections can reuse a writable shared-memory
        mapping held by another connection in this process. Always snapshot
        WAL databases so SQLite bookkeeping stays outside the Hermes home.
        The snapshot is reused until the source mtime changes.
        """
        if self._allowed_root_error is not None:
            raise self._allowed_root_error
        _assert_regular_sqlite_file(self._path)
        db_path = _resolve_path_or_oserror(self._path)
        if self._allowed_root is not None and not db_path.is_relative_to(self._allowed_root):
            raise OSError(f"Refusing to open database outside allowed root: {self._path}")
        wal_path = db_path.with_name(f"{db_path.name}-wal")
        if wal_path.is_symlink():
            raise OSError(f"Refusing to open database with unsafe SQLite WAL sidecar: {wal_path}")
        # _exists_strict, not Path.exists(): on Python 3.14 an unreadable -wal
        # would otherwise read as "no WAL" and silently route to immutable=1,
        # serving checkpoint-lagging data instead of failing the source.
        if not _exists_strict(wal_path) and _sqlite_header_is_wal(db_path):
            return db_path, True
        snapshot_dir, snapshot_db = snapshot_wal_database(
            db_path, prefix="hermesd-state-", protected_home=self._protected_home
        )
        self._snapshot_dir = snapshot_dir
        return snapshot_db, False

    def _source_signature(self) -> _DbSourceSignature | None:
        return _db_source_signature(self._path)

    def _source_changed(self) -> bool:
        current = self._source_signature()
        return current is None or current != self._connected_signature

    def _mark_cached_reads_stale(self) -> None:
        if self._cached_sessions_initialized:
            self._last_read_sessions_stale = True
        if self._cached_session_count_initialized:
            self._last_read_session_count_stale = True
        if self._cached_tool_stats_initialized:
            self._last_read_tool_stats_stale = True
        if self._cached_message_search_initialized:
            self._last_message_search_stale = True
        if self._cached_model_usage_initialized:
            self._last_read_model_usage_stale = True

    def _ensure_connection(self) -> sqlite3.Connection | None:
        if self._closed:
            return None
        if self._conn and self._source_changed():
            self._connect()
        if self._conn:
            return self._conn
        if self._connect_backoff_reads > 0:
            self._connect_backoff_reads -= 1
            return None
        self._connect()
        return self._conn

    def _current_version(self) -> int | None:
        if not self._conn:
            return None
        try:
            cur = self._conn.execute("PRAGMA data_version")
            row = cur.fetchone()
            if row is None:
                return self._current_data_version
            version = int(row[0])
            if version == self._current_data_version:
                return self._current_data_version
            self._current_data_version = version
            return version
        except sqlite3.Error:
            return None

    def read_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            self._cached_sessions = self._read_cached(
                cached_value=self._cached_sessions,
                get_cached_version=lambda: self._cached_sessions_version,
                set_cached_version=lambda version: setattr(
                    self,
                    "_cached_sessions_version",
                    version,
                ),
                set_stale=lambda stale: setattr(self, "_last_read_sessions_stale", stale),
                mark_initialized=lambda: setattr(self, "_cached_sessions_initialized", True),
                reader=self._read_all_sessions,
            )
            return self._cached_sessions

    # The last_read_*_stale properties below are advisory flags (the UI only
    # uses them to annotate possibly-stale data). They are read outside the
    # collector's critical sections, so snapshot them under the lock to keep
    # cross-thread reads formally synchronized rather than relying on CPython
    # attribute-load atomicity.
    @property
    def last_read_sessions_stale(self) -> bool:
        with self._lock:
            return self._last_read_sessions_stale

    @property
    def last_read_session_count_stale(self) -> bool:
        with self._lock:
            return self._last_read_session_count_stale

    @property
    def last_read_tool_stats_stale(self) -> bool:
        with self._lock:
            return self._last_read_tool_stats_stale

    @property
    def last_message_search_stale(self) -> bool:
        with self._lock:
            return self._last_message_search_stale

    def _read_all_sessions(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        select_cols = list(self._session_columns(conn))
        session_cols = self._session_column_set(conn)
        has_cache_clock = "prompt_cache_clock" in session_cols
        # Extract just the fields consumers need without reading the private JSON document.
        if "model_config" in session_cols:
            # Ordinary text without the key or escapes cannot contain the JSON
            # path. Escaped keys and BLOB inputs still go through SQLite JSON.
            select_cols.append(
                "CASE WHEN model_config IS NULL THEN 0 "
                "WHEN typeof(model_config) = 'text' AND instr(model_config, 'yolo_mode') = 0 "
                "AND instr(model_config, char(92)) = 0 THEN 0 "
                "WHEN json_valid(model_config) "
                "THEN COALESCE(json_extract(model_config, '$.yolo_mode') = 1, 0) "
                "ELSE 0 END AS yolo_mode"
            )
            if has_cache_clock:
                select_cols.extend(
                    f"CASE WHEN prompt_cache_clock IS NOT NULL AND json_valid(model_config) "
                    f"THEN json_extract(model_config, '$.{key}') END AS cache_route_{key}"
                    for key in ("provider", "base_url")
                )
        if has_cache_clock and {"session_id", "active", "compacted"} <= self._message_columns(conn):
            # Agent's durable generation is the count of messages archived by compaction.
            select_cols.append(
                "CASE WHEN prompt_cache_clock IS NOT NULL THEN "
                "(SELECT COUNT(*) FROM messages m "
                "WHERE m.session_id = sessions.id AND m.active = 0 AND m.compacted = 1) "
                "END AS cache_generation"
            )
        columns = ", ".join(select_cols)
        # last_activity_at only exists on newer hermes-agent schemas; older
        # databases must keep the original started_at ordering.
        order_by = (
            "COALESCE(last_activity_at, started_at)"
            if "last_activity_at" in session_cols
            else "started_at"
        )
        where = self._hidden_session_filter(conn)
        cur = conn.execute(f"SELECT {columns} FROM sessions{where} ORDER BY {order_by} DESC")
        rows = [dict(row) for row in cur.fetchall()]
        if has_cache_clock:
            # The sessions reader imports SQLite helpers that depend on this module.
            from hermesd.collect.sessions import _parse_prompt_cache_clock

            for row in rows:
                clock = row.pop("prompt_cache_clock", None)
                if clock is not None:
                    row["prompt_cache_fields"] = _parse_prompt_cache_clock(clock, session=row)
                # Only the redacted projection survives in the cached session rows.
                row.pop("cache_route_provider", None)
                row.pop("cache_route_base_url", None)
                row.pop("cache_generation", None)
        return rows

    def _hidden_session_filter(self, conn: sqlite3.Connection) -> str:
        """Return the WHERE clause hiding soft-deleted sessions, or '' on old schemas."""
        if "hidden" not in self._session_column_set(conn):
            return ""
        return " WHERE COALESCE(hidden, 0) = 0"

    def _session_column_set(self, conn: sqlite3.Connection) -> set[str]:
        if self._session_column_names is None:
            cur = conn.execute("PRAGMA table_info(sessions)")
            self._session_column_names = {str(row["name"]) for row in cur.fetchall()}
        return self._session_column_names

    def _session_columns(self, conn: sqlite3.Connection) -> list[str]:
        wanted_columns = [
            "id",
            "source",
            "created_source",
            "model",
            "parent_session_id",
            "started_at",
            "ended_at",
            "message_count",
            "tool_call_count",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "reasoning_tokens",
            "billing_provider",
            "billing_base_url",
            "billing_mode",
            "end_reason",
            "estimated_cost_usd",
            "cost_status",
            "pricing_version",
            "title",
            "api_call_count",
            "cwd",
            "rewind_count",
            "archived",
            "auto_archived",
            "handoff_state",
            "handoff_platform",
            "handoff_error",
            # hermes-agent 0.21 columns; absent on older databases.
            "git_branch",
            "chat_type",
            "display_name",
            "title_source",
            "profile_name",
            "pinned",
            "last_activity_at",
            "last_activity_description",
            "actual_cost_usd",
            "cost_source",
            # Rotation-stable gateway chat key; the session-hygiene join reads
            # it. See Agent v0.23.5, persistence/sqlite/_schema_ddl.py:133.
            "session_key",
            # Durable anti-thrash fields from Agent v0.23.5
            # persistence/sqlite/_schema_ddl.py:176-181.
            "compression_failure_cooldown_until",
            "compression_failure_error",
            "compression_fallback_streak",
            "compression_ineffective_count",
            "compression_overload_streak",
            "compression_recovery_deadline",
            # Analytics columns from Agent v0.23.5
            # persistence/sqlite/_schema_ddl.py:157,183.
            "git_repo_root",
            "transport_profile",
            "prompt_cache_clock",
        ]
        available = self._session_column_set(conn)
        return [column for column in wanted_columns if column in available]

    @property
    def last_read_model_usage_stale(self) -> bool:
        with self._lock:
            return self._last_read_model_usage_stale

    def read_model_usage(self, now: float) -> dict[str, list[dict[str, Any]]]:
        """Aggregated `session_model_usage` rows for the all-time, 24h and 7d windows.

        Returns empty windows when the table is absent. A table without
        last_seen yields only the all-time window. SQLite errors keep the
        last-good result.
        """
        with self._lock:
            cutoffs = _model_usage_cutoffs(now)
            conn = self._ensure_connection()
            if conn is None:
                return self._cached_model_usage
            version = self._current_version()
            cache_key = (version, cutoffs)
            if version is not None and self._cached_model_usage_key == cache_key:
                self._last_read_model_usage_stale = False
                return self._cached_model_usage
            try:
                usage = self._read_model_usage(conn, cutoffs)
            except sqlite3.Error:
                self._last_read_model_usage_stale = True
                self._record_read_error()
                return self._cached_model_usage
            self._cached_model_usage = usage
            self._cached_model_usage_key = cache_key
            self._cached_model_usage_initialized = True
            self._consecutive_errors = 0
            self._last_read_model_usage_stale = False
            return usage

    def _read_model_usage(
        self,
        conn: sqlite3.Connection,
        cutoffs: tuple[float | None, ...],
    ) -> dict[str, list[dict[str, Any]]]:
        if not self._model_usage_table_present(conn):
            return _empty_model_usage()
        columns = self._model_usage_columns(conn)
        if "model" not in columns:
            return _empty_model_usage()
        if "last_seen" not in columns:
            return {"all": self._aggregate_model_usage(conn, None)}
        return {
            window[0]: self._aggregate_model_usage(conn, cutoff)
            for window, cutoff in zip(_MODEL_USAGE_WINDOWS, cutoffs, strict=True)
        }

    def _model_usage_table_present(self, conn: sqlite3.Connection) -> bool:
        if self._model_usage_available is None:
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='session_model_usage'"
            )
            self._model_usage_available = cur.fetchone() is not None
        return self._model_usage_available

    def _model_usage_columns(self, conn: sqlite3.Connection) -> set[str]:
        if self._model_usage_column_names is None:
            cur = conn.execute("PRAGMA table_info(session_model_usage)")
            self._model_usage_column_names = {str(row["name"]) for row in cur.fetchall()}
        return self._model_usage_column_names

    def _aggregate_model_usage(
        self,
        conn: sqlite3.Connection,
        cutoff: float | None,
    ) -> list[dict[str, Any]]:
        cols = self._model_usage_columns(conn)
        has_last_seen = "last_seen" in cols
        where_clause = "" if cutoff is None else "WHERE last_seen >= ? "
        parameters: tuple[Any, ...] = () if cutoff is None else (cutoff,)
        provider_col = "billing_provider" if "billing_provider" in cols else "''"
        task_col = "task" if "task" in cols else "''"
        api_calls_col = "api_call_count" if "api_call_count" in cols else "0"
        input_col = "input_tokens" if "input_tokens" in cols else "0"
        output_col = "output_tokens" if "output_tokens" in cols else "0"
        cache_read_col = "cache_read_tokens" if "cache_read_tokens" in cols else "0"
        cache_write_col = "cache_write_tokens" if "cache_write_tokens" in cols else "0"
        reasoning_col = "reasoning_tokens" if "reasoning_tokens" in cols else "0"
        est_col = "estimated_cost_usd" if "estimated_cost_usd" in cols else "0"
        actual_col = "actual_cost_usd" if "actual_cost_usd" in cols else "0"
        status_col = "cost_status" if "cost_status" in cols else "''"
        last_seen_expr = "MAX(last_seen)" if has_last_seen else "0"
        # Window functions run over all groups before LIMIT. The two ranks
        # count distinct models even when providers or tasks split their rows.
        window_totals = (
            "DENSE_RANK() OVER (ORDER BY COALESCE(model, '') ASC) "
            "+ DENSE_RANK() OVER (ORDER BY COALESCE(model, '') DESC) - 1 AS window_model_count, "
            f"TOTAL(COALESCE(SUM({input_col}), 0) + COALESCE(SUM({output_col}), 0)) "
            "OVER () AS window_token_count, "
            if cutoff is not None
            else ""
        )
        cur = conn.execute(
            f"SELECT model, {provider_col} AS provider, {task_col} AS task, "
            f"SUM({api_calls_col}) AS api_calls, "
            f"SUM({input_col}) AS input_tokens, "
            f"SUM({output_col}) AS output_tokens, "
            f"SUM({cache_read_col}) AS cache_read_tokens, "
            f"SUM({cache_write_col}) AS cache_write_tokens, "
            f"SUM({reasoning_col}) AS reasoning_tokens, "
            f"SUM({est_col}) AS estimated_cost_usd, "
            f"SUM({actual_col}) AS actual_cost_usd, "
            # Per-row cost split: a row with a provider-billed cost, or an
            # authoritative zero/known one (reported/exact/included), counts
            # toward the reported side; every other row toward the estimated
            # side. A billed row's own estimate is never double-counted.
            # NULL comparisons evaluate falsy, so NULL actual/cost_status rows
            # land on the estimated side.
            f"SUM(CASE WHEN {actual_col} > 0 THEN {actual_col} "
            f"WHEN {status_col} IN ({_AUTHORITATIVE_COST_STATUS_SQL}) "
            f"THEN COALESCE({actual_col}, {est_col}, 0) "
            f"ELSE 0 END) AS reported_cost_usd, "
            f"SUM(CASE WHEN {actual_col} > 0 "
            f"OR {status_col} IN ({_AUTHORITATIVE_COST_STATUS_SQL}) "
            f"THEN 0 ELSE COALESCE({est_col}, 0) END) AS estimated_only_cost_usd, "
            f"SUM(CASE WHEN {actual_col} > 0 "
            f"OR {status_col} IN ({_AUTHORITATIVE_COST_STATUS_SQL}) "
            f"THEN 1 ELSE 0 END) AS reported_row_count, "
            "COUNT(*) AS row_count, "
            f"{window_totals}"
            f"{last_seen_expr} AS last_seen "
            f"FROM session_model_usage {where_clause}"
            f"GROUP BY model, {provider_col}, {task_col} "
            f"ORDER BY COALESCE(SUM({input_col}), 0) + COALESCE(SUM({output_col}), 0) "
            f"+ COALESCE(SUM({cache_read_col}), 0) + COALESCE(SUM({cache_write_col}), 0) "
            f"+ COALESCE(SUM({reasoning_col}), 0) DESC, model ASC "
            f"LIMIT {_MODEL_USAGE_ROW_LIMIT}",
            parameters,
        )
        return [dict(row) for row in cur.fetchall()]

    def read_session_count(self) -> int:
        with self._lock:
            self._cached_session_count = self._read_cached(
                cached_value=self._cached_session_count,
                get_cached_version=lambda: self._cached_session_count_version,
                set_cached_version=lambda version: setattr(
                    self,
                    "_cached_session_count_version",
                    version,
                ),
                set_stale=lambda stale: setattr(self, "_last_read_session_count_stale", stale),
                mark_initialized=lambda: setattr(
                    self,
                    "_cached_session_count_initialized",
                    True,
                ),
                reader=self._read_session_count,
            )
            return self._cached_session_count

    def _read_session_count(self, conn: sqlite3.Connection) -> int:
        # Must agree with read_sessions: hidden rows are not shown, so not counted.
        cur = conn.execute(f"SELECT COUNT(*) FROM sessions{self._hidden_session_filter(conn)}")
        row = cur.fetchone()
        return int(row[0]) if row is not None else 0

    def read_tool_stats(self) -> list[dict[str, Any]]:
        with self._lock:
            self._cached_tool_stats = self._read_cached(
                cached_value=self._cached_tool_stats,
                get_cached_version=lambda: self._cached_tool_stats_version,
                set_cached_version=lambda version: setattr(
                    self,
                    "_cached_tool_stats_version",
                    version,
                ),
                set_stale=lambda stale: setattr(self, "_last_read_tool_stats_stale", stale),
                mark_initialized=lambda: setattr(self, "_cached_tool_stats_initialized", True),
                reader=self._read_tool_stats,
            )
            return self._cached_tool_stats

    def _read_tool_stats(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        # messages.active exists only on newer hermes-agent schemas; 0 marks a
        # message compacted out of the live transcript, which must not be counted.
        active_filter = (
            " AND COALESCE(active, 1) = 1" if self._filters_inactive_messages(conn) else ""
        )
        cur = conn.execute(
            "SELECT tool_name, COUNT(*) as call_count "
            f"FROM messages WHERE tool_name IS NOT NULL{active_filter} "
            "GROUP BY tool_name ORDER BY call_count DESC"
        )
        return [dict(row) for row in cur.fetchall()]

    def _message_columns(self, conn: sqlite3.Connection) -> set[str]:
        if self._message_column_names is None:
            cur = conn.execute("PRAGMA table_info(messages)")
            self._message_column_names = {str(row["name"]) for row in cur.fetchall()}
        return self._message_column_names

    def search_session_ids_by_message(self, query: str) -> set[str]:
        normalized = query.strip()
        if not normalized:
            return set()
        with self._lock:
            conn = self._ensure_connection()
            if conn is None:
                if self._cached_message_search_query == normalized:
                    return self._cached_message_search_results
                return set()
            version = self._current_version()
            if (
                version is not None
                and self._cached_message_search_version == version
                and self._cached_message_search_query == normalized
            ):
                self._last_message_search_stale = False
                return self._cached_message_search_results
            try:
                session_ids: set[str] = set()
                if self._messages_fts_enabled(conn):
                    try:
                        session_ids = self._search_session_ids_by_fts(conn, normalized)
                    except sqlite3.Error as exc:
                        # Interrupts clear SQLite's interrupt flag; propagate
                        # immediately instead of launching a full LIKE scan.
                        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                            raise
                # Token matches do not cover substrings inside other sessions' tokens.
                session_ids.update(self._search_session_ids_by_like(conn, normalized))
                self._cached_message_search_query = normalized
                self._cached_message_search_results = session_ids
                self._cached_message_search_initialized = True
                if version is not None:
                    self._cached_message_search_version = version
                self._consecutive_errors = 0
                self._last_message_search_stale = False
            except sqlite3.Error:
                self._last_message_search_stale = self._cached_message_search_initialized
                self._record_read_error()
                if self._cached_message_search_query != normalized:
                    return set()
            return self._cached_message_search_results

    def run_readout(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run `fn` against the shared read-only connection, reconnecting if needed.

        Callers that need extra tables out of the same database reuse this
        instead of opening a second connection every tick. ``sqlite3.Error``
        propagates on purpose: the calling source treats it as a failure and
        keeps its last-good data.
        """
        with self._lock:
            conn = self._ensure_connection()
            if conn is None:
                raise sqlite3.OperationalError(f"database unavailable: {self._path}")
            try:
                result = fn(conn)
            except sqlite3.Error:
                self._record_read_error()
                raise
            self._consecutive_errors = 0
            return result

    def _read_cached(
        self,
        *,
        cached_value: T,
        get_cached_version: Callable[[], int | None],
        set_cached_version: Callable[[int], None],
        set_stale: Callable[[bool], None],
        mark_initialized: Callable[[], None],
        reader: Callable[[sqlite3.Connection], T],
    ) -> T:
        conn = self._ensure_connection()
        if conn is None:
            return cached_value
        version = self._current_version()
        if version is not None and get_cached_version() == version:
            set_stale(False)
            return cached_value
        try:
            value = reader(conn)
        except sqlite3.Error:
            set_stale(True)
            self._record_read_error()
            return cached_value
        if version is not None:
            set_cached_version(version)
        self._consecutive_errors = 0
        set_stale(False)
        mark_initialized()
        return value

    def _record_read_error(self) -> None:
        self._consecutive_errors += 1
        if self._consecutive_errors >= _RECONNECT_ERROR_THRESHOLD:
            self._connect()
            if self._conn is None:
                self._consecutive_errors = 0

    def _messages_fts_enabled(self, conn: sqlite3.Connection) -> bool:
        if self._messages_fts_available is not None:
            return self._messages_fts_available
        try:
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='messages_fts'"
            )
            self._messages_fts_available = cur.fetchone() is not None
        except sqlite3.Error:
            self._messages_fts_available = False
        return self._messages_fts_available

    def _search_session_ids_by_fts(self, conn: sqlite3.Connection, query: str) -> set[str]:
        fts_query = _quote_fts_query(query)
        if self._messages_fts_supports_session_id is None:
            cur = conn.execute("PRAGMA table_info(messages_fts)")
            columns = {str(row[1]) for row in cur.fetchall()}
            self._messages_fts_supports_session_id = "session_id" in columns
        active_only = self._filters_inactive_messages(conn)
        if self._messages_fts_supports_session_id and not active_only:
            sql = "SELECT DISTINCT session_id FROM messages_fts WHERE messages_fts MATCH ?"
        else:
            # Joining messages on rowid is required to read session_id when the
            # FTS table lacks it, and to apply the active filter when it has it.
            active_filter = " AND COALESCE(messages.active, 1) = 1" if active_only else ""
            sql = (
                "SELECT DISTINCT messages.session_id "
                "FROM messages_fts "
                "JOIN messages ON messages.id = messages_fts.rowid "
                f"WHERE messages_fts MATCH ?{active_filter}"
            )
        cur = conn.execute(sql, (fts_query,))
        return {str(row[0]) for row in cur.fetchall() if row[0]}

    def _filters_inactive_messages(self, conn: sqlite3.Connection) -> bool:
        """True when messages.active exists, marking rows compacted out of the transcript."""
        return "active" in self._message_columns(conn)

    def _search_session_ids_by_like(self, conn: sqlite3.Connection, query: str) -> set[str]:
        pattern = f"%{_escape_like_pattern(query.lower())}%"
        columns = self._message_columns(conn)
        matches = [
            f"LOWER(COALESCE({column}, '')) LIKE ? ESCAPE '\\'"
            for column in ("content", "tool_name")
            if column in columns
        ]
        if not matches or "session_id" not in columns:
            return set()
        active_filter = " AND COALESCE(active, 1) = 1" if "active" in columns else ""
        cur = conn.execute(
            "SELECT DISTINCT session_id "
            "FROM messages "
            f"WHERE ({' OR '.join(matches)})"
            f"{active_filter} "
            "LIMIT ?",
            (*([pattern] * len(matches)), _LIKE_SEARCH_LIMIT),
        )
        return {str(row[0]) for row in cur.fetchall() if row[0]}

    def interrupt(self) -> None:
        """Abort any in-flight query on the connection (safe to call cross-thread)."""
        with self._connection_ref_lock:
            conn = self._conn
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.interrupt()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._close_connection()


def _empty_model_usage() -> dict[str, list[dict[str, Any]]]:
    return {window[0]: [] for window in _MODEL_USAGE_WINDOWS}


def _model_usage_cutoffs(now: float) -> tuple[float | None, ...]:
    bucket = (now // _MODEL_USAGE_CUTOFF_BUCKET_SECONDS) * _MODEL_USAGE_CUTOFF_BUCKET_SECONDS
    return tuple(None if span is None else bucket - span for _, span in _MODEL_USAGE_WINDOWS)


def _escape_like_pattern(query: str) -> str:
    return query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _sqlite_header_is_wal(path: Path) -> bool:
    with _open_regular_file(path) as handle:
        header = handle.read(20)
    return header.startswith(b"SQLite format 3\x00") and header[18:20] == b"\x02\x02"


def readonly_sqlite_uri(path: Path, *, immutable: bool) -> str:
    """Use an immutable open for sidecar-free WAL sources and read-only for private copies."""
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    return f"{path.resolve().as_uri()}{suffix}"


# Copy attempts before a snapshot of a database that keeps changing is refused.
_SNAPSHOT_ATTEMPTS = 2


def _snapshot_stability_key(db_path: Path) -> tuple[_DbFileSignature, tuple[int, int] | None]:
    main, wal, _journal = _read_db_source_signature(db_path)
    return main, (wal[0], wal[1]) if wal is not None else None


def _assert_regular_sqlite_file(path: Path) -> None:
    """Reject symlinks, FIFOs, directories, and devices before sqlite3.connect."""
    st = os.lstat(path)
    if not S_ISREG(st.st_mode):
        raise OSError(f"Refusing to open non-regular SQLite database: {path}")


def _copy_regular_file(src: Path, dst: Path) -> None:
    """Copy a non-symlink regular file without blocking on FIFOs or preserving 0444 mode."""
    with _open_regular_file(src) as reader, dst.open("wb") as writer:
        shutil.copyfileobj(reader, writer)


def _assert_no_active_rollback_journal(db_path: Path) -> None:
    journal = db_path.with_name(f"{db_path.name}-journal")
    try:
        with _open_regular_file(journal) as handle:
            first_byte = handle.read(1)
    except FileNotFoundError:
        return
    # SQLite invalidates retained PERSIST journals by zeroing the header.
    if first_byte not in (b"", b"\x00"):
        raise OSError(f"SQLite rollback journal is active: {db_path}")


def _snapshot_temp_parent(protected_home: Path) -> Path:
    # gettempdir() probes candidates by creating a file. Validate each path
    # before passing it explicitly to TemporaryDirectory.
    for candidate in (
        tempfile.tempdir,
        os.getenv("TMPDIR"),
        os.getenv("TEMP"),
        os.getenv("TMP"),
        "/tmp",
        "/var/tmp",
    ):
        if candidate:
            try:
                directory = Path(os.fsdecode(candidate)).resolve()
                if (
                    not _path_is_within(directory, protected_home)
                    and directory.is_dir()
                    and os.access(directory, os.W_OK | os.X_OK)
                ):
                    return directory
            except (OSError, RuntimeError):
                continue
    raise OSError("No writable SQLite snapshot directory outside the Hermes home")


def snapshot_wal_database(
    db_path: Path, *, prefix: str, protected_home: Path | None = None
) -> tuple[tempfile.TemporaryDirectory[str], Path]:
    """Copy a database and any WAL sidecar into a private temporary directory.

    Returns the TemporaryDirectory (caller owns cleanup) and the snapshot db
    path. A missing -wal is allowed; a present one must resolve safely under
    db_path's directory or the snapshot is refused. -shm is not copied: SQLite
    rebuilds the wal-index from the WAL in the private snapshot directory.

    An active rollback journal may correspond to uncommitted pages in the db
    file. Reject the read before or after copying if a journal is active, and
    verify the file's signature to catch a completed transaction racing the copy.

    The db and -wal are copied separately, so a checkpoint landing between
    the two copies would pair mismatched files. A checkpoint rewrites the db,
    so the pair is accepted only if the db is unchanged and the -wal is the
    same file across the copy; otherwise it is retried, then refused with
    OSError (callers keep their last-good data). Frames appended to the -wal
    meanwhile are harmless: SQLite ignores a torn tail by frame checksum, so a
    busy writer does not make every snapshot fail.
    """
    snapshot_dir = tempfile.TemporaryDirectory(
        prefix=prefix, dir=_snapshot_temp_parent(protected_home or db_path.parent)
    )
    snapshot_root = Path(snapshot_dir.name)
    snapshot_db = snapshot_root / db_path.name
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    snapshot_wal = snapshot_root / wal_path.name
    try:
        for _attempt in range(_SNAPSHOT_ATTEMPTS):
            before = _snapshot_stability_key(db_path)
            _assert_no_active_rollback_journal(db_path)
            _copy_regular_file(db_path, snapshot_db)
            snapshot_wal.unlink(missing_ok=True)
            if wal_path.is_symlink():
                raise OSError(f"Refusing to snapshot unsafe SQLite sidecar: {wal_path}")
            if _exists_strict(wal_path):
                if not _safe_child_path(wal_path, db_path.parent):
                    raise OSError(f"Refusing to snapshot unsafe SQLite sidecar: {wal_path}")
                _copy_regular_file(wal_path, snapshot_wal)
            _assert_no_active_rollback_journal(db_path)
            if _snapshot_stability_key(db_path) == before:
                return snapshot_dir, snapshot_db
        raise OSError(f"SQLite database changed during snapshot: {db_path}")
    except BaseException:
        snapshot_dir.cleanup()
        raise


def _quote_fts_query(query: str) -> str:
    escaped = query.replace('"', '""')
    return f'"{escaped}"'
