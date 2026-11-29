from __future__ import annotations

import base64
import contextlib
import json
import re
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import TypeAlias

from rich.cells import cell_len
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.segment import Segment, Segments
from rich.text import Text

from hermesd import __version__
from hermesd.collector import Collector
from hermesd.defaults import DEFAULT_LOG_TAIL_BYTES, DEFAULT_REFRESH_RATE
from hermesd.models import DashboardState
from hermesd.panels import PANEL_NAMES, render_panel
from hermesd.panels.formatting import sanitize_single_line_text
from hermesd.panels.operations import estop_banner
from hermesd.theme import Theme, load_theme

_LOG_VIEWS = ("agent", "gateway", "errors", "cron")
_DOTS_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
# Fail-safe for the input thread: transient OSError/termios errors are retried,
# but this many consecutive failures mean the terminal is unrecoverable.
_MAX_CONSECUTIVE_INPUT_FAILURES = 5
_PANEL_NUMBERS = tuple(sorted(PANEL_NAMES))
# Upper bound on a single OSC 52 clipboard write. Terminals buffer the whole
# escape sequence, so an unbounded dump of a huge view can stall or drop it.
_OSC52_MAX_BYTES = 96 * 1024
_OSC52_TRUNCATION_MARKER = f"\n[hermesd: copy truncated at {_OSC52_MAX_BYTES} bytes]\n"
# Matches an incomplete CSI/OSC escape at the end of a string so a byte-budget
# cut never emits a half-written sequence.
_ANSI_ESCAPE_TAIL_RE = re.compile(r"\x1b(?:\[[0-9;:?]*|\][^\a]*)?$")


def _panel_num_by_name(name: str) -> int:
    for panel_num, panel_name in PANEL_NAMES.items():
        if panel_name == name:
            return panel_num
    raise RuntimeError(f"Required panel missing: {name}")


_LOG_PANEL_NUM = _panel_num_by_name("Logs")
_SESSIONS_PANEL_NUM = _panel_num_by_name("Sessions")
_PROFILES_PANEL_NUM = _panel_num_by_name("Profiles")
# Every detail except Logs scrolls its complete rendered output: any detail can
# outgrow the terminal, and without the viewport its tail is clipped with no
# way to reach it. Logs keeps its own line window so its tab bar stays visible.
_RENDERED_VIEWPORT_PANEL_NUMS = frozenset(set(_PANEL_NUMBERS) - {_LOG_PANEL_NUM})
_WIDE_LAYOUT_SPEC: tuple[tuple[str, int | None, tuple[int, ...]], ...] = (
    ("row1", 4, (1,)),
    ("row2", None, (2, 3)),
    ("row3", None, (4, 5)),
    ("row4", None, (6, 7)),
    ("row5", 7, (8, 9)),
    ("row6", 6, (10, 11)),
    ("row7", 6, (12, 13)),
)
_COMPACT_LAYOUT_SPEC: tuple[tuple[str, int | None, tuple[int, ...]], ...] = (
    ("row1", 3, (1,)),
    ("row2", 3, (2,)),
    ("row3", 3, (3,)),
    ("row4", 3, (4, 5)),
    ("row5", 3, (6, 7)),
    ("row6", 3, (8, 9)),
    ("row7", 3, (10, 11)),
    ("row8", 3, (12, 13)),
)
# Last resort below the compact minimum: two panels per row after Gateway.
_REDUCED_LAYOUT_SPEC: tuple[tuple[str, int | None, tuple[int, ...]], ...] = (
    ("row1", 3, (1,)),
    ("row2", 3, (2, 3)),
    ("row3", 3, (4, 5)),
    ("row4", 3, (6, 7)),
    ("row5", 3, (8, 9)),
    ("row6", 3, (10, 11)),
    ("row7", 3, (12, 13)),
)
_TALL_NARROW_LAYOUT_SPEC: tuple[tuple[str, int | None, tuple[int, ...]], ...] = tuple(
    (f"row{panel_num}", None, (panel_num,)) for panel_num in _PANEL_NUMBERS
)
# Top border + one content line + bottom border: the least a flexible row
# needs to show any content at all.
_MIN_FLEX_ROW_HEIGHT = 3


def _layout_min_height(spec: tuple[tuple[str, int | None, tuple[int, ...]], ...]) -> int:
    """Terminal rows a spec needs so no panel is squeezed to bare borders."""
    rows = sum(_MIN_FLEX_ROW_HEIGHT if size is None else size for _, size, _ in spec)
    return rows + 2  # one-line header and footer


_WIDE_LAYOUT_MIN_HEIGHT = _layout_min_height(_WIDE_LAYOUT_SPEC)
_COMPACT_LAYOUT_MIN_HEIGHT = _layout_min_height(_COMPACT_LAYOUT_SPEC)
_SESSION_SORTS = ("recent", "cost", "tokens")
# SS3 cursor keys map onto their CSI form so both cursor modes decode alike.
_SS3_TO_CSI = {final: f"\x1b[{final}" for final in "ABCDHF"}
_TermiosSettings: TypeAlias = (
    list[int | list[bytes | int]] | list[int | list[bytes]] | list[int | list[int]]
)


@dataclass(frozen=True, slots=True)
class ViewSnapshot:
    mode: str
    detail_panel: int | None
    focus_panel: int
    scroll_offset: int
    log_sub_view: str
    show_help: bool
    profile_cycle_index: int
    filter_query: str
    filter_edit_mode: bool
    session_sort: str


