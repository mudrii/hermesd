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
    SessionInfo,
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


def test_sessions_detail_displays_cache_evidence_and_deadline_at_snapshot_time() -> None:
    now = 1_790_000_000.0
    state = DashboardState(
        collected_at=now,
        sessions=[
            SessionInfo(
                session_id="warm-001",
                prompt_cache_confidence="proven",
                prompt_cache_route_class="anthropic_spec",
                prompt_cache_tier="5m",
                prompt_cache_guaranteed_until=now + 60,
                prompt_cache_estimated_until=now + 240,
                prompt_cache_route="https://user:route-private-value@example.test/private",
            ),
            SessionInfo(
                session_id="maybe001",
                prompt_cache_confidence="declared",
                prompt_cache_route_class="openai_spec",
                prompt_cache_tier="30m",
                prompt_cache_guaranteed_until=now - 60,
                prompt_cache_estimated_until=now + 180,
            ),
            SessionInfo(
                session_id="resident",
                prompt_cache_confidence="proven",
                prompt_cache_route_class="https://user:class-private-value@example.test/",
                prompt_cache_tier="https://user:tier-private-value@example.test/",
            ),
            SessionInfo(
                session_id="cold-001",
                prompt_cache_confidence="declared",
                prompt_cache_estimated_until=now - 1,
            ),
            SessionInfo(
                session_id="unknown1",
                prompt_cache_confidence="unknown",
                prompt_cache_route_class="openai_spec",
                prompt_cache_guaranteed_until=now + 3600,
            ),
        ],
    )
    theme = Theme()
    text = render_to_str(render_panel(2, state, theme, detail=True), width=80, no_color=True)
    assert "Prompt Cache" in text
    cache = text.split("Prompt Cache", 1)[1].split("Sessions", 1)[0]
    warm = next(line for line in cache.splitlines() if "warm-001" in line)
    maybe = next(line for line in cache.splitlines() if "maybe001" in line)
    assert all(value in warm for value in ("warm", "Anthropic spec", "5m", "1m guaranteed"))
    assert all(value in maybe for value in ("maybe warm", "OpenAI spec", "30m", "3m estimated"))
    assert "no timed expiry" in cache
    assert "cold" in cache
    assert "unknown1" not in cache
    assert "private-value" not in text

    later = state.model_copy(update={"collected_at": now + 61})
    text = render_to_str(render_panel(2, later, theme, detail=True), width=80, no_color=True)
    assert "1m guaranteed" not in text
    assert "2m estimated" in text


def test_tokens_detail_counts_estimated_and_resident_cache_without_learned_routes() -> None:
    now = 1_790_000_000.0
    state = DashboardState(
        collected_at=now,
        sessions=[
            SessionInfo(
                session_id="maybe",
                prompt_cache_confidence="assumed",
                prompt_cache_estimated_until=now + 90,
            ),
            SessionInfo(session_id="resident1", prompt_cache_confidence="declared"),
            SessionInfo(session_id="resident2", prompt_cache_confidence="declared"),
            SessionInfo(
                session_id="unknown",
                prompt_cache_confidence="unknown",
                prompt_cache_estimated_until=now - 1,
            ),
        ],
    )

    text = render_to_str(render_panel(3, state, Theme(), detail=True), width=80, no_color=True)

    assert "Prompt Cache Health" in text
    assert "sessions: 1 maybe warm · 2 resident" in text
    assert "cold" not in text

    later = state.model_copy(update={"collected_at": now + 91})
    text = render_to_str(render_panel(3, later, Theme(), detail=True), width=80, no_color=True)
    assert "sessions: 2 resident · 1 cold" in text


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
