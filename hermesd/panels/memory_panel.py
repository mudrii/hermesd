from __future__ import annotations

import rich.box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from hermesd.models import DashboardState, MemoryOverview
from hermesd.panels.formatting import escape_terminal_text as escape
from hermesd.panels.formatting import fmt_bytes, sanitize_terminal_text, section_heading
from hermesd.theme import Theme


def render_memory(state: DashboardState, theme: Theme, detail: bool = False) -> Panel:
    if detail:
        return _render_detail(state, theme)
    return _render_compact(state, theme)


def _render_compact(state: DashboardState, theme: Theme) -> Panel:
    memory = state.memory
    lines = Text()
    lines.append("  Provider: ", style=theme.ui_label)
    lines.append(sanitize_terminal_text(memory.provider) or "builtin", style=theme.banner_text)
    if memory.provider_disabled:
        lines.append(" (⚠ disabled)", style=theme.ui_warn)
    if memory.provider_migration_failures:
        lines.append(f" (⚠ migration x{memory.provider_migration_failures})", style=theme.ui_error)
    lines.append("\n")
    lines.append("  Files: ", style=theme.ui_label)
    lines.append(f"{memory.memory_file_count}", style=theme.ui_accent)
    if memory.drift_backup_count:
        lines.append(f"  ⚠ {memory.drift_backup_count} drift backup(s)", style=theme.ui_warn)
    lines.append("\n")
    lines.append("  SOUL: ", style=theme.ui_label)
    lines.append(_soul_compact_label(memory), style=theme.banner_text)

    return Panel(
        lines,
        title=f"[{theme.panel_title_style}]\\[10] Memory[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(0, 1),
    )


def _render_detail(state: DashboardState, theme: Theme) -> Panel:
    memory = state.memory
    sections: list[RenderableType] = []

    summary = Table(box=None, show_header=False, padding=(0, 2))
    summary.add_column("Key", style=theme.ui_label, min_width=14)
    summary.add_column("Value", style=theme.banner_text, ratio=1)
    provider_label = escape(memory.provider) if memory.provider else "builtin"
    if memory.provider_disabled:
        provider_label += " (⚠ disabled)"
    if memory.provider_migration_failures:
        provider_label += f" · migration failed x{memory.provider_migration_failures}"
    summary.add_row("Provider", provider_label)
    summary.add_row("Memory Files", str(memory.memory_file_count))
    if memory.drift_backup_count:
        backups_preview = ", ".join(
            sanitize_terminal_text(name) for name in memory.drift_backup_files[:3]
        )
        hidden = max(0, memory.drift_backup_count - min(3, len(memory.drift_backup_files)))
        count = memory.drift_backup_count
        noun = "backup" if count == 1 else "backups"
        preview = f" ({backups_preview})" if backups_preview else ""
        suffix = f" (+{hidden} more)" if hidden else ""
        summary.add_row(
            "Drift Backups",
            Text(f"⚠ {count} drift {noun}{preview}{suffix}", style=theme.ui_warn),
        )
    for name, words, chars, limit in (
        ("MEMORY.md", memory.memory_word_count, memory.memory_char_count, memory.memory_char_limit),
        ("USER.md", memory.user_word_count, memory.user_char_count, memory.user_char_limit),
    ):
        style = theme.ui_warn if limit and chars > limit else theme.banner_text
        summary.add_row(name, Text(f"{words} words ({chars} / {limit} chars)", style=style))
    summary.add_row("SOUL.md", _soul_summary(memory.soul_size_bytes, memory.soul_excerpt))
    if (
        memory.skill_usage_count
        or memory.learned_skill_count
        or memory.pinned_skill_count
        or memory.agent_created_skill_count
        or memory.memory_card_count
    ):
        summary.add_row(
            "Learning",
            f"{memory.skill_usage_count} used skills  "
            f"{memory.learned_skill_count} learned  "
            f"{memory.pinned_skill_count} pinned  "
            f"{memory.agent_created_skill_count} agent-created  "
            f"{memory.memory_card_count} memory cards",
        )
    sections.append(summary)

    if memory.memory_files:
        sections.append(section_heading("Files", theme))

        files_table = Table(box=None, show_header=True, padding=(0, 1))
        files_table.add_column("Name", style=theme.ui_accent)
        files_table.add_column("Role", style=theme.banner_text)
        for name in memory.memory_files:
            files_table.add_row(escape(name), _file_role(name))
        sections.append(files_table)

    if memory.soul_excerpt:
        sections.append(section_heading("SOUL Excerpt", theme))
        sections.append(
            Text(f"  {sanitize_terminal_text(memory.soul_excerpt)}\n", style=theme.banner_dim)
        )

    return Panel(
        Group(*sections),
        title=f"[{theme.panel_title_style}]\\[10] Memory[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(1, 2),
    )


def _file_role(name: str) -> str:
    lowered = name.lower()
    if lowered == "memory.md":
        return "Long-term memory"
    if lowered == "user.md":
        return "User profile"
    return "Memory artifact"


def _soul_compact_label(memory: MemoryOverview) -> str:
    if memory.soul_excerpt:
        return "present"
    if memory.soul_size_bytes > 0:
        return "empty"
    return "none"


def _soul_summary(size_bytes: int, excerpt: str) -> str:
    if size_bytes <= 0:
        return "missing"
    size_label = f"{size_bytes} bytes" if size_bytes < 1024 else fmt_bytes(size_bytes)
    if excerpt:
        return size_label
    return f"{size_label} (empty)"
