from __future__ import annotations

from contextlib import closing
from io import StringIO
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.layout import Layout
from rich.style import Style

from hermesd.app import DashboardApp
from hermesd.models import (
    AuthorityState,
    ConfigSummary,
    DashboardState,
    DbRecoveryState,
    DiskUsageState,
    FleetRelayState,
    GatewayState,
    HostedRoomState,
    LocalRuntimePresetDecision,
    LocalRuntimeState,
    LogFileUsage,
    MemoryOverview,
    OperationsState,
    PlatformStatus,
    ProfilesState,
    ProfileSummary,
    PromptCacheRouteEntry,
    PromptCacheRoutesState,
    RuntimeStatus,
    SessionCoordinationState,
    SessionInfo,
    SkillsMemory,
    TokenAnalytics,
)
from hermesd.panels import PANEL_NAMES, render_panel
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


@pytest.mark.parametrize("width", [40, 80])
def test_compact_operations_shows_priority_alert_in_four_body_lines(width: int) -> None:
    state = DashboardState(
        operations=OperationsState(
            db_recovery=DbRecoveryState(pre_update_emergency_abandoned_staging_count=1)
        )
    )
    output = StringIO()
    console = Console(file=output, width=width, height=6, force_terminal=False)
    console.print(Layout(render_panel(12, state, Theme())))
    assert "Pre-update staging" in output.getvalue()


@pytest.mark.parametrize("width", [40, 80])
def test_compact_operations_shows_completed_backups(width: int) -> None:
    state = DashboardState(
        operations=OperationsState(db_recovery=DbRecoveryState(pre_update_emergency_backup_count=2))
    )

    assert "Pre-update backups: 2" in render_to_str(
        render_panel(12, state, Theme()), width=width, no_color=True
    )


@pytest.mark.parametrize("width", [40, 80])
def test_compact_operations_keeps_estop_backups_and_concurrent_alerts_visible(width: int) -> None:
    state = DashboardState(
        runtime=RuntimeStatus(estop_engaged=True),
        operations=OperationsState(
            db_recovery=DbRecoveryState(
                pre_update_emergency_backup_count=2,
                pre_update_emergency_abandoned_staging_count=1,
            ),
            state_db_fts_stale=True,
            response_unsettled_key_count=3,
        ),
    )
    output = StringIO()
    console = Console(file=output, width=width, height=6, force_terminal=False)
    console.print(Layout(render_panel(12, state, Theme())))

    body = output.getvalue().splitlines()[1:5]
    assert "PAUSED (ESTOP)" in body[0]
    assert "Pre-update staging: 1 abandoned" in body[1]
    assert "+2 more alerts" in body[2]
    assert "Pre-update backups: 2" in body[3]


@pytest.mark.parametrize(
    ("width", "notice"),
    [(40, "⚠3 · 2 backups"), (80, "Staging 1 · +2 alerts · Backups 2")],
)
def test_short_overview_shows_operations_alerts_and_backups(
    hermes_home: Path, width: int, notice: str
) -> None:
    state = DashboardState(
        runtime=RuntimeStatus(estop_engaged=True),
        operations=OperationsState(
            db_recovery=DbRecoveryState(
                pre_update_emergency_backup_count=2,
                pre_update_emergency_abandoned_staging_count=1,
            ),
            state_db_fts_stale=True,
            response_unsettled_key_count=3,
        ),
    )
    output = StringIO()
    console = Console(file=output, width=width, height=24, force_terminal=False)
    with closing(DashboardApp(hermes_home)) as app:
        app._set_state(state)
        console.print(app._build_layout(console))

    assert "PAUSED (ESTOP)" in output.getvalue().splitlines()[0]
    assert notice in output.getvalue()


@pytest.mark.parametrize("crowded", [False, True])
def test_wide_overview_keeps_gateway_warnings_ahead_of_platforms(
    hermes_home: Path, crowded: bool
) -> None:
    state = DashboardState(
        gateway=GatewayState(
            running=True,
            pid=123,
            config_stale=True,
            prior_oom_kill_seen=True,
            update_receipt_unfinished=crowded,
            runtime_code_skew=crowded,
            bootstrap_failed_count=int(crowded),
            paused_gateways_orphaned_count=int(crowded),
            platforms=[
                PlatformStatus(name=name, state="connected", profile="coding")
                for name in ("telegram", "discord", "slack", "whatsapp", "matrix", "email")
            ],
        )
    )
    output = StringIO()
    console = Console(file=output, width=120, height=42, force_terminal=False)
    with closing(DashboardApp(hermes_home)) as app:
        app._set_state(state)
        console.print(app._build_layout(console))

    text = output.getvalue()
    assert "Running" in text
    assert "coding/telegram" in text
    assert "config changed, restart needed" in text
    assert "previous OOM kill" in text
    if crowded:
        assert "+3 warnings" in text


