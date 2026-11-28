"""Phase 5 audit regression tests: markup safety, sanitization, Logs scroll, TUI runtime, UX."""

from __future__ import annotations

import math
import signal
from pathlib import Path

from rich.console import Console

from hermesd.app import DashboardApp, ViewState, _decode_input_keys_with_remainder
from hermesd.models import (
    BackgroundProcessInfo,
    ConfigBackupGroup,
    ConfigBackupKind,
    ConfigSummary,
    CronJob,
    CronRecoveryLedger,
    CronRecoveryState,
    CronState,
    CuratorRun,
    DashboardState,
    DatabaseJournal,
    DbRecoveryState,
    DelegationLiveManifest,
    DelegationLiveTask,
    DiskUsageState,
    DuplicatePlatformCredential,
    GatewayState,
    GoalSummary,
    HostedRoomState,
    KanbanBoardSummary,
    KanbanRunSummary,
    KanbanState,
    KanbanTaskSummary,
    LogFileUsage,
    LogLine,
    LogState,
    MCPCacheEntry,
    MCPCacheEntryState,
    MCPSchemaCache,
    OperationsState,
    PendingActionSubsystem,
    PlatformStatus,
    ProfilesState,
    RetiredWalGeneration,
    RuntimeStatus,
    SessionInfo,
    SessionLease,
    SkillCurationWindow,
    SkillsMemory,
    StateSnapshotSummary,
    TokenAnalytics,
    TokenBreakdown,
    TokenSummary,
    TokenWindowSummary,
    WorkerIdentity,
)
from hermesd.panels import render_panel
from hermesd.panels.formatting import (
    fmt_bytes,
    fmt_usd,
    sanitize_single_line_text,
    sanitize_terminal_text,
    tail_terminal_text,
    truncate_terminal_text,
)
from hermesd.panels.logs import max_detail_scroll_offset, render_logs
from hermesd.panels.operations import estop_banner
from hermesd.theme import Theme
from tests.conftest import render_to_str


def test_split_field_rich_markup_injection_is_blocked() -> None:
    """AUD-002: split '[' and ']' across adjacent fields must render literally, not as markup."""
    theme = Theme()

    # 1. Gateway _platforms_table: error_code + error_message
    gw_state = DashboardState(
        gateway=GatewayState(
            platforms=[
                PlatformStatus(
                    name="telegram",
                    state="error",
                    error_code="[bold red",
                    error_message="]INJECTED",
                )
            ]
        )
    )
    gw_text = render_to_str(render_panel(1, gw_state, theme, detail=True), width=160, no_color=True)
    assert "[bold red / ]INJECTED" in gw_text

    # 2. Operations split fields: event_kind_counts, pending_actions, blocked_scripts,
    #    retired_wal, journal_modes, snapshot failed_dbs/oversized_skipped
    ops_state = DashboardState(
        operations=OperationsState(
            hosted_rooms=HostedRoomState(
                db_present=True,
                event_kind_counts={"[red": 1, "x]": 2},
            ),
            pending_action_total=2,
            pending_actions=[
                PendingActionSubsystem(subsystem="[bold", count=1),
                PendingActionSubsystem(subsystem="red]", count=1),
            ],
            blocked_script_count=2,
            blocked_script_names=["[bold red", "evil.sh]"],
            db_recovery=DbRecoveryState(
                artifacts_present=True,
                retired_wal_count=1,
                newest_retired_wal=RetiredWalGeneration(
                    manifest_present=True,
                    captured_at="[red",
                    trigger="x]",
                    main_mode="wal",
                ),
            ),
            snapshot_count=1,
            snapshots=[
                StateSnapshotSummary(
                    name="snap1",
                    kind="dir",
                    manifest_present=True,
                    file_count=2,
                    failed_dbs=["[bold red", "a.db]"],
                    oversized_skipped=["[blue", "b.db]"],
                )
            ],
        ),
        disk=DiskUsageState(
            databases=[
                DatabaseJournal(name="[red", journal_mode="wal"),
                DatabaseJournal(name="x]", journal_mode="rollback"),
            ]
        ),
    )
    ops_text = render_to_str(
        render_panel(12, ops_state, theme, detail=True), width=200, no_color=True
    )
    assert "[red 1" in ops_text
    assert "x] 2" in ops_text
    assert "[bold: 1" in ops_text
    assert "red]: 1" in ops_text
    assert "[bold red, evil.sh]" in ops_text
    assert "[red" in ops_text
    assert "trigger=x]" in ops_text
    assert "[bold red, a.db]" in ops_text
    assert "[blue, b.db]" in ops_text

    # 3. Kanban _boards_table: block_kind_counts
    kb_state = DashboardState(
        kanban=KanbanState(
            db_present=True,
            boards=[
                KanbanBoardSummary(
                    slug="ops",
                    block_kind_counts={"[bold red": 1, "z]": 2},
                )
            ],
        )
    )
    kb_text = render_to_str(
        render_panel(11, kb_state, theme, detail=True), width=160, no_color=True
    )
    assert "[bold red:1, z]:2" in kb_text


