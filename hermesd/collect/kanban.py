"""Kanban board SQL readers and per-board discovery."""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import stat
from datetime import datetime
from itertools import islice
from pathlib import Path, PurePath
from typing import Any

from hermesd.collect.common import (
    _coerce_int,
    _exists_strict,
    _optional_int,
    _path_resolves_under,
    _safe_child_path,
)
from hermesd.collect.redaction import _redact_secret_text, _redact_secret_url, _redact_url_capped
from hermesd.collect.sqlite_util import (
    _column_exists,
    _connect_readonly_sqlite,
    _count_by,
    _count_rows,
    _query_rows,
    _select_columns,
    _table_columns,
    _table_count,
    _table_count_or_zero,
    _table_exists,
)
from hermesd.models import (
    KanbanBoardSummary,
    KanbanNotifySubSummary,
    KanbanRunSummary,
    KanbanState,
    KanbanTaskLink,
    KanbanTaskSummary,
)
from hermesd.paths import HermesPaths

# Defaults from v0.23's hermes_cli/kanban_db.py.
_DEFAULT_CLAIM_TTL_SECONDS = 900
_CLAIM_HEARTBEAT_MAX_STALE_SECONDS = 3600
_BLOCK_KIND_GROUP_LIMIT = 16
_WORKER_LOG_SCAN_LIMIT = 500
_WORKER_LOG_BOARD_LIMIT = 200
_WORKER_LOG_BOARD_SCAN_LIMIT = 4096

# Failure circuit breaker: the trip threshold order is per-task max_retries >
# the dispatcher's kanban.failure_limit config > DEFAULT_FAILURE_LIMIT = 2
# (hermes_cli/kanban_db_dispatch.py:33 and _record_task_failure :986-1013,
# recompute_ready hermes_cli/kanban_db.py:2012-2050). A task's max_retries is
# an explicit override whenever the column is NOT NULL — upstream passes 0
# through its int coercion (hermes_cli/kanban_db.py:1892-1894) and switches on
# ``task_override is not None`` (kanban_db_dispatch.py:1027-1032), so a stored
# 0 is "trip on the first failure" rather than NULL's "fall through to the
# config value". The CLI itself refuses ``--max-retries 0``
# (hermes_cli/kanban.py:359-361), so such a row is a legacy or direct-DB
# write; it is still read as the override it says it is.
_DEFAULT_FAILURE_LIMIT = 2

# Statuses a worker holds a claim in. Shared by the active-task list and the
# stale-claim count: upstream complete_task clears claim_expires but leaves
# last_heartbeat_at, so a finished task's old heartbeat is not a stale claim.
_ACTIVE_TASK_STATUSES = ("in_progress", "running", "claimed")
_ACTIVE_TASK_STATUS_SQL = ", ".join(f"'{status}'" for status in _ACTIVE_TASK_STATUSES)


def _kanban_claim_ttl_seconds(cfg: dict[str, Any]) -> int:
    for key in ("claim_ttl_seconds", "worker_claim_ttl_seconds", "claim_timeout_seconds"):
        value = _coerce_int(cfg.get(key))
        if value > 0:
            return value
    return _DEFAULT_CLAIM_TTL_SECONDS


_TASK_SELECT_COLUMNS = (
    "id",
    "title",
    "assignee",
    "status",
    "priority",
    "consecutive_failures",
    "worker_pid",
    "session_id",
    "last_failure_error",
    "last_heartbeat_at",
    "claim_expires",
    "current_run_id",
    "model_override",
    "provider_override",
    "reasoning_effort",
    "branch_name",
    "skills",
    "completed_at",
    "workspace_path",
    "goal_mode",
    "current_step_key",
    "block_kind",
    "block_recurrences",
    "completion_contract",
    "max_retries",
    "worker_started_at",
)
_TASK_RUN_SELECT_COLUMNS = (
    "id",
    "task_id",
    "profile",
    "status",
    "outcome",
    "worker_pid",
    "worker_started_at",
    "started_at",
    "ended_at",
    "error",
    "summary",
)