@pytest.mark.parametrize("height", [24, 26, 42])
def test_short_overview_shows_gateway_status_and_priority_warnings(
    hermes_home: Path, height: int
) -> None:
    state = DashboardState(
        gateway=GatewayState(running=True, pid=123, config_stale=True, prior_oom_kill_seen=True)
    )
    output = StringIO()
    console = Console(file=output, width=80, height=height, force_terminal=False)
    with closing(DashboardApp(hermes_home)) as app:
        app._set_state(state)
        console.print(app._build_layout(console))

    text = output.getvalue()
    assert "Running" in text
    assert "config changed, restart needed" in text
    assert "previous OOM kill" in text


@pytest.mark.parametrize(("running", "label"), [(True, "Running"), (False, "Stopped")])
def test_short_gateway_keeps_status_when_version_is_known(
    hermes_home: Path, running: bool, label: str
) -> None:
    state = DashboardState(
        gateway=GatewayState(running=running, pid=123, hermes_version="0.23.5", config_stale=True)
    )
    output = StringIO()
    console = Console(file=output, width=80, height=24, force_terminal=False)
    with closing(DashboardApp(hermes_home)) as app:
        app._set_state(state)
        console.print(app._build_layout(console))

    assert f"{label} · ⚠ config changed, restart needed" in output.getvalue()


@pytest.mark.parametrize(("height", "overflow"), [(24, "· +4"), (66, "  +4 warnings")])
def test_gateway_fits_priority_warnings_and_overflow_at_80_columns(
    hermes_home: Path, height: int, overflow: str
) -> None:
    state = DashboardState(
        gateway=GatewayState(
            running=True,
            pid=123,
            hermes_version="0.23.5",
            config_stale=True,
            prior_oom_kill_seen=True,
            update_receipt_unfinished=True,
            runtime_code_skew=True,
            bootstrap_failed_count=1,
            paused_gateways_orphaned_count=1,
        )
    )
    output = StringIO()
    console = Console(file=output, width=80, height=height, force_terminal=False)
    with closing(DashboardApp(hermes_home)) as app:
        app._set_state(state)
        console.print(app._build_layout(console))

    assert "Running" in output.getvalue()
    warning_line = next(line for line in output.getvalue().splitlines() if "config changed" in line)
    assert "config changed, restart needed" in warning_line
    assert "previous OOM kill" in warning_line
    assert warning_line.rstrip().endswith(overflow)


def test_stopped_short_gateway_keeps_watchdog_with_other_warnings(hermes_home: Path) -> None:
    state = DashboardState(
        gateway=GatewayState(
            watchdog_exit_reason="loop_liveness_watchdog",
            config_stale=True,
            prior_oom_kill_seen=True,
        )
    )
    output = StringIO()
    console = Console(file=output, width=80, height=24, force_terminal=False)
    with closing(DashboardApp(hermes_home)) as app:
        app._set_state(state)
        console.print(app._build_layout(console))

    assert "Stopped · ⚠ watchdog exit · ⚠ config changed, restart needed · +1 warning" in (
        output.getvalue()
    )


@pytest.mark.parametrize(
    ("width", "running", "expected"),
    [
        (40, False, "Stopped · ⚠ watchdog exit · +6"),
        (52, True, "Running · ⚠ config changed, restart needed · +5"),
    ],
)
def test_narrow_gateway_uses_a_shorter_overflow_count_to_keep_priority_warning(
    hermes_home: Path, width: int, running: bool, expected: str
) -> None:
    state = DashboardState(
        gateway=GatewayState(
            running=running,
            pid=123 if running else 0,
            watchdog_exit_reason="" if running else "loop_liveness_watchdog",
            config_stale=True,
            prior_oom_kill_seen=True,
            update_receipt_unfinished=True,
            runtime_code_skew=True,
            bootstrap_failed_count=1,
            paused_gateways_orphaned_count=1,
        )
    )
    output = StringIO()
    console = Console(file=output, width=width, height=24, force_terminal=False)
    with closing(DashboardApp(hermes_home)) as app:
        app._set_state(state)
        console.print(app._build_layout(console))

    assert expected in output.getvalue()