class ViewState:
    def __init__(self) -> None:
        self.mode: str = "overview"
        self.detail_panel: int | None = None
        self.focus_panel: int = _PANEL_NUMBERS[0]
        self.scroll_offset: int = 0
        self.log_sub_view: str = "agent"
        self.show_help: bool = False
        self.profile_cycle_index: int = 0
        self.filter_query: str = ""
        self.filter_edit_mode: bool = False
        self.session_sort: str = "recent"

    def enter_detail(self, panel_num: int) -> None:
        self.mode = "detail"
        self.detail_panel = panel_num
        self.focus_panel = panel_num
        self.scroll_offset = 0
        self.profile_cycle_index = 0
        self.filter_query = ""
        self.filter_edit_mode = False
        self.session_sort = "recent"

    def exit_detail(self) -> None:
        self.mode = "overview"
        self.detail_panel = None
        self.scroll_offset = 0
        self.profile_cycle_index = 0
        self.filter_query = ""
        self.filter_edit_mode = False
        self.session_sort = "recent"

    def scroll_down(self) -> None:
        self.scroll_offset += 1

    def scroll_up(self) -> None:
        self.scroll_offset = max(0, self.scroll_offset - 1)

    def cycle_log_view_in(self, views: tuple[str, ...]) -> None:
        if not views:
            return
        self.scroll_offset = 0
        if self.log_sub_view not in views:
            self.log_sub_view = views[0]
            return
        idx = views.index(self.log_sub_view)
        self.log_sub_view = views[(idx + 1) % len(views)]

    def cycle_profile_view(self) -> None:
        self.profile_cycle_index += 1

    def start_filter(self) -> None:
        self.filter_edit_mode = True

    def stop_filter(self) -> None:
        self.filter_edit_mode = False

    def append_filter_char(self, char: str) -> None:
        self.filter_query += char
        self.scroll_offset = 0

    def pop_filter_char(self) -> None:
        self.filter_query = self.filter_query[:-1]
        self.scroll_offset = 0

    def cycle_session_sort(self) -> None:
        idx = _SESSION_SORTS.index(self.session_sort)
        self.session_sort = _SESSION_SORTS[(idx + 1) % len(_SESSION_SORTS)]

    def focus_next(self) -> None:
        idx = _PANEL_NUMBERS.index(self.focus_panel)
        self.enter_detail(_PANEL_NUMBERS[(idx + 1) % len(_PANEL_NUMBERS)])

    def focus_previous(self) -> None:
        idx = _PANEL_NUMBERS.index(self.focus_panel)
        self.enter_detail(_PANEL_NUMBERS[(idx - 1) % len(_PANEL_NUMBERS)])

    def jump_top(self) -> None:
        self.scroll_offset = 0

    def jump_bottom(self) -> None:
        self.scroll_offset = 999_999

    def toggle_focus(self) -> None:
        if self.mode == "detail":
            self.exit_detail()
            return
        self.enter_detail(self.focus_panel)


def _view_snapshot(view: ViewState) -> ViewSnapshot:
    return ViewSnapshot(
        mode=view.mode,
        detail_panel=view.detail_panel,
        focus_panel=view.focus_panel,
        scroll_offset=view.scroll_offset,
        log_sub_view=view.log_sub_view,
        show_help=view.show_help,
        profile_cycle_index=view.profile_cycle_index,
        filter_query=view.filter_query,
        filter_edit_mode=view.filter_edit_mode,
        session_sort=view.session_sort,
    )