def _read_kanban_state(
    db_path: Path,
    base_state: KanbanState,
    *,
    now: float,
    resolved: bool = False,
    protected_home: Path | None = None,
) -> KanbanState:
    """Board state from kanban.db.

    ``resolved`` means the path is already a shared snapshot of the WAL
    database (the collector copies it once per refresh and points every reader
    at the same file), so the sidecar check must not run again.
    """
    with _connect_readonly_sqlite(
        db_path, resolved=resolved, protected_home=protected_home
    ) as conn:
        conn.row_factory = sqlite3.Row
        task_cols = _table_columns(conn, "tasks")
        selected_task_cols = ", ".join(_select_columns(task_cols, _TASK_SELECT_COLUMNS)) or "id"
        run_cols = _table_columns(conn, "task_runs")
        selected_run_cols = ", ".join(_select_columns(run_cols, _TASK_RUN_SELECT_COLUMNS)) or "id"
        claim_counts = _claim_attention_counts(conn, now)
        task_order = ", ".join(
            _claim_epoch_sql(column) for column in ("last_heartbeat_at", "started_at", "created_at")
        )
        status_counts = _count_by(conn, "SELECT status, COUNT(*) FROM tasks GROUP BY status")
        assignee_counts = _count_by(
            conn,
            "SELECT COALESCE(NULLIF(assignee, ''), 'unassigned'), COUNT(*) "
            "FROM tasks GROUP BY COALESCE(NULLIF(assignee, ''), 'unassigned')",
        )
        active_rows = _query_rows(
            conn,
            f"SELECT {selected_task_cols} FROM tasks "
            f"WHERE status IN ({_ACTIVE_TASK_STATUS_SQL}) "
            "OR current_run_id IS NOT NULL OR worker_pid IS NOT NULL "
            f"ORDER BY COALESCE({task_order}, 0) DESC LIMIT 10",
        )
        problem_rows = _query_rows(
            conn,
            f"SELECT {selected_task_cols} FROM tasks "
            "WHERE status IN ('blocked', 'failed', 'error') "
            "OR consecutive_failures > 0 OR COALESCE(last_failure_error, '') != '' "
            f"ORDER BY COALESCE({task_order}, 0) DESC LIMIT 10",
        )
        run_rows = _query_rows(
            conn,
            f"SELECT {selected_run_cols} FROM task_runs "
            f"ORDER BY {_claim_epoch_sql('started_at')} DESC, id DESC LIMIT 10",
        )
        recent_task_rows = _read_recent_enriched_tasks(conn, selected_task_cols)
        worker_lost_count = 0
        pr_accepted_count = 0
        event_cols = _table_columns(conn, "task_events")
        event_kind = "kind" if "kind" in event_cols else "event_type"
        if event_kind in event_cols:
            event_counts = _count_by(
                conn,
                f"SELECT {event_kind}, COUNT(*) FROM task_events "
                f"WHERE {event_kind} IN ('worker_lost', 'pr_acceptance') GROUP BY {event_kind}",
            )
            worker_lost_count = int(event_counts.get("worker_lost") or 0)
            pr_accepted_count = int(event_counts.get("pr_acceptance") or 0)
        task_count = _table_count(conn, "tasks")
        run_count = _table_count(conn, "task_runs")
        block_kind_counts: dict[str, int] = {}
        with contextlib.suppress(sqlite3.Error, OSError):
            block_kind_counts = _board_block_kind_counts(conn)
        root_board = KanbanBoardSummary(
            slug="root",
            current=base_state.current_board in {"", "root", "default"},
            task_count=task_count,
            run_count=run_count,
            problem_count=sum(
                status_counts.get(status, 0) for status in ("blocked", "failed", "error")
            ),
            block_kind_counts=block_kind_counts,
            **claim_counts,
        )
        return base_state.model_copy(
            update={
                "db_present": True,
                "task_count": task_count,
                "run_count": run_count,
                "event_count": _table_count(conn, "task_events"),
                "comment_count": _table_count(conn, "task_comments"),
                "link_count": _table_count_or_zero(conn, "task_links"),
                "attachment_count": _table_count_or_zero(conn, "task_attachments"),
                "worker_lost_event_count": worker_lost_count,
                "pr_accepted_event_count": pr_accepted_count,
                **claim_counts,
                "boards": [root_board],
                "status_counts": status_counts,
                "assignee_counts": assignee_counts,
                "active_tasks": [
                    _kanban_task_from_row(row, failure_limit=base_state.failure_limit)
                    for row in active_rows
                ],
                "problem_tasks": [
                    _kanban_task_from_row(row, failure_limit=base_state.failure_limit)
                    for row in problem_rows
                ],
                "recent_tasks": [
                    _kanban_task_from_row(row, failure_limit=base_state.failure_limit)
                    for row in recent_task_rows
                ],
                "task_links": _read_task_links(conn),
                "recent_runs": [_kanban_run_from_row(row) for row in run_rows],
            }
        )


