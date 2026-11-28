"""Session, token and cost analytics derived from the sessions table."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hermesd.collect.common import (
    _MAX_PID,
    _age_seconds,
    _as_dict,
    _as_list,
    _coerce_bool,
    _coerce_finite_float_or_none,
    _coerce_float,
    _coerce_int,
    _excerpt,
    _iso_to_epoch,
    _json_object_capped,
    _optional_epoch,
    _printable_capped,
)
from hermesd.collect.redaction import (
    _redact_bare_credentials,
    _redact_command_string,
    _redact_secret_args,
    _redact_secret_text,
    _redact_secret_url,
    _redact_text_fields,
    _redact_url_capped,
)
from hermesd.collect.sqlite_util import (
    _count_by,
    _count_rows,
    _query_rows,
    _table_count_or_zero,
    _table_exists,
)
from hermesd.file_cache import _read_capped
from hermesd.models import (
    AUTHORITATIVE_COST_STATUSES,
    AuthorityState,
    BackgroundProcessInfo,
    ConversationGeneration,
    DailyUsage,
    GatewayHygieneState,
    GatewayRouteState,
    ProcessLiveness,
    PromptCacheRouteEntry,
    PromptCacheRoutesState,
    RepoActivity,
    SessionLease,
    SessionLeaseKind,
    TokenBreakdown,
    TokenSummary,
    TokenWindowSummary,
    TopSession,
    UsageAnalytics,
)


def _summarize_tokens(
    rows: list[dict[str, Any]],
    started_at_min: float | None = None,
) -> TokenSummary:
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    reasoning_tokens = 0
    total_cost_usd = 0.0
    contributing_rows = 0
    reported_rows = 0
    for row in rows:
        # SQLite is untyped: coerce before comparing, or a text epoch raises.
        started_at = _coerce_float(row.get("started_at"))
        if started_at_min is not None and started_at < started_at_min:
            continue
        contributing_rows += 1
        if _session_cost_is_reported(row):
            reported_rows += 1
        input_tokens += _coerce_int(row.get("input_tokens"))
        output_tokens += _coerce_int(row.get("output_tokens"))
        cache_read_tokens += _coerce_int(row.get("cache_read_tokens"))
        cache_write_tokens += _coerce_int(row.get("cache_write_tokens"))
        reasoning_tokens += _coerce_int(row.get("reasoning_tokens"))
        total_cost_usd += _resolved_session_cost(row)
    return TokenSummary(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        reasoning_tokens=reasoning_tokens,
        total_cost_usd=total_cost_usd,
        cost_is_estimated=contributing_rows == 0 or reported_rows < contributing_rows,
    )


def _summarize_window(
    label: str,
    rows: list[dict[str, Any]],
    days: int,
    *,
    now: float | None = None,
) -> TokenWindowSummary:
    cutoff = (now if now is not None else time.time()) - days * 86400
    filtered = [row for row in rows if _coerce_float(row.get("started_at")) >= cutoff]
    totals = _summarize_tokens(filtered)
    prompt_tokens = totals.input_tokens + totals.cache_read_tokens
    cache_ratio = totals.cache_read_tokens / prompt_tokens if prompt_tokens > 0 else 0.0
    return TokenWindowSummary(
        label=label,
        session_count=len(filtered),
        input_tokens=totals.input_tokens,
        output_tokens=totals.output_tokens,
        cache_read_tokens=totals.cache_read_tokens,
        total_cost_usd=totals.total_cost_usd,
        cache_ratio=cache_ratio,
        cost_is_estimated=totals.cost_is_estimated,
    )


def _count_cost_statuses(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        status = str(row.get("cost_status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return counts


def _effective_session_source(row: Mapping[str, Any]) -> str:
    """Originating surface when v0.23 normalized ``source`` to ``local``."""
    return str(row.get("created_source") or row.get("source") or "unknown")


def _summarize_breakdown(
    rows: list[dict[str, Any]],
    key_name: str,
    *,
    key_fn: Callable[[dict[str, Any]], str] | None = None,
) -> list[TokenBreakdown]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        # Breakdown labels are rendered and serialized; URL-shaped values such
        # as billing_base_url may carry userinfo or secret query params.
        raw_label = key_fn(row) if key_fn is not None else str(row.get(key_name) or "unknown")
        label = _redact_secret_url(raw_label)
        grouped.setdefault(label, []).append(row)

    summaries = []
    for label, group in grouped.items():
        totals = _summarize_tokens(group)
        summaries.append(
            TokenBreakdown(
                label=label,
                session_count=len(group),
                input_tokens=totals.input_tokens,
                output_tokens=totals.output_tokens,
                cache_read_tokens=totals.cache_read_tokens,
                total_cost_usd=totals.total_cost_usd,
                cost_is_estimated=totals.cost_is_estimated,
            )
        )
    return sorted(
        summaries,
        key=lambda summary: (-summary.total_cost_usd, -summary.input_tokens, summary.label),
    )


_DAILY_USAGE_DAYS = 14
_TOP_SESSION_LIMIT = 5
_REPO_ROW_LIMIT = 10
_DAY_SECONDS = 86400.0


def _usage_analytics(rows: list[dict[str, Any]], *, now: float) -> UsageAnalytics:
    """Upstream's insights/analytics views over the visible session rows.

    Every view keys a session by ``started_at``, like upstream: the daily
    series and hour-of-day activity bucket it by *local* start time
    (``agent/insights.py:413-421``), the rolling windows use ``now - days``
    cutoffs. Cost is the per-session display cost (provider-billed when known,
    else the estimate), so the figures agree with the rest of the panel.
    """
    started = [(_coerce_float(row.get("started_at")), row) for row in rows]
    week_cutoff = now - 7 * _DAY_SECONDS
    week = [row for started_at, row in started if started_at >= week_cutoff]
    day = [row for started_at, row in started if started_at >= now - _DAY_SECONDS]
    return UsageAnalytics(
        daily=_daily_usage(started, now),
        by_source_24h=_summarize_breakdown(
            day, key_name="source", key_fn=_effective_session_source
        ),
        by_source_7d=_summarize_breakdown(
            week, key_name="source", key_fn=_effective_session_source
        ),
        top_sessions_7d=_top_sessions(week),
        hourly_sessions_7d=_hourly_sessions(
            started_at for started_at, _ in started if started_at >= week_cutoff
        ),
        repos=_repo_activity(started, now),
    )


def _daily_usage(started: list[tuple[float, dict[str, Any]]], now: float) -> list[DailyUsage]:
    today = date.fromtimestamp(now)
    days = [today - timedelta(days=offset) for offset in range(_DAILY_USAGE_DAYS - 1, -1, -1)]
    first_midnight = datetime.combine(days[0], datetime.min.time()).timestamp()
    grouped: dict[date, list[dict[str, Any]]] = {day: [] for day in days}
    for started_at, row in started:
        if started_at < first_midnight:
            continue
        moment = _local_datetime(started_at)
        bucket = grouped.get(moment.date()) if moment is not None else None
        if bucket is not None:
            bucket.append(row)
    daily = []
    for day, day_rows in grouped.items():
        totals = _summarize_tokens(day_rows)
        daily.append(
            DailyUsage(
                day=day.isoformat(),
                sessions=len(day_rows),
                input_tokens=totals.input_tokens,
                output_tokens=totals.output_tokens,
                api_calls=sum(_coerce_int(row.get("api_call_count")) for row in day_rows),
                total_cost_usd=totals.total_cost_usd,
                cost_is_estimated=totals.cost_is_estimated,
            )
        )
    return daily


def _top_sessions(rows: list[dict[str, Any]]) -> list[TopSession]:
    ranked = sorted(
        rows,
        key=lambda row: (
            -_resolved_session_cost(row),
            -(_coerce_int(row.get("input_tokens")) + _coerce_int(row.get("output_tokens"))),
            str(row.get("id") or ""),
        ),
    )
    return [
        TopSession(
            session_id=str(row.get("id") or ""),
            # Same chat-controlled free text as the session listing: redact at
            # this boundary too, before the Tokens panel or JSON snapshot sees it.
            title=_redact_secret_text(str(row.get("display_name") or row.get("title") or "")),
            source=str(row.get("created_source") or row.get("source") or ""),
            model=str(row.get("model") or ""),
            input_tokens=_coerce_int(row.get("input_tokens")),
            output_tokens=_coerce_int(row.get("output_tokens")),
            total_cost_usd=_resolved_session_cost(row),
            cost_is_estimated=not _session_cost_is_reported(row),
            started_at=_coerce_float(row.get("started_at")),
        )
        for row in ranked[:_TOP_SESSION_LIMIT]
    ]


def _hourly_sessions(started_ats: Iterable[float]) -> list[int]:
    hours = [0] * 24
    for started_at in started_ats:
        moment = _local_datetime(started_at)
        if moment is not None:
            hours[moment.hour] += 1
    return hours


def _local_datetime(epoch: float) -> datetime | None:
    """Local time of ``epoch``; None for a value outside the platform's range."""
    try:
        return datetime.fromtimestamp(epoch)
    except (OverflowError, OSError, ValueError):
        return None