class DashboardApp:
    def __init__(
        self,
        hermes_home: Path,
        refresh_rate: int = DEFAULT_REFRESH_RATE,
        no_color: bool = False,
        profile_name: str | None = None,
        log_tail_bytes: int = DEFAULT_LOG_TAIL_BYTES,
    ) -> None:
        if refresh_rate <= 0:
            raise ValueError("refresh_rate must be positive")
        if log_tail_bytes <= 0:
            raise ValueError("log_tail_bytes must be positive")
        self._refresh_rate = refresh_rate
        self._no_color = no_color
        self._collector = Collector(
            hermes_home,
            profile_name=profile_name,
            log_tail_bytes=log_tail_bytes,
        )
        self._home = self._collector.root_home
        self._theme = load_theme(self._home)
        self._view = ViewState()
        profile_mode_label = "root" if profile_name is None else f"profile:{profile_name}"
        self._state: DashboardState = DashboardState(
            hermes_home=self._home,
            selected_profile=profile_name,
            profile_mode_label=profile_mode_label,
        )
        self._running = threading.Event()
        self._stop_requested = threading.Event()
        self._force_refresh = threading.Event()
        # Guards collector/search -> render shared state: _state, _theme,
        # _input_error, _message_search_inflight.
        self._lock = threading.Lock()
        # Guards _view (mode/detail/scroll/filter) mutated by the input thread
        # and read by the render loop.
        self._view_lock = threading.RLock()
        self._spinner_idx = 0
        self._input_error: str | None = None
        self._collector_thread: threading.Thread | None = None
        self._input_thread: threading.Thread | None = None
        self._message_search_thread: threading.Thread | None = None
        self._message_search_inflight = ""
        # Monotonic data revision, bumped by every _set_state. Message-search
        # results are tagged with the revision they were computed against so a
        # collector refresh invalidates them even when the query is unchanged.
        self._state_generation = 0
        # (state, theme, view key, rendered lines) of the last viewport detail;
        # state and theme are compared by identity (both are replaced, never
        # mutated). A tuple swap is atomic, so concurrent builds stay safe.
        self._detail_lines_cache: (
            tuple[DashboardState, Theme, tuple[object, ...], list[list[Segment]]] | None
        ) = None
        self._message_search_ok: tuple[str, int] | None = None
        self._message_search_failed: tuple[str, int] | None = None
        # True while a worker is still willing to pick up _message_search_inflight.
        # Cleared by the worker under _lock in the same critical section that
        # observes an empty queue, so a query enqueued while the thread object
        # is merely unwinding cannot be dropped.
        self._message_search_active = False
        self._closed = threading.Event()
        self._console = Console(force_terminal=None if no_color else True, no_color=no_color)

    def run(self) -> None:
        self._stop_requested.clear()
        self._running.set()

        # Install handlers before the first collect so Ctrl+C during a slow
        # initial collect is handled instead of raising a traceback, and always
        # restore the prior handlers on exit.
        previous_sigint = signal.signal(signal.SIGINT, self._signal_handler)
        previous_sigterm = signal.signal(signal.SIGTERM, self._signal_handler)

        try:
            try:
                self._set_state(self._collector.collect())
            except KeyboardInterrupt:
                return
            if self._stop_requested.is_set() or not self._running.is_set():
                return

            self._collector_thread = threading.Thread(target=self._collector_loop, daemon=True)
            self._collector_thread.start()

            self._input_thread = threading.Thread(target=self._input_loop, daemon=True)
            self._input_thread.start()

            try:
                with Live(
                    self._build_layout(), console=self._console, refresh_per_second=2, screen=True
                ) as live:
                    while self._running.is_set():
                        if self._stop_requested.wait(0.5):
                            break
                        if not self._running.is_set():
                            break
                        self._spinner_idx = (self._spinner_idx + 1) % len(_DOTS_FRAMES)
                        live.update(self._build_layout())
            except KeyboardInterrupt:
                pass
            except Exception as exc:
                # Top-level render boundary: a panel or Live failure must not reach
                # the user as a traceback. Report one line and exit non-zero;
                # SystemExit passes through main() untouched, so the process ends
                # with status 1 after the finally block has closed everything.
                print(f"hermesd: render failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                raise SystemExit(1) from exc
        finally:
            self._running.clear()
            self.close()
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGINT, previous_sigint)
                signal.signal(signal.SIGTERM, previous_sigterm)

    def _capture_layout_text(self, panel_num: int | None = None, refresh: bool = False) -> str:
        if refresh:
            self._set_state(self._collector.collect())
        # Plain text only: the captured text is pasted verbatim by OSC 52
        # clients, so it must never carry SGR sequences.
        snapshot_console = Console(
            width=max(self._console.width, 120),
            height=max(self._console.height, 48),
            force_terminal=False,
            no_color=True,
        )
        view = self._snapshot_view_state()
        if panel_num is not None:
            # Render the detail view from a scratch ViewState so a concurrent
            # keypress mutating _view mid-capture is never restored away.
            scratch = ViewState()
            scratch.log_sub_view = view.log_sub_view
            scratch.enter_detail(panel_num)
            return self._capture_full_detail_text(
                snapshot_console, panel_num, _view_snapshot(scratch)
            )
        with snapshot_console.capture() as capture:
            snapshot_console.print(self._build_layout(console=snapshot_console, view=view))
        return capture.get()

    def _capture_full_detail_text(
        self, console: Console, panel_num: int, view: ViewSnapshot
    ) -> str:
        # A detail snapshot prints the whole panel: going through the Layout
        # would crop it to the console height, silently truncating piped output.
        with self._lock:
            state = self._state
            theme = self._theme
            input_error = self._input_error
        panel = render_panel(
            panel_num,
            state,
            theme,
            detail=True,
            log_sub_view=view.log_sub_view,
            # Unbounded: the Logs window lists every line in a snapshot.
            detail_height=sys.maxsize,
        )
        with console.capture() as capture:
            console.print(self._build_header(state, theme, console=console))
            console.print(panel)
            console.print(self._build_footer(state, theme, view, input_error))
        return capture.get()

    @property
    def root_home(self) -> Path:
        """Return the bound Hermes home for this run."""
        return self._home

    def render_snapshot_text(self, panel_num: int | None = None) -> str:
        return self._capture_layout_text(panel_num=panel_num, refresh=True)

    def render_snapshot_json(self, panel_num: int | None = None) -> str:
        state = self._collector.collect()
        self._set_state(state)
        if panel_num is not None and panel_num not in PANEL_NAMES:
            raise ValueError(f"Unknown snapshot panel: {panel_num}")
        panel_name = PANEL_NAMES[panel_num] if panel_num is not None else ""
        state_payload = state.model_dump(mode="json")
        state_payload["session_message_match_ids"] = sorted(state.session_message_match_ids)
        payload = {
            "panel_num": panel_num,
            "panel_name": panel_name,
            "state": state_payload,
        }
        return json.dumps(_normalize_json_payload(payload), indent=2, sort_keys=True)

    def render_current_view_text(self) -> str:
        return self._capture_layout_text(refresh=False)

    def copy_current_view(self) -> str:
        copied_text = _truncate_for_osc52(self.render_current_view_text())
        sequence = _osc52_sequence(copied_text)
        console = self._console
        # Hold the console's render lock so the raw OSC52 write cannot
        # interleave with a Live frame being flushed by the render loop.
        # Console._lock is Rich-private; fall back to an unguarded write if a
        # future Rich version renames it (worst case: one garbled frame).
        render_lock = getattr(console, "_lock", None) or contextlib.nullcontext()
        with render_lock:
            console.file.write(sequence)
            console.file.flush()
        return copied_text

    def _snapshot_view_state(self) -> ViewSnapshot:
        with self._view_lock:
            return _view_snapshot(self._view)

    def close(self) -> None:
        self._closed.set()
        self._running.clear()
        self._stop_requested.set()
        self._force_refresh.set()
        with self._lock:
            self._message_search_inflight = ""
        # Abort any in-flight SQLite query (search worker or collector thread)
        # so background threads exit promptly before the DB closes underneath.
        with contextlib.suppress(Exception):
            self._collector.interrupt_searches()
        current_thread = threading.current_thread()
        search_thread = self._message_search_thread
        if (
            search_thread is not None
            and search_thread is not current_thread
            and search_thread.is_alive()
        ):
            search_thread.join(timeout=5.0)
        for thread in (self._collector_thread, self._input_thread):
            if thread is not None and thread is not current_thread and thread.is_alive():
                thread.join(timeout=1.0)
        self._collector.close()

    def _signal_handler(self, sig: int, frame: FrameType | None) -> None:
        self._running.clear()
        self._stop_requested.set()
        self._force_refresh.set()
        with contextlib.suppress(Exception):
            self._collector.interrupt_searches()
        with contextlib.suppress(OSError, ValueError):
            signal.signal(sig, signal.SIG_DFL)

    def _collector_loop(self) -> None:
        while self._running.is_set():
            self._force_refresh.wait(timeout=self._refresh_rate)
            self._force_refresh.clear()
            if not self._running.is_set():
                break
            try:
                new_state = self._collector.collect()
                self._set_state(new_state)
            except Exception:
                with self._lock:
                    self._state = self._state.model_copy(update={"is_stale": True})

    def _input_loop(self) -> None:
        if not sys.stdin.isatty():
            return
        import os as _os
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_settings: _TermiosSettings | None = None
        failures = 0
        pending = b""
        try:
            old_settings = termios.tcgetattr(fd)
            tty.setcbreak(fd)
            while self._running.is_set():
                try:
                    if not select.select([fd], [], [], 0.25)[0]:
                        if pending in (b"\x1b", b"\x1bO"):
                            # No continuation arrived: a lone Esc is Esc, and a
                            # lone ESC O is Alt+O (ignored like other Alt keys).
                            self.handle_key(pending.decode("ascii"))
                            pending = b""
                        elif pending:
                            # Discard a stale incomplete CSI prefix so it can
                            # never wedge subsequent keypresses.
                            pending = b""
                        if failures > 0:
                            failures = 0
                            with self._lock:
                                if self._input_error and self._input_error.startswith(
                                    "input error:"
                                ):
                                    self._input_error = None
                        continue
                    data = _os.read(fd, 64)
                    if not data:
                        break
                    action, pending = self._handle_input_data(data, pending)
                    if action == "quit":
                        self._running.clear()
                        self._stop_requested.set()
                        break
                    if failures > 0:
                        failures = 0
                        with self._lock:
                            if self._input_error and self._input_error.startswith("input error:"):
                                self._input_error = None
                except Exception as exc:
                    # Transient termios/select/read errors must not kill the
                    # app: restore the terminal and keep polling. Only a run
                    # of consecutive failures is treated as unrecoverable.
                    failures += 1
                    with self._lock:
                        self._input_error = f"input error: {exc}"
                    if failures >= _MAX_CONSECUTIVE_INPUT_FAILURES:
                        self._running.clear()
                        self._stop_requested.set()
                        break
                    try:
                        if old_settings is not None:
                            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
                        tty.setcbreak(fd)
                    except Exception as restore_exc:
                        with self._lock:
                            self._input_error = f"input error: {restore_exc}"
                        self._running.clear()
                        self._stop_requested.set()
                        break
        except Exception as exc:
            with self._lock:
                self._input_error = f"input error: {exc}"
            self._running.clear()
            self._stop_requested.set()
        finally:
            if old_settings is not None:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    def _handle_input_data(self, data: bytes, pending: bytes = b"") -> tuple[str | None, bytes]:
        if pending == b"\x1b" and not data.startswith((b"[", b"O")):
            # A lone Esc held across a read boundary was a real Esc keypress:
            # terminals send Alt+key in one write, so it cannot be an Alt prefix.
            keys, remainder = _decode_input_keys_with_remainder(data)
            keys.insert(0, "\x1b")
        else:
            keys, remainder = _decode_input_keys_with_remainder(pending + data)
        last_action: str | None = None
        for key in keys:
            action = self.handle_key(key)
            if action == "quit":
                return action, b""
            last_action = action or last_action
        return last_action, remainder

    def _set_state(self, state: DashboardState) -> None:
        with self._lock:
            self._state_generation += 1
            message_query = self._state.session_message_match_query
            message_match_ids = self._state.session_message_match_ids
            if message_query and not state.session_message_match_query:
                state = state.model_copy(
                    update={
                        "session_message_match_query": message_query,
                        "session_message_match_ids": message_match_ids,
                    }
                )
            self._state = state
            needs_theme_reload = self._theme.skin_name != state.active_skin
        if not needs_theme_reload:
            return
        # Load the theme (file open + YAML parse) outside the lock so the
        # render thread is never blocked on disk I/O during a skin change.
        theme = load_theme(self._home)
        with self._lock:
            self._theme = theme

    def handle_key(self, key: str) -> str | None:
        with self._view_lock:
            action = self._handle_key_locked(key)
        if action == "copy":
            # Rendering the whole layout is slow; do it after the view lock is
            # released so the render loop is not blocked by the input thread.
            self.copy_current_view()
            return None
        return action

    def _handle_key_locked(self, key: str) -> str | None:
        if not key:
            return None
        if key[0] == "\x1b":
            self._handle_escape_key(key)
            return None
        if self._view.filter_edit_mode:
            self._handle_filter_key(key)
            return None
        return self._handle_command_key(key)

    def _handle_escape_key(self, key: str) -> None:
        if len(key) == 1 and self._view.show_help:
            self._view.show_help = False
        elif len(key) == 1 and self._view.filter_edit_mode:
            self._view.stop_filter()
        elif len(key) == 1 and self._view.mode == "detail":
            self._view.exit_detail()

    def _handle_filter_key(self, key: str) -> None:
        if key in ("\r", "\n"):
            self._view.stop_filter()
        elif key in ("\x7f", "\b"):
            self._view.pop_filter_char()
        elif len(key) == 1 and key.isprintable():
            self._view.append_filter_char(key)

    def _handle_command_key(self, key: str) -> str | None:
        if key == "q":
            return "quit"
        if key == "r":
            self._force_refresh.set()
            return "refresh"
        if key == "?":
            self._view.show_help = not self._view.show_help
            return None
        if key == "f":
            self._view.toggle_focus()
            return None
        if key == "c":
            # Deferred to handle_key so the render happens outside _view_lock.
            return "copy"
        if key == "]":
            self._view.focus_next()
            return None
        if key == "[":
            self._view.focus_previous()
            return None
        if key == "\t" and self._view.detail_panel == _LOG_PANEL_NUM:
            self._view.cycle_log_view_in(self._current_log_views())
            return None
        if key == "/" and self._view.detail_panel in {_SESSIONS_PANEL_NUM, _LOG_PANEL_NUM}:
            self._view.start_filter()
            return None
        if key == "s" and self._view.detail_panel == _SESSIONS_PANEL_NUM:
            self._view.cycle_session_sort()
            return None
        if key == "p" and self._view.detail_panel == _PROFILES_PANEL_NUM:
            self._view.cycle_profile_view()
            return None
        if key == "g":
            if self._current_detail_is_scrollable():
                self._view.jump_top()
            return None
        if key == "G":
            if self._current_detail_is_scrollable():
                self._view.jump_bottom()
            return None
        if key == "j":
            if self._current_detail_is_scrollable():
                self._view.scroll_down()
            return None
        if key == "k":
            if self._current_detail_is_scrollable():
                self._view.scroll_up()
            return None
        if len(key) == 1 and key.isdigit():
            panel_num = 10 if key == "0" and 10 in _PANEL_NUMBERS else int(key)
            if panel_num in _PANEL_NUMBERS and (
                self._view.mode != "detail" or self._view.detail_panel != panel_num
            ):
                self._view.enter_detail(panel_num)
            return None
        return None

    def _current_log_views(self) -> tuple[str, ...]:
        with self._lock:
            streams = self._state.logs.streams
        if streams:
            return tuple(stream.name for stream in streams)
        return _LOG_VIEWS

    def _current_detail_is_scrollable(self) -> bool:
        # Every detail scrolls: Logs windows its own lines and all other
        # panels use the rendered-line viewport, clamped on the next render.
        return self._view.detail_panel is not None

    def _build_layout(
        self, console: Console | None = None, view: ViewSnapshot | None = None
    ) -> Layout:
        render_console = console or self._console
        with self._lock:
            state = self._state
            theme = self._theme
            input_error = self._input_error
        write_back = view is None
        if view is None:
            with self._view_lock:
                view = _view_snapshot(self._view)
        mode = view.mode
        detail_panel = view.detail_panel
        scroll_offset = view.scroll_offset
        log_sub_view = view.log_sub_view
        show_help = view.show_help
        profile_view_index = view.profile_cycle_index
        filter_query = view.filter_query
        session_sort = view.session_sort
        session_message_match_ids: set[str] | None = None
        message_query = ""
        if mode == "detail" and detail_panel == _SESSIONS_PANEL_NUM and filter_query:
            from hermesd.panels.sessions import extract_message_search_query

            message_query = extract_message_search_query(filter_query)
        if message_query:
            self._ensure_session_message_search(message_query)
            if state.session_message_match_query == message_query:
                session_message_match_ids = state.session_message_match_ids
        # Rows between the one-line header and footer.
        body_height = max(1, render_console.height - 2)
        max_offset = None
        if mode == "detail" and detail_panel is not None:
            max_offset = _detail_max_scroll_offset(
                detail_panel,
                state,
                log_sub_view,
                filter_query,
                body_height,
                render_console.width,
            )
            if max_offset is not None and scroll_offset > max_offset:
                scroll_offset = max_offset

        layout = Layout()
        layout.split_column(
            Layout(name="header", size=1),
            Layout(name="body"),
            Layout(name="footer", size=1),
        )

        layout["header"].update(self._build_header(state, theme, console=render_console))

        if show_help:
            layout["body"].update(self._build_help(theme))
        elif mode == "detail" and detail_panel:

            def detail() -> Panel:
                return render_panel(
                    detail_panel,
                    state,
                    theme,
                    detail=True,
                    log_sub_view=log_sub_view,
                    scroll_offset=scroll_offset,
                    profile_view_index=profile_view_index,
                    filter_query=filter_query,
                    session_sort=session_sort,
                    session_message_match_ids=session_message_match_ids,
                    detail_height=body_height,
                    detail_width=render_console.width,
                )

            if detail_panel in _RENDERED_VIEWPORT_PANEL_NUMS:
                # Viewport panels ignore scroll_offset/detail_height (only Logs
                # reads them), so their rendered lines depend on nothing below:
                # idle frames and scrolling slice the same lines instead of
                # re-rendering the whole detail twice a second.
                key = (
                    detail_panel,
                    profile_view_index,
                    filter_query,
                    session_sort,
                    render_console.width,
                )
                cached = self._detail_lines_cache
                if (
                    cached is not None
                    and cached[0] is state
                    and cached[1] is theme
                    and cached[2] == key
                ):
                    lines = cached[3]
                else:
                    lines = _render_detail_lines(detail(), render_console)
                    self._detail_lines_cache = (state, theme, key, lines)
                viewport, max_offset = _slice_detail_viewport(lines, render_console, scroll_offset)
                layout["body"].update(viewport)
            else:
                layout["body"].update(detail())
        else:
            layout["body"].update(self._build_overview(state, theme, console=render_console))

        if write_back and max_offset is not None:
            # Persist the effective bottom so G followed by k immediately moves
            # up; snapshot/copy rendering must not mutate the live view.
            with self._view_lock:
                if (
                    self._view.mode == "detail"
                    and self._view.detail_panel == detail_panel
                    and self._view.scroll_offset > max_offset
                ):
                    self._view.scroll_offset = max_offset

        layout["footer"].update(self._build_footer(state, theme, view, input_error))
        return layout

    def _ensure_session_message_search(self, message_query: str) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            generation = self._state_generation
            if self._message_search_ok == (message_query, generation):
                return
            if self._message_search_failed == (message_query, generation):
                # Failed searches are retried on the next data refresh, not on
                # every render of the same revision.
                return
            self._message_search_inflight = message_query
            if self._message_search_active:
                return
            thread = threading.Thread(
                target=self._search_session_messages_worker,
                daemon=True,
            )
            self._message_search_thread = thread
            self._message_search_active = True
        thread.start()

    def _search_session_messages_worker(self) -> None:
        while True:
            with self._lock:
                message_query = self._message_search_inflight
                if not message_query or self._closed.is_set():
                    self._message_search_inflight = ""
                    self._message_search_active = False
                    return
                generation = self._state_generation
            search_error = ""
            try:
                match_ids = self._collector.search_session_ids_by_message(message_query)
            except Exception as exc:
                match_ids = set()
                search_error = f"message search error: {type(exc).__name__}"
            with self._lock:
                if self._closed.is_set():
                    self._message_search_inflight = ""
                    self._message_search_active = False
                    return
                if self._message_search_inflight != message_query:
                    continue
                self._state = self._state.model_copy(
                    update={
                        "session_message_match_query": message_query,
                        "session_message_match_ids": match_ids,
                    }
                )
                if search_error:
                    # Not resolved: the next refresh must retry this query.
                    self._message_search_failed = (message_query, generation)
                    self._input_error = search_error
                else:
                    self._message_search_ok = (message_query, generation)
                    self._message_search_failed = None
                    if self._input_error and self._input_error.startswith("message search error:"):
                        self._input_error = None
                self._message_search_inflight = ""

    def _build_header(
        self,
        state: DashboardState,
        theme: Theme | None = None,
        console: Console | None = None,
    ) -> Text:
        active_theme = theme or self._theme
        active_console = console or self._console
        bg = active_theme.status_bar_bg
        now = datetime.now().strftime("%H:%M:%S")
        t = Text(style=f"on {bg}")
        title = f"hermesd {__version__}"
        decorated_title = f" ⚕ {title}"
        if cell_len(decorated_title) <= active_console.width:
            title = decorated_title
        t.append(title, style=f"bold {active_theme.banner_title} on {bg}")
        if state.runtime.estop_engaged:
            t.append(
                f"  {sanitize_single_line_text(estop_banner(state.runtime))}",
                style=f"bold {active_theme.ui_error} on {bg}",
            )
        if state.runtime.banner:
            t.append(
                f"  {sanitize_single_line_text(state.runtime.banner)}",
                style=f"bold {active_theme.ui_warn} on {bg}",
            )
        right_labels = [sanitize_single_line_text(state.profile_mode_label)]
        if state.active_skin != "default":
            right_labels.insert(0, f"{sanitize_single_line_text(state.active_skin)} skin")
        right_text = "   ".join(right_labels)
        right_segment = f"{right_text}   {now} "
        padding_width = max(1, active_console.width - cell_len(t.plain) - cell_len(right_segment))
        if cell_len(t.plain) + cell_len(right_segment) < active_console.width:
            t.append(
                f"{' ' * padding_width}{right_segment}",
                style=f"{active_theme.banner_dim} on {bg}",
            )
        if cell_len(t.plain) > active_console.width:
            t.truncate(active_console.width, overflow="crop")
        elif cell_len(t.plain) < active_console.width:
            t.append(
                " " * (active_console.width - cell_len(t.plain)),
                style=f"{active_theme.banner_dim} on {bg}",
            )
        return t

    def _build_footer(
        self,
        state: DashboardState,
        theme: Theme,
        view: ViewSnapshot,
        input_error: str | None,
    ) -> Text:
        t = Text(style=f"on {theme.status_bar_bg}")
        if view.mode == "overview":
            self._append_overview_footer_actions(t, theme)
        else:
            self._append_detail_footer_actions(
                t,
                theme,
                panel=view.detail_panel,
                scrollable=view.detail_panel is not None,
                editing=view.filter_edit_mode,
                query=view.filter_query,
                sort_mode=view.session_sort,
            )

        self._append_footer_status(
            t,
            theme,
            state=state,
            footer_error=input_error,
        )
        return t

    def _append_footer_action(self, text: Text, theme: Theme, key: str, label: str) -> None:
        bg = theme.status_bar_bg
        text.append(key, style=f"bold {theme.banner_title} on {bg}")
        text.append(label, style=f"{theme.session_border} on {bg}")

    def _append_overview_footer_actions(self, text: Text, theme: Theme) -> None:
        self._append_footer_action(text, theme, f" [{_panel_shortcut_label()}]", " Expand  ")
        self._append_footer_action(text, theme, "[]", " Prev/next  ")
        self._append_footer_action(text, theme, "[r]", " Refresh  ")
        self._append_footer_action(text, theme, "[q]", " Quit  ")
        self._append_footer_action(text, theme, "[?]", " Help  ")
        self._append_footer_action(text, theme, "[f]", " Focus  ")
        self._append_footer_action(text, theme, "[c]", " Copy")

    def _append_detail_footer_actions(
        self,
        text: Text,
        theme: Theme,
        panel: int | None,
        scrollable: bool,
        editing: bool,
        query: str,
        sort_mode: str,
    ) -> None:
        self._append_footer_action(text, theme, " [Esc]", " Back  ")
        self._append_footer_action(text, theme, "[f]", " Toggle focus  ")
        self._append_footer_action(text, theme, "[c]", " Copy  ")
        self._append_footer_action(text, theme, "[]", " Prev/next  ")
        if scrollable:
            self._append_footer_action(text, theme, "[j/k]", " Scroll  ")
        if panel == _LOG_PANEL_NUM:
            self._append_footer_action(text, theme, "[Tab]", " Switch log  ")
        if panel in {_SESSIONS_PANEL_NUM, _LOG_PANEL_NUM}:
            self._append_footer_action(text, theme, "[/]", " Filter  ")
        if panel == _SESSIONS_PANEL_NUM:
            self._append_footer_action(text, theme, "[s]", " Sort  ")
            text.append(f"sort={sort_mode}  ", style=f"{theme.banner_dim} on {theme.status_bar_bg}")
        if scrollable:
            # Same condition as [j/k]: every scrollable detail answers to g/G, so
            # the hint follows the capability instead of a panel list that can
            # drift away from _RENDERED_VIEWPORT_PANEL_NUMS.
            self._append_footer_action(text, theme, "[g/G]", " Top/bottom  ")
        if panel == _PROFILES_PANEL_NUM:
            self._append_footer_action(text, theme, "[p]", " Cycle profile  ")
        if editing:
            self._append_footer_action(text, theme, "[Enter]", " Apply  ")
        if query:
            text.append(
                f"filter={sanitize_single_line_text(query)}  ",
                style=f"{theme.banner_dim} on {theme.status_bar_bg}",
            )
        self._append_footer_action(text, theme, "[q]", " Quit")

    def _append_footer_status(
        self,
        text: Text,
        theme: Theme,
        state: DashboardState,
        footer_error: str | None,
    ) -> None:
        spinner = _DOTS_FRAMES[self._spinner_idx]
        stale = " (stale)" if state.is_stale else ""
        bg = theme.status_bar_bg
        text.append("  ", style=f"{theme.session_border} on {bg}")
        text.append("●", style=f"{_health_style(state, theme)} on {bg}")
        text.append(
            f" {state.health.ok_sources}/{state.health.total_sources}",
            style=f"{theme.session_border} on {bg}",
        )
        if state.health.failed_sources:
            failed = ",".join(state.health.failed_sources[:3])
            if len(state.health.failed_sources) > 3:
                failed = f"{failed},+{len(state.health.failed_sources) - 3}"
            text.append(
                f" {sanitize_single_line_text(failed)}",
                style=f"{theme.banner_dim} on {bg}",
            )
        text.append(
            f"   {spinner} {self._refresh_rate}s{stale}",
            style=f"{theme.session_border} on {bg}",
        )
        if footer_error:
            text.append("  ", style=f"{theme.session_border} on {bg}")
            text.append(
                sanitize_single_line_text(footer_error),
                style=f"{theme.ui_error} on {bg}",
            )
        elif state.runtime.banner:
            text.append("  ", style=f"{theme.session_border} on {bg}")
            text.append(
                sanitize_single_line_text(state.runtime.banner.lower()),
                style=f"{theme.ui_warn} on {bg}",
            )

    def _build_overview(
        self,
        state: DashboardState,
        theme: Theme | None = None,
        console: Console | None = None,
    ) -> Layout:
        active_theme = theme or self._theme
        active_console = console or self._console
        width = active_console.width
        height = active_console.height

        if width < 100 and height >= 50:
            spec = _TALL_NARROW_LAYOUT_SPEC
        elif width >= 100 and height >= _WIDE_LAYOUT_MIN_HEIGHT:
            spec = _WIDE_LAYOUT_SPEC
        elif height >= _COMPACT_LAYOUT_MIN_HEIGHT:
            spec = _COMPACT_LAYOUT_SPEC
        else:
            spec = _REDUCED_LAYOUT_SPEC
        return self._build_overview_from_spec(state, active_theme, spec)

    def _build_overview_from_spec(
        self,
        state: DashboardState,
        theme: Theme,
        spec: tuple[tuple[str, int | None, tuple[int, ...]], ...],
    ) -> Layout:
        body = Layout()
        rows = [
            Layout(name=row_name, size=row_size) if row_size is not None else Layout(name=row_name)
            for row_name, row_size, _ in spec
        ]
        body.split_column(*rows)
        for row_name, _, panel_nums in spec:
            row = body[row_name]
            if len(panel_nums) == 1:
                row.update(render_panel(panel_nums[0], state, theme))
                continue
            row_children = [
                Layout(name=f"{row_name}_{index}") for index, _ in enumerate(panel_nums, start=1)
            ]
            row.split_row(*row_children)
            for index, panel_num in enumerate(panel_nums, start=1):
                row[f"{row_name}_{index}"].update(render_panel(panel_num, state, theme))
        return body

    def _build_help(self, theme: Theme | None = None) -> Panel:
        active_theme = theme or self._theme
        import rich.box

        lines = Text()
        lines.append("  Keyboard Shortcuts\n\n", style=f"bold {active_theme.banner_title}")
        shortcuts = [
            (_panel_shortcut_label(), "Expand panel to full-screen"),
            ("[]", "Move to previous/next panel"),
            ("Esc", "Return to overview"),
            ("f", "Toggle focus mode for the last selected panel"),
            ("c", "Copy the current rendered view as plain text via OSC 52"),
            ("j/k", "Scroll down/up in scrollable detail views"),
            ("Tab", "Cycle log sub-view (logs panel)"),
            ("/", "Edit detail filter (sessions/logs)"),
            ("s", "Cycle session sort (Sessions panel)"),
            ("g/G", "Jump to top/bottom in scrollable detail views"),
            ("p", "Cycle viewed profile (Profiles panel)"),
            ("r", "Force refresh"),
            ("q", "Quit"),
            ("?", "Toggle this help"),
        ]
        for key, desc in shortcuts:
            lines.append(f"  {key:>6}", style=f"bold {active_theme.ui_accent}")
            lines.append(f"  {desc}\n", style=active_theme.banner_text)
        return Panel(
            lines,
            title=f"[{active_theme.panel_title_style}]Help[/]",
            border_style=active_theme.panel_border_style,
            box=rich.box.HORIZONTALS,
            padding=(1, 2),
        )