def _board_block_kind_counts(conn: sqlite3.Connection) -> dict[str, int]:
    if not _column_exists(conn, "tasks", "block_kind"):
        return {}
    groups = _count_by(
        conn,
        "SELECT block_kind, COUNT(*) FROM tasks WHERE COALESCE(block_kind, '') != '' "
        "GROUP BY block_kind ORDER BY 2 DESC, 1 LIMIT ?",
        (_BLOCK_KIND_GROUP_LIMIT,),
    )
    counts: dict[str, int] = {}
    for raw, count in groups.items():
        label = _redact_url_capped(raw, 48)
        if label:
            counts[label] = counts.get(label, 0) + count
    return counts


def _read_kanban_board_summary(
    db_path: Path,
    *,
    slug: str,
    current: bool,
    now: float,
    resolved: bool = False,
    protected_home: Path | None = None,
) -> KanbanBoardSummary:
    with _connect_readonly_sqlite(
        db_path, resolved=resolved, protected_home=protected_home
    ) as conn:
        conn.row_factory = sqlite3.Row
        return KanbanBoardSummary(
            slug=slug,
            current=current,
            task_count=_table_count(conn, "tasks"),
            run_count=_table_count_or_zero(conn, "task_runs"),
            problem_count=_count_rows(
                conn,
                "SELECT COUNT(*) FROM tasks WHERE status IN ('blocked', 'failed', 'error')",
            ),
            **_claim_attention_counts(conn, now),
            block_kind_counts=_board_block_kind_counts(conn),
        )


def _claim_epoch(value: object) -> int:
    """Normalize Unix seconds or a legacy ISO-8601 claim date."""
    if isinstance(value, str):
        if len(value) > 64:
            return 0
        epoch = _coerce_int(value)
        if not epoch:
            # Agent's _to_epoch interprets a timestamp without a zone locally.
            try:
                epoch = int(datetime.fromisoformat(value.strip()).timestamp())
            except (ValueError, OSError, OverflowError):
                return 0
    elif isinstance(value, int | float):
        epoch = _coerce_int(value)
    else:
        return 0
    return epoch if 0 < epoch <= 2**63 - 1 else 0


def _claim_epoch_sql(column: str) -> str:
    return (
        f"CASE WHEN typeof({column}) = 'text' THEN NULLIF(kanban_claim_epoch({column}), 0) "
        f"WHEN typeof({column}) IN ('integer', 'real') THEN CAST({column} AS INTEGER) END"
    )


def _claim_attention_counts(conn: sqlite3.Connection, now_epoch: float) -> dict[str, int]:
    conn.create_function("kanban_claim_epoch", 1, _claim_epoch, deterministic=True)
    columns = _table_columns(conn, "tasks")
    if not {"status"}.issubset(columns) or not {"claim_expires", "last_heartbeat_at"} & columns:
        return {}
    now = int(now_epoch)
    expired = (
        f"status = 'running' AND ({_claim_epoch_sql('claim_expires')}) BETWEEN 1 AND {now - 1}"
        if "claim_expires" in columns
        else "0"
    )
    old_heartbeat = (
        f"({_claim_epoch_sql('last_heartbeat_at')}) BETWEEN 1 "
        f"AND {now - _CLAIM_HEARTBEAT_MAX_STALE_SECONDS - 1}"
        if "last_heartbeat_at" in columns
        else "0"
    )
    row = _query_rows(
        conn,
        "SELECT "
        f"COUNT(CASE WHEN ({expired}) OR ({old_heartbeat}) THEN 1 END) AS stale_claim_count, "
        f"COUNT(CASE WHEN {expired} THEN 1 END) AS expired_claim_count, "
        f"COUNT(CASE WHEN {old_heartbeat} THEN 1 END) AS stale_heartbeat_count "
        f"FROM tasks WHERE status IN ({_ACTIVE_TASK_STATUS_SQL})",
    )[0]
    return {key: _coerce_int(value) for key, value in row.items()}