def test_pre_sanitization_slicing_and_control_sanitization() -> None:
    """AUD-008 & AUD-023: ANSI/OSC payloads are stripped before truncation and on single lines."""
    osc = "\x1b]8;;https://evil.test\x07visible_tail"
    assert "evil.test" not in truncate_terminal_text(osc, 8)
    assert truncate_terminal_text(osc, 8) == "visible_"
    assert tail_terminal_text(osc, 4) == "tail"
    assert "evil.test" not in tail_terminal_text(osc, 12)

    # Multi-line text with unterminated OSC on line 1 preserves line 2
    multiline = "ok\x1b]8;;https://evil.test\nsecond line"
    cleaned = sanitize_terminal_text(multiline)
    assert "evil.test" not in cleaned
    assert "second line" in cleaned

    # C1 ST (\x9c), C1 OSC (\x9d), and 3-byte charset (\x1b(B) stripped cleanly
    assert sanitize_terminal_text("a\x1b]8;;http://x\x9cb") == "ab"
    assert sanitize_terminal_text("a\x9d8;;http://x\x07b") == "ab"
    assert sanitize_terminal_text("a\x1b(Bb") == "ab"

    # Single-line sanitization collapses newlines for headers/banners
    assert "\n" not in sanitize_single_line_text("line1\nline2\x1b[31m!")
    assert "\n" not in estop_banner(RuntimeStatus(estop_engaged=True, estop_reason="a\nb"))

    # Unsanitized Text.append sites in config, cron, logs, and app header/footer
    theme = Theme()
    cfg_state = DashboardState(
        config=ConfigSummary(
            config_backups_present=True,
            config_backup_groups=[
                ConfigBackupGroup(
                    kind=ConfigBackupKind.GOOD,
                    reason="good",
                    newest_stamp="2026\x1b[2J-11-28",
                )
            ],
        )
    )
    assert "\x1b[2J" not in render_to_str(render_panel(5, cfg_state, theme), width=100)

    cron_state = DashboardState(
        cron_recovery=CronRecoveryState(
            ledgers=[CronRecoveryLedger(label="stuck\x1b[2J-jobs", count_24h=1, count_7d=1)]
        )
    )
    assert "\x1b[2J" not in render_to_str(render_panel(6, cron_state, theme), width=100)
    assert "\x1b[2J" not in render_to_str(
        render_panel(6, cron_state, theme, detail=True), width=140
    )


def test_logs_wrapped_lines_scroll_to_bottom_without_clipping() -> None:
    """AUD-012: jumping to bottom (G) with wrapped log lines fits viewport and shows newest line."""
    long_lines = [
        LogLine(
            timestamp="12:00:00",
            level="CRITICAL" if i == 19 else "WARN",
            message=f"entry-{i:02d} " + ("payload " * 25),
        )
        for i in range(20)
    ]
    state = DashboardState(logs=LogState(agent_lines=long_lines))
    width, height = 80, 24
    max_off = max_detail_scroll_offset(state, "agent", "", detail_height=height, detail_width=width)
    assert max_off > 0
    panel = render_logs(
        state,
        Theme(),
        detail=True,
        sub_view="agent",
        scroll_offset=999_999,
        detail_height=height,
        detail_width=width,
    )
    console = Console(width=width, no_color=True)
    rendered_rows = console.render_lines(panel, console.options.update(height=None), pad=False)
    assert len(rendered_rows) <= height
    text = render_to_str(panel, width=width, no_color=True)
    assert "entry-19" in text
    assert "↑ " in text

    top_text = render_to_str(
        render_logs(
            state,
            Theme(),
            detail=True,
            sub_view="agent",
            scroll_offset=0,
            detail_height=height,
            detail_width=width,
        ),
        width=width,
        no_color=True,
    )
    assert "↓ " in top_text