def _panel_shortcut_label() -> str:
    panel_numbers = sorted(PANEL_NAMES)
    if not panel_numbers:
        return ""
    if panel_numbers == list(range(1, 11)):
        return "1-9,0"
    if panel_numbers == list(range(1, panel_numbers[-1] + 1)) and panel_numbers[-1] > 10:
        return "1-9,0,[]"
    if panel_numbers == list(range(panel_numbers[0], panel_numbers[-1] + 1)):
        return f"{panel_numbers[0]}-{panel_numbers[-1]}"
    shortcuts = ["0" if panel_num == 10 else str(panel_num) for panel_num in panel_numbers]
    return ",".join(shortcuts)


def _decode_input_keys_with_remainder(data: bytes) -> tuple[list[str], bytes]:
    """Decode raw input into keys plus any incomplete trailing escape sequence.

    A partial escape sequence (e.g. "\\x1b[" split across the 64-byte bulk
    read boundary) is returned as the remainder so the caller can prepend it
    to the next read instead of mangling the terminator byte into a keypress.
    """
    text = data.decode("utf-8", errors="replace")
    keys: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "\x1b":
            keys.append(char)
            index += 1
            continue

        next_index = index + 1
        if next_index >= len(text):
            return keys, b"\x1b"
        introducer = text[next_index]
        if introducer == "O":
            # SS3: application-cursor arrows (ESC O A) and F1-F4 (ESC O P).
            if next_index + 1 >= len(text):
                return keys, b"\x1bO"
            final = text[next_index + 1]
            keys.append(_SS3_TO_CSI.get(final, f"\x1bO{final}"))
            index = next_index + 2
            continue
        if introducer != "[":
            if introducer.isprintable():
                # Alt+key arrives as ESC + key in one write: one key, not Esc.
                keys.append(f"\x1b{introducer}")
                index = next_index + 1
                continue
            keys.append("\x1b")
            index = next_index
            continue

        end = next_index + 1
        while end < len(text) and " " <= text[end] <= "?":
            end += 1
        if end - next_index > 32:
            # Malformed oversized CSI parameter run: consume the optional
            # terminator byte too and drop the entire sequence rather than
            # holding an unbounded remainder or leaking trailing parameter bytes.
            if end < len(text) and "@" <= text[end] <= "~":
                end += 1
            index = end
            continue
        if end >= len(text):
            # Incomplete CSI sequence: hold it back for the next read.
            return keys, text[index:].encode("utf-8", errors="replace")
        if "@" <= text[end] <= "~":
            end += 1
            keys.append(text[index:end])
            index = end
        else:
            # Malformed CSI interrupted by a control char (e.g. ESC/Enter):
            # abort the bad prefix and resume at `end` so subsequent keypresses
            # are never swallowed.
            index = end
    return keys, b""