def _read_task_links(conn: sqlite3.Connection) -> list[KanbanTaskLink]:
    """Parent/child links, [] on a pre-links schema; read errors propagate so the
    kanban source fails to its last-good value instead of reporting false empty."""
    if not _table_exists(conn, "task_links"):
        return []
    rows = _query_rows(
        conn,
        "SELECT parent_id, child_id FROM task_links "
        "ORDER BY COALESCE(parent_id, ''), COALESCE(child_id, '') LIMIT 20",
    )
    return [
        KanbanTaskLink(
            parent_id=str(row.get("parent_id") or ""),
            child_id=str(row.get("child_id") or ""),
        )
        for row in rows
    ]


# Text columns that postdate the original kanban tasks schema; each one is
# optional, so only columns confirmed present may appear in the query.
# completion_contract is included so a review task gated on a completion
# contract surfaces even though it matches no other enrichment predicate.
_ENRICHED_TASK_TEXT_COLUMNS = (
    "workspace_path",
    "goal_mode",
    "current_step_key",
    "branch_name",
    "completion_contract",
)


def _breaker_limit(max_retries: int | None, failure_limit: int) -> int:
    """Upstream trip threshold: task override, then config, then the default.

    ``max_retries`` is the raw column, so 0 survives as an immediate-trip
    override instead of being mistaken for NULL. The threshold is only ever
    reached *after* a failure, so the trip test below floors it at one
    (``kanban_db_dispatch.py:1025-1033`` increments before comparing).
    """
    if max_retries is not None:
        return max(0, max_retries)
    if failure_limit > 0:
        return failure_limit
    return _DEFAULT_FAILURE_LIMIT


def _read_recent_enriched_tasks(
    conn: sqlite3.Connection, selected_task_cols: str = "*"
) -> list[dict[str, Any]]:
    """Recent tasks with completion/workspace enrichment, [] when no enrichment
    column exists; read errors propagate to the kanban source's last-good fallback.

    The heartbeat/start/created sort keys are guaranteed present: the active-
    and problem-task reads above this call already reference them unguarded.
    """
    conditions = []
    order_columns = []
    if _column_exists(conn, "tasks", "completed_at"):
        conditions.append("completed_at IS NOT NULL")
        order_columns.append("completed_at")
    conditions.extend(
        f"COALESCE({column}, '') != ''"
        for column in _ENRICHED_TASK_TEXT_COLUMNS
        if _column_exists(conn, "tasks", column)
    )
    if not conditions:
        return []
    conn.create_function("kanban_claim_epoch", 1, _claim_epoch, deterministic=True)
    order_columns.extend(("last_heartbeat_at", "started_at", "created_at"))
    normalized_order = ", ".join(_claim_epoch_sql(column) for column in order_columns)
    return _query_rows(
        conn,
        f"SELECT {selected_task_cols} FROM tasks WHERE "
        + " OR ".join(conditions)
        + f" ORDER BY COALESCE({normalized_order}, 0) DESC LIMIT 10",
    )


def _kanban_task_from_row(row: dict[str, Any], *, failure_limit: int = 0) -> KanbanTaskSummary:
    consecutive_failures = _coerce_int(row.get("consecutive_failures"))
    max_retries = _optional_int(row.get("max_retries"))
    breaker_limit = _breaker_limit(max_retries, failure_limit)
    return KanbanTaskSummary(
        task_id=str(row.get("id") or ""),
        title=_redact_secret_text(str(row.get("title") or "")[:4096])[:400],
        assignee=str(row.get("assignee") or ""),
        status=str(row.get("status") or ""),
        priority=_coerce_int(row.get("priority")),
        consecutive_failures=consecutive_failures,
        worker_pid=_coerce_int(row.get("worker_pid")),
        session_id=str(row.get("session_id") or ""),
        last_failure_error=_redact_secret_text(str(row.get("last_failure_error") or "")[:4096])[
            :400
        ],
        last_heartbeat_at=_claim_epoch(row.get("last_heartbeat_at")),
        claim_expires=_claim_epoch(row.get("claim_expires")),
        current_run_id=_coerce_int(row.get("current_run_id")),
        model_override=str(row.get("model_override") or ""),
        provider_override=_redact_url_capped(row.get("provider_override"), 96),
        reasoning_effort=_redact_url_capped(row.get("reasoning_effort"), 64),
        branch_name=str(row.get("branch_name") or ""),
        skills=str(row.get("skills") or ""),
        completed_at=_claim_epoch(row.get("completed_at")),
        workspace_path=str(row.get("workspace_path") or ""),
        goal_mode=str(row.get("goal_mode") or ""),
        current_step_key=str(row.get("current_step_key") or ""),
        block_kind=_redact_url_capped(row.get("block_kind"), 48),
        block_recurrences=_coerce_int(row.get("block_recurrences")),
        # The contract may be a PR URL, so it goes through the same URL
        # redactor as every other URL hermesd surfaces; a plain ``OWNER/REPO``
        # has no credential shape and passes through unchanged.
        completion_contract=_redact_secret_url(str(row.get("completion_contract") or "")),
        max_retries=max_retries,
        breaker_limit=breaker_limit,
        # A breaker trips on failures: upstream increments the counter before it
        # compares, so a fresh task under a 0 limit is not "0/0 tripped".
        breaker_tripped=consecutive_failures >= max(breaker_limit, 1),
        worker_started_at=_fingerprint_text(row.get("worker_started_at")),
    )