@pytest.mark.parametrize("width", [40, 80])
@pytest.mark.parametrize("panel_num", sorted(PANEL_NAMES))
def test_compact_panel_stays_inside_narrow_terminal(panel_num: int, width: int) -> None:
    output = StringIO()
    console = Console(file=output, width=width, height=20, force_terminal=False)
    console.print(render_panel(panel_num, DashboardState(), Theme()))
    lines = output.getvalue().splitlines()
    assert lines and f"[{panel_num}]" in lines[0]
    assert all(cell_len(line) <= width for line in lines)


def test_operations_detail_shows_runtime_refusal_room_work_and_relay_age() -> None:
    state = DashboardState(
        operations=OperationsState(
            hosted_rooms=HostedRoomState(db_present=True, work_record_counts={"pending": 4}),
            local_runtime=LocalRuntimeState(
                present=True,
                refused_model_count=1,
                presets=[
                    LocalRuntimePresetDecision(
                        model_id="fixture-model", window=4096, refusal="memory limit"
                    )
                ],
            ),
            fleet_relay=FleetRelayState(relay_present=True, oldest_outbox_age_seconds=75.0),
        )
    )
    text = render_to_str(render_panel(12, state, Theme(), detail=True), width=160, no_color=True)
    assert "4 pending" in text
    assert "fixture-model" in text
    assert "memory limit" in text
    assert "oldest outbox 1m" in text


@pytest.mark.parametrize("phase", ["draining", "starting"])
def test_compact_gateway_labels_runtime_phase(phase: str) -> None:
    state = DashboardState(gateway=GatewayState(running=True, state=phase, pid=42))
    assert phase.title() in render_to_str(render_panel(1, state, Theme()), no_color=True)


def test_gateway_detail_formats_git_version_and_shows_api_counters() -> None:
    state = DashboardState(
        gateway=GatewayState(
            running_code_version="git.123abc",
            api_messages_today=3,
            api_tokens_today=99,
            api_active_runs=1,
            api_stored_runs=7,
        )
    )
    text = render_to_str(render_panel(1, state, Theme(), detail=True), width=160, no_color=True)
    assert "Running Hermes git.123abc" in text
    assert "3 messages" in text
    assert "99 tokens" in text
    assert "1 active" in text and "7 stored" in text


def test_panels_disclose_bounded_detail_lists() -> None:
    routes = [PromptCacheRouteEntry(provider="fixture", reads=1, attempts=2) for _ in range(12)]
    state = DashboardState(
        config=ConfigSummary(lsp_installed_servers=[f"server-{i}" for i in range(9)]),
        memory=MemoryOverview(drift_backup_count=4, drift_backup_files=["one", "two", "three"]),
        token_analytics=TokenAnalytics(
            prompt_cache_routes=PromptCacheRoutesState(
                present=True,
                active_route_count=14,
                malformed_route_count=1,
                routes=routes,
                routes_truncated=True,
            )
        ),
    )
    config = render_to_str(render_panel(5, state, Theme(), detail=True), width=160, no_color=True)
    memory = render_to_str(render_panel(10, state, Theme(), detail=True), width=160, no_color=True)
    tokens = render_to_str(render_panel(3, state, Theme(), detail=True), width=160, no_color=True)
    assert "(+1 more)" in config
    assert "(+1 more)" in memory
    assert "(+4 more)" in tokens
    assert "1 malformed" in tokens and "1/2" in tokens


def test_plugin_lifecycle_reports_hidden_names() -> None:
    info = SkillsMemory(
        plugin_update_available_names=[f"update-{i}" for i in range(8)],
        default_plugins_owed=[f"owed-{i}" for i in range(9)],
    )
    line = _plugins_lifecycle_line(info, Theme())
    assert line is not None
    assert "(+2 more)" in line.plain and "(+3 more)" in line.plain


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
    console = Console(width=140, force_terminal=True, color_system="truecolor", _environ={})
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