def test_formatting_rollover_and_non_finite_guards() -> None:
    """AUD-019, AUD-031, AUD-049: fmt_bytes rollover, fmt_usd -0.00/NaN, non-finite panel fields."""
    assert fmt_bytes(1024 * 1024 - 1) == "1.0 MB"
    assert fmt_bytes(1024**3 - 1) == "1.0 GB"
    assert fmt_usd(-0.001) == "$0.00"
    assert fmt_usd(float("nan")) == "—"
    assert fmt_usd(float("inf")) == "—"

    theme = Theme()
    nan_state = DashboardState(
        cron=CronState(last_tick_ago_seconds=float("nan")),
        disk=DiskUsageState(
            log_files=[
                LogFileUsage(name="agent.log", size_bytes=1024, growth_bytes_per_hour=float("inf"))
            ]
        ),
        curator=CuratorRun(
            run_present=True,
            managed_skill_count=1,
            skill_windows=[
                SkillCurationWindow(
                    name="sk1",
                    state="active",
                    days_until_stale=0.3,
                    days_until_archive=float("nan"),
                    patch_pending_reuse=True,
                )
            ],
        ),
        session_coordination=DashboardState().session_coordination.model_copy(
            update={
                "leases": [
                    SessionLease(key="k1", expires_in_seconds=float("nan")),
                ]
            }
        ),
        mcp_cache=MCPSchemaCache(
            mcp_cache_present=True,
            mcp_cached_server_count=2,
            mcp_cached_server_names=["srv1"],
            mcp_expired_entry_count=1,
            mcp_entries=[
                MCPCacheEntry(
                    name="srv1",
                    state=MCPCacheEntryState.EXPIRED,
                    ttl_ms=3_600_000.0,
                    age_seconds=3_660.0,
                )
            ],
        ),
    )
    for panel_num in (2, 6, 7, 12, 13):
        out = render_to_str(render_panel(panel_num, nan_state, theme, detail=True), width=160)
        assert "nan" not in out.lower()
        assert "inf" not in out.lower()

    # Expired MCP entry shows 1m since expiry (not 1h since written_at) and (+1 more)
    ov_text = render_to_str(render_panel(7, nan_state, theme, detail=True), width=160)
    assert "1h ttl elapsed 1m ago" in ov_text
    assert "(+1 more)" in ov_text

    # Curator shows <1d (not 0d) and unreused marker
    cur_text = render_to_str(render_panel(13, nan_state, theme, detail=True), width=160)
    assert "<1d" in cur_text
    assert "unreused" in cur_text


def test_tokens_and_sessions_cost_alignment() -> None:
    """AUD-032: Tokens & Sessions agree on actual_cost_usd > 0 and per-row estimation."""
    theme = Theme()
    state = DashboardState(
        tokens_total=TokenSummary(total_cost_usd=5.0, cost_is_estimated=True),
        sessions=[
            SessionInfo(
                session_id="sess_billed_1",
                actual_cost_usd=2.50,
                estimated_cost_usd=9.99,
                cost_status="",
            ),
            SessionInfo(
                session_id="sess_est_2",
                actual_cost_usd=0.0,
                estimated_cost_usd=1.25,
                cost_status="estimated",
            ),
        ],
        token_analytics=TokenAnalytics(
            windows=[
                TokenWindowSummary(
                    label="7d",
                    session_count=1,
                    total_cost_usd=2.50,
                    cost_is_estimated=False,
                )
            ],
            by_provider=[
                TokenBreakdown(
                    label="openai",
                    session_count=1,
                    total_cost_usd=2.50,
                    cost_is_estimated=False,
                )
            ],
        ),
    )
    tok_text = render_to_str(render_panel(3, state, theme, detail=True), width=160, no_color=True)
    sess_text = render_to_str(render_panel(2, state, theme, detail=True), width=160, no_color=True)
    # Billed session shows $2.50 (without ~) in both panels
    assert "$2.50" in tok_text
    assert "~$2.50" not in tok_text
    assert "$2.50" in sess_text
    assert "~$2.50" not in sess_text
    # Estimated session shows ~$1.25 in both panels
    assert "~$1.25" in tok_text
    assert "~$1.25" in sess_text