def _repo_activity(started: list[tuple[float, dict[str, Any]]], now: float) -> list[RepoActivity]:
    week_cutoff = now - 7 * _DAY_SECONDS
    month_cutoff = now - 30 * _DAY_SECONDS
    counts: dict[str, list[int]] = {}
    for started_at, row in started:
        repo = str(row.get("git_repo_root") or "")
        if not repo or started_at < month_cutoff:
            continue
        pair = counts.setdefault(repo, [0, 0])
        pair[1] += 1
        if started_at >= week_cutoff:
            pair[0] += 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1][1], -item[1][0], item[0]))
    return [
        RepoActivity(repo_root=repo, sessions_7d=week, sessions_30d=month)
        for repo, (week, month) in ranked[:_REPO_ROW_LIMIT]
    ]


# Approximate fallback cost per 1M tokens (USD), used only when a session row
# carries no provider-reported cost. Not billing authority: provider-reported
# costs always win (see _resolved_session_cost). Figures are list prices for the
# GPT-4o / Claude Sonnet tier as of 2026-07; re-check when that tier reprices.
_COST_PER_M = {
    "input": 2.50,  # GPT-4o / Claude Sonnet class
    "output": 10.00,
    "cache_read": 0.30,  # typical prompt caching discount
    "cache_write": 3.125,  # input x 1.25, typical cache write premium
    "reasoning": 10.00,
}


def _estimate_cost(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    reasoning_tokens: int,
    cache_write_tokens: int = 0,
) -> float:
    input_tokens = _bounded_token_count(input_tokens)
    output_tokens = _bounded_token_count(output_tokens)
    cache_read_tokens = _bounded_token_count(cache_read_tokens)
    cache_write_tokens = _bounded_token_count(cache_write_tokens)
    reasoning_tokens = _bounded_token_count(reasoning_tokens)
    return (
        input_tokens * _COST_PER_M["input"]
        + output_tokens * _COST_PER_M["output"]
        + cache_read_tokens * _COST_PER_M["cache_read"]
        + cache_write_tokens * _COST_PER_M["cache_write"]
        + reasoning_tokens * _COST_PER_M["reasoning"]
    ) / 1_000_000


def _session_cost_is_reported(row: dict[str, Any]) -> bool:
    # A non-zero actual_cost_usd (hermes-agent 0.21) is provider-billed and
    # authoritative regardless of cost_status.
    if _coerce_float(row.get("actual_cost_usd")) > 0:
        return True
    return str(row.get("cost_status") or "") in AUTHORITATIVE_COST_STATUSES and (
        row.get("actual_cost_usd") is not None or row.get("estimated_cost_usd") is not None
    )