def _fingerprint_text(value: object) -> str:
    """``worker_started_at`` as stored: text fingerprint, legacy integer or ""."""
    return "" if value is None else str(value)


def _kanban_run_from_row(row: dict[str, Any]) -> KanbanRunSummary:
    return KanbanRunSummary(
        run_id=_coerce_int(row.get("id")),
        task_id=str(row.get("task_id") or ""),
        profile=str(row.get("profile") or ""),
        status=str(row.get("status") or ""),
        outcome=str(row.get("outcome") or ""),
        worker_pid=_coerce_int(row.get("worker_pid")),
        worker_started_at=_fingerprint_text(row.get("worker_started_at")),
        started_at=_claim_epoch(row.get("started_at")),
        ended_at=_claim_epoch(row.get("ended_at")),
        error=_redact_secret_text(str(row.get("error") or "")[:4096])[:400],
        summary=_redact_secret_text(str(row.get("summary") or "")[:4096])[:400],
    )


def _kanban_board_present(paths: HermesPaths, board_slug: str) -> bool:
    if not board_slug:
        return False
    if board_slug in {"root", "default"}:
        path = paths.shared_path("kanban.db")
        return _safe_child_path(path, paths.root_home) and path.is_file()
    if PurePath(board_slug).name != board_slug or board_slug in {".", ".."}:
        return False
    boards_root = paths.shared_path("kanban", "boards")
    if not _safe_child_path(boards_root, paths.root_home):
        return False
    path = boards_root / board_slug / "kanban.db"
    return _safe_child_path(path, boards_root) and path.is_file()


# --- Notify subscriptions ---------------------------------------------------
#
# kanban_notify_subs is written by add_notify_sub (:67-131) and its
# unseen-event cursor is claimed/advanced/rewound by
# claim/advance/rewind_notify_cursor (:340-371, :380-395, :409-429); the
# gateway kanban-notifier is the consumer (gateway/kanban_watchers_notifier.py).
# The table lives in the same root-anchored kanban.db as the board itself —
# kanban_home() = get_default_hermes_root(), "Shared across profiles BY
# DESIGN" (hermes_cli/kanban_db.py:399-407) — so this reader is ROOT-scoped
# like the kanban source it complements.

_NOTIFY_BACKLOG_SUB_LIMIT = 10
_NOTIFY_ORPHAN_PROFILE_LIMIT = 5
# Bound on the per-platform rollup: the detail row joins every key, so a board
# watched over many distinct platforms must not grow that row without end.
_NOTIFY_PLATFORM_LIMIT = 6

# "default" is what upstream get_active_profile_name() reports for the root
# home (hermes_cli/profiles.py:358-366); it owns no profiles/ directory, so
# a sub stamped with it is not orphaned. ""/NULL stamps are legacy unowned
# rows that the dispatch owner covers (include_unowned, :119-146).
_DEFAULT_PROFILE_NAME = "default"


def _kanban_notify_from_row(row: dict[str, Any]) -> KanbanNotifySubSummary:
    last_event_id = _coerce_int(row.get("last_event_id"))
    max_event_id = _coerce_int(row.get("max_event_id"))
    return KanbanNotifySubSummary(
        task_id=str(row.get("task_id") or ""),
        platform=str(row.get("platform") or ""),
        notifier_profile=str(row.get("notifier_profile") or ""),
        delivery_mode=str(row.get("delivery_mode") or ""),
        last_event_id=last_event_id,
        max_event_id=max_event_id,
        backlog=max(0, _coerce_int(row.get("unseen_event_count"))),
    )