def test_app_csi_input_wedge_and_view_state_scroll_reset(hermes_home: Path) -> None:
    """AUD-024 & AUD-049: malformed CSI never wedges keys; Tab/filter reset scroll; signals restored."""
    # Incomplete CSI followed by Enter/Esc/digit must NOT swallow the next keys
    keys, rem = _decode_input_keys_with_remainder(b"\x1b[1\rq")
    assert keys == ["\r", "q"]
    assert rem == b""

    keys2, rem2 = _decode_input_keys_with_remainder(b"\x1b[1\x1b[A")
    assert keys2 == ["\x1b[A"]
    assert rem2 == b""

    # Oversized CSI parameter run is dropped rather than growing pending unboundedly
    keys3, rem3 = _decode_input_keys_with_remainder(b"\x1b[" + b"1" * 40)
    assert keys3 == []
    assert rem3 == b""

    # ViewState resets scroll_offset on Tab and filter edits
    vs = ViewState()
    vs.scroll_offset = 12
    vs.cycle_log_view_in(("agent", "gateway"))
    assert vs.scroll_offset == 0
    vs.scroll_offset = 5
    vs.append_filter_char("e")
    assert vs.scroll_offset == 0
    vs.scroll_offset = 4
    vs.pop_filter_char()
    assert vs.scroll_offset == 0

    # DashboardApp.run restores signal handlers and sanitizes header/footer controls
    app = DashboardApp(hermes_home, no_color=True)
    try:
        header = app._build_header(
            DashboardState(
                profile_mode_label="profile:x\x1b[2J\ninject",
                runtime=RuntimeStatus(banner="OFFLINE\x1b[31m\nLINE2"),
            )
        )
        assert "\x1b" not in header.plain
        assert "\n" not in header.plain

        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)
        # Trigger immediate stop during initial collect so run() exits cleanly
        orig_collect = app._collector.collect

        def stop_during_collect():
            res = orig_collect()
            app._stop_requested.set()
            return res

        app._collector.collect = stop_during_collect  # type: ignore[method-assign]
        app.run()
        assert signal.getsignal(signal.SIGINT) == prev_int
        assert signal.getsignal(signal.SIGTERM) == prev_term
    finally:
        app.close()


