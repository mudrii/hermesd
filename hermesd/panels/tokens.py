from __future__ import annotations

import math
from collections import Counter

import rich.box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from hermesd.models import (
    DashboardState,
    ModelUsage,
    TokenAnalytics,
    TokenBreakdown,
    UsageAnalytics,
)
from hermesd.panels.formatting import (
    escape_terminal_text as escape,
)
from hermesd.panels.formatting import (
    fmt_age_seconds,
    fmt_tokens,
    fmt_usd,
    sanitize_terminal_text,
    section_heading,
    sparkline,
    tail_terminal_text,
    truncate_terminal_text,
)
from hermesd.theme import Theme

_DETAIL_MAX_SESSION_ROWS = 50
_COMPACT_TOP_MODELS = 3
_TOP_SESSION_TITLE_CHARS = 32


def _fmt_cost(value: float, *, estimated: bool) -> str:
    """Format a USD cost, prefixing '~' when the figure is an estimate.

    Routes through fmt_usd so negatives render as -$x.xx (not $-x.xx).
    """
    rendered = fmt_usd(value)
    return f"~{rendered}" if estimated and rendered != "—" else rendered


def render_tokens(state: DashboardState, theme: Theme, detail: bool = False) -> Panel:
    if detail:
        return _render_detail(state, theme)
    return _render_compact(state, theme)


def _render_compact(state: DashboardState, theme: Theme) -> Panel:
    t = state.tokens_today
    total = state.tokens_total
    lines = Text()
    lines.append("  Today", style=theme.ui_label)
    lines.append(
        f"  In:{fmt_tokens(t.input_tokens):>6}  Out:{fmt_tokens(t.output_tokens):>6}\n",
        style=theme.ui_accent,
    )
    lines.append("       ", style=theme.ui_label)
    lines.append(f"  Cache-R:{fmt_tokens(t.cache_read_tokens):>6}\n", style=theme.banner_text)
    lines.append("  Cost", style=theme.ui_label)
    lines.append(
        f"   Today:{_fmt_cost(t.total_cost_usd, estimated=t.cost_is_estimated)}\n",
        style=theme.ui_accent,
    )
    lines.append("       ", style=theme.ui_label)
    lines.append(
        f"   Total:{_fmt_cost(total.total_cost_usd, estimated=total.cost_is_estimated)}",
        style=theme.banner_dim,
    )
    _append_top_models(lines, state, theme)
    _append_cache_health_compact(lines, state, theme)
    _append_daily_sparkline(lines, state.usage_analytics, theme)

    return Panel(
        lines,
        title=f"[{theme.panel_title_style}]\\[3] Tokens / Cost[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(0, 1),
    )


def _render_detail(state: DashboardState, theme: Theme) -> Panel:
    analytics = state.token_analytics
    # Aggregate tables mix estimated and reported sessions; reuse the
    # summary-level flag the compact view uses.
    aggregate_estimated = state.tokens_total.cost_is_estimated
    sections: list[RenderableType] = []

    if analytics.cost_status_counts:
        sections.append(section_heading("Cost Status", theme, leading_blank=False))
        sections.append(_cost_status_line(analytics, theme))

    if analytics.by_endpoint:
        sections.append(section_heading("By Endpoint", theme))
        sections.append(_render_breakdown_table(analytics.by_endpoint, theme, aggregate_estimated))

    if analytics.windows:
        sections.append(section_heading("Recent Windows", theme))
        sections.append(_windows_table(analytics, theme, aggregate_estimated))

    if _usage_rows_available(state):
        sections.append(section_heading("By Model", theme))
        sections.extend(_model_usage_section(analytics, theme))
    elif analytics.by_model:
        sections.append(section_heading("By Model", theme))
        sections.append(_render_breakdown_table(analytics.by_model, theme, aggregate_estimated))

    if analytics.by_provider:
        sections.append(section_heading("By Provider", theme))
        sections.append(_render_breakdown_table(analytics.by_provider, theme, aggregate_estimated))

    cache_health = _prompt_cache_health_sections(state, theme)
    if cache_health:
        sections.extend(cache_health)

    sections.extend(_usage_analytics_sections(state.usage_analytics, theme, aggregate_estimated))

    sections.append(section_heading("Sessions", theme))
    sections.append(_sessions_table(state, theme))
    if len(state.sessions) > _DETAIL_MAX_SESSION_ROWS:
        sections.append(
            Text(
                f"  … and {len(state.sessions) - _DETAIL_MAX_SESSION_ROWS} more\n",
                style=theme.banner_dim,
            )
        )

    return Panel(
        Group(*sections),
        title=f"[{theme.panel_title_style}]\\[3] Tokens / Cost[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(1, 2),
    )