def _read_kanban_notify_fields(
    conn: sqlite3.Connection, *, known_profiles: frozenset[str] | None
) -> dict[str, Any]:
    """Notify-subscription health from an open kanban.db connection.

    ``known_profiles`` is the set of profile names under the root ``profiles/``
    store, or None when that store could not be read safely and orphan
    detection must stay silent rather than report every stamped sub orphaned.

    The table is unbounded (one row per watcher), so the row list is capped
    like every sibling query in this module and nothing that claims to be a
    total is derived from it: the counts, the platform rollup, the backlog sum
    and peak, the sub-with-backlog count, and the distinct notifier profiles
    all come from their own aggregates over the whole table.
    """
    if not _table_exists(conn, "kanban_notify_subs"):
        return {}
    wanted = _select_columns(
        _table_columns(conn, "kanban_notify_subs"),
        ("task_id", "platform", "notifier_profile", "delivery_mode", "last_event_id"),
    )
    if not {"task_id", "last_event_id"}.issubset(wanted):
        return {}
    # Column order is not stable across migrated databases, so the select list
    # is built from confirmed names only (see sqlite_util._table_columns).
    select_list = ", ".join(f"s.{name} AS {name}" for name in wanted)
    # max_event_id is the newest event id of THIS task (the panel's "Newest"
    # column); unseen_event_count is the subscription's own backlog. task_events.id
    # is a global autoincrement, so the gap between the two is not the backlog:
    # upstream selects this task's rows with id > cursor
    # (kanban_db_notify.py:310-337).
    has_events = _table_exists(conn, "task_events")
    # Totals first, from aggregates over the whole table.
    sub_count = _count_rows(conn, "SELECT COUNT(*) FROM kanban_notify_subs")
    platform_counts: dict[str, int] = {}
    # platform and notifier_profile are optional columns: without one, its
    # rollup is simply empty rather than a failed read.
    platform_rows = (
        _query_rows(
            conn, "SELECT platform, COUNT(*) AS subs FROM kanban_notify_subs GROUP BY platform"
        )
        if "platform" in wanted
        else []
    )
    for row in platform_rows:
        # Rolled up in Python so a non-ASCII platform lowercases the way
        # Python does, not the way SQLite's ASCII-only LOWER does.
        platform = str(row.get("platform") or "")
        key = platform.lower() if platform else "unknown"
        platform_counts[key] = platform_counts.get(key, 0) + _coerce_int(row.get("subs"))
    # The detail row joins every key, so the rollup keeps only the busiest
    # platforms and flags the cut rather than growing without end.
    platforms_truncated = len(platform_counts) > _NOTIFY_PLATFORM_LIMIT
    platform_counts = dict(
        sorted(platform_counts.items(), key=lambda item: (-item[1], item[0]))[
            :_NOTIFY_PLATFORM_LIMIT
        ]
    )
    orphan_names: set[str] = set()
    if known_profiles is not None and "notifier_profile" in wanted:
        # Distinct stamps only: profile names are a handful, not one per sub.
        for row in _query_rows(conn, "SELECT DISTINCT notifier_profile FROM kanban_notify_subs"):
            profile = str(row.get("notifier_profile") or "").strip()
            if profile and profile != _DEFAULT_PROFILE_NAME and profile not in known_profiles:
                orphan_names.add(profile)

    backlog_total = 0
    max_backlog = 0
    backlog_sub_count = 0
    backlog_subs: list[KanbanNotifySubSummary] = []
    if has_events and sub_count > 0:
        # Single-pass JOIN over task_events with COALESCE(s.last_event_id, 0)
        # so NULL cursors count all events instead of evaluating NULL (falsy).
        totals_row = (
            _query_rows(
                conn,
                "WITH sub_unseen AS ("
                "  SELECT sub.rowid, COUNT(e.id) AS u "
                "  FROM kanban_notify_subs sub "
                "  LEFT JOIN task_events e "
                "    ON e.task_id = sub.task_id AND e.id > COALESCE(sub.last_event_id, 0) "
                "  GROUP BY sub.rowid"
                ") "
                "SELECT COALESCE(SUM(u), 0) AS total, "
                "       COALESCE(MAX(u), 0) AS peak, "
                "       COALESCE(SUM(CASE WHEN u > 0 THEN 1 ELSE 0 END), 0) AS active_subs "
                "FROM sub_unseen",
            )
            or [{}]
        )[0]
        backlog_total = _coerce_int(totals_row.get("total"))
        max_backlog = _coerce_int(totals_row.get("peak"))
        backlog_sub_count = _coerce_int(totals_row.get("active_subs"))
        if backlog_sub_count > 0:
            tie_break = "s.task_id, s.platform" if "platform" in wanted else "s.task_id"
            backlog_subs = [
                _kanban_notify_from_row(row)
                for row in _query_rows(
                    conn,
                    f"SELECT {select_list}, "
                    "MAX(e.id) AS max_event_id, "
                    "COUNT(e.id) AS unseen_event_count "
                    "FROM kanban_notify_subs s "
                    "JOIN task_events e "
                    "  ON e.task_id = s.task_id AND e.id > COALESCE(s.last_event_id, 0) "
                    "GROUP BY s.rowid "
                    f"ORDER BY unseen_event_count DESC, {tie_break} "
                    f"LIMIT {_NOTIFY_BACKLOG_SUB_LIMIT}",
                )
            ]
    orphans = sorted(orphan_names)
    return {
        "notify_sub_count": sub_count,
        "notify_platform_counts": platform_counts,
        "notify_platforms_truncated": platforms_truncated,
        "notify_backlog_total": backlog_total,
        "notify_max_backlog": max_backlog,
        "notify_backlog_sub_count": backlog_sub_count,
        "notify_backlog_subs": backlog_subs,
        "notify_orphan_profile_count": len(orphans),
        "notify_orphan_profiles": orphans[:_NOTIFY_ORPHAN_PROFILE_LIMIT],
    }