def test_panel_ux_and_consistency_fixes() -> None:
    """AUD-033 & AUD-049: empty gates, dedup, unrendered fields, profiles clock/dups, tools ?."""
    theme = Theme()

    # Operations: unparsed live manifest & None pending age & subgoals & live task goal
    ops_state = DashboardState(
        operations=OperationsState(
            delegation_live_unparsed_count=1,
            pending_action_total=1,
            pending_actions=[PendingActionSubsystem(subsystem="skills", count=1)],
            goal_count=1,
            goals=[GoalSummary(session_id="s1", goal="ship", subgoal_count=3)],
            delegation_live_manifests=[
                DelegationLiveManifest(
                    delegation_id="d1",
                    task_count=1,
                    tasks=[DelegationLiveTask(index=0, status="running", goal="build widget")],
                )
            ],
        )
    )
    ops_compact = render_to_str(render_panel(12, ops_state, theme), width=120, no_color=True)
    assert "oldest —" in ops_compact
    ops_detail = render_to_str(
        render_panel(12, ops_state, theme, detail=True), width=160, no_color=True
    )
    assert "No operations artifacts found" not in ops_detail
    assert "3 subgoals" in ops_detail
    assert "build widget" in ops_detail

    # Kanban: deduplicated compact breaker IDs + detail reused count & last_failure_error & run PID
    kb_task = KanbanTaskSummary(
        task_id="T-1",
        status="blocked",
        breaker_tripped=True,
        consecutive_failures=3,
        breaker_limit=3,
        last_failure_error="worker crashed",
    )
    kb_state = DashboardState(
        kanban=KanbanState(
            db_present=True,
            worker_pid_reused_count=2,
            active_tasks=[kb_task],
            problem_tasks=[kb_task],
            recent_runs=[
                KanbanRunSummary(
                    run_id=1,
                    task_id="T-1",
                    status="failed",
                    worker_pid=4242,
                    worker_identity=WorkerIdentity.REUSED,
                )
            ],
        )
    )
    kb_compact = render_to_str(render_panel(11, kb_state, theme), width=120, no_color=True)
    assert kb_compact.count("T-1") == 1
    kb_detail = render_to_str(
        render_panel(11, kb_state, theme, detail=True), width=180, no_color=True
    )
    assert "Reused Worker PIDs" in kb_detail
    assert "worker crashed" in kb_detail
    assert "4242 reused" in kb_detail

    # Gateway: unfinished update shown even with empty last_update_outcome, no "finished — ago"
    gw_state = DashboardState(
        gateway=GatewayState(update_receipt_unfinished=True, update_pending_manual_serve_count=1)
    )
    gw_detail = render_to_str(
        render_panel(1, gw_state, theme, detail=True), width=160, no_color=True
    )
    assert "Updates" in gw_detail
    assert "finished — ago" not in gw_detail

    # Profiles: duplicate credentials shown even with 0 discovered profiles
    prof_state = DashboardState(
        profiles=ProfilesState(
            duplicate_platform_credentials=[
                DuplicatePlatformCredential(
                    key="SLACK_BOT_TOKEN", platform="slack", profiles=["default", "work"]
                )
            ]
        )
    )
    prof_detail = render_to_str(
        render_panel(9, prof_state, theme, detail=True), width=160, no_color=True
    )
    assert "SLACK_BOT_TOKEN" in prof_detail

    # Cron: repeat_times == 0 renders 0/0, not 0/∞
    cron_state = DashboardState(
        cron=CronState(jobs=[CronJob(job_id="j1", name="Zero", repeat_times=0)])
    )
    cron_detail = render_to_str(
        render_panel(6, cron_state, theme, detail=True), width=160, no_color=True
    )
    assert "repeat 0/0" in cron_detail

    # Config: singular "1 finding" and auxiliary slot names
    cfg_state = DashboardState(
        config=ConfigSummary(stale_root_keys=["model"], auxiliary_slots=["vision"])
    )
    cfg_compact = render_to_str(render_panel(5, cfg_state, theme), width=120, no_color=True)
    assert "1 finding" in cfg_compact
    assert "1 findings" not in cfg_compact
    cfg_detail = render_to_str(
        render_panel(5, cfg_state, theme, detail=True), width=160, no_color=True
    )
    assert "1 (vision)" in cfg_detail

    # Tools: UNVERIFIED worker identity renders '?'
    tools_state = DashboardState(
        background_processes=[
            BackgroundProcessInfo(
                session_id="s1",
                pid=999,
                alive=True,
                identity=WorkerIdentity.UNVERIFIED,
            )
        ]
    )
    tools_detail = render_to_str(
        render_panel(4, tools_state, theme, detail=True), width=160, no_color=True
    )
    assert "999 ?" in tools_detail

    # Overview: plugin_scan_truncated shows Plugins section even when plugins list is empty
    ov_state = DashboardState(skills_memory=SkillsMemory(plugin_scan_truncated=True))
    ov_detail = render_to_str(
        render_panel(7, ov_state, theme, detail=True), width=160, no_color=True
    )
    assert "Plugins" in ov_detail
    assert "truncated" in ov_detail

    # Sessions: compression warnings scan beyond sessions[:10] and search covers display_name
    many_sessions = [SessionInfo(session_id=f"s_{i:02d}") for i in range(15)]
    many_sessions[12].compression_failure_error = "deep compression failure"
    many_sessions[12].display_name = "unicorn-branch-session"
    sess_state = DashboardState(sessions=many_sessions)
    sess_detail = render_to_str(
        render_panel(2, sess_state, theme, detail=True, filter_query="unicorn-branch"),
        width=160,
        no_color=True,
    )
    assert "deep compression failure" in sess_detail
    assert math.isfinite(1.0)
