from __future__ import annotations

import pytest
from rich.console import Console
from rich.style import Style

from hermesd.models import (
    AuthorityState,
    DashboardState,
    DiskUsageState,
    LogFileUsage,
    ProfilesState,
    ProfileSummary,
    PromptCacheRouteEntry,
    PromptCacheRoutesState,
    SessionCoordinationState,
    SkillsMemory,
    TokenAnalytics,
)
from hermesd.panels import render_panel
from hermesd.panels.overview import _plugins_lifecycle_line
from hermesd.theme import Theme
from tests.conftest import render_to_str


def test_operations_describes_unrotated_logs_without_a_short_upstream_list() -> None:
    disk = DiskUsageState(
        log_file_count=1,
        logs_dir_bytes=11 * 1024**2,
        unrotated_oversize_count=1,
        log_files=[
            LogFileUsage(name="workspace.log", size_bytes=11 * 1024**2, unrotated_oversize=True)
        ],
    )
    text = render_to_str(
        render_panel(12, DashboardState(disk=disk), Theme(), detail=True), no_color=True
    )

    assert "1 unrotated > 10 MiB" in text
    assert "workspace.log" in text
    assert "upstream rotates only" not in text


def test_prompt_cache_rule_color_matches_each_route_verdict() -> None:
    theme = Theme()
    styles = {
        "healthy": theme.ui_ok,
        "learning": theme.banner_dim,
        "no-cache": theme.ui_error,
        "write-on-hit": theme.ui_warn,
        "short-lived": theme.ui_warn,
    }
    state = DashboardState(
        token_analytics=TokenAnalytics(
            prompt_cache_routes=PromptCacheRoutesState(
                present=True,
                active_route_count=len(styles),
                routes=[PromptCacheRouteEntry(provider="fixture", rule=rule) for rule in styles],
            )
        )
    )
    console = Console(width=140, force_terminal=True, color_system="truecolor")
    panel = render_panel(3, state, theme, detail=True)
    rendered = {
        segment.text.strip(): segment.style.color
        for segment in console.render(panel)
        if segment.style is not None and segment.text.strip() in styles
    }

    assert rendered == {rule: Style.parse(style).color for rule, style in styles.items()}


def test_profile_tombstone_count_is_separated_from_the_profile_excerpt() -> None:
    state = DashboardState(
        profiles=ProfilesState(profiles=[ProfileSummary(name="fixture")], deleted_tombstone_count=2)
    )
    lines = render_to_str(render_panel(9, state, Theme(), detail=True), no_color=True).splitlines()
    tombstones_at = next(i for i, line in enumerate(lines) if "Deleted tombstones" in line)

    assert not lines[tombstones_at - 1].strip()
    assert "SOUL:" in lines[tombstones_at - 2]


def test_authority_heading_only_appears_when_detail_has_a_row() -> None:
    theme = Theme()
    for auth, expected_row in (
        (AuthorityState(present=True), ""),
        (AuthorityState(present=True, worker_outbox_count=2), "2 outbox files"),
        (AuthorityState(present=True, workers_by_kind={"managed": 2}), "kinds [managed:2]"),
    ):
        state = DashboardState(session_coordination=SessionCoordinationState(authority=auth))
        text = render_to_str(render_panel(2, state, theme, detail=True), no_color=True)
        assert ("Unified Authority & Workers" in text) is bool(expected_row)
        if expected_row:
            assert expected_row in text


@pytest.mark.parametrize(
    ("skills", "label"),
    [
        (SkillsMemory(plugin_auto_apply=True), "auto-apply: on"),
        (SkillsMemory(plugin_isolation="isolated"), "isolation: isolated"),
        (SkillsMemory(plugin_update_lock_count=2), "2 update lock(s)"),
        (SkillsMemory(default_plugins_settled=True), "default plugins: settled"),
    ],
)
def test_plugin_lifecycle_signals_render_without_inventory_rows(
    skills: SkillsMemory, label: str
) -> None:
    state = DashboardState(skills_memory=skills)
    text = render_to_str(render_panel(7, state, Theme(), detail=True), no_color=True)

    assert label in text
    assert "imports plugin code" not in text


def test_empty_plugin_lifecycle_does_not_produce_a_renderable_row() -> None:
    assert _plugins_lifecycle_line(SkillsMemory(), Theme()) is None


def test_plugin_lifecycle_keeps_observed_catalog_warnings_without_inventory() -> None:
    state = DashboardState(
        skills_memory=SkillsMemory(
            plugin_auto_apply=True,
            plugin_catalog_cache_present=True,
            plugin_catalog_cache_usable=False,
        )
    )
    text = render_to_str(render_panel(7, state, Theme(), detail=True), no_color=True)
    assert "catalog cache is unreadable" in text