def _read_kanban_dir_depth(kanban_dir: Path, root: Path) -> dict[str, Any]:
    """Stat-only Kanban worker logs and dispatcher lock under ROOT ``kanban/``."""
    task_log_count = 0
    task_log_bytes = 0
    remaining = _WORKER_LOG_SCAN_LIMIT

    def scan_logs(board: Path) -> None:
        nonlocal task_log_count, task_log_bytes, remaining
        logs_dir = board / "logs"
        if not _safe_child_path(logs_dir, board):
            return
        with contextlib.suppress(FileNotFoundError), os.scandir(logs_dir) as entries:
            for entry in islice(entries, remaining):
                remaining -= 1
                if not entry.name.endswith(".log"):
                    continue
                with contextlib.suppress(FileNotFoundError):
                    metadata = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(metadata.st_mode):
                        task_log_count += 1
                        task_log_bytes += metadata.st_size

    if _safe_child_path(kanban_dir, root):
        scan_logs(kanban_dir)
        boards_dir = kanban_dir / "boards"
        if remaining and _safe_child_path(boards_dir, kanban_dir):
            with contextlib.suppress(FileNotFoundError), os.scandir(boards_dir) as boards:
                checked = 0
                candidates = sorted(
                    islice(boards, _WORKER_LOG_BOARD_SCAN_LIMIT), key=lambda entry: entry.name
                )
                for board in candidates:
                    if not remaining or checked >= _WORKER_LOG_BOARD_LIMIT:
                        break
                    if board.name == "default" or not re.fullmatch(
                        r"[a-z0-9][a-z0-9_-]{0,63}", board.name
                    ):
                        continue
                    if not board.is_dir(follow_symlinks=False):
                        continue
                    board_dir = Path(board.path)
                    marker = board_dir / "board.json"
                    if _safe_child_path(marker, board_dir) and marker.is_file():
                        scan_logs(board_dir)
                        checked += 1
    lock_path = kanban_dir / ".dispatcher.lock"
    dispatcher_lock = (
        not lock_path.is_symlink()
        and _path_resolves_under(lock_path, root)
        and _exists_strict(lock_path)
        and lock_path.is_file()
    )
    return {
        "task_log_count": task_log_count,
        "task_log_bytes": task_log_bytes,
        "dispatcher_lock_present": dispatcher_lock,
    }


def _read_kanban_notify(
    db_path: Path,
    *,
    known_profiles: frozenset[str] | None,
    resolved: bool = False,
    protected_home: Path | None = None,
) -> dict[str, Any]:
    """kanban_notify_subs reads; {} on a pre-subs schema, errors propagate so
    the kanban_notify source fails to its last-good value."""
    with _connect_readonly_sqlite(
        db_path, resolved=resolved, protected_home=protected_home
    ) as conn:
        conn.row_factory = sqlite3.Row
        return _read_kanban_notify_fields(conn, known_profiles=known_profiles)
