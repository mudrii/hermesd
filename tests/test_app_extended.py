from __future__ import annotations

import base64
import io
import json
import re
import threading
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.layout import Layout
from rich.text import Text

from hermesd import __version__
from hermesd.app import (
    _LOG_PANEL_NUM,
    _OSC52_MAX_BYTES,
    _OSC52_TRUNCATION_MARKER,
    _PROFILES_PANEL_NUM,
    _SESSIONS_PANEL_NUM,
    DashboardApp,
    _decode_input_keys_with_remainder,
    _health_style,
    _normalize_json_payload,
    _panel_num_by_name,
    _panel_shortcut_label,
    _truncate_for_osc52,
)
from hermesd.models import (
    ApiRunReservationsState,
    CronExecution,
    CronExecutionsState,
    CronJob,
    CronState,
    DashboardState,
    DesktopPluginInfo,
    GatewayState,
    HealthSummary,
    HostedRoomState,
    LogLine,
    LogState,
    LogStream,
    MigrationProfileRecord,
    MigrationState,
    OperationsState,
    PluginInfo,
    RuntimeStatus,
    SessionInfo,
)
from hermesd.panels import PANEL_NAMES
from hermesd.theme import Theme, load_theme
from tests.conftest import render_to_str


def _join_finished(thread: threading.Thread | None, timeout: float = 5.0) -> None:
    """Join a background worker and fail loudly if it is still running."""
    assert thread is not None
    thread.join(timeout=timeout)
    assert not thread.is_alive(), "background thread did not finish in time"


def test_panel_name_constants_resolve():
    assert PANEL_NAMES[_LOG_PANEL_NUM] == "Logs"
    assert PANEL_NAMES[_SESSIONS_PANEL_NUM] == "Sessions"
    assert PANEL_NAMES[_PROFILES_PANEL_NUM] == "Profiles"


def _footer(
    app: DashboardApp, state: DashboardState | None = None, input_error: str | None = None
) -> Text:
    return app._build_footer(
        app._state if state is None else state,
        app._theme,
        app._snapshot_view_state(),
        input_error,
    )


def test_panel_name_lookup_fails_with_context():
    with pytest.raises(RuntimeError, match="Required panel missing: Missing Panel"):
        _panel_num_by_name("Missing Panel")