def _render_detail_lines(panel: Panel, console: Console) -> list[list[Segment]]:
    # Scroll the complete rendered detail, not just its last table: preceding
    # sections may themselves exceed the terminal height. Removing the height
    # constraint keeps Rich from cropping first.
    return console.render_lines(
        panel, console.options.update(height=None), new_lines=True, pad=False
    )


def _slice_detail_viewport(
    lines: list[list[Segment]], console: Console, offset: int
) -> tuple[Segments, int]:
    # Header/footer use two rows.
    height = max(1, console.height - 2)
    max_offset = max(0, len(lines) - height)
    offset = max(0, min(offset, max_offset))
    return Segments(
        [segment for line in lines[offset : offset + height] for segment in line]
    ), max_offset


def _detail_max_scroll_offset(
    panel_num: int,
    state: DashboardState,
    log_sub_view: str,
    filter_query: str,
    detail_height: int,
    detail_width: int | None = None,
) -> int | None:
    """Logs' max scroll offset for ``detail_height`` rows; None for other panels.

    Logs delegates to its panel's own clamp. Every other detail uses the
    rendered-line viewport instead.
    """
    if panel_num == _LOG_PANEL_NUM:
        from hermesd.panels.logs import max_detail_scroll_offset

        return max_detail_scroll_offset(
            state, log_sub_view, filter_query, detail_height, detail_width
        )
    return None


