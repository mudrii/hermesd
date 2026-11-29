from __future__ import annotations

import time

import rich.box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from hermesd.models import BackgroundProcessInfo, DashboardState, ToolStats, WorkerIdentity
from hermesd.panels.formatting import (
    IdentityMemo,
    fmt_bytes,
    sanitize_terminal_text,
    section_heading,
)
from hermesd.panels.formatting import escape_terminal_text as escape
from hermesd.theme import Theme


def render_tools(state: DashboardState, theme: Theme, detail: bool = False) -> Panel:
    if detail:
        return _render_detail(state, theme)
    return _render_compact(state, theme)


def _render_compact(state: DashboardState, theme: Theme) -> Panel:
    lines = Text()
    if state.operations.package_manager.tools_facts_corrupt:
        lines.append("  ⚠ tool facts corrupt\n", style=theme.ui_warn)
    lines.append(f"  {state.available_tools} available", style=theme.banner_text)
    lines.append(f"  {state.total_tool_calls} calls\n", style=theme.ui_accent)
    lines.append("  Background: ", style=theme.ui_label)
    lines.append(f"{len(state.background_processes)} proc", style=theme.banner_text)
    orphaned = sum(1 for process in state.background_processes if process.orphaned)
    if orphaned:
        lines.append(f"  ⚠ {orphaned} orphaned", style=theme.ui_warn)
    lines.append("\n")
    lines.append("  Checkpoints: ", style=theme.ui_label)
    lines.append(f"{len(state.checkpoints)} repo", style=theme.banner_text)
    if state.disk.checkpoint_gc_pending or any(cp.gc_pending for cp in state.checkpoints):
        lines.append("  ⚠ GC pending", style=theme.ui_warn)
    lines.append("\n")
    unavailable = len(state.toolset_availability.unavailable_toolsets)
    if unavailable:
        plural = "" if unavailable == 1 else "s"
        lines.append(f"  ⚠ {unavailable} toolset{plural} unavailable\n", style=theme.ui_warn)
    for ts in state.tool_stats[:3]:
        lines.append(f"  {sanitize_terminal_text(ts.name)}", style=theme.ui_label)
        lines.append(f" ({ts.call_count})\n", style=theme.banner_dim)

    return Panel(
        lines,
        title=f"[{theme.panel_title_style}]\\[4] Tools[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(0, 1),
    )


def _render_detail(state: DashboardState, theme: Theme) -> Panel:
    sections: list[RenderableType] = [
        *_tool_calls_section(state, theme),
        Text("\n"),
        *_available_tools_section(state, theme),
        *_toolset_availability_lines(state, theme),
        Text("\n"),
        *_background_processes_section(state, theme),
        Text("\n"),
        *_pm_tools_section(state, theme),
        *_lsp_section(state, theme),
        *_checkpoints_section(state, theme),
    ]

    return Panel(
        Group(*sections),
        title=f"[{theme.panel_title_style}]\\[4] Tools[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(1, 2),
    )


def _tool_calls_section(state: DashboardState, theme: Theme) -> list[RenderableType]:
    header = section_heading(
        f"Tool Calls ({state.total_tool_calls} total)", theme, leading_blank=False
    )
    if not state.tool_stats:
        return [header, Text("  No tool call data\n", style=theme.banner_dim)]
    return [header, _tool_calls_table(state.tool_stats, theme)]


# The collector fallback can emit one ToolStats per session, so without a
# memo this table is rebuilt from an unbounded list at 2 Hz.
_tool_calls_table_memo: IdentityMemo[Table] = IdentityMemo()


def _tool_calls_table(tool_stats: list[ToolStats], theme: Theme) -> Table:
    return _tool_calls_table_memo.get(
        (tool_stats, theme), lambda: _build_tool_calls_table(tool_stats, theme)
    )


def _build_tool_calls_table(tool_stats: list[ToolStats], theme: Theme) -> Table:
    calls_table = Table(box=None, show_header=True, padding=(0, 2))
    calls_table.add_column("Name", style=theme.ui_label)
    calls_table.add_column("Calls", justify="right", style=theme.ui_accent)
    for ts in tool_stats:
        calls_table.add_row(escape(ts.name), str(ts.call_count))
    return calls_table