def _usage_rows_available(state: DashboardState) -> bool:
    """True when the per-model usage table backs the model breakdown."""
    analytics = state.token_analytics
    return analytics.usage_source == "session_model_usage" and bool(analytics.model_usage_all)


def _split_cost_cell(reported: float, estimated_only: float, reported_rows: int, rows: int) -> str:
    """Cost cell for an aggregate with a known reported/estimated row split."""
    if reported_rows == 0:
        return f"{fmt_usd(estimated_only)} est."
    if reported_rows < rows:
        return f"{fmt_usd(reported)} + {fmt_usd(estimated_only)} est."
    return fmt_usd(reported)


def _usage_cost_cell(usage: ModelUsage) -> str:
    """Provider-billed cost, the estimate with an `est.` marker, or both when mixed."""
    if usage.row_count == 0:
        # Rows built without aggregate counts keep the legacy winner-take-all
        # display.
        if usage.has_actual_cost:
            return fmt_usd(usage.actual_cost_usd)
        return f"{fmt_usd(usage.estimated_cost_usd)} est."
    return _split_cost_cell(
        usage.reported_cost_usd,
        usage.estimated_only_cost_usd,
        usage.reported_row_count,
        usage.row_count,
    )


def _append_top_models(lines: Text, state: DashboardState, theme: Theme) -> None:
    if not _usage_rows_available(state):
        return
    top = [usage for usage in state.token_analytics.model_usage_all if not usage.task][
        :_COMPACT_TOP_MODELS
    ]
    if not top:
        return
    lines.append("\n  Models", style=theme.ui_label)
    for index, usage in enumerate(top):
        lines.append("  " if index else " ", style=theme.banner_dim)
        lines.append(sanitize_terminal_text(usage.model or "unknown"), style=theme.banner_text)
        lines.append(f" {_usage_cost_cell(usage)}", style=theme.ui_accent)


def _append_daily_sparkline(lines: Text, analytics: UsageAnalytics, theme: Theme) -> None:
    tokens = [day.input_tokens + day.output_tokens for day in analytics.daily]
    if not any(tokens):
        return
    lines.append("\n  14d", style=theme.ui_label)
    lines.append(f"   {sparkline(tokens)}", style=theme.ui_accent)


def _usage_analytics_sections(
    analytics: UsageAnalytics, theme: Theme, aggregate_estimated: bool
) -> list[RenderableType]:
    sections: list[RenderableType] = []
    if any(day.sessions for day in analytics.daily):
        sections.append(section_heading("Daily Usage (14d)", theme))
        sections.append(_daily_table(analytics, theme))
    if analytics.by_source_7d:
        sections.append(section_heading("By Source", theme))
        sections.append(_source_table(analytics, theme, aggregate_estimated))
    if analytics.top_sessions_7d:
        sections.append(section_heading("Top Sessions (7d)", theme))
        sections.append(_top_sessions_table(analytics, theme))
    return sections