def _resolved_session_cost(row: dict[str, Any]) -> float:
    actual_cost = _coerce_float(row.get("actual_cost_usd"))
    if actual_cost > 0:
        return actual_cost
    raw_cost = row.get("estimated_cost_usd")
    cost = _coerce_float(raw_cost)
    if _session_cost_is_reported(row):
        # An explicit authoritative zero wins over a positive estimate; older
        # rows without actual_cost_usd store their reported cost in raw_cost.
        if row.get("actual_cost_usd") is not None:
            return actual_cost
        return cost
    if cost:
        return cost
    return _estimate_cost(
        _coerce_int(row.get("input_tokens")),
        _coerce_int(row.get("output_tokens")),
        _coerce_int(row.get("cache_read_tokens")),
        _coerce_int(row.get("reasoning_tokens")),
        _coerce_int(row.get("cache_write_tokens")),
    )


def _bounded_token_count(value: int) -> int:
    if value <= 0:
        return 0
    return min(value, 10**15)


def _context_limit_for(context_lengths: Mapping[str, int], model: str, base_url: str) -> int:
    normalized_base = base_url.rstrip("/")
    exact = context_lengths.get(f"{model}@{normalized_base}")
    if exact is not None:
        return exact

    origin = _url_origin(normalized_base)
    if not origin:
        return 0
    for key, value in sorted(context_lengths.items()):
        cached_model, sep, cached_base = key.partition("@")
        if sep and cached_model == model and _url_origin(cached_base) == origin:
            return value
    return 0


