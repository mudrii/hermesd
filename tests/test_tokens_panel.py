"""Tests for the [3] Tokens / Cost panel."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from hermesd.app import DashboardApp
from hermesd.models import (
    DailyUsage,
    DashboardState,
    ModelUsage,
    SessionInfo,
    TokenAnalytics,
    TokenBreakdown,
    TokenSummary,
    TopSession,
    UsageAnalytics,
)
from hermesd.panels.formatting import sparkline
from hermesd.panels.tokens import render_tokens
from hermesd.theme import Theme
from tests.conftest import render_to_str


def test_tokens_detail_caps_session_table_with_footer() -> None:
    sessions = [SessionInfo(session_id=f"sess_{i:04d}") for i in range(55)]
    rendered = render_to_str(render_tokens(DashboardState(sessions=sessions), Theme(), detail=True))
    assert "… and 5 more" in rendered


def test_tokens_detail_no_footer_when_under_cap() -> None:
    sessions = [SessionInfo(session_id=f"sess_{i:04d}") for i in range(3)]
    rendered = render_to_str(render_tokens(DashboardState(sessions=sessions), Theme(), detail=True))
    assert "… and" not in rendered


def test_collected_cost_estimates_are_labelled_consistently(tmp_path: Path, monkeypatch) -> None:
    """Given a reported status with no price, both panels identify the fallback estimate."""
    with closing(sqlite3.connect(tmp_path / "state.db")) as writer:
        writer.executescript("""
            CREATE TABLE sessions (
                id TEXT, source TEXT, model TEXT, started_at REAL,
                estimated_cost_usd REAL, actual_cost_usd REAL, cost_status TEXT, input_tokens INTEGER
            );
            CREATE TABLE messages (session_id TEXT, content TEXT, tool_name TEXT);
            INSERT INTO sessions VALUES ('estimated', 'cli', 'demo', 1, NULL, NULL, 'reported', 1000000);
            INSERT INTO sessions VALUES ('included', 'cli', 'demo', 2, 1.25, 0, 'included', 100);
        """)
    monkeypatch.setenv("COLUMNS", "160")
    with closing(DashboardApp(tmp_path, refresh_rate=5, no_color=True)) as app:
        for panel in (2, 3):
            lines = app.render_snapshot_text(panel).splitlines()
            assert any("stimated" in line and "~$2.50" in line for line in lines)
            assert any(
                "included" in line and "$0.00" in line and "~$" not in line for line in lines
            )


def test_usage_window_totals_include_models_outside_the_display_limit(tmp_path: Path, monkeypatch):
    """Given 51 models and a repeated model, token windows count input+output tokens and serialize."""
    now = time.time()
    with closing(sqlite3.connect(tmp_path / "state.db")) as writer:
        writer.executescript("""
            CREATE TABLE sessions (id TEXT, started_at REAL);
            CREATE TABLE messages (session_id TEXT, content TEXT, tool_name TEXT);
            CREATE TABLE session_model_usage (
                model TEXT, billing_provider TEXT, task TEXT, last_seen REAL,
                input_tokens INTEGER, output_tokens INTEGER
            );
        """)
        writer.executemany(
            "INSERT INTO session_model_usage VALUES (?, 'p1', '', ?, 1000, 500)",
            [(f"model-{i}", now) for i in range(51)],
        )
        writer.execute(
            "INSERT INTO session_model_usage VALUES ('model-0', 'p2', 'title', ?, 2000, 500)",
            (now - 2 * 86_400,),
        )
        writer.commit()
    monkeypatch.setenv("COLUMNS", "160")
    with closing(DashboardApp(tmp_path, refresh_rate=5, no_color=True)) as app:
        result = app.render_snapshot_text(3)
        payload = json.loads(app.render_snapshot_json(3))
    # 51 * (1000 + 500) = 76,500; 7d adds 2,500 = 79,000 across the same 51 distinct models
    assert "24h 51 models  76.5K tok" in result
    assert "7d 51 models  79.0K tok" in result
    analytics = payload["state"]["token_analytics"]
    assert analytics["model_usage_24h_totals"] == {"model_count": 51, "token_count": 76500}
    assert analytics["model_usage_7d_totals"] == {"model_count": 51, "token_count": 79000}


def test_model_usage_without_timestamps_reports_only_lifetime_usage(
    tmp_path: Path, monkeypatch
) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as writer:
        writer.executescript("""
            CREATE TABLE sessions (id TEXT, started_at REAL);
            CREATE TABLE messages (session_id TEXT, content TEXT, tool_name TEXT);
            CREATE TABLE session_model_usage (model TEXT, input_tokens INTEGER);
            INSERT INTO session_model_usage VALUES ('fixture-model', 250);
        """)
    monkeypatch.setenv("COLUMNS", "160")
    with closing(DashboardApp(tmp_path, no_color=True)) as app:
        rendered = app.render_snapshot_text(3)
        analytics = json.loads(app.render_snapshot_json(3))["state"]["token_analytics"]

    assert "fixture-model" in rendered
    assert "24h unavailable" in rendered
    assert "7d unavailable" in rendered
    assert analytics["model_usage_all"][0]["input_tokens"] == 250
    for window in ("24h", "7d"):
        assert analytics[f"model_usage_{window}"] == []
        assert analytics[f"model_usage_{window}_totals"] is None


def test_session_info_has_authoritative_cost_truth_table() -> None:
    """Explicit cost_is_estimated overrides status/actual heuristics; None preserves fallback."""
    assert SessionInfo(session_id="a", cost_is_estimated=False).has_authoritative_cost is True
    assert (
        SessionInfo(
            session_id="b", actual_cost_usd=1.5, cost_status="reported", cost_is_estimated=True
        ).has_authoritative_cost
        is False
    )
    assert SessionInfo(session_id="c", actual_cost_usd=0.25).has_authoritative_cost is True
    assert SessionInfo(session_id="d", cost_status="included").has_authoritative_cost is True
    assert SessionInfo(session_id="e", cost_status="estimated").has_authoritative_cost is False


def _usage_state() -> DashboardState:
    return DashboardState(
        tokens_today=TokenSummary(input_tokens=100, output_tokens=50, total_cost_usd=0.5),
        tokens_total=TokenSummary(input_tokens=900, output_tokens=200, total_cost_usd=1.5),
        token_analytics=TokenAnalytics(
            usage_source="session_model_usage",
            model_usage_all=[
                ModelUsage(
                    model="gpt-5.4",
                    provider="openai",
                    api_calls=7,
                    input_tokens=100_000,
                    output_tokens=20_000,
                    cache_read_tokens=5_000,
                    estimated_cost_usd=0.9,
                    actual_cost_usd=0.55,
                    has_actual_cost=True,
                ),
                ModelUsage(
                    model="claude-opus",
                    provider="anthropic",
                    api_calls=3,
                    input_tokens=40_000,
                    output_tokens=8_000,
                    estimated_cost_usd=0.30,
                ),
                ModelUsage(
                    model="gpt-5.4-mini",
                    provider="openai",
                    task="title",
                    api_calls=2,
                    input_tokens=900,
                    estimated_cost_usd=0.01,
                ),
            ],
            model_usage_24h=[ModelUsage(model="gpt-5.4", provider="openai", input_tokens=10_000)],
            model_usage_7d=[ModelUsage(model="gpt-5.4", provider="openai", input_tokens=90_000)],
        ),
    )


def _legacy_state() -> DashboardState:
    return DashboardState(
        sessions=[SessionInfo(session_id="sess_legacy", model="legacy-model")],
        token_analytics=TokenAnalytics(
            by_model=[TokenBreakdown(label="legacy-model", session_count=1, input_tokens=10)],
        ),
    )


def test_compact_shows_top_models_from_usage_table() -> None:
    rendered = render_to_str(render_tokens(_usage_state(), Theme()), width=100)

    assert "gpt-5.4" in rendered
    assert "claude-opus" in rendered


def test_compact_omits_model_line_when_usage_table_absent() -> None:
    rendered = render_to_str(render_tokens(_legacy_state(), Theme()), width=100)

    assert "Models" not in rendered


def test_detail_uses_usage_table_with_actual_and_estimated_costs() -> None:
    rendered = render_to_str(render_tokens(_usage_state(), Theme(), detail=True), width=140)

    assert "By Model" in rendered
    assert "$0.55" in rendered
    assert "est." in rendered
    # Task-tagged rows collapse into the aux subtotal.
    assert "aux (1)" in rendered
    assert "gpt-5.4-mini" not in rendered
    assert "24h" in rendered


def test_detail_keeps_session_model_breakdown_when_usage_source_is_sessions() -> None:
    rendered = render_to_str(render_tokens(_legacy_state(), Theme(), detail=True), width=140)

    assert "legacy-model" in rendered
    assert "aux" not in rendered


def test_compact_omits_models_line_when_every_row_is_task_tagged() -> None:
    # Auxiliary (task-tagged) usage never earns the compact Models line.
    state = DashboardState(
        token_analytics=TokenAnalytics(
            usage_source="session_model_usage",
            model_usage_all=[
                ModelUsage(model="gpt-5.4-mini", provider="openai", task="title", api_calls=2)
            ],
        )
    )
    rendered = render_to_str(render_tokens(state, Theme()), width=100, no_color=True)

    assert "Models" not in rendered


def test_detail_omits_aux_row_when_no_task_tagged_models() -> None:
    state = _usage_state()
    state.token_analytics.model_usage_all = [
        usage for usage in state.token_analytics.model_usage_all if not usage.task
    ]

    rendered = render_to_str(render_tokens(state, Theme(), detail=True), width=140, no_color=True)

    assert "By Model" in rendered
    assert "gpt-5.4" in rendered
    assert "aux" not in rendered


def test_detail_escapes_markup_hostile_model_names() -> None:
    state = _usage_state()
    state.token_analytics.model_usage_all[0].model = "[/] evil [x]\x1b[2Jmodel"

    rendered = render_to_str(render_tokens(state, Theme(), detail=True), width=160)

    assert "[/]" in rendered
    assert "[x]" in rendered
    assert "\x1b[2J" not in rendered


def _mixed_usage_state() -> DashboardState:
    return DashboardState(
        token_analytics=TokenAnalytics(
            usage_source="session_model_usage",
            model_usage_all=[
                ModelUsage(
                    model="gpt-5.4",
                    provider="openai",
                    api_calls=5,
                    input_tokens=1000,
                    output_tokens=100,
                    estimated_cost_usd=3.00,
                    actual_cost_usd=1.00,
                    has_actual_cost=True,
                    reported_cost_usd=1.00,
                    estimated_only_cost_usd=2.00,
                    reported_row_count=1,
                    row_count=2,
                ),
                ModelUsage(
                    model="claude-opus",
                    provider="anthropic",
                    api_calls=2,
                    input_tokens=500,
                    output_tokens=50,
                    estimated_cost_usd=0.40,
                    estimated_only_cost_usd=0.40,
                    row_count=1,
                ),
                ModelUsage(
                    model="gpt-5.4-mini",
                    provider="openai",
                    task="title",
                    api_calls=3,
                    input_tokens=100,
                    output_tokens=10,
                    estimated_cost_usd=0.05,
                    actual_cost_usd=0.02,
                    has_actual_cost=True,
                    reported_cost_usd=0.02,
                    estimated_only_cost_usd=0.03,
                    reported_row_count=1,
                    row_count=2,
                ),
            ],
        ),
    )


def test_detail_labels_mixed_actual_and_estimated_group() -> None:
    rendered = render_to_str(render_tokens(_mixed_usage_state(), Theme(), detail=True), width=140)

    # The estimate-only rows are shown, not silently dropped behind the actuals.
    assert "$1.00 + $2.00 est." in rendered


def test_detail_all_estimated_group_keeps_est_suffix() -> None:
    rendered = render_to_str(render_tokens(_mixed_usage_state(), Theme(), detail=True), width=140)

    assert "$0.40 est." in rendered


def test_aux_subtotal_uses_identical_mixed_semantics() -> None:
    rendered = render_to_str(render_tokens(_mixed_usage_state(), Theme(), detail=True), width=140)

    assert "aux (1)" in rendered
    assert "$0.02 + $0.03 est." in rendered


def test_detail_all_actual_group_shows_plain_cost() -> None:
    state = DashboardState(
        token_analytics=TokenAnalytics(
            usage_source="session_model_usage",
            model_usage_all=[
                ModelUsage(
                    model="gpt-5.4",
                    provider="openai",
                    api_calls=4,
                    input_tokens=800,
                    output_tokens=80,
                    actual_cost_usd=0.75,
                    has_actual_cost=True,
                    reported_cost_usd=0.75,
                    reported_row_count=2,
                    row_count=2,
                ),
            ],
        ),
    )
    rendered = render_to_str(render_tokens(state, Theme(), detail=True), width=140)

    assert "$0.75" in rendered
    assert "est." not in rendered


def test_detail_authoritative_zero_cost_group_shows_plain_zero() -> None:
    state = DashboardState(
        token_analytics=TokenAnalytics(
            usage_source="session_model_usage",
            model_usage_all=[
                ModelUsage(
                    model="gpt-5.4-mini",
                    provider="openai",
                    api_calls=2,
                    input_tokens=300,
                    output_tokens=30,
                    reported_cost_usd=0.0,
                    reported_row_count=1,
                    row_count=1,
                ),
            ],
        ),
    )
    rendered = render_to_str(render_tokens(state, Theme(), detail=True), width=140)

    assert "$0.00" in rendered
    assert "est." not in rendered


def test_model_usage_cost_split_fields_serialize_in_snapshot() -> None:
    state = _mixed_usage_state()
    payload = state.model_dump(mode="json")
    first = payload["token_analytics"]["model_usage_all"][0]
    assert first["reported_cost_usd"] == 1.00
    assert first["estimated_only_cost_usd"] == 2.00
    assert first["reported_row_count"] == 1
    assert first["row_count"] == 2


def _analytics_state() -> DashboardState:
    daily = [DailyUsage(day=f"2026-09-{day:02d}") for day in range(11, 25)]
    daily[-1] = DailyUsage(
        day="2026-09-24",
        sessions=3,
        input_tokens=120_000,
        output_tokens=30_000,
        api_calls=17,
        total_cost_usd=1.25,
        cost_is_estimated=False,
    )
    daily[-2] = DailyUsage(day="2026-09-23", sessions=1, input_tokens=10_000, total_cost_usd=0.1)
    return DashboardState(
        usage_analytics=UsageAnalytics(
            daily=daily,
            by_source_24h=[
                TokenBreakdown(
                    label="telegram", session_count=2, input_tokens=5_000, total_cost_usd=0.4
                )
            ],
            by_source_7d=[
                TokenBreakdown(
                    label="telegram", session_count=4, input_tokens=9_000, total_cost_usd=0.9
                ),
                TokenBreakdown(label="cron", session_count=40, input_tokens=80_000),
            ],
            top_sessions_7d=[
                TopSession(
                    session_id="20260924_abcdef12",
                    title="[/] evil [x]\x1b[2Jtitle",
                    source="telegram",
                    model="gpt-5.4",
                    input_tokens=50_000,
                    output_tokens=5_000,
                    total_cost_usd=0.75,
                    cost_is_estimated=False,
                )
            ],
        )
    )


def test_tokens_detail_renders_daily_usage_table() -> None:
    rendered = render_to_str(render_tokens(_analytics_state(), Theme(), detail=True), width=160)

    assert "Daily Usage (14d)" in rendered
    assert "09-24" in rendered
    # Like upstream's daily series, only days with sessions get a row.
    assert "09-11" not in rendered
    assert "$1.25" in rendered
    assert "~$0.10" in rendered
    assert "17" in rendered


def test_tokens_detail_renders_source_breakdown_for_both_windows() -> None:
    rendered = render_to_str(render_tokens(_analytics_state(), Theme(), detail=True), width=160)

    assert "By Source" in rendered
    source_lines = [line for line in rendered.splitlines() if "telegram" in line]
    assert any("5.0K" in line and "9.0K" in line for line in source_lines)
    cron_line = next(line for line in rendered.splitlines() if "cron" in line)
    assert "40" in cron_line


def test_tokens_detail_renders_top_sessions_with_escaped_title() -> None:
    rendered = render_to_str(render_tokens(_analytics_state(), Theme(), detail=True), width=160)

    assert "Top Sessions (7d)" in rendered
    assert "abcdef12" in rendered
    assert "[/] evil [x]" in rendered
    assert "\x1b[2J" not in rendered
    assert "gpt-5.4" in rendered
    assert "$0.75" in rendered


def test_tokens_detail_omits_analytics_sections_without_data() -> None:
    rendered = render_to_str(render_tokens(DashboardState(), Theme(), detail=True), width=160)

    assert "Daily Usage" not in rendered
    assert "By Source" not in rendered
    assert "Top Sessions" not in rendered


def test_tokens_compact_shows_daily_token_sparkline() -> None:
    rendered = render_to_str(render_tokens(_analytics_state(), Theme()), width=80)

    assert "14d" in rendered
    assert "▁" * 12 + "▂█" in rendered


def test_tokens_compact_hides_sparkline_without_usage() -> None:
    state = DashboardState(
        usage_analytics=UsageAnalytics(daily=[DailyUsage(day="2026-09-24")] * 14)
    )
    rendered = render_to_str(render_tokens(state, Theme()), width=80)

    assert "14d" not in rendered


def test_sparkline_scales_to_the_largest_value() -> None:
    assert sparkline([0, 1, 4, 8]) == "▁▂▅█"
    assert sparkline([0, 0]) == "▁▁"
    assert sparkline([]) == ""


def test_oversized_token_count_from_sqlite_renders_bounded_snapshots(hermes_home) -> None:
    """SQLite keeps a TEXT value in an INTEGER column, and Pydantic coerces the
    underscore-separated digits into an arbitrary-precision int. Every accepted
    count must format: panel 3, the overview, and the JSON dump all complete."""
    import sqlite3
    import time

    from hermesd.app import DashboardApp

    conn = sqlite3.connect(str(hermes_home / "state.db"))
    conn.executescript(
        "CREATE TABLE sessions ("
        "id TEXT, source TEXT, started_at REAL, ended_at REAL, input_tokens INTEGER);"
    )
    conn.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?)",
        ("s1", "cli", time.time(), None, "_".join(["9"] * 400)),
    )
    conn.commit()
    conn.close()

    app = DashboardApp(hermes_home, no_color=True)
    try:
        state = app._collector.collect()
        panel_text = app.render_snapshot_text(panel_num=3)
        overview_text = app.render_snapshot_text()
        json_text = app.render_snapshot_json()
    finally:
        app.close()

    assert state.sessions[0].input_tokens == 10**400 - 1
    assert ">=999T" in panel_text
    for output in (panel_text, overview_text, json_text):
        assert len(output) < 100_000