def _available_tools_section(state: DashboardState, theme: Theme) -> list[RenderableType]:
    header = section_heading(
        f"Available Tools ({state.available_tools})", theme, leading_blank=False
    )
    names = state.available_tool_names
    if not names:
        return [header, Text("  No active session with tools\n", style=theme.banner_dim)]
    tools_table = Table(box=None, show_header=False, padding=(0, 2))
    tools_table.add_column("Tool", style=theme.banner_text)
    tools_table.add_column("Tool", style=theme.banner_text)
    tools_table.add_column("Tool", style=theme.banner_text)
    for i in range(0, len(names), 3):
        row = [escape(names[i]) if i < len(names) else ""]
        row.append(escape(names[i + 1]) if i + 1 < len(names) else "")
        row.append(escape(names[i + 2]) if i + 2 < len(names) else "")
        tools_table.add_row(*row)
    return [header, tools_table]


def _toolset_availability_lines(state: DashboardState, theme: Theme) -> list[RenderableType]:
    """Toolset load status from the banner snapshot; empty without a snapshot."""
    availability = state.toolset_availability
    if not availability.enabled_toolsets and not availability.unavailable_toolsets:
        return []
    line = Text("\n  Toolsets: ", style=theme.ui_label)
    line.append(f"{len(availability.enabled_toolsets)} enabled", style=theme.banner_text)
    if availability.unavailable_toolsets:
        names = ", ".join(sanitize_terminal_text(n) for n in availability.unavailable_toolsets)
        line.append(f" · unavailable: {names}", style=theme.ui_warn)
    extras = [
        f"{availability.lazy_tool_count} lazy" if availability.lazy_tool_count else "",
        f"{availability.disabled_tool_count} disabled" if availability.disabled_tool_count else "",
    ]
    configured = [part for part in extras if part]
    if configured:
        line.append(f" · {' · '.join(configured)}", style=theme.banner_dim)
    line.append("\n")
    return [line]


def _pm_tools_section(state: DashboardState, theme: Theme) -> list[RenderableType]:
    pm = state.operations.package_manager
    if not (pm.tools_facts_present or pm.tools_facts_corrupt):
        return []
    header = section_heading("Managed Tool Facts", theme, leading_blank=False)
    line = Text(f"  {pm.tools_facts_count} managed tool(s) recorded", style=theme.banner_text)
    if pm.tools_facts_corrupt:
        line.append("  ⚠ tools/facts.corrupt present", style=theme.ui_warn)
    line.append("\n")
    return [header, line]


def _lsp_section(state: DashboardState, theme: Theme) -> list[RenderableType]:
    cfg = state.config
    if not (cfg.lsp_enabled or cfg.lsp_installed_servers):
        return []
    header = section_heading("LSP Servers", theme, leading_blank=False)
    status = "enabled" if cfg.lsp_enabled else "disabled"
    names = ", ".join(sanitize_terminal_text(s) for s in cfg.lsp_installed_servers)
    text = f"  {status}" + (f" · installed: {names}" if names else "") + "\n"
    return [header, Text(text, style=theme.banner_text)]


def _background_processes_section(state: DashboardState, theme: Theme) -> list[RenderableType]:
    header = section_heading(
        f"Background Processes ({len(state.background_processes)})", theme, leading_blank=False
    )
    if not state.background_processes:
        return [header, Text("  No running background processes\n", style=theme.banner_dim)]
    process_table = Table(box=None, show_header=True, padding=(0, 1))
    process_table.add_column("Session", style=theme.ui_label, min_width=14)
    process_table.add_column("PID", justify="right", style=theme.ui_accent, min_width=5)
    process_table.add_column("Purpose", style=theme.banner_text, min_width=8)
    process_table.add_column("Port", justify="right", style=theme.banner_dim, min_width=5)
    process_table.add_column("Profile", style=theme.banner_dim, min_width=7)
    process_table.add_column("Notify", style=theme.banner_text, min_width=6)
    process_table.add_column("Watch", style=theme.banner_dim, min_width=8)
    process_table.add_column("Started", style=theme.banner_dim, min_width=8)
    process_table.add_column("Command", style=theme.banner_text, ratio=1)
    for process in state.background_processes:
        process_table.add_row(
            escape(process.session_id),
            _pid_label(process.pid, process.alive, process.identity),
            _purpose_label(process),
            str(process.port) if process.port else "—",
            escape(process.profile) or "—",
            "Yes" if process.notify_on_complete else "No",
            _watch_summary(process.watch_patterns, process.watcher_interval),
            _started_label(process.started_at),
            escape(process.command),
        )
    return [header, process_table]