def test_handle_key_refresh(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    result = app.handle_key("r")
    assert result == "refresh"
    assert app._force_refresh.is_set()
    app.close()


def test_handle_key_acquires_view_lock(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    entered = 0

    class RecordingLock:
        def __enter__(self):
            nonlocal entered
            entered += 1

        def __exit__(self, exc_type, exc, traceback):
            return None

    app._view_lock = RecordingLock()

    assert app.handle_key("q") == "quit"
    assert entered == 1
    app.close()


def test_handle_key_help_toggle(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    assert app._view.show_help is False
    app.handle_key("?")
    assert app._view.show_help is True
    app.handle_key("?")
    assert app._view.show_help is False
    app.close()


def test_handle_key_escape_closes_help_before_detail(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.enter_detail(2)
    app._view.show_help = True

    app.handle_key("\x1b")

    assert app._view.show_help is False
    assert app._view.mode == "detail"
    assert app._view.detail_panel == 2

    app.handle_key("\x1b")

    assert app._view.mode == "overview"
    app.close()


def test_handle_key_j_k_ignored_when_view_not_scrollable(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)

    app.handle_key("j")
    app.handle_key("j")

    assert app._view.scroll_offset == 0
    app._view.scroll_offset = 2
    app.handle_key("k")
    assert app._view.scroll_offset == 2
    app.close()


def test_handle_key_c_copies_current_view(populated_hermes_home: Path, monkeypatch):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)
    expected = "stable current view"
    monkeypatch.setattr(app, "render_current_view_text", lambda: expected)
    app.handle_key("c")
    copied = buffer.getvalue()
    assert "]52;c;" in copied
    assert _decoded_osc52_payload(copied) == expected
    app.close()


def _decoded_osc52_payload(output: str) -> str:
    match = re.search(r"\]52;c;([A-Za-z0-9+/=]+)\a", output)
    assert match is not None
    return base64.b64decode(match.group(1)).decode()


def test_handle_key_f_toggles_focus_mode(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("f")
    assert app._view.mode == "detail"
    assert app._view.detail_panel == 1
    app.handle_key("f")
    assert app._view.mode == "overview"
    app.close()


def test_handle_key_f_reuses_last_selected_panel(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("5")
    app.handle_key("f")
    assert app._view.mode == "overview"
    app.handle_key("f")
    assert app._view.mode == "detail"
    assert app._view.detail_panel == 5
    app.close()


def test_handle_key_scroll_in_detail(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("8")
    app.handle_key("j")
    assert app._view.scroll_offset == 1
    app.handle_key("j")
    assert app._view.scroll_offset == 2
    app.handle_key("k")
    assert app._view.scroll_offset == 1
    app.close()


def test_handle_key_tab_cycles_log_view(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("8")
    assert app._view.detail_panel == 8
    assert app._view.log_sub_view == "agent"
    app.handle_key("\t")
    assert app._view.log_sub_view == "gateway"
    app.handle_key("\t")
    assert app._view.log_sub_view == "errors"
    app.handle_key("\t")
    assert app._view.log_sub_view == "cron"
    app.close()


def test_handle_key_tab_ignored_outside_logs(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("3")
    app.handle_key("\t")
    assert app._view.log_sub_view == "agent"
    app.close()


def test_handle_key_slash_enters_filter_mode_in_sessions(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("2")
    app.handle_key("/")
    assert app._view.filter_edit_mode is True
    assert app._view.filter_query == ""
    app.close()


def test_handle_key_filter_text_and_enter(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("8")
    app.handle_key("/")
    app.handle_key("e")
    app.handle_key("r")
    app.handle_key("r")
    assert app._view.filter_query == "err"
    assert app._view.filter_edit_mode is True
    app.handle_key("\r")
    assert app._view.filter_edit_mode is False
    assert app._view.filter_query == "err"
    app.close()


def test_filter_edit_mode_treats_command_keys_as_text(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("2")
    app.handle_key("/")

    assert app.handle_key("q") is None
    assert app.handle_key("r") is None
    assert app.handle_key("s") is None
    assert app.handle_key("1") is None

    assert app._view.filter_query == "qrs1"
    assert app._view.session_sort == "recent"
    assert app._view.detail_panel == 2
    assert not app._force_refresh.is_set()
    app.close()


def test_handle_key_filter_backspace(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("2")
    app.handle_key("/")
    app.handle_key("a")
    app.handle_key("b")
    app.handle_key("\x7f")
    assert app._view.filter_query == "a"
    app.close()


def test_handle_key_escape_exits_filter_mode_before_detail(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("2")
    app.handle_key("/")
    app.handle_key("x")
    app.handle_key("\x1b")
    assert app._view.mode == "detail"
    assert app._view.detail_panel == 2
    assert app._view.filter_edit_mode is False
    assert app._view.filter_query == "x"
    app.close()


def test_handle_key_slash_ignored_outside_filter_panels(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("5")
    app.handle_key("/")
    assert app._view.filter_edit_mode is False
    assert app._view.filter_query == ""
    app.close()


def test_handle_key_s_cycles_session_sort(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("2")
    assert app._view.session_sort == "recent"
    app.handle_key("s")
    assert app._view.session_sort == "cost"
    app.handle_key("s")
    assert app._view.session_sort == "tokens"
    app.handle_key("s")
    assert app._view.session_sort == "recent"
    app.close()


def test_digit_key_for_current_detail_panel_preserves_filter_state(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("2")
    app._view.filter_query = "source:cli"
    app._view.scroll_offset = 3
    app._view.session_sort = "cost"

    app.handle_key("2")

    assert app._view.filter_query == "source:cli"
    assert app._view.scroll_offset == 3
    assert app._view.session_sort == "cost"
    app.close()


def test_handle_key_s_ignored_outside_sessions(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("8")
    app.handle_key("s")
    assert app._view.session_sort == "recent"
    app.close()


def test_handle_key_g_and_big_g_jump_scroll(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("8")
    app.handle_key("j")
    app.handle_key("j")
    assert app._view.scroll_offset == 2
    app.handle_key("G")
    assert app._view.scroll_offset > 2
    app.handle_key("g")
    assert app._view.scroll_offset == 0
    app.close()


def test_footer_advertises_top_bottom_only_for_scrollable_detail_panels(
    populated_hermes_home: Path,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    state = app._state

    app.handle_key("7")
    skills_footer = _footer(app, state).plain
    assert "Scroll" in skills_footer
    assert "Top/bottom" in skills_footer

    app.handle_key("8")
    logs_footer = _footer(app, state).plain
    assert "Scroll" in logs_footer
    assert "Top/bottom" in logs_footer

    app.handle_key("2")
    sessions_footer = _footer(app, state).plain
    assert "Scroll" in sessions_footer
    assert "Top/bottom" in sessions_footer

    app.handle_key("5")
    config_footer = _footer(app, state).plain
    # The Config detail is longer than a default terminal (72 lines against a
    # 22-line viewport at 80x24), so its corrupt-snapshot alert is only
    # reachable if the panel scrolls.
    assert "Scroll" in config_footer
    assert "Top/bottom" in config_footer
    app.close()


def test_jump_bottom_then_scroll_up_changes_logs_offset(populated_hermes_home: Path):
    """After G, the stored offset is clamped on render so k moves off the bottom."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    lines = [LogLine(message=f"line {i}") for i in range(15)]
    app._set_state(app._state.model_copy(update={"logs": LogState(agent_lines=lines)}))
    # 20 rows leave an 18-row body: 8 rows of Logs chrome + a 10-line window.
    app._console = Console(file=io.StringIO(), width=120, height=20)
    app.handle_key("8")
    app.handle_key("G")
    app._build_layout()
    assert app._view.scroll_offset == 5  # 15 lines - 10 visible
    app.handle_key("k")
    assert app._view.scroll_offset == 4
    app.close()


def test_jump_bottom_then_scroll_up_changes_skills_offset(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    plugins = [PluginInfo(name=f"agent-{i}") for i in range(40)]
    skills_memory = app._state.skills_memory.model_copy(
        update={
            "plugins": plugins,
            "desktop_plugins": [DesktopPluginInfo(name="desktop-lower")],
        }
    )
    app._set_state(app._state.model_copy(update={"skills_memory": skills_memory}))
    app.handle_key("7")
    app._console = Console(file=io.StringIO(), width=100, height=24, no_color=True)
    with app._console.capture() as top_capture:
        app._console.print(app._build_layout())
    assert "desktop-lower" not in top_capture.get()

    app.handle_key("G")
    with app._console.capture() as bottom_capture:
        app._console.print(app._build_layout())
    assert "desktop-lower" in bottom_capture.get()
    assert app._view.scroll_offset > 0
    bottom_offset = app._view.scroll_offset

    app.handle_key("k")
    assert app._view.scroll_offset == bottom_offset - 1
    app.close()


def _sessions_view_state(app: DashboardApp, count: int) -> None:
    sessions = [SessionInfo(session_id=f"sess{i:04d}", started_at=float(i)) for i in range(count)]
    app._set_state(app._state.model_copy(update={"sessions": sessions}))


def test_jump_bottom_then_scroll_up_changes_sessions_offset(populated_hermes_home: Path):
    """G clamps to the rendered bottom so k moves up immediately."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    _sessions_view_state(app, 40)
    app.handle_key("2")
    app.handle_key("G")
    app._build_layout(console=Console(width=120, height=24))
    bottom = app._view.scroll_offset
    assert 0 < bottom < 1000
    app.handle_key("k")
    assert app._view.scroll_offset == bottom - 1
    app.close()


def test_sessions_detail_scroll_offset_reaches_content_at_small_height(
    populated_hermes_home: Path,
):
    """At ordinary terminal heights the viewport makes the final row reachable."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    _sessions_view_state(app, 40)
    app._console = Console(
        file=io.StringIO(), width=140, height=24, force_terminal=True, no_color=True
    )
    app.handle_key("2")

    with app._console.capture() as top_capture:
        app._console.print(app._build_layout())
    top_text = top_capture.get()
    assert "sess0039" in top_text  # windowed top row survives the height crop
    assert "sess0019" not in top_text

    app.handle_key("G")
    with app._console.capture() as bottom_capture:
        app._console.print(app._build_layout())
    bottom_text = bottom_capture.get()
    assert "sess0000" in bottom_text
    assert "sess0039" not in bottom_text
    app.close()


@pytest.mark.parametrize("height", [24, 40])
def test_sessions_scroll_reaches_final_table_with_populated_sections(
    populated_hermes_home: Path, height: int
):
    app = DashboardApp(populated_hermes_home, no_color=True)
    try:
        sessions = [
            SessionInfo(
                session_id=f"sess{i:04d}",
                started_at=i + 1,
                display_name=f"Name {i}",
                cwd="/tmp/example",
                billing_provider="provider",
                billing_mode="api",
                cost_status="exact",
            )
            for i in range(10)
        ]
        app._set_state(app._state.model_copy(update={"sessions": sessions}))
        app._console = Console(file=io.StringIO(), width=120, height=height, no_color=True)
        app.handle_key("2")
        app.handle_key("G")
        with app._console.capture() as captured:
            app._console.print(app._build_layout())
        assert "Cost Status" in captured.get()
        assert "sess0000" in captured.get()
        assert app._view.scroll_offset > 0
        bottom = app._view.scroll_offset
        app.handle_key("k")
        app._build_layout()
        assert app._view.scroll_offset == bottom - 1
    finally:
        app.close()


def test_sessions_detail_scroll_offset_resets_when_leaving_panel(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    _sessions_view_state(app, 40)
    app.handle_key("2")
    app.handle_key("j")
    app.handle_key("j")
    assert app._view.scroll_offset == 2
    app.handle_key("\x1b")
    assert app._view.scroll_offset == 0
    app.handle_key("2")
    assert app._view.scroll_offset == 0
    app.close()


def test_sessions_viewport_reclamps_after_resize_and_filter(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, no_color=True)
    try:
        _sessions_view_state(app, 40)
        app._console = Console(file=io.StringIO(), width=120, height=24, no_color=True)
        app.handle_key("2")
        app.handle_key("G")
        app._build_layout()
        short_bottom = app._view.scroll_offset

        app._console.height = 40
        app._build_layout()
        assert app._view.scroll_offset == max(0, short_bottom - 16)

        app._view.filter_query = "id:sess0000"
        with app._console.capture() as captured:
            app._console.print(app._build_layout())
        assert app._view.scroll_offset == 0
        assert "sess0000" in captured.get()
        assert "sess0039" not in captured.get()
    finally:
        app.close()


def test_sessions_copy_clamps_its_view_without_mutating_live_offset(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, no_color=True)
    try:
        _sessions_view_state(app, 40)
        app._console = Console(file=io.StringIO(), width=120, height=24, no_color=True)
        app.handle_key("2")
        app.handle_key("G")
        before = app._snapshot_view_state()
        copied = app.copy_current_view()
        assert "sess0000" in copied
        assert app._snapshot_view_state() == before
    finally:
        app.close()


def test_operations_detail_scroll_reaches_lower_sections_and_reclamps(
    populated_hermes_home: Path,
):
    app = DashboardApp(populated_hermes_home, no_color=True)
    try:
        operations = OperationsState(
            state_db_size_bytes=1024,
            hosted_rooms=HostedRoomState(db_present=True),
            api_runs=ApiRunReservationsState(db_present=True),
        )
        app._set_state(app._state.model_copy(update={"operations": operations}))
        app._console = Console(file=io.StringIO(), width=100, height=24, no_color=True)
        app._view.enter_detail(_panel_num_by_name("Operations"))

        with app._console.capture() as top_capture:
            app._console.print(app._build_layout())
        assert "Retained API Run Reservations" not in top_capture.get()

        app.handle_key("G")
        with app._console.capture() as bottom_capture:
            app._console.print(app._build_layout())
        assert "Retained API Run Reservations" in bottom_capture.get()
        assert app._view.scroll_offset > 0
        bottom = app._view.scroll_offset

        app.handle_key("k")
        app._build_layout()
        assert app._view.scroll_offset == bottom - 1

        app._view.jump_bottom()
        app._build_layout()
        short_bottom = app._view.scroll_offset
        app._console.height = 40
        app._build_layout()
        assert app._view.scroll_offset == max(0, short_bottom - 16)

        before = app._snapshot_view_state()
        app.copy_current_view()
        assert app._snapshot_view_state() == before

        footer = _footer(app).plain
        assert "Scroll" in footer
        assert "Top/bottom" in footer
    finally:
        app.close()


@pytest.mark.parametrize(
    ("panel_name", "state", "lower_marker"),
    [
        (
            "Gateway & Platforms",
            DashboardState(
                gateway=GatewayState(
                    running=True,
                    served_profiles=["default", "dev", "coding"],
                    served_profiles_recorded=True,
                ),
                migration=MigrationState(
                    manifest_present=True,
                    manifest_parsed=True,
                    manifest_schema_valid=True,
                    manifest_version=1,
                    default_profile=MigrationProfileRecord(profile="default", served=True),
                    secondaries=[
                        MigrationProfileRecord(profile="dev", served=True),
                        MigrationProfileRecord(
                            profile="coding",
                            home="/h/.hermes/profiles/coding",
                            served=True,
                        ),
                    ],
                    secondary_count=2,
                    multiplex_flag_on=True,
                    default_gateway_live=True,
                    served_recorded=True,
                ),
            ),
            "/h/.hermes/profiles/coding",
        ),
        (
            "Cron",
            DashboardState(
                cron=CronState(job_count=1, jobs=[CronJob(job_id="job-a", name="alpha")]),
                cron_executions=CronExecutionsState(
                    db_present=True,
                    retained_total_count=40,
                    retained_terminal_count=40,
                    retention_cap=1000,
                    oldest_claimed_age_seconds=7200.0,
                    newest_claimed_age_seconds=60.0,
                    recent=[
                        CronExecution(
                            execution_id="e1",
                            job_id="job-a",
                            job_name="alpha",
                            status="completed",
                        )
                    ],
                ),
            ),
            "Recent Executions",
        ),
    ],
)
def test_long_gateway_and_cron_details_reach_lower_sections(
    populated_hermes_home: Path,
    panel_name: str,
    state: DashboardState,
    lower_marker: str,
):
    app = DashboardApp(populated_hermes_home, no_color=True)
    try:
        app._set_state(state)
        app._console = Console(file=io.StringIO(), width=100, height=24, no_color=True)
        app._view.enter_detail(_panel_num_by_name(panel_name))

        with app._console.capture() as top_capture:
            app._console.print(app._build_layout())
        assert lower_marker not in top_capture.get()

        app.handle_key("G")
        with app._console.capture() as bottom_capture:
            app._console.print(app._build_layout())
        assert lower_marker in bottom_capture.get()
        assert app._view.scroll_offset > 0
    finally:
        app.close()


def test_handle_key_invalid_returns_none(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    result = app.handle_key("x")
    assert result is None
    app.close()


def test_handle_key_digit_9_enters_profiles_detail(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("9")
    assert app._view.mode == "detail"
    assert app._view.detail_panel == 9
    app.close()


def test_handle_key_multi_char_ignored(populated_hermes_home: Path):
    """Multi-char input that isn't an escape sequence is ignored."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    result = app.handle_key("ab")
    assert result is None
    assert app._view.mode == "overview"
    app.close()


def test_handle_key_p_cycles_profile_view_in_profiles_panel(profiled_hermes_home: Path):
    app = DashboardApp(profiled_hermes_home, refresh_rate=5)
    app.handle_key("9")
    assert app._view.profile_cycle_index == 0
    app.handle_key("p")
    assert app._view.profile_cycle_index == 1
    app.close()


def test_handle_key_p_ignored_outside_profiles_panel(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("3")
    app.handle_key("p")
    assert app._view.profile_cycle_index == 0
    app.close()


def test_build_help_panel(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.show_help = True
    layout = app._build_layout()
    assert "Help" in str(layout["body"].renderable.title)
    app.close()


def test_build_help_panel_uses_dynamic_panel_range(populated_hermes_home: Path, monkeypatch):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    monkeypatch.setattr(
        "hermesd.app.PANEL_NAMES",
        {
            1: "Gateway & Platforms",
            2: "Sessions",
            3: "Tokens / Cost",
            4: "Tools",
            5: "Config",
            6: "Cron",
            7: "Skills / Integrations",
            8: "Logs",
            9: "Profiles",
        },
    )
    panel = app._build_help()
    assert "1-9" in panel.renderable.plain
    app.close()


def test_build_detail_layout(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.enter_detail(2)
    layout = app._build_layout()
    assert "[2] Sessions" in render_to_str(layout["body"].renderable)
    app.close()


def test_build_detail_layout_uses_session_message_search(populated_hermes_home: Path, monkeypatch):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    called: dict[str, str] = {}

    def fake_search(query: str) -> set[str]:
        called["query"] = query
        return {"sess_001"}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", fake_search)
    layout = app._build_layout()
    assert "[2] Sessions" in render_to_str(layout["body"].renderable)
    _join_finished(app._message_search_thread)
    assert called["query"] == "response"
    assert app._state.session_message_match_query == "response"
    assert app._state.session_message_match_ids == {"sess_001"}
    app.close()


def test_build_detail_layout_does_not_block_on_session_message_search(
    populated_hermes_home: Path,
    monkeypatch,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"

    def fail_if_called_inline(query: str) -> set[str]:
        raise AssertionError("message search should run outside layout rendering")

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", fail_if_called_inline)
    layout = app._build_layout()

    assert "[2] Sessions" in render_to_str(layout["body"].renderable)
    _join_finished(app._message_search_thread)
    app.close()


def test_session_message_search_error_is_distinct_from_no_matches(
    populated_hermes_home: Path,
    monkeypatch,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"

    def fail_search(query: str) -> set[str]:
        raise RuntimeError("db down")

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", fail_search)
    app._build_layout()
    _join_finished(app._message_search_thread)

    assert app._input_error == "message search error: RuntimeError"
    assert app._state.session_message_match_query == "response"
    assert app._state.session_message_match_ids == set()
    app.close()


def test_close_cancels_inflight_message_search_without_state_write(
    populated_hermes_home: Path,
    monkeypatch,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    started = threading.Event()
    release = threading.Event()

    def slow_search(query: str) -> set[str]:
        started.set()
        release.wait(timeout=2)
        return {"sess_001"}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", slow_search)
    app._build_layout()
    assert started.wait(timeout=1)

    close_thread = threading.Thread(target=app.close)
    close_thread.start()
    assert app._closed.wait(timeout=1)
    release.set()
    close_thread.join(timeout=5)

    assert not close_thread.is_alive()
    assert app._state.session_message_match_query == ""
    assert app._state.session_message_match_ids == set()


def test_decode_input_keys_treats_escape_with_printable_as_alt_key():
    assert _decode_input_keys_with_remainder(b"\x1b1") == (["\x1b1"], b"")


def test_decode_input_keys_splits_escape_followed_by_control_byte():
    assert _decode_input_keys_with_remainder(b"\x1b\x1b") == (["\x1b"], b"\x1b")


def test_decode_input_keys_keeps_arrow_sequence_together():
    assert _decode_input_keys_with_remainder(b"\x1b[A") == (["\x1b[A"], b"")


def test_decode_input_keys_maps_ss3_arrows_to_csi():
    assert _decode_input_keys_with_remainder(b"\x1bOA\x1bOD") == (["\x1b[A", "\x1b[D"], b"")


def test_handle_input_data_dispatches_escape_and_remaining_keys(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.enter_detail(2)

    app._handle_input_data(b"\x1b\x1b1")

    assert app._view.mode == "overview"
    app.close()


def test_handle_input_data_ignores_arrow_sequence_in_filter_mode(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.enter_detail(2)
    app._view.start_filter()

    app._handle_input_data(b"\x1b[A")

    assert app._view.filter_edit_mode is True
    assert app._view.mode == "detail"
    app.close()


def test_render_snapshot_json_rejects_invalid_panel(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)

    try:
        with pytest.raises(ValueError, match="Unknown snapshot panel"):
            app.render_snapshot_json(panel_num=99)
    finally:
        app.close()


def test_render_snapshot_json_sorts_set_backed_fields(populated_hermes_home: Path, monkeypatch):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    state = app._collector.collect().model_copy(
        update={"session_message_match_ids": {"sess_b", "sess_a", "sess_c"}}
    )
    monkeypatch.setattr(app._collector, "collect", lambda: state)

    payload = json.loads(app.render_snapshot_json())

    assert payload["state"]["session_message_match_ids"] == ["sess_a", "sess_b", "sess_c"]
    app.close()


def _run_collector_loop_once(app: DashboardApp, collect) -> None:
    """Drive exactly one iteration of the collector loop with the given collect()."""

    class StubCollector:
        def close(self):
            pass

    stub = StubCollector()
    collect_called = threading.Event()

    def collect_once_and_stop():
        app._running.clear()
        collect_called.set()
        return collect()

    stub.collect = collect_once_and_stop
    app._collector = stub
    app._running.set()
    app._force_refresh.set()

    thread = threading.Thread(target=app._collector_loop)
    thread.start()
    assert collect_called.wait(timeout=5), "collector loop never invoked collect"
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_collector_loop_marks_state_stale_and_keeps_last_good_payload(
    populated_hermes_home: Path,
):
    """A failed collect marks the state stale but preserves the last good payload."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    real_collector = app._collector
    good_state = real_collector.collect().model_copy(
        update={"health": HealthSummary(total_sources=7, ok_sources=7)}
    )
    app._set_state(good_state)
    assert app._state.sessions, "fixture must provide sessions to preserve"
    good_sessions = app._state.sessions
    good_gateway = app._state.gateway

    def failing_collect():
        raise RuntimeError("collector failed")

    _run_collector_loop_once(app, failing_collect)

    assert app._state.is_stale is True
    assert app._state.sessions == good_sessions
    assert app._state.gateway == good_gateway
    assert app._state.health.total_sources == 7
    real_collector.close()
    app.close()


def test_collector_loop_clears_stale_after_next_successful_collect(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    real_collector = app._collector
    app._set_state(real_collector.collect())

    def failing_collect():
        raise RuntimeError("collector failed")

    _run_collector_loop_once(app, failing_collect)
    assert app._state.is_stale is True

    recovered = real_collector.collect().model_copy(
        update={"health": HealthSummary(total_sources=3, ok_sources=3)}
    )
    _run_collector_loop_once(app, lambda: recovered)

    assert app._state.is_stale is False
    assert app._state.health.total_sources == 3
    real_collector.close()
    app.close()


def test_input_loop_handles_quit_and_restores_terminal(
    populated_hermes_home: Path, fake_terminal, monkeypatch
):
    import os

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._running.set()

    def fake_read(fd: int, size: int) -> bytes:
        assert size == 64
        return b"q"

    monkeypatch.setattr(os, "read", fake_read)

    app._input_loop()

    assert app._running.is_set() is False
    assert fake_terminal == {"fd": 123, "settings": ["old-settings"]}
    app.close()


def test_input_loop_records_error_and_restores_terminal(
    populated_hermes_home: Path, fake_terminal, monkeypatch
):
    import os

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._running.set()

    def fail_read(fd: int, size: int) -> bytes:
        raise OSError("stdin failed")

    monkeypatch.setattr(os, "read", fail_read)

    app._input_loop()

    assert app._running.is_set() is False
    assert app._input_error == "input error: stdin failed"
    assert fake_terminal == {"fd": 123, "settings": ["old-settings"]}
    app.close()


def test_snapshot_view_state_captures_all_fields(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.mode = "detail"
    app._view.detail_panel = 8
    app._view.focus_panel = 7
    app._view.scroll_offset = 12
    app._view.log_sub_view = "errors"
    app._view.show_help = True
    app._view.profile_cycle_index = 3
    app._view.filter_query = "message:timeout"
    app._view.filter_edit_mode = True
    app._view.session_sort = "cost"

    snapshot = app._snapshot_view_state()

    assert snapshot.mode == "detail"
    assert snapshot.detail_panel == 8
    assert snapshot.focus_panel == 7
    assert snapshot.scroll_offset == 12
    assert snapshot.log_sub_view == "errors"
    assert snapshot.show_help is True
    assert snapshot.profile_cycle_index == 3
    assert snapshot.filter_query == "message:timeout"
    assert snapshot.filter_edit_mode is True
    assert snapshot.session_sort == "cost"
    app.close()


def test_capture_layout_text_leaves_view_untouched_when_build_layout_raises(
    populated_hermes_home: Path,
    monkeypatch,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)

    def fail_build_layout(*args, **kwargs):
        raise RuntimeError("render failed")

    monkeypatch.setattr("hermesd.app.render_panel", fail_build_layout)

    with pytest.raises(RuntimeError, match="render failed"):
        app._capture_layout_text(panel_num=2)

    assert app._view.mode == "overview"
    assert app._view.detail_panel is None
    app.close()


def test_build_header_with_custom_skin(populated_hermes_home: Path):
    import yaml

    config_path = populated_hermes_home / "config.yaml"
    config_path.write_text(yaml.dump({"display": {"skin": "ares"}}))
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    assert app._theme.skin_name == "ares"
    state = app._collector.collect()
    header = app._build_header(state)
    assert header is not None
    app.close()


def test_build_header_pads_to_console_width(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._console = Console(width=100, height=24, force_terminal=True)
    header = app._build_header(app._state)

    assert len(header.plain) == app._console.width
    app.close()


def test_build_header_shows_hermesd_version(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    header = app._build_header(app._state)

    assert f"hermesd {__version__}" in header.plain
    app.close()


def test_build_header_fits_narrow_console(populated_hermes_home: Path):
    """Given narrow terminals, the header drops the emblem only when needed to keep full version."""
    full_brand_width = cell_len(f" ⚕ hermesd {__version__}")
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    try:
        app._console = Console(width=full_brand_width - 1, height=24, force_terminal=True)
        narrow = app._build_header(app._state)
        assert cell_len(narrow.plain) == app._console.width
        assert f"hermesd {__version__}" in narrow.plain
        assert "⚕" not in narrow.plain

        app._console = Console(width=full_brand_width, height=24, force_terminal=True)
        exact = app._build_header(app._state)
        assert cell_len(exact.plain) == app._console.width
        assert f" ⚕ hermesd {__version__}" in exact.plain
    finally:
        app.close()


def test_app_refreshes_theme_when_skin_changes(populated_hermes_home: Path):
    import yaml

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    assert app._theme.skin_name == "default"

    config_path = populated_hermes_home / "config.yaml"
    config_path.write_text(yaml.dump({"display": {"skin": "ares"}}))

    new_state = app._collector.collect()
    app._set_state(new_state)

    assert app._theme.skin_name == "ares"
    app.close()


def test_app_unknown_skin_keeps_fallback_theme_on_repeated_updates(populated_hermes_home: Path):
    import yaml

    config_path = populated_hermes_home / "config.yaml"
    config_path.write_text(yaml.dump({"display": {"skin": "nonexistent"}}))

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    state = app._collector.collect()

    app._set_state(state)
    first_theme = app._theme
    app._set_state(state)

    assert app._theme is first_theme
    assert app._theme.skin_name == "default"
    app.close()


def test_build_footer_overview(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    footer = _footer(app)
    assert footer is not None
    assert "1-9,0" in footer.plain
    assert "Prev/next" in footer.plain
    assert "[f]" in footer.plain
    assert "[c]" in footer.plain
    assert "0/0" in footer.plain
    app.close()


def test_build_footer_overview_uses_dynamic_panel_range(populated_hermes_home: Path, monkeypatch):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    monkeypatch.setattr(
        "hermesd.app.PANEL_NAMES",
        {
            1: "Gateway & Platforms",
            2: "Sessions",
            3: "Tokens / Cost",
            4: "Tools",
            5: "Config",
            6: "Cron",
            7: "Skills / Integrations",
            8: "Logs",
            9: "Profiles",
        },
    )
    footer = _footer(app)
    assert "[1-9]" in footer.plain
    app.close()


def test_build_footer_detail_logs(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.enter_detail(8)
    footer = _footer(app)
    from rich.text import Text

    assert isinstance(footer, Text)
    assert "[f]" in footer.plain
    assert "[c]" in footer.plain
    assert "[/]" in footer.plain
    assert "[g/G]" in footer.plain
    app.close()


def test_build_footer_detail_sessions_shows_sort(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.enter_detail(2)
    footer = _footer(app)
    assert "[s]" in footer.plain
    assert "[j/k]" in footer.plain
    assert "[g/G]" in footer.plain
    assert "sort=recent" in footer.plain
    app.close()


def test_top_bottom_keys_ignore_overview(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)

    app.handle_key("G")
    assert app._view.scroll_offset == 0

    app.handle_key("g")
    assert app._view.scroll_offset == 0
    app.close()


@pytest.mark.parametrize("panel_num", [n for n in sorted(PANEL_NAMES) if n != _LOG_PANEL_NUM])
def test_every_non_logs_detail_scrolls_through_rendered_viewport(
    populated_hermes_home: Path, panel_num: int
):
    """A detail taller than the terminal must be reachable with j/k/G, never clipped."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    try:
        app._console = Console(file=io.StringIO(), width=100, height=5, no_color=True)
        app._view.enter_detail(panel_num)
        with app._console.capture() as top_capture:
            app._console.print(app._build_layout())

        app.handle_key("G")
        with app._console.capture() as bottom_capture:
            app._console.print(app._build_layout())
        bottom = app._view.scroll_offset

        assert 0 < bottom < 999_999
        assert bottom_capture.get() != top_capture.get()
        app.handle_key("k")
        assert app._view.scroll_offset == bottom - 1
        footer = _footer(app).plain
        assert "[j/k]" in footer
    finally:
        app.close()


def test_short_viewport_detail_clamps_bottom_to_zero(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    try:
        app._console = Console(file=io.StringIO(), width=100, height=200, no_color=True)
        app.handle_key("0")
        app.handle_key("G")
        app._build_layout()
        assert app._view.scroll_offset == 0
    finally:
        app.close()


def test_config_detail_corrupt_alert_is_reachable_at_80x24(populated_hermes_home: Path):
    """The corrupt-snapshot alert must not sit below an unscrollable fold.

    The Config detail renders roughly 72 lines while a default terminal shows
    about 22, and the backups section is appended last — so before the panel had
    a viewport the alert could not be reached at all, not even by scrolling.
    """
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    from hermesd.models import ConfigBackupGroup

    config = app._state.config.model_copy(
        update={
            "config_backups_present": True,
            "config_backup_groups": [
                ConfigBackupGroup(reason="good", kind="good", count=1, newest_stamp="20260907"),
                ConfigBackupGroup(reason="corrupt", kind="corrupt", count=2),
            ],
        }
    )
    app._set_state(app._state.model_copy(update={"config": config}))
    app.handle_key("5")
    app._console = Console(file=io.StringIO(), width=80, height=24, no_color=True)

    with app._console.capture() as top_capture:
        app._console.print(app._build_layout())
    assert "Corrupt snapshots" not in top_capture.get(), "the alert is below the fold at 80x24"

    app.handle_key("G")
    with app._console.capture() as bottom_capture:
        app._console.print(app._build_layout())
    assert app._view.scroll_offset > 0
    bottom = bottom_capture.get()
    assert "Corrupt snapshots" in bottom
    assert "2" in bottom
    app.close()


def test_build_help_panel_shows_filter_shortcut(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    panel = app._build_help()
    assert "1-9,0" in panel.renderable.plain
    assert "Toggle focus mode" in panel.renderable.plain
    assert "Copy the current rendered view" in panel.renderable.plain
    assert "/" in panel.renderable.plain
    assert "detail filter" in panel.renderable.plain
    assert "Cycle session sort" in panel.renderable.plain
    assert "Jump to top/bottom" in panel.renderable.plain
    app.close()


def test_build_footer_shows_input_error(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._input_error = "input failure"
    footer = app._build_layout()["footer"].renderable
    assert "input failure" in footer.plain
    app.close()


def test_build_footer_shows_health_failures(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    state = app._state.model_copy(
        update={
            "health": HealthSummary(
                total_sources=16, ok_sources=14, failed_sources=["logs", "cron"]
            )
        }
    )
    footer = _footer(app, state)
    assert "14/16" in footer.plain
    assert "logs,cron" in footer.plain
    app.close()


def test_build_header_shows_offline_banner(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    state = app._state.model_copy(
        update={"runtime": RuntimeStatus(agent_running=False, banner="AGENT OFFLINE")}
    )
    header = app._build_header(state)
    assert "AGENT OFFLINE" in header.plain
    app.close()


def test_build_footer_shows_offline_banner(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    state = app._state.model_copy(
        update={"runtime": RuntimeStatus(agent_running=False, banner="AGENT OFFLINE")}
    )
    footer = _footer(app, state)
    assert "agent offline" in footer.plain
    app.close()


def test_compact_overview_renders_tools_and_skills_panels(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._console = Console(width=80, height=24, force_terminal=True)
    state = app._collector.collect()
    overview = app._build_overview(state)

    with app._console.capture() as cap:
        app._console.print(overview)
    text = cap.get()

    for panel_name in PANEL_NAMES.values():
        assert panel_name in text
    app.close()


def test_wide_overview_renders_existing_panels(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._console = Console(width=120, height=40, force_terminal=True)
    state = app._collector.collect()
    overview = app._build_overview(state)

    with app._console.capture() as cap:
        app._console.print(overview)
    text = cap.get()

    for panel_name in PANEL_NAMES.values():
        assert panel_name in text
    app.close()


def test_tall_narrow_overview_uses_single_column_rows(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._console = Console(width=90, height=55, force_terminal=True)
    state = app._collector.collect()
    overview = app._build_overview(state)

    assert len(overview.children) == len(PANEL_NAMES)

    with app._console.capture() as cap:
        app._console.print(overview)
    text = cap.get()

    for panel_name in PANEL_NAMES.values():
        assert panel_name in text
    app.close()


def test_app_close_idempotent(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.close()
    app.close()
    assert app._closed.is_set()


def test_app_close_wakes_collector_wait(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=30)
    assert app._force_refresh.is_set() is False
    app.close()
    assert app._force_refresh.is_set() is True


def test_no_color_mode(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    assert app._console.no_color is True
    app.close()


def test_app_requires_positive_refresh_rate(populated_hermes_home: Path):
    with pytest.raises(ValueError, match="refresh_rate must be positive"):
        DashboardApp(populated_hermes_home, refresh_rate=0)


def test_app_requires_positive_log_tail_bytes(populated_hermes_home: Path):
    with pytest.raises(ValueError, match="log_tail_bytes must be positive"):
        DashboardApp(populated_hermes_home, refresh_rate=5, log_tail_bytes=0)


def test_copy_current_view_returns_overview_text(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)
    copied = app.copy_current_view()
    assert "Gateway & Platforms" in copied
    assert "Memory" in copied
    app.close()


def test_copy_current_view_returns_detail_text(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)
    app._set_state(app._collector.collect())
    app.handle_key("2")
    copied = app.copy_current_view()
    assert "[2] Sessions" in copied
    assert "sess_001" in copied
    app.close()


def test_copy_current_view_does_not_swap_console_during_render(
    populated_hermes_home: Path,
    monkeypatch,
):
    """The copy path must never reassign self._console (render loop reads it concurrently)."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)
    app._console = console
    seen: dict[str, bool] = {}
    original_build = app._build_layout

    def spy_build(*args, **kwargs):
        seen["console_is_original"] = app._console is console
        return original_build(*args, **kwargs)

    monkeypatch.setattr(app, "_build_layout", spy_build)
    copied = app.copy_current_view()

    assert seen["console_is_original"] is True
    assert app._console is console
    assert "Gateway & Platforms" in copied
    assert "]52;c;" in buffer.getvalue()
    app.close()


def test_set_state_loads_theme_without_holding_state_lock(
    populated_hermes_home: Path,
    monkeypatch,
):
    import yaml

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    config_path = populated_hermes_home / "config.yaml"
    config_path.write_text(yaml.dump({"display": {"skin": "ares"}}))
    lock_free_during_load: list[bool] = []

    def spying_load(home):
        acquired = app._lock.acquire(blocking=False)
        if acquired:
            app._lock.release()
        lock_free_during_load.append(acquired)
        return load_theme(home)

    monkeypatch.setattr("hermesd.app.load_theme", spying_load)
    app._set_state(app._collector.collect())

    assert lock_free_during_load == [True]
    assert app._theme.skin_name == "ares"
    app.close()


@pytest.mark.parametrize(
    ("ok_sources", "total_sources", "style_attr"),
    [
        (3, 3, "ui_ok"),
        (1, 4, "ui_warn"),
        (0, 1, "ui_error"),
        (0, 0, "banner_dim"),
    ],
)
def test_health_style_boundaries(ok_sources: int, total_sources: int, style_attr: str):
    theme = Theme()
    state = DashboardState(health=HealthSummary(total_sources=total_sources, ok_sources=ok_sources))
    assert _health_style(state, theme) == getattr(theme, style_attr)


def test_handle_key_empty_string_is_noop(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    assert app.handle_key("") is None
    assert app._view.mode == "overview"
    app.close()


def test_handle_key_tab_cycles_named_log_streams(populated_hermes_home: Path):
    """When the collector reports named streams, Tab cycles those instead of defaults."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    streams = [LogStream(name="alpha"), LogStream(name="beta")]
    app._set_state(app._state.model_copy(update={"logs": LogState(streams=streams)}))
    app.handle_key("8")
    assert app._view.log_sub_view == "agent"
    app.handle_key("\t")
    assert app._view.log_sub_view == "alpha"
    app.handle_key("\t")
    assert app._view.log_sub_view == "beta"
    app.handle_key("\t")
    assert app._view.log_sub_view == "alpha"
    app.close()


def test_tab_reaches_real_aux_log_streams(populated_hermes_home: Path):
    """End-to-end: real audit/mcp-stderr logs collected and reachable via Tab."""
    logs = populated_hermes_home / "logs"
    logs.mkdir(exist_ok=True)
    hub = populated_hermes_home / "skills" / ".hub"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "audit.log").write_text("2026-07-11T17:43:46Z INSTALL demo official:builtin safe\n")
    (logs / "mcp-stderr.log").write_text("2026-04-09 15:41:58,123 - hermes - INFO - mcp entry\n")
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app.handle_key("8")
    names = [stream.name for stream in app._state.logs.streams]
    assert "skills.audit" in names
    assert "mcp.stderr" in names
    visited = {app._view.log_sub_view}
    for _ in range(len(names) + 1):
        app.handle_key("\t")
        visited.add(app._view.log_sub_view)
    assert {"skills.audit", "mcp.stderr"} <= visited
    app.close()


def test_jump_bottom_clamps_to_first_stream_when_sub_view_missing(populated_hermes_home: Path):
    """Scroll clamping follows the first named stream when the sub-view is absent."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    lines = [LogLine(message=f"line {i}") for i in range(15)]
    streams = [LogStream(name="custom", lines=lines)]
    app._set_state(app._state.model_copy(update={"logs": LogState(streams=streams)}))
    # 20 rows leave an 18-row body: 8 rows of Logs chrome + a 10-line window.
    app._console = Console(file=io.StringIO(), width=120, height=20)
    app.handle_key("8")
    app.handle_key("G")
    app._build_layout()
    assert app._view.scroll_offset == 5  # 15 lines - 10 visible
    app.close()


def test_collector_loop_updates_state_on_successful_collect(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    real_collector = app._collector
    marker_state = app._collector.collect().model_copy(
        update={"health": HealthSummary(total_sources=1, ok_sources=1)}
    )

    class MarkerCollector:
        def collect(self):
            return marker_state

        def close(self):
            pass

    app._collector = MarkerCollector()
    app._running.set()
    app._force_refresh.set()

    collect_called = threading.Event()

    def collect_once_and_stop():
        app._running.clear()
        collect_called.set()
        return marker_state

    app._collector.collect = collect_once_and_stop

    thread = threading.Thread(target=app._collector_loop)
    thread.start()
    assert collect_called.wait(timeout=5), "collector loop never invoked collect"
    thread.join(timeout=5)
    assert not thread.is_alive()

    assert app._state.health.total_sources == 1
    assert app._state.health.ok_sources == 1
    real_collector.close()
    app.close()


def test_input_loop_returns_immediately_without_tty(populated_hermes_home: Path, monkeypatch):
    import termios

    class FakeStdin:
        def isatty(self) -> bool:
            return False

    def fail_tcgetattr(fd: int):
        raise AssertionError("terminal must not be touched without a tty")

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._running.set()
    monkeypatch.setattr("sys.stdin", FakeStdin())
    monkeypatch.setattr(termios, "tcgetattr", fail_tcgetattr)

    app._input_loop()

    assert app._running.is_set() is True
    assert app._input_error is None
    app.close()


def test_input_loop_polls_until_input_ready(
    populated_hermes_home: Path, fake_terminal, monkeypatch
):
    """An empty select poll is skipped; the next ready poll is processed."""
    import os
    import select

    selects = iter([([], [], []), ([123], [], [])])
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._running.set()
    monkeypatch.setattr(select, "select", lambda read, write, err, timeout: next(selects))
    monkeypatch.setattr(os, "read", lambda fd, size: b"q")

    app._input_loop()

    assert app._running.is_set() is False
    app.close()


def test_input_loop_stops_on_stdin_eof_without_quitting(
    populated_hermes_home: Path, fake_terminal, monkeypatch
):
    """EOF on stdin ends input handling but does not quit the dashboard."""
    import os

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._running.set()
    monkeypatch.setattr(os, "read", lambda fd, size: b"")

    app._input_loop()

    assert app._running.is_set() is True
    assert app._input_error is None
    assert fake_terminal == {"fd": 123, "settings": ["old-settings"]}
    app.close()


def test_set_state_preserves_message_search_results_across_refresh(
    populated_hermes_home: Path,
    monkeypatch,
):
    """A collector refresh must not clobber completed message-search results."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    monkeypatch.setattr(app._collector, "search_session_ids_by_message", lambda query: {"sess_001"})
    app._build_layout()
    _join_finished(app._message_search_thread)
    assert app._state.session_message_match_query == "response"

    app._set_state(app._collector.collect())  # fresh state has no search results

    assert app._state.session_message_match_query == "response"
    assert app._state.session_message_match_ids == {"sess_001"}
    app.close()


def test_completed_message_search_is_not_rerun_on_next_render(
    populated_hermes_home: Path,
    monkeypatch,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    calls: list[str] = []

    def counting_search(query: str) -> set[str]:
        calls.append(query)
        return {"sess_001"}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", counting_search)
    app._build_layout()
    _join_finished(app._message_search_thread)

    app._build_layout()  # results now available; no new search should start

    assert calls == ["response"]
    assert app._state.session_message_match_ids == {"sess_001"}
    app.close()


def test_message_search_reruns_after_refresh_with_unchanged_query(
    populated_hermes_home: Path,
    monkeypatch,
):
    """A collector refresh re-runs the same query so new matches appear."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    results = iter([{"sess_001"}, {"sess_001", "sess_002"}])
    calls: list[str] = []

    def search(query: str) -> set[str]:
        calls.append(query)
        return next(results, {"sess_001", "sess_002"})

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", search)
    app._build_layout()
    _join_finished(app._message_search_thread)
    assert app._state.session_message_match_ids == {"sess_001"}

    app._set_state(app._collector.collect())  # data refresh, query unchanged
    app._build_layout()
    _join_finished(app._message_search_thread)

    assert calls == ["response", "response"]
    assert app._state.session_message_match_query == "response"
    assert app._state.session_message_match_ids == {"sess_001", "sess_002"}
    app.close()


def test_message_search_refresh_drops_removed_matches(
    populated_hermes_home: Path,
    monkeypatch,
):
    """A collector refresh re-runs the same query so removed matches disappear."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    results = iter([{"sess_001", "sess_002"}, set()])

    def search(query: str) -> set[str]:
        return next(results, set())

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", search)
    app._build_layout()
    _join_finished(app._message_search_thread)
    assert app._state.session_message_match_ids == {"sess_001", "sess_002"}

    app._set_state(app._collector.collect())
    app._build_layout()
    _join_finished(app._message_search_thread)

    assert app._state.session_message_match_query == "response"
    assert app._state.session_message_match_ids == set()
    app.close()


def test_failed_message_search_retries_on_next_refresh(
    populated_hermes_home: Path,
    monkeypatch,
):
    """A transient search failure is retried after a refresh, then succeeds."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    calls: list[str] = []
    failing = [True]

    def search(query: str) -> set[str]:
        calls.append(query)
        if failing[0]:
            failing[0] = False
            raise RuntimeError("db down")
        return {"sess_001"}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", search)
    app._build_layout()
    _join_finished(app._message_search_thread)
    assert app._input_error == "message search error: RuntimeError"
    assert app._state.session_message_match_ids == set()

    app._set_state(app._collector.collect())
    app._build_layout()
    _join_finished(app._message_search_thread)

    assert calls == ["response", "response"]
    assert app._input_error is None
    assert app._state.session_message_match_query == "response"
    assert app._state.session_message_match_ids == {"sess_001"}
    app.close()


def test_failed_message_search_does_not_retry_without_refresh(
    populated_hermes_home: Path,
    monkeypatch,
):
    """A failed search must not be retried on every render at the same data revision."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:response"
    calls: list[str] = []

    def fail_search(query: str) -> set[str]:
        calls.append(query)
        raise RuntimeError("db down")

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", fail_search)
    app._build_layout()
    _join_finished(app._message_search_thread)

    app._build_layout()
    app._build_layout()

    assert calls == ["response"]
    app.close()


def test_ensure_session_message_search_noop_after_close(
    populated_hermes_home: Path,
    monkeypatch,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.close()

    def fail_search(query: str) -> set[str]:
        raise AssertionError("no search may start after close")

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", fail_search)
    app._ensure_session_message_search("response")

    assert app._message_search_thread is None


def test_message_search_worker_no_pending_query_is_noop(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    before = app._state

    app._search_session_messages_worker()

    assert app._state is before
    assert app._input_error is None
    app.close()


def test_message_search_worker_applies_latest_query_after_requery(
    populated_hermes_home: Path,
    monkeypatch,
):
    """A query change while a search runs reuses the worker and keeps only the latest result."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)
    app._view.filter_query = "message:first"
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow_search(query: str) -> set[str]:
        calls.append(query)
        if query == "first":
            started.set()
            release.wait(timeout=2)
        return {query}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", slow_search)
    app._build_layout()
    assert started.wait(timeout=1)
    first_thread = app._message_search_thread

    app._view.filter_query = "message:second"
    app._build_layout()
    release.set()
    _join_finished(app._message_search_thread)

    assert app._message_search_thread is first_thread
    assert calls == ["first", "second"]
    assert app._state.session_message_match_query == "second"
    assert app._state.session_message_match_ids == {"second"}
    app.close()


def test_later_successful_search_clears_previous_search_error(
    populated_hermes_home: Path,
    monkeypatch,
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    app._view.enter_detail(2)

    def search(query: str) -> set[str]:
        if query == "bad":
            raise RuntimeError("db down")
        return {"sess_001"}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", search)
    app._view.filter_query = "message:bad"
    app._build_layout()
    _join_finished(app._message_search_thread)
    assert app._input_error == "message search error: RuntimeError"

    app._view.filter_query = "message:good"
    app._build_layout()
    _join_finished(app._message_search_thread)

    assert app._input_error is None
    assert app._state.session_message_match_query == "good"
    app.close()


def test_build_header_truncates_when_wider_than_console(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._console = Console(width=10, height=24, force_terminal=True)
    header = app._build_header(app._state)

    assert cell_len(header.plain) <= app._console.width
    assert "hermesd" in header.plain[:10]
    app.close()


def test_build_footer_uses_explicit_input_error_argument(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    footer = _footer(app, input_error="render thread error")
    assert "render thread error" in footer.plain
    app.close()


def test_build_footer_detail_profiles_shows_cycle_action(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._view.enter_detail(_PROFILES_PANEL_NUM)
    footer = _footer(app)
    assert "[p]" in footer.plain
    assert "Cycle profile" in footer.plain
    app.close()


def test_build_footer_shows_enter_apply_while_editing_filter(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app.handle_key("2")
    app.handle_key("/")
    footer = _footer(app)
    assert "[Enter]" in footer.plain
    assert "Apply" in footer.plain
    app.close()


def test_build_footer_truncates_long_failed_source_list(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    state = app._state.model_copy(
        update={
            "health": HealthSummary(
                total_sources=10,
                ok_sources=5,
                failed_sources=["a", "b", "c", "d", "e"],
            )
        }
    )
    footer = _footer(app, state)
    assert "a,b,c,+2" in footer.plain
    app.close()


@pytest.mark.parametrize(
    ("panel_names", "expected"),
    [
        ({}, ""),
        ({num: f"P{num}" for num in range(1, 11)}, "1-9,0"),
        ({2: "A", 3: "B", 4: "C"}, "2-4"),
        ({1: "A", 3: "B", 10: "C"}, "1,3,0"),
    ],
)
def test_panel_shortcut_label_variants(monkeypatch, panel_names: dict[int, str], expected: str):
    monkeypatch.setattr("hermesd.app.PANEL_NAMES", panel_names)
    assert _panel_shortcut_label() == expected


def test_decode_input_keys_lone_escape():
    assert _decode_input_keys_with_remainder(b"\x1b") == ([], b"\x1b")


def test_decode_input_keys_keeps_parameterized_sequence_together():
    assert _decode_input_keys_with_remainder(b"\x1b[1;5A") == (["\x1b[1;5A"], b"")


def test_decode_input_keys_unterminated_sequence():
    assert _decode_input_keys_with_remainder(b"\x1b[") == ([], b"\x1b[")


def test_health_style_defaults_theme_when_not_provided():
    state = DashboardState(health=HealthSummary(total_sources=2, ok_sources=2))
    assert _health_style(state) == Theme().ui_ok


def test_normalize_json_payload_sorts_nested_sets():
    payload = {"b": {"ids": {"z", "a"}}, "a": [1, {"x", "w"}]}
    assert _normalize_json_payload(payload) == {"a": [1, ["w", "x"]], "b": {"ids": ["a", "z"]}}


def test_copy_current_view_preserves_detail_filter_and_sort(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)
    app._set_state(app._collector.collect())
    app.handle_key("2")
    app._view.filter_query = "source:telegram"
    app._view.session_sort = "cost"

    copied = app.copy_current_view()

    assert "Filter: source:telegram" in copied
    assert "Sort: cost" in copied
    app.close()


def test_sessions_filter_and_sort_render_after_keypress_workflow(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    app._console = Console(width=140, height=40, force_terminal=True, no_color=True)
    app._set_state(app._collector.collect())

    app.handle_key("2")
    app.handle_key("/")
    for char in "source:telegram":
        app.handle_key(char)
    app.handle_key("\r")
    app.handle_key("s")
    copied = app.copy_current_view()

    assert "Filter: source:telegram" in copied
    assert "Sort: cost" in copied
    assert "telegram" in copied
    assert "cli" not in copied
    app.close()


class _DepthTrackingLock:
    """RLock wrapper that records how many nested acquisitions are held."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.depth = 0

    def __enter__(self):
        self._lock.acquire()
        self.depth += 1
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.depth -= 1
        self._lock.release()


def test_copy_key_renders_outside_view_lock(populated_hermes_home: Path, monkeypatch):
    """The 'c' key must not render the whole layout while holding _view_lock."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    app._console = Console(
        file=io.StringIO(), width=120, height=40, force_terminal=True, no_color=True
    )
    lock = _DepthTrackingLock()
    app._view_lock = lock
    depths: list[int] = []
    original_build = app._build_layout

    def spy_build(console=None, view=None):
        depths.append(lock.depth)
        return original_build(console=console, view=view)

    monkeypatch.setattr(app, "_build_layout", spy_build)

    app.handle_key("c")

    assert depths, "copy must render the layout"
    assert depths == [0] * len(depths)
    app.close()


def test_copy_key_still_emits_osc52_payload(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)

    assert app.handle_key("c") is None

    assert "Gateway & Platforms" in _decoded_osc52_payload(buffer.getvalue())
    app.close()


def test_copy_current_view_caps_oversized_payload(populated_hermes_home: Path, monkeypatch):
    """A huge view is truncated so the terminal is not flooded with one OSC 52 write."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)
    monkeypatch.setattr(app, "render_current_view_text", lambda: "x" * (_OSC52_MAX_BYTES * 3))

    copied = app.copy_current_view()

    payload = _decoded_osc52_payload(buffer.getvalue())
    assert len(payload.encode("utf-8")) <= _OSC52_MAX_BYTES
    assert payload == copied
    assert payload.endswith("\n")
    assert "truncated" in payload
    assert payload.startswith("x")
    app.close()


def test_copy_current_view_leaves_normal_payload_untouched(
    populated_hermes_home: Path, monkeypatch
):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True, no_color=True)
    monkeypatch.setattr(app, "render_current_view_text", lambda: "small view")

    copied = app.copy_current_view()

    assert copied == "small view"
    assert _decoded_osc52_payload(buffer.getvalue()) == "small view"
    app.close()


def test_copy_current_view_color_mode_copies_plain_text(populated_hermes_home: Path, monkeypatch):
    """OSC 52 copy must carry plain text even when the live console renders color."""
    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.setenv("COLORTERM", "truecolor")
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    buffer = io.StringIO()
    app._console = Console(file=buffer, width=120, height=40, force_terminal=True)

    copied = app.copy_current_view()

    assert "Gateway & Platforms" in copied
    assert "\x1b" not in copied
    assert "\x1b" not in _decoded_osc52_payload(buffer.getvalue())
    app.close()


def test_capture_layout_text_preserves_view_mutation_during_render(
    populated_hermes_home: Path, monkeypatch
):
    """A view mutation landing mid-capture must survive; capture must not restore over it."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    app._console = Console(
        file=io.StringIO(), width=120, height=40, force_terminal=True, no_color=True
    )
    original_build = app._build_layout

    def mutating_build(*args, **kwargs):
        with app._view_lock:
            app._view.enter_detail(3)
        return original_build(*args, **kwargs)

    monkeypatch.setattr(app, "_build_layout", mutating_build)

    app.copy_current_view()

    assert app._view.mode == "detail"
    assert app._view.detail_panel == 3
    app.close()


def test_truncate_for_osc52_strips_partial_escape_at_boundary():
    """The byte cut must not leave a half-written ANSI escape at the boundary."""
    budget = _OSC52_MAX_BYTES - len(_OSC52_TRUNCATION_MARKER.encode("utf-8"))
    text = "x" * (budget - 2) + "\x1b[31m" + "y" * 64

    truncated = _truncate_for_osc52(text)

    assert truncated.endswith(_OSC52_TRUNCATION_MARKER)
    head = truncated[: -len(_OSC52_TRUNCATION_MARKER)]
    assert head == "x" * (budget - 2)


def test_truncate_for_osc52_keeps_complete_escape_sequences():
    budget = _OSC52_MAX_BYTES - len(_OSC52_TRUNCATION_MARKER.encode("utf-8"))
    text = "\x1b[31m" + "x" * budget

    truncated = _truncate_for_osc52(text)

    assert truncated.startswith("\x1b[31m" + "x" * (budget - 5))


def test_ensure_search_runs_query_queued_while_old_thread_lingers(
    populated_hermes_home: Path,
    monkeypatch,
):
    """A finished worker whose thread object is still alive must not swallow a new query."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    linger = threading.Event()
    stale_thread = threading.Thread(target=lambda: linger.wait(5), daemon=True)
    stale_thread.start()
    app._message_search_thread = stale_thread
    calls: list[str] = []

    def recording_search(query: str) -> set[str]:
        calls.append(query)
        return {"sess_001"}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", recording_search)
    try:
        app._ensure_session_message_search("second")
        assert app._message_search_thread is not stale_thread
        _join_finished(app._message_search_thread)
    finally:
        linger.set()
        stale_thread.join(timeout=5)

    assert not stale_thread.is_alive()
    assert calls == ["second"]
    assert app._state.session_message_match_query == "second"
    app.close()


def test_message_search_worker_releases_slot_when_it_exits(
    populated_hermes_home: Path, monkeypatch
):
    """Once the worker returns, a later query starts a fresh worker instead of being dropped."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._set_state(app._collector.collect())
    calls: list[str] = []

    def recording_search(query: str) -> set[str]:
        calls.append(query)
        return {query}

    monkeypatch.setattr(app._collector, "search_session_ids_by_message", recording_search)

    app._ensure_session_message_search("first")
    _join_finished(app._message_search_thread)
    first_thread = app._message_search_thread
    assert first_thread.is_alive() is False

    app._ensure_session_message_search("second")
    _join_finished(app._message_search_thread)

    assert calls == ["first", "second"]
    assert app._state.session_message_match_query == "second"
    assert app._state.session_message_match_ids == {"second"}
    app.close()


def test_input_loop_survives_invalid_utf8_bytes(
    populated_hermes_home: Path, fake_terminal, monkeypatch
):
    """Undecodable bytes from the terminal are replaced, not raised, on the input thread."""
    import os

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._running.set()
    reads = iter([b"\xff\xfe", b"\x1b\xff", b"q"])
    monkeypatch.setattr(os, "read", lambda fd, size: next(reads))

    app._input_loop()

    assert app._running.is_set() is False
    assert app._input_error is None
    assert app._view.mode == "overview"
    app.close()


def test_input_loop_survives_tcgetattr_failure_without_restoring(
    populated_hermes_home: Path, monkeypatch
):
    """If the terminal cannot be read at startup, the thread records the error and stops."""
    import termios
    import tty

    class FakeStdin:
        def isatty(self) -> bool:
            return True

        def fileno(self) -> int:
            return 123

    app = DashboardApp(populated_hermes_home, refresh_rate=5)
    app._running.set()
    monkeypatch.setattr("sys.stdin", FakeStdin())

    def fail_tcgetattr(fd: int):
        raise termios.error("not a terminal")

    def fail_tcsetattr(fd: int, when: int, settings: object) -> None:
        raise AssertionError("must not restore settings that were never captured")

    monkeypatch.setattr(termios, "tcgetattr", fail_tcgetattr)
    monkeypatch.setattr(termios, "tcsetattr", fail_tcsetattr)
    monkeypatch.setattr(tty, "setcbreak", lambda fd: None)

    app._input_loop()

    assert app._running.is_set() is False
    assert app._input_error is not None
    assert "not a terminal" in app._input_error
    app.close()


def test_snapshot_panel_prints_full_detail_without_viewport_truncation(
    populated_hermes_home: Path, monkeypatch
):
    """A piped --snapshot-panel must include every row, not a terminal-height crop."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    try:
        sessions = [
            SessionInfo(session_id=f"sess{i:04d}", started_at=float(i + 1)) for i in range(45)
        ]
        state = app._collector.collect().model_copy(update={"sessions": sessions})
        monkeypatch.setattr(app._collector, "collect", lambda: state)
        app._console = Console(file=io.StringIO(), width=120, height=24, no_color=True)

        snapshot = app.render_snapshot_text(panel_num=_SESSIONS_PANEL_NUM)
    finally:
        app.close()

    lines = snapshot.splitlines()
    assert f"hermesd {__version__}" in lines[0]
    assert "sess0044" in snapshot
    assert "sess0000" in snapshot
    assert snapshot.rindex("[Esc] Back") > snapshot.rindex("sess0000")
    # The old Layout path cropped piped output at max(height, 48) rows.
    assert len(lines) > 48


def test_snapshot_panel_logs_lists_every_line(populated_hermes_home: Path, monkeypatch):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    try:
        lines = [LogLine(message=f"logline-{i:03d}") for i in range(60)]
        state = app._collector.collect().model_copy(update={"logs": LogState(agent_lines=lines)})
        monkeypatch.setattr(app._collector, "collect", lambda: state)

        snapshot = app.render_snapshot_text(panel_num=_LOG_PANEL_NUM)
    finally:
        app.close()

    assert "logline-000" in snapshot
    assert "logline-059" in snapshot


def test_logs_detail_window_fills_available_height(populated_hermes_home: Path):
    """The Logs window grows with the terminal instead of a fixed 10 lines."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    try:
        lines = [LogLine(message=f"logline-{i:03d}") for i in range(60)]
        app._set_state(app._state.model_copy(update={"logs": LogState(agent_lines=lines)}))
        app._console = Console(file=io.StringIO(), width=120, height=40, no_color=True)
        app.handle_key("8")
        with app._console.capture() as captured:
            app._console.print(app._build_layout())
        text = captured.get()
        match = re.search(r"\[1-(\d+)/60\]", text)
        assert match is not None
        visible = int(match.group(1))
        assert visible > 10
        assert f"logline-{visible - 1:03d}" in text
        assert f"logline-{visible:03d}" not in text

        app.handle_key("G")
        app._build_layout()
        assert app._view.scroll_offset == 60 - visible
    finally:
        app.close()


def test_logs_detail_window_keeps_minimum_on_tiny_terminal(populated_hermes_home: Path):
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    try:
        lines = [LogLine(message=f"logline-{i:03d}") for i in range(60)]
        app._set_state(app._state.model_copy(update={"logs": LogState(agent_lines=lines)}))
        app._console = Console(file=io.StringIO(), width=120, height=6, no_color=True)
        app.handle_key("8")
        app.handle_key("G")
        app._build_layout()
        assert app._view.scroll_offset == 57
    finally:
        app.close()


@pytest.mark.parametrize(
    ("width", "height"),
    [(140, 30), (140, 34), (80, 24), (80, 26), (100, 23), (120, 40), (90, 55)],
)
def test_overview_gives_every_panel_room_for_content(
    populated_hermes_home: Path, width: int, height: int
):
    """No panel is squeezed to bare borders or cropped off the bottom."""
    app = DashboardApp(populated_hermes_home, refresh_rate=5, no_color=True)
    try:
        app._console = Console(file=io.StringIO(), width=width, height=height, no_color=True)
        layout = app._build_layout()
        body = layout["body"].renderable
        assert isinstance(body, Layout)
        body_height = height - 2  # one-line header and footer
        regions = body.render(app._console, app._console.options.update(height=body_height))
        panel_regions = [placed.region for child, placed in regions.items() if not child.children]

        assert len(panel_regions) == len(PANEL_NAMES)
        for region in panel_regions:
            # Top border + at least one content line + bottom border, on screen.
            assert region.height >= 3
            assert region.y + region.height <= body_height
        with app._console.capture() as captured:
            app._console.print(layout)
        for panel_name in PANEL_NAMES.values():
            assert panel_name in captured.get()
    finally:
        app.close()