def _url_origin(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _tool_names_from_entries(value: object, *, allow_bare_names: bool = False) -> set[str]:
    """Extract tool names from a banner/session ``tools`` list of any shape.

    ``allow_bare_names`` keeps the legacy session-file shape (a plain list of
    tool names) working; the banner snapshot always uses mappings.
    """
    names: set[str] = set()
    for item in _as_list(value):
        raw: object
        if isinstance(item, dict):
            function = item.get("function")
            raw = function.get("name") if isinstance(function, dict) else None
            if not raw:
                raw = item.get("name")
        else:
            raw = item if allow_bare_names else None
        if isinstance(raw, str) and raw:
            names.add(raw)
    return names


def _read_session_tools(path: Path) -> object:
    """Return the raw ``tools`` value of a session file without caching it.

    The read is capped at the shared parsed-file byte limit: session files hold
    full transcripts and can be tens of MB, so an oversize file raises OSError
    instead of being parsed whole. A session file the index names but that no
    longer exists simply has no tools. A file that exists but cannot be decoded
    raises instead: silently treating it as empty shrinks the reported tool
    inventory, where raising fails the tools source and keeps the last-good
    inventory — the same handling a symlinked session file already gets.
    """
    try:
        data = json.loads(_read_capped(path))
    except FileNotFoundError:
        return None
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise OSError(f"Unreadable session file: {path.name}") from exc
    return data.get("tools") if isinstance(data, dict) else None


def _background_process_from_ledger(
    entry: Mapping[str, Any],
    pid_exists: Callable[[int], bool],
) -> BackgroundProcessInfo:
    raw_pid = entry.get("pid")
    pid = 0 if isinstance(raw_pid, bool) else _coerce_int(raw_pid)
    purpose = str(entry.get("purpose") or "")
    raw_argv = entry.get("argv")
    if isinstance(raw_argv, list):
        command = " ".join(_redact_secret_args(raw_argv))[:400]
    else:
        command = _redact_command_string(str(raw_argv or "")[:4096])[:400]
    return BackgroundProcessInfo(
        session_id=str(entry.get("session_id") or "") or purpose or f"pid:{pid}",
        command=command,
        pid=pid,
        # The ledger records the install root a process runs from; it is the
        # closest thing it carries to a working directory.
        cwd=str(entry.get("install") or ""),
        started_at=(
            _coerce_float(entry.get("create_time")) or _coerce_float(entry.get("registered_at"))
        ),
        purpose=purpose,
        port=_coerce_int(entry.get("port")),
        profile=str(entry.get("profile") or ""),
        alive=0 < pid <= _MAX_PID and pid_exists(pid),
    )


# ── Session coordination sources (state.db side of panel 2) ─────────────────

# Rows per coordination table held in the state.db readout. The live tables are
# tiny (one row per active conversation/lock upstream), so these caps only
# guard a runaway database; the *_total counts stay exact regardless.
_COORDINATION_ROW_LIMIT = 40
_HYGIENE_ROW_LIMIT = 50
_ROUTE_ROW_LIMIT = 50
_GENERATION_ROW_LIMIT = 10

# Holder strings embed the owning process: "pid=N:tid=N:agent=hex:nonce=hex8"
# (agent/conversation_compression.py:1485). Same parse upstream uses when it
# decides a holder is reclaimable (hermes_state.py:124).
_HOLDER_PID_RE = re.compile(r"(?:^|:)pid=(\d{1,10})(?::|$)")


def _holder_pid(holder: str) -> int:
    """Local pid embedded in a lease holder string; 0 when there is none.

    A holder without a parseable ``pid=`` (or with a non-positive one) is
    *unstructured*: upstream keeps its lease until TTL expiry instead of
    reclaiming on a kernel guess (``hermes_state.py:119-143``).
    """
    match = _HOLDER_PID_RE.search(holder or "")
    if not match:
        return 0
    pid = int(match.group(1))
    return pid if 0 < pid <= 2**31 - 1 else 0


def _holder_liveness(pid: int, pid_exists: Callable[[int], bool]) -> ProcessLiveness:
    """Whether a lease holder's pid is provably gone, upstream's conservative way.

    Only kernel proof the pid is gone marks a holder dead; a reused pid reads as
    alive, because the wrong-alive answer self-heals at the TTL while the
    wrong-dead answer would fork a lineage.
    """
    if pid <= 0:
        return ProcessLiveness.UNVERIFIABLE
    return ProcessLiveness.LIVE if pid_exists(pid) else ProcessLiveness.DEAD


@dataclass(frozen=True, slots=True)
class _SessionCoordinationRows:
    """Raw state.db coordination rows, before clock/pid enrichment.

    Cached against state.db's mtime like every readout component, so it holds
    only database values — never an age, an expired verdict, or a liveness
    check (see ``StateDbRead`` in ``collect/operations.py``).
    """

    lease_rows: tuple[dict[str, Any], ...] = ()
    lock_rows: tuple[dict[str, Any], ...] = ()
    lease_total: int = 0
    hygiene_rows: tuple[dict[str, Any], ...] = ()
    hygiene_total: int = 0
    routing_rows: tuple[dict[str, Any], ...] = ()
    routing_total: int = 0
    generation_rows: tuple[dict[str, Any], ...] = ()
    generation_chat_total: int = 0
    generation_reset_total: int = 0
    # Every session id in the store, *including* hidden ones. Route targets are
    # resolved against this set, not against the visible listing.
    session_ids: frozenset[str] = frozenset()
    # Recorded compression failure per hygiene session_key, hidden chats included.
    hygiene_errors: Mapping[str, str] = field(default_factory=dict)
    # Unified gateway authority, managed workers & durable subagents (v0.23).
    authority_present: bool = False
    runtime_epoch: int = 0
    instance_id: str = ""
    admissions_by_status: Mapping[str, int] = field(default_factory=dict)
    admissions_by_intent: Mapping[str, int] = field(default_factory=dict)
    workers_by_kind: Mapping[str, int] = field(default_factory=dict)
    workers_by_status: Mapping[str, int] = field(default_factory=dict)
    worker_receipt_count: int = 0
    subagent_total: int = 0
    subagent_by_state: Mapping[str, int] = field(default_factory=dict)
    subagent_pinned_count: int = 0
    subagent_meta_rows: tuple[tuple[int, float | None], ...] = ()


def _read_session_coordination_rows(
    conn: Any, errors: dict[str, sqlite3.Error]
) -> _SessionCoordinationRows:
    """Every coordination table hermesd reads from state.db, absent-tolerant.

    The shapes mirror upstream ``hermes_state_common.py``: ``session_turn_leases``
    / ``compression_locks`` (``:506-518``, writers
    ``hermes_state_compression.py:437-609``), ``gateway_routing`` (``:447-457``,
    payload written by ``gateway/session.py:540-552``), ``gateway_hygiene_state``
    (``:459-465``, writer ``hermes_state_gateway.py:559-581``) and
    ``conversation_generations`` (``:482-487``, bumped by
    ``hermes_state_messages.py:38-43``) — all through
    ``get_hermes_home()/"state.db"`` (``hermes_state.py:165,183``), i.e. the
    selected profile's store.

    Tables predate nothing: agents older than the lease/hygiene/routing
    features simply have no table, which reads as empty — the same contract as
    the operations and gateway-ledger readers. Once a table exists, a read
    error is recorded in ``errors`` under the owning source's name and that
    group alone reads as empty, so the source fails to its last-good value
    while one broken table cannot fail its siblings.
    """
    fields: dict[str, Any] = {}
    for source_name, reader in _COORDINATION_GROUP_READERS:
        try:
            fields.update(reader(conn))
        except sqlite3.Error as exc:
            errors[source_name] = exc
    return _SessionCoordinationRows(**fields)


def _read_lease_rows(conn: Any) -> dict[str, Any]:
    lease_rows: tuple[dict[str, Any], ...] = ()
    lock_rows: tuple[dict[str, Any], ...] = ()
    lease_total = 0
    if _table_exists(conn, "session_turn_leases"):
        # Soonest expiry first: the row about to lapse is the one worth watching.
        lease_rows = tuple(
            _query_rows(
                conn,
                "SELECT conversation_id, holder, acquired_at, expires_at FROM session_turn_leases "
                f"ORDER BY COALESCE(expires_at, 0) LIMIT {_COORDINATION_ROW_LIMIT}",
            )
        )
        lease_total += _table_count_or_zero(conn, "session_turn_leases")
    if _table_exists(conn, "compression_locks"):
        lock_rows = tuple(
            _query_rows(
                conn,
                "SELECT session_id, holder, acquired_at, expires_at FROM compression_locks "
                f"ORDER BY COALESCE(expires_at, 0) LIMIT {_COORDINATION_ROW_LIMIT}",
            )
        )
        lease_total += _table_count_or_zero(conn, "compression_locks")
    return {"lease_rows": lease_rows, "lock_rows": lock_rows, "lease_total": lease_total}


def _read_hygiene_rows(conn: Any) -> dict[str, Any]:
    if not _table_exists(conn, "gateway_hygiene_state"):
        return {}
    # A 0-streak row is cleared state upstream keeps only transiently; it is
    # not a warning and never reaches the panel. The total counts exactly the
    # rows the list is filtered to, so a capped list can never be mistaken
    # for the count.
    hygiene_rows = tuple(
        _query_rows(
            conn,
            "SELECT session_key, failure_streak FROM gateway_hygiene_state "
            "WHERE COALESCE(failure_streak, 0) > 0 "
            f"ORDER BY COALESCE(failure_streak, 0) DESC LIMIT {_HYGIENE_ROW_LIMIT}",
        )
    )
    hygiene_total = _count_rows(
        conn,
        "SELECT COUNT(*) FROM gateway_hygiene_state WHERE COALESCE(failure_streak, 0) > 0",
    )
    return {
        "hygiene_rows": hygiene_rows,
        "hygiene_total": hygiene_total,
        "hygiene_errors": _read_hygiene_errors(conn, hygiene_rows),
    }


def _read_hygiene_errors(conn: Any, hygiene_rows: tuple[dict[str, Any], ...]) -> dict[str, str]:
    """Recorded compression failure per hygiene ``session_key``, newest first.

    Read from the *unfiltered* sessions table: canonical bot chats are born
    hidden (``hermes_state_sessions.py:898-900``) while their hygiene streak is
    live, so joining against the visible listing would drop their reason.
    """
    keys = sorted({str(row.get("session_key") or "") for row in hygiene_rows} - {""})
    if not keys or not _table_exists(conn, "sessions"):
        return {}
    # A literal PRAGMA: "sessions" is read by HermesDB, not the name allowlist.
    columns = {str(row[1] or "") for row in conn.execute("PRAGMA table_info(sessions)")}
    if not {"session_key", "compression_failure_error"}.issubset(columns):
        return {}
    order_by = (
        "COALESCE(last_activity_at, started_at)" if "last_activity_at" in columns else "started_at"
    )
    placeholders = ", ".join("?" for _ in keys)
    errors: dict[str, str] = {}
    for row in _query_rows(
        conn,
        "SELECT session_key, compression_failure_error FROM sessions "
        f"WHERE session_key IN ({placeholders}) "
        "AND COALESCE(compression_failure_error, '') != '' "
        f"ORDER BY {order_by} DESC",
        tuple(keys),
    ):
        errors.setdefault(
            str(row.get("session_key") or ""), str(row.get("compression_failure_error") or "")
        )
    return errors


def _read_routing_rows(conn: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    routing_rows: tuple[dict[str, Any], ...] = ()
    if _table_exists(conn, "gateway_routing"):
        routing_rows = tuple(
            _query_rows(
                conn,
                "SELECT scope, session_key, entry_json, updated_at FROM gateway_routing "
                f"ORDER BY COALESCE(updated_at, 0) DESC LIMIT {_ROUTE_ROW_LIMIT}",
            )
        )
        fields["routing_rows"] = routing_rows
        fields["routing_total"] = _table_count_or_zero(conn, "gateway_routing")
    # Route targets: probe only the <=_ROUTE_ROW_LIMIT session_ids referenced by
    # the loaded routing rows instead of scanning the entire sessions table.
    # Unfiltered by `hidden`: upstream keeps hidden sessions resumable.
    if routing_rows and _table_exists(conn, "sessions"):
        target_ids = sorted(
            {
                sid
                for row in routing_rows
                if (entry := _json_object_capped(row.get("entry_json"))) is not None
                and (sid := str(entry.get("session_id") or ""))
            }
        )
        if target_ids:
            placeholders = ", ".join("?" for _ in target_ids)
            fields["session_ids"] = frozenset(
                str(row.get("id"))
                for row in _query_rows(
                    conn,
                    f"SELECT id FROM sessions WHERE id IN ({placeholders})",
                    tuple(target_ids),
                )
                if row.get("id")
            )
        else:
            fields["session_ids"] = frozenset()
    return fields


def _read_generation_rows(conn: Any) -> dict[str, Any]:
    if not _table_exists(conn, "conversation_generations"):
        return {}
    return {
        "generation_rows": tuple(
            _query_rows(
                conn,
                "SELECT source, session_key, generation FROM conversation_generations "
                f"ORDER BY COALESCE(generation, 0) DESC, session_key LIMIT {_GENERATION_ROW_LIMIT}",
            )
        ),
        "generation_chat_total": _table_count_or_zero(conn, "conversation_generations"),
        "generation_reset_total": _count_rows(
            conn, "SELECT COALESCE(SUM(COALESCE(generation, 0)), 0) FROM conversation_generations"
        ),
    }


_ADMISSION_STATUSES = ("queued", "started", "unknown", "terminal")
_ADMISSION_INTENTS = ("queue", "steer", "redirect")
_WORKER_KINDS = ("cron", "child", "compute", "kanban")
_WORKER_STATUSES = ("registered", "running", "unknown", "terminal")
_SUBAGENT_META_ROW_LIMIT = 500


def _read_authority_rows(conn: Any) -> dict[str, Any]:
    """Read unified gateway authority, worker, and subagent counts without content columns.

    Strictly never selects ``payload_json``, ``lineage_json``, ``adoption_digest``,
    ``result_json``, or ``record_json``.
    """
    present = False
    runtime_epoch = 0
    instance_id = ""
    if _table_exists(conn, "runtime_epoch"):
        rows = _query_rows(
            conn, "SELECT epoch, instance_id FROM runtime_epoch WHERE singleton = 1 LIMIT 1"
        )
        if rows:
            present = True
            runtime_epoch = max(0, _coerce_int(rows[0].get("epoch")))
            instance_id = _printable_capped(rows[0].get("instance_id"), 64)

    admissions_by_status: dict[str, int] = {}
    admissions_by_intent: dict[str, int] = {}
    if _table_exists(conn, "session_admissions"):
        status_ph = ", ".join("?" * len(_ADMISSION_STATUSES))
        admissions_by_status = _count_by(
            conn,
            f"SELECT status, COUNT(*) FROM session_admissions WHERE status IN ({status_ph}) GROUP BY status",
            _ADMISSION_STATUSES,
        )
        intent_ph = ", ".join("?" * len(_ADMISSION_INTENTS))
        admissions_by_intent = _count_by(
            conn,
            f"SELECT intent, COUNT(*) FROM session_admissions WHERE intent IN ({intent_ph}) GROUP BY intent",
            _ADMISSION_INTENTS,
        )
        if admissions_by_status or admissions_by_intent:
            present = True

    workers_by_kind: dict[str, int] = {}
    workers_by_status: dict[str, int] = {}
    if _table_exists(conn, "worker_executions"):
        kind_ph = ", ".join("?" * len(_WORKER_KINDS))
        workers_by_kind = _count_by(
            conn,
            f"SELECT kind, COUNT(*) FROM worker_executions WHERE kind IN ({kind_ph}) GROUP BY kind",
            _WORKER_KINDS,
        )
        wstatus_ph = ", ".join("?" * len(_WORKER_STATUSES))
        workers_by_status = _count_by(
            conn,
            f"SELECT status, COUNT(*) FROM worker_executions WHERE status IN ({wstatus_ph}) GROUP BY status",
            _WORKER_STATUSES,
        )
        if workers_by_kind or workers_by_status:
            present = True

    worker_receipt_count = _table_count_or_zero(conn, "worker_receipts")
    if worker_receipt_count > 0:
        present = True

    subagent_total = 0
    subagent_by_state: dict[str, int] = {}
    subagent_pinned_count = 0
    subagent_meta: list[tuple[int, float | None]] = []
    if _table_exists(conn, "resumable_subagents"):
        subagent_total = _table_count_or_zero(conn, "resumable_subagents")
        if subagent_total > 0:
            present = True
            raw_sub_states = _count_by(
                conn,
                "SELECT COALESCE(state, 'unknown'), COUNT(*) "
                "FROM resumable_subagents GROUP BY state ORDER BY 2 DESC LIMIT 16",
            )
            subagent_by_state = {
                _printable_capped(k, 32) or "unknown": v for k, v in raw_sub_states.items()
            }
            subagent_pinned_count = _count_rows(
                conn, "SELECT COUNT(*) FROM resumable_subagents WHERE COALESCE(pinned, 0) != 0"
            )
            for row in _query_rows(
                conn,
                f"SELECT owner_pid, expires_at FROM resumable_subagents LIMIT {_SUBAGENT_META_ROW_LIMIT}",
            ):
                raw_pid = row.get("owner_pid")
                pid = 0 if isinstance(raw_pid, bool) else _coerce_int(raw_pid)
                subagent_meta.append(
                    (pid if 0 < pid <= _MAX_PID else 0, _optional_epoch(row.get("expires_at")))
                )

    return {
        "authority_present": present,
        "runtime_epoch": runtime_epoch,
        "instance_id": instance_id,
        "admissions_by_status": admissions_by_status,
        "admissions_by_intent": admissions_by_intent,
        "workers_by_kind": workers_by_kind,
        "workers_by_status": workers_by_status,
        "worker_receipt_count": worker_receipt_count,
        "subagent_total": subagent_total,
        "subagent_by_state": subagent_by_state,
        "subagent_pinned_count": subagent_pinned_count,
        "subagent_meta_rows": tuple(subagent_meta),
    }


# Each coordination table group, keyed by the collector source that owns it.
_COORDINATION_GROUP_READERS: tuple[tuple[str, Callable[[Any], dict[str, Any]]], ...] = (
    ("session_leases", _read_lease_rows),
    ("gateway_hygiene", _read_hygiene_rows),
    ("gateway_routes", _read_routing_rows),
    ("generation_churn", _read_generation_rows),
    ("authority", _read_authority_rows),
)


def _session_lease(
    row: dict[str, Any],
    kind: SessionLeaseKind,
    *,
    now: float,
    pid_exists: Callable[[int], bool],
) -> SessionLease:
    """One coordination row, enriched against the injected clock and pid probe.

    ``expired`` uses the same boundary upstream's claimers do
    (``hermes_state_compression.py:460-463``: reclaim when
    ``expires_at <= now`` or the holder's pid is dead). An expired lease whose
    holder still matches is *revived* rather than stolen
    (``:433-439``), so expiry alone is benign — the orphan verdict needs the
    dead-pid half.
    """
    holder = str(row.get("holder") or "")
    pid = _holder_pid(holder)
    acquired_at = _coerce_float(row.get("acquired_at")) or None
    expires_at = _coerce_float(row.get("expires_at")) or None
    return SessionLease(
        kind=kind,
        key=str(row.get("conversation_id") or row.get("session_id") or ""),
        holder=holder,
        pid=pid,
        held_seconds=_age_seconds(acquired_at, now),
        expires_in_seconds=(expires_at - now) if expires_at is not None else None,
        expired=expires_at is not None and expires_at <= now,
        liveness=_holder_liveness(pid, pid_exists),
    )


def _session_lease_fields(
    rows: _SessionCoordinationRows,
    *,
    now: float,
    pid_exists: Callable[[int], bool],
) -> dict[str, Any]:
    leases = [
        _session_lease(row, SessionLeaseKind.TURN_LEASE, now=now, pid_exists=pid_exists)
        for row in rows.lease_rows
    ]
    leases.extend(
        _session_lease(row, SessionLeaseKind.COMPRESSION_LOCK, now=now, pid_exists=pid_exists)
        for row in rows.lock_rows
    )
    return {"leases": leases, "lease_total": rows.lease_total}


# The hygiene cooldown ladder: multipliers over the default 300s base cooldown
# (``hygiene_failure_cooldown_seconds``), clamped
# at one hour (gateway/run.py:101-103,147-149). Streak 3+ is effectively
# "pre-turn compaction off" for that chat.
_HYGIENE_SUSPENSION_STREAK = 3


def _hygiene_fields(
    rows: tuple[dict[str, Any], ...],
    errors_by_key: Mapping[str, str],
    total: int = 0,
) -> dict[str, Any]:
    """Pair each streak with the chat's recorded compression failure, if any.

    The join key is the rotation-stable ``session_key`` column, written by the
    gateway repair paths; a chat with no session row or no recorded error
    simply carries an empty reason.
    """
    hygiene = [
        GatewayHygieneState(
            session_key=str(row.get("session_key") or ""),
            failure_streak=_coerce_int(row.get("failure_streak")),
            suspended=_coerce_int(row.get("failure_streak")) >= _HYGIENE_SUSPENSION_STREAK,
            compression_failure_error=_redact_secret_text(
                errors_by_key.get(str(row.get("session_key") or ""), "")
            ),
        )
        for row in rows
    ]
    return {"hygiene": hygiene, "hygiene_total": total}


def _route_free_text(value: object) -> str:
    """Redact one remote-controlled ``entry_json`` string.

    Runs the full text redactor (URLs, Bearer tokens, key=value fields, and
    bounded bare credentials) plus the unanchored bare-credential pass for
    glued chat metadata prefixes.
    """
    raw = str(value or "")[:4096]
    return _redact_text_fields(_redact_bare_credentials(_redact_secret_text(raw)))


# Chat-controlled free text from ``entry_json``: redacted *and* clipped, because
# the 64 KiB column cap leaves room for a display name or a reason long enough to
# swamp the panel's cell and the JSON snapshot. Redaction runs first, so a
# credential can never survive as a truncated prefix.
_ROUTE_TEXT_CHARS = 40


def _route_text(value: object) -> str:
    return _route_free_text(value)[:_ROUTE_TEXT_CHARS]


def _gateway_route(
    row: dict[str, Any],
    *,
    now: float,
    known_session_ids: frozenset[str] | set[str],
) -> GatewayRouteState:
    """Decode one routing row's ``entry_json`` into display state.

    The payload is ``SessionEntry.to_dict()`` (``gateway/session.py:540-552``):
    an unbounded free-text map that also carries token counters and Slack
    watermarks. It is decoded through the bounded JSON reader and only the
    state flags below survive; ``display_name`` — attacker-controlled chat
    metadata — is redacted and clipped before it reaches the model. Timestamps
    are ISO strings in the entry; the table's ``updated_at`` REAL backs the
    entry up when its own stamp is unusable.
    """
    entry = _json_object_capped(row.get("entry_json")) or {}
    session_id = str(entry.get("session_id") or "")
    updated_at = _iso_to_epoch(entry.get("updated_at"))
    if updated_at is None:
        updated_at = _coerce_float(row.get("updated_at")) or None
    turn_token = str(entry.get("active_turn_token") or "")
    turn_started = _iso_to_epoch(entry.get("active_turn_started_at"))
    return GatewayRouteState(
        session_key=str(row.get("session_key") or ""),
        session_id=session_id,
        platform=str(entry.get("platform") or ""),
        chat_type=str(entry.get("chat_type") or ""),
        display_name=_route_text(entry.get("display_name")),
        updated_at_age_seconds=_age_seconds(updated_at, now),
        suspended=_coerce_bool(entry.get("suspended")),
        resume_pending=_coerce_bool(entry.get("resume_pending")),
        resume_reason=_route_text(entry.get("resume_reason")),
        was_auto_reset=_coerce_bool(entry.get("was_auto_reset")),
        auto_reset_reason=_route_text(entry.get("auto_reset_reason")),
        # The durable executing-turn marker: its start age is only meaningful
        # while a token exists (gateway/session.py:515-518).
        turn_age_seconds=_age_seconds(turn_started, now) if turn_token else None,
        dangling=bool(session_id) and session_id not in known_session_ids,
    )


def _gateway_route_fields(
    rows: tuple[dict[str, Any], ...],
    *,
    route_total: int,
    now: float,
    known_session_ids: frozenset[str] | set[str],
) -> dict[str, Any]:
    routes = [_gateway_route(row, now=now, known_session_ids=known_session_ids) for row in rows]
    return {"routes": routes, "route_total": route_total}


def _generation_fields(rows: _SessionCoordinationRows) -> dict[str, Any]:
    generations = [
        ConversationGeneration(
            source=str(row.get("source") or ""),
            session_key=str(row.get("session_key") or ""),
            generation=_coerce_int(row.get("generation")),
        )
        for row in rows.generation_rows
    ]
    return {
        "generations": generations,
        "generation_chat_total": rows.generation_chat_total,
        "generation_reset_total": rows.generation_reset_total,
    }


def _authority_fields(
    rows: _SessionCoordinationRows,
    *,
    now: float,
    pid_exists: Callable[[int], bool],
    worker_outbox_count: int = 0,
) -> dict[str, Any]:
    """Materialize ``AuthorityState`` at ``now`` with live owner PID checks."""
    expired = 0
    live_owners = 0
    dead_owners = 0
    for pid, expires_at in rows.subagent_meta_rows:
        if expires_at is not None and expires_at <= now:
            expired += 1
        if pid > 0:
            if pid_exists(pid):
                live_owners += 1
            else:
                dead_owners += 1
    admissions = dict(rows.admissions_by_status)
    workers = dict(rows.workers_by_status)
    return {
        "authority": AuthorityState(
            present=rows.authority_present or worker_outbox_count > 0,
            runtime_epoch=rows.runtime_epoch,
            instance_id=rows.instance_id,
            admissions_by_status=admissions,
            admissions_by_intent=dict(rows.admissions_by_intent),
            admissions_queued=int(admissions.get("queued") or 0),
            admissions_started=int(admissions.get("started") or 0),
            admissions_unknown=int(admissions.get("unknown") or 0),
            workers_by_kind=dict(rows.workers_by_kind),
            workers_by_status=workers,
            workers_active=int(workers.get("registered") or 0) + int(workers.get("running") or 0),
            workers_unknown=int(workers.get("unknown") or 0),
            worker_receipt_count=rows.worker_receipt_count,
            worker_outbox_count=max(0, worker_outbox_count),
            subagent_total=rows.subagent_total,
            subagent_by_state=dict(rows.subagent_by_state),
            subagent_pinned_count=rows.subagent_pinned_count,
            subagent_expired_count=expired,
            subagent_live_owner_count=live_owners,
            subagent_dead_owner_count=dead_owners,
        )
    }


# ── Prompt cache lifecycle & learned routes (v0.23 P1-2) ───────────────────

_PROMPT_CACHE_ROUTE_EXPIRY_SECONDS = 7 * 24 * 3600.0
_PROMPT_CACHE_MIN_SAMPLES = 2
_PROMPT_CACHE_DEFAULT_TIER_SECONDS = 1800.0
_PROMPT_CACHE_MIN_FIRE_SECONDS = 60.0
_PROMPT_CACHE_ROUTE_ROW_LIMIT = 24


def _format_cache_route(raw_route: object) -> str:
    """Format and redact a prompt_cache_clock ``route`` tuple or string."""
    if isinstance(raw_route, list | tuple) and len(raw_route) >= 3:
        provider = _printable_capped(raw_route[0], 40)
        endpoint = _redact_secret_url(str(raw_route[1] or "")[:1024])
        model = _printable_capped(raw_route[2], 80)
        head = f"{provider}/{model}" if provider and model else (model or provider)
        combined = f"{head}@{endpoint}" if endpoint else head
        return _redact_secret_text(combined)[:200]
    if isinstance(raw_route, str) and raw_route.strip():
        return _redact_secret_text(_redact_secret_url(raw_route.strip()[:1024]))[:200]
    return ""


def _parse_prompt_cache_clock(raw: object) -> dict[str, Any]:
    """Extract redacted prompt-cache clock fields from ``sessions.prompt_cache_clock``."""
    data = _json_object_capped(raw)
    if not data:
        return {}
    return {
        "prompt_cache_tier": _excerpt(data.get("tier") or "", 32),
        "prompt_cache_confidence": _excerpt(data.get("confidence") or "", 32),
        "prompt_cache_route_class": _excerpt(data.get("route_class") or "", 32),
        "prompt_cache_route": _format_cache_route(data.get("route") or data.get("destination")),
        "prompt_cache_guaranteed_until": _optional_epoch(data.get("guaranteed_until")),
        "prompt_cache_estimated_until": _optional_epoch(data.get("estimated_until")),
    }


def _finite_number(value: object) -> float | None:
    return _coerce_finite_float_or_none(value)


def _distinct_sample_sessions(
    entry: Mapping[str, Any], field_name: str, keep: list[bool] | None = None
) -> int:
    raw_gaps = entry.get(field_name)
    values = raw_gaps if isinstance(raw_gaps, list) else []
    if not values:
        return 0
    raw_sids = entry.get(f"{field_name}_sessions")
    sids = [str(s) for s in raw_sids] if isinstance(raw_sids, list) else []
    aligned = ([""] * len(values) + sids)[-len(values) :]
    return len({sid for idx, sid in enumerate(aligned) if keep is None or keep[idx]})


def _classify_prompt_cache_route(entry: Mapping[str, Any]) -> str:
    """Mirror ``agent/prompt_cache_routes.py::_rule`` without mutating disk."""
    reads = max(0, _coerce_int(entry.get("reads")))
    attempts = max(0, _coerce_int(entry.get("attempts")))
    write_on_hit = max(0, _coerce_int(entry.get("write_on_hit")))
    if (
        reads == 0
        and attempts >= _PROMPT_CACHE_MIN_SAMPLES
        and _distinct_sample_sessions(entry, "miss_gaps") >= _PROMPT_CACHE_MIN_SAMPLES
    ):
        return "no-cache"
    if (
        write_on_hit >= _PROMPT_CACHE_MIN_SAMPLES
        and _distinct_sample_sessions(entry, "write_on_hit_gaps") >= _PROMPT_CACHE_MIN_SAMPLES
    ):
        return "write-on-hit"
    hit_gaps = [
        num for x in _as_list(entry.get("hit_gaps")) if (num := _finite_number(x)) is not None
    ]
    longest_hit_val = _finite_number(entry.get("longest_hit")) or 0.0
    longest_hit = max([longest_hit_val, *hit_gaps], default=0.0)
    miss_gaps = [
        num for x in _as_list(entry.get("miss_gaps")) if (num := _finite_number(x)) is not None
    ]
    keep = [longest_hit < gap < _PROMPT_CACHE_DEFAULT_TIER_SECONDS for gap in miss_gaps]
    early = [gap for gap, ok in zip(miss_gaps, keep, strict=True) if ok]
    if (
        len(early) >= _PROMPT_CACHE_MIN_SAMPLES
        and _distinct_sample_sessions(entry, "miss_gaps", keep) >= _PROMPT_CACHE_MIN_SAMPLES
    ):
        life = min(early)
        delay = life * (5.0 / 6.0)
        return "short-lived" if delay < _PROMPT_CACHE_MIN_FIRE_SECONDS else f"lifetime:{int(life)}"
    return "healthy" if reads >= _PROMPT_CACHE_MIN_SAMPLES else "learning"


def _parse_prompt_cache_routes(
    raw: Mapping[str, Any], *, now: float, present: bool
) -> PromptCacheRoutesState:
    """Summarize PROFILE ``cache/prompt_cache_routes.json`` with redacted endpoints."""
    if not present:
        return PromptCacheRoutesState()
    expired = 0
    malformed = 0
    rule_counts: dict[str, int] = {}
    entries: list[PromptCacheRouteEntry] = []
    for raw_key, raw_val in raw.items():
        entry = _as_dict(raw_val)
        updated = _finite_number(entry.get("updated")) if entry else None
        if not entry or updated is None:
            malformed += 1
            continue
        if now - updated >= _PROMPT_CACHE_ROUTE_EXPIRY_SECONDS:
            expired += 1
            continue
        parts = str(raw_key).split("|", 3)
        provider = _printable_capped(parts[0] if len(parts) > 0 else "", 40)
        endpoint = _redact_url_capped(parts[1] if len(parts) > 1 else "", 160)
        model = _printable_capped(parts[2] if len(parts) > 2 else "", 80)
        mode = _printable_capped(parts[3] if len(parts) > 3 else "", 16)
        rule = _classify_prompt_cache_route(entry)
        bucket = "short-lived" if rule.startswith("lifetime:") else rule
        rule_counts[bucket] = rule_counts.get(bucket, 0) + 1
        entries.append(
            PromptCacheRouteEntry(
                provider=provider,
                endpoint=endpoint,
                model=model,
                mode=mode,
                rule=rule,
                reads=max(0, _coerce_int(entry.get("reads"))),
                attempts=max(0, _coerce_int(entry.get("attempts"))),
                write_on_hit=max(0, _coerce_int(entry.get("write_on_hit"))),
                samples=max(0, _coerce_int(entry.get("samples"))),
                longest_hit_seconds=max(0.0, _finite_number(entry.get("longest_hit")) or 0.0),
                age_seconds=_age_seconds(updated, now),
            )
        )
    # Surface degraded rules first, then newest updated.
    severity = {"no-cache": 0, "write-on-hit": 1, "short-lived": 2}
    entries.sort(
        key=lambda e: (
            severity.get("short-lived" if e.rule.startswith("lifetime:") else e.rule, 3),
            e.age_seconds if e.age_seconds is not None else math.inf,
            e.model,
        )
    )
    return PromptCacheRoutesState(
        present=True,
        active_route_count=len(entries),
        expired_route_count=expired,
        malformed_route_count=malformed,
        rule_counts=rule_counts,
        routes=entries[:_PROMPT_CACHE_ROUTE_ROW_LIMIT],
        routes_truncated=len(entries) > _PROMPT_CACHE_ROUTE_ROW_LIMIT,
    )