def _daily_table(analytics: UsageAnalytics, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Day", style=theme.ui_label)
    table.add_column("Sessions", justify="right", style=theme.banner_text)
    table.add_column("API", justify="right", style=theme.banner_text)
    table.add_column("In", justify="right", style=theme.banner_text)
    table.add_column("Out", justify="right", style=theme.banner_text)
    table.add_column("Cost", justify="right", style=theme.ui_accent)
    for day in analytics.daily:
        if not day.sessions:
            continue
        table.add_row(
            escape(sanitize_terminal_text(day.day)[5:]),
            str(day.sessions),
            str(day.api_calls),
            fmt_tokens(day.input_tokens),
            fmt_tokens(day.output_tokens),
            _fmt_cost(day.total_cost_usd, estimated=day.cost_is_estimated),
        )
    return table


def _source_table(analytics: UsageAnalytics, theme: Theme, estimated: bool) -> Table:
    # 24h is a subset of 7d, so the 7d rows name every source.
    day_by_label = {entry.label: entry for entry in analytics.by_source_24h}
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Source", style=theme.ui_label)
    table.add_column("24h Sess", justify="right", style=theme.banner_text)
    table.add_column("24h Tok", justify="right", style=theme.banner_text)
    table.add_column("24h Cost", justify="right", style=theme.ui_accent)
    table.add_column("7d Sess", justify="right", style=theme.banner_text)
    table.add_column("7d Tok", justify="right", style=theme.banner_text)
    table.add_column("7d Cost", justify="right", style=theme.ui_accent)
    for week in analytics.by_source_7d:
        day = day_by_label.get(week.label)
        day_est = (
            day.cost_is_estimated
            if day is not None and day.cost_is_estimated is not None
            else estimated
        )
        week_est = week.cost_is_estimated if week.cost_is_estimated is not None else estimated
        table.add_row(
            escape(week.label),
            str(day.session_count) if day else "—",
            fmt_tokens(day.input_tokens + day.output_tokens) if day else "—",
            _fmt_cost(day.total_cost_usd, estimated=day_est) if day else "—",
            str(week.session_count),
            fmt_tokens(week.input_tokens + week.output_tokens),
            _fmt_cost(week.total_cost_usd, estimated=week_est),
        )
    return table


def _top_sessions_table(analytics: UsageAnalytics, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Session", style=theme.session_label)
    table.add_column("Title", style=theme.banner_text)
    table.add_column("Source", style=theme.ui_label)
    table.add_column("Model", style=theme.banner_dim)
    table.add_column("Tokens", justify="right", style=theme.banner_text)
    table.add_column("Cost", justify="right", style=theme.ui_accent)
    for top in analytics.top_sessions_7d:
        title = truncate_terminal_text(top.title, _TOP_SESSION_TITLE_CHARS, ellipsis="…")
        table.add_row(
            escape(tail_terminal_text(top.session_id, 8)),
            escape(title) if title else "—",
            escape(top.source) if top.source else "—",
            escape(top.model) if top.model else "—",
            fmt_tokens(top.input_tokens + top.output_tokens),
            _fmt_cost(top.total_cost_usd, estimated=top.cost_is_estimated),
        )
    return table


def _model_usage_section(analytics: TokenAnalytics, theme: Theme) -> list[RenderableType]:
    """Per-model usage table plus the 24h/7d window summary line."""
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Model", style=theme.ui_label)
    table.add_column("Provider", style=theme.banner_dim)
    table.add_column("Calls", justify="right", style=theme.banner_text)
    table.add_column("In", justify="right", style=theme.banner_text)
    table.add_column("Out", justify="right", style=theme.banner_text)
    table.add_column("Cache-R", justify="right", style=theme.banner_text)
    table.add_column("Cost", justify="right", style=theme.ui_accent)
    aux: list[ModelUsage] = []
    cache_warm: list[ModelUsage] = []
    for usage in analytics.model_usage_all:
        if usage.task == "cache_warm":
            cache_warm.append(usage)
            continue
        if usage.task:
            aux.append(usage)
            continue
        table.add_row(
            escape(usage.model or "unknown"),
            escape(usage.provider) if usage.provider else "—",
            str(usage.api_calls),
            fmt_tokens(usage.input_tokens),
            fmt_tokens(usage.output_tokens),
            fmt_tokens(usage.cache_read_tokens),
            _usage_cost_cell(usage),
        )
    if cache_warm:
        table.add_row(*_task_subtotal_row("cache_warm", cache_warm))
    if aux:
        table.add_row(*_aux_subtotal_row(aux))
    return [table, _usage_windows_line(analytics, theme)]


def _task_subtotal_row(label: str, rows_list: list[ModelUsage]) -> tuple[str, ...]:
    """One subtotal row summing a task-tagged model-usage bucket (e.g. ``aux`` or ``cache_warm``)."""
    rows = sum(usage.row_count for usage in rows_list)
    if rows:
        cost = _split_cost_cell(
            sum(usage.reported_cost_usd for usage in rows_list),
            sum(usage.estimated_only_cost_usd for usage in rows_list),
            sum(usage.reported_row_count for usage in rows_list),
            rows,
        )
    else:
        # Hand-built rows without aggregate counts: legacy winner-take-all.
        actual = sum(usage.actual_cost_usd for usage in rows_list)
        estimated = sum(usage.estimated_cost_usd for usage in rows_list)
        cost = fmt_usd(actual) if actual > 0 else f"{fmt_usd(estimated)} est."
    return (
        f"{label} ({len(rows_list)})",
        "—",
        str(sum(usage.api_calls for usage in rows_list)),
        fmt_tokens(sum(usage.input_tokens for usage in rows_list)),
        fmt_tokens(sum(usage.output_tokens for usage in rows_list)),
        fmt_tokens(sum(usage.cache_read_tokens for usage in rows_list)),
        cost,
    )


def _aux_subtotal_row(aux: list[ModelUsage]) -> tuple[str, ...]:
    """One `aux` row summing the task-tagged (auxiliary) model usage."""
    return _task_subtotal_row("aux", aux)


def _append_cache_health_compact(lines: Text, state: DashboardState, theme: Theme) -> None:
    pcr = state.token_analytics.prompt_cache_routes
    degraded = sum(pcr.rule_counts.get(k, 0) for k in ("no-cache", "write-on-hit", "short-lived"))
    warm_calls = sum(
        u.api_calls for u in state.token_analytics.model_usage_all if u.task == "cache_warm"
    )
    if not degraded and not warm_calls:
        return
    parts: list[str] = []
    if warm_calls:
        parts.append(f"{warm_calls} warm calls")
    if degraded:
        parts.append(f"⚠ {degraded} degraded route(s)")
    lines.append("\n  Cache", style=theme.ui_label)
    lines.append(f"  {' · '.join(parts)}", style=theme.ui_warn if degraded else theme.banner_text)


def _prompt_cache_health_sections(state: DashboardState, theme: Theme) -> list[RenderableType]:
    now = state.collected_at
    pcr = state.token_analytics.prompt_cache_routes
    counts = Counter(session.prompt_cache_status(now) for session in state.sessions)
    temperatures = [
        f"{counts[status]} {status.replace('_', ' ')}"
        for status in ("warm", "maybe_warm", "resident", "cold")
        if counts[status]
    ]
    if not pcr.present and not temperatures:
        return []
    sections: list[RenderableType] = [section_heading("Prompt Cache Health", theme)]
    summary = Text("  ")
    bits: list[str] = []
    if temperatures:
        bits.append(f"sessions: {' · '.join(temperatures)}")
    if pcr.present:
        bits.append(f"routes: {pcr.active_route_count} active")
        if pcr.expired_route_count:
            bits.append(f"{pcr.expired_route_count} expired")
        if pcr.malformed_route_count:
            bits.append(f"{pcr.malformed_route_count} malformed")
        if pcr.rule_counts:
            rules = ", ".join(
                f"{sanitize_terminal_text(k)}:{v}" for k, v in sorted(pcr.rule_counts.items())
            )
            bits.append(f"[{rules}]")
    summary.append(" · ".join(bits), style=theme.banner_text)
    sections.append(summary)
    if pcr.routes:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Provider", style=theme.ui_label)
        table.add_column("Model", style=theme.banner_text)
        table.add_column("Mode", style=theme.banner_dim)
        table.add_column("Rule")
        table.add_column("Samples", justify="right", style=theme.banner_text)
        table.add_column("Reads/attempts", justify="right", style=theme.banner_text)
        table.add_column("Longest hit", justify="right", style=theme.banner_dim)
        table.add_column("Age", justify="right", style=theme.banner_dim)
        rule_styles = {
            "healthy": theme.ui_ok,
            "no-cache": theme.ui_error,
            "write-on-hit": theme.ui_warn,
            "short-lived": theme.ui_warn,
        }
        for route in pcr.routes[:10]:
            provider = sanitize_terminal_text(route.provider) or "—"
            endpoint = sanitize_terminal_text(route.endpoint)
            if endpoint:
                provider += f"\n{endpoint}"
            table.add_row(
                escape(provider),
                escape(route.model) or "—",
                escape(route.mode) or "—",
                Text(
                    sanitize_terminal_text(route.rule) or "—",
                    style=rule_styles.get(route.rule, theme.banner_dim),
                ),
                str(route.samples),
                f"{route.reads}/{route.attempts}" if route.reads or route.attempts else "—",
                fmt_age_seconds(route.longest_hit_seconds) if route.longest_hit_seconds else "—",
                fmt_age_seconds(route.age_seconds),
            )
        sections.append(table)
        hidden = max(pcr.active_route_count, len(pcr.routes)) - min(10, len(pcr.routes))
        if hidden > 0 or pcr.routes_truncated:
            disclosure = f"(+{hidden} more)" if hidden > 0 else "route list truncated"
            sections.append(Text(f"  {disclosure}", style=theme.banner_dim))
    return sections


def _usage_windows_line(analytics: TokenAnalytics, theme: Theme) -> Text:
    line = Text("  ")
    for label, rows, totals in (
        ("24h", analytics.model_usage_24h, analytics.model_usage_24h_totals),
        ("7d", analytics.model_usage_7d, analytics.model_usage_7d_totals),
    ):
        line.append(f"{label} ", style=theme.ui_label)
        if totals is None and not rows:
            line.append("unavailable   ", style=theme.banner_dim)
            continue
        if totals is None:
            model_count = len({row.model for row in rows})
            tokens = sum(row.input_tokens + row.output_tokens for row in rows)
        else:
            model_count = totals.model_count
            tokens = totals.token_count
        line.append(f"{model_count} models  {fmt_tokens(tokens)} tok   ", style=theme.banner_text)
    return line


def _sessions_table(state: DashboardState, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Session", style=theme.session_label)
    table.add_column("In", justify="right", style=theme.banner_text)
    table.add_column("Out", justify="right", style=theme.banner_text)
    table.add_column("Cache-R", justify="right", style=theme.banner_text)
    table.add_column("Cache-W", justify="right", style=theme.banner_text)
    table.add_column("Reason", justify="right", style=theme.banner_text)
    table.add_column("Cost", justify="right", style=theme.ui_accent)

    for s in state.sessions[:_DETAIL_MAX_SESSION_ROWS]:
        cost = s.actual_cost_usd if s.actual_cost_usd > 0 else s.estimated_cost_usd
        table.add_row(
            escape(tail_terminal_text(s.session_id, 8)),
            fmt_tokens(s.input_tokens),
            fmt_tokens(s.output_tokens),
            fmt_tokens(s.cache_read_tokens),
            fmt_tokens(s.cache_write_tokens),
            fmt_tokens(s.reasoning_tokens),
            _fmt_cost(cost, estimated=not s.has_authoritative_cost),
        )
    return table


def _cost_status_line(analytics: TokenAnalytics, theme: Theme) -> Text:
    ordered = sorted(
        analytics.cost_status_counts.items(),
        key=lambda item: (-item[1], item[0]),
    )
    line = Text("  ")
    for index, (status, count) in enumerate(ordered):
        if index:
            line.append("  ·  ", style=theme.banner_dim)
        line.append(sanitize_terminal_text(status), style=theme.ui_label)
        line.append(f" {count}", style=theme.banner_text)
    return line


def _windows_table(analytics: TokenAnalytics, theme: Theme, estimated: bool) -> Table:
    windows = Table(box=None, show_header=True, padding=(0, 2))
    windows.add_column("Window", style=theme.ui_label)
    windows.add_column("Sessions", justify="right", style=theme.banner_text)
    windows.add_column("In", justify="right", style=theme.banner_text)
    windows.add_column("Out", justify="right", style=theme.banner_text)
    windows.add_column("Cache %", justify="right", style=theme.banner_text)
    windows.add_column("Cost", justify="right", style=theme.ui_accent)
    for window in analytics.windows:
        win_est = window.cost_is_estimated if window.cost_is_estimated is not None else estimated
        windows.add_row(
            escape(window.label),
            str(window.session_count),
            fmt_tokens(window.input_tokens),
            fmt_tokens(window.output_tokens),
            f"{window.cache_ratio * 100:.0f}%" if math.isfinite(window.cache_ratio) else "—",
            _fmt_cost(window.total_cost_usd, estimated=win_est),
        )
    return windows


def _render_breakdown_table(entries: list[TokenBreakdown], theme: Theme, estimated: bool) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Label", style=theme.ui_label)
    table.add_column("Sessions", justify="right", style=theme.banner_text)
    table.add_column("In", justify="right", style=theme.banner_text)
    table.add_column("Out", justify="right", style=theme.banner_text)
    table.add_column("Cache-R", justify="right", style=theme.banner_text)
    table.add_column("Cost", justify="right", style=theme.ui_accent)
    for entry in entries:
        row_est = entry.cost_is_estimated if entry.cost_is_estimated is not None else estimated
        table.add_row(
            escape(entry.label),
            str(entry.session_count),
            fmt_tokens(entry.input_tokens),
            fmt_tokens(entry.output_tokens),
            fmt_tokens(entry.cache_read_tokens),
            _fmt_cost(entry.total_cost_usd, estimated=row_est),
        )
    return table