def _checkpoints_section(state: DashboardState, theme: Theme) -> list[RenderableType]:
    header = section_heading(f"Checkpoints ({len(state.checkpoints)})", theme, leading_blank=False)
    sections: list[RenderableType] = [header]
    gc_pending = state.disk.checkpoint_gc_pending or any(cp.gc_pending for cp in state.checkpoints)
    if gc_pending or state.disk.checkpoint_legacy_count:
        notice = Text("  ")
        if gc_pending:
            notice.append("⚠ GC pending", style=theme.ui_warn)
        if state.disk.checkpoint_legacy_count:
            if gc_pending:
                notice.append("  ·  ", style=theme.banner_dim)
            notice.append(
                f"{state.disk.checkpoint_legacy_count} legacy archive(s) "
                f"({fmt_bytes(state.disk.checkpoint_legacy_bytes)})",
                style=theme.banner_dim,
            )
        notice.append("\n")
        sections.append(notice)
    if not state.checkpoints:
        sections.append(Text("  No filesystem checkpoints\n", style=theme.banner_dim))
        return sections
    checkpoint_table = Table(box=None, show_header=True, padding=(0, 1))
    checkpoint_table.add_column("Workdir", style=theme.ui_label, min_width=16)
    checkpoint_table.add_column("Commits", justify="right", style=theme.ui_accent, min_width=7)
    checkpoint_table.add_column("Store", style=theme.banner_dim)
    checkpoint_table.add_column("Latest", style=theme.banner_text, ratio=1)
    checkpoint_table.add_column("When", style=theme.banner_dim, min_width=8)
    for checkpoint in state.checkpoints:
        checkpoint_table.add_row(
            escape(checkpoint.workdir_name or checkpoint.repo_id),
            str(checkpoint.commit_count),
            f"v{checkpoint.storage_version}" if checkpoint.storage_version else "—",
            escape(checkpoint.last_reason) if checkpoint.last_reason else "—",
            _started_label(checkpoint.last_checkpoint_at or 0.0),
        )
    sections.append(checkpoint_table)
    return sections


def _pid_label(pid: int, alive: bool, identity: WorkerIdentity = WorkerIdentity.NONE) -> str:
    """PID cell, marked with ✗ when the recorded pid is gone.

    A live pid whose start time no longer matches the recorded ``create_time``
    belongs to another process, so it is marked as reused rather than alive;
    ``UNVERIFIED`` marks a live pid whose start time could not be confirmed.
    """
    if not pid:
        return "—"
    if identity is WorkerIdentity.REUSED:
        return f"{pid} ✗ pid reused"
    if identity is WorkerIdentity.UNVERIFIED:
        return f"{pid} ?" if alive else f"{pid} ✗"
    return str(pid) if alive else f"{pid} ✗"


def _purpose_label(process: BackgroundProcessInfo) -> str:
    purpose = escape(process.purpose) or "—"
    if process.orphaned:
        return f"{purpose} ⚠ orphaned (spawner {process.spawner_pid} gone)"
    return purpose


def _watch_summary(patterns: list[str], watcher_interval: int) -> str:
    if not patterns:
        return "—"
    count = len(patterns)
    if watcher_interval > 0:
        return f"{count} @{watcher_interval}s"
    return str(count)


def _started_label(started_at: float) -> str:
    if started_at <= 0:
        return "—"
    try:
        return time.strftime("%H:%M:%S", time.localtime(started_at))
    except (OverflowError, OSError, ValueError):
        return "—"