def _health_style(state: DashboardState, theme: Theme | None = None) -> str:
    if state.health.total_sources == 0:
        active_theme = theme or Theme()
        return active_theme.banner_dim
    if theme is None:
        theme = Theme()
    if state.health.ok_sources == state.health.total_sources:
        return theme.ui_ok
    if state.health.ok_sources == 0:
        return theme.ui_error
    return theme.ui_warn


def _normalize_json_payload(value: object) -> object:
    if isinstance(value, dict):
        return {key: _normalize_json_payload(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_normalize_json_payload(item) for item in value]
    if isinstance(value, set):
        return sorted(value)
    return value


def _truncate_for_osc52(text: str) -> str:
    """Cap a clipboard payload at _OSC52_MAX_BYTES, marking where it was cut."""
    encoded = text.encode("utf-8")
    if len(encoded) <= _OSC52_MAX_BYTES:
        return text
    budget = _OSC52_MAX_BYTES - len(_OSC52_TRUNCATION_MARKER.encode("utf-8"))
    head = encoded[:budget].decode("utf-8", errors="ignore")
    head = _ANSI_ESCAPE_TAIL_RE.sub("", head)
    return f"{head}{_OSC52_TRUNCATION_MARKER}"


def _osc52_sequence(text: str) -> str:
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"\033]52;c;{encoded}\a"
