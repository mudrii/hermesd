from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import hermesd.collector as collector_module
from hermesd.collector import Collector
from hermesd.panels import render_panel
from hermesd.panels.sessions import render_sessions
from hermesd.theme import Theme
from tests.conftest import create_kanban_db_tables, render_to_str

_NOW = 1_800_000_000


def test_kanban_separates_event_kinds_heartbeat_and_claim_deadline(hermes_home: Path) -> None:
    with closing(sqlite3.connect(hermes_home / "kanban.db")) as conn, conn:
        create_kanban_db_tables(conn)
        conn.executemany(
            "INSERT INTO task_events (task_id, kind, created_at) VALUES ('task', ?, ?)",
            ((kind, _NOW) for kind in ("worker_lost", "pr_acceptance", "pr_acceptance", "other")),
        )
        conn.executemany(
            "INSERT INTO tasks (id,title,status,created_at,last_heartbeat_at,claim_expires) "
            "VALUES (?,?,'running',?,?,?)",
            (
                ("short", "short", 1, _NOW - 901, _NOW + 1),
                ("boundary", "boundary", 1, _NOW - 3600, _NOW + 1),
                ("heartbeat", "heartbeat", 1, _NOW - 3601, _NOW + 1),
                ("deadline", "deadline", 1, _NOW - 30, _NOW - 1),
            ),
        )
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        state = collector.collect()

    kanban = state.kanban
    assert (kanban.worker_lost_event_count, kanban.pr_accepted_event_count) == (1, 2)
    assert (kanban.stale_claim_count, kanban.expired_claim_count, kanban.stale_heartbeat_count) == (
        2,
        1,
        1,
    )
    panel = render_to_str(render_panel(11, state, Theme(), detail=True), width=160, no_color=True)
    assert "Expired Claim Deadlines" in panel
    assert "Stale Worker Heartbeats" in panel


def test_kanban_deduplicates_archived_boards_and_ignores_db_only_stubs(hermes_home: Path) -> None:
    kanban = hermes_home / "kanban"
    boards = kanban / "boards"
    for relative in (
        "_archived/old-board-1800000000",
        "_archived/old-board-1800000000-1",
        "_archived/legacy-1800000000",
        "old-board",
        "stub",
        "new",
    ):
        (boards / relative).mkdir(parents=True)
    (kanban / "current").write_text("old-board\n", encoding="utf-8")
    (boards / "old-board" / "board.json").write_text('{"archived": true}', encoding="utf-8")
    (boards / "new" / "board.json").write_text('{"archived": false}', encoding="utf-8")
    with closing(sqlite3.connect(boards / "stub" / "kanban.db")) as conn:
        create_kanban_db_tables(conn)
    with closing(Collector(hermes_home)) as collector:
        board_state = collector.collect().kanban

    assert board_state.archived_board_count == 2
    assert board_state.current_board_archived
    assert [board.slug for board in board_state.boards] == ["new"]


def test_authority_counts_all_eligible_expiries_and_only_active_owners(
    hermes_home: Path, sample_db: Path
) -> None:
    with closing(sqlite3.connect(sample_db)) as conn, conn:
        conn.executescript(
            "CREATE TABLE resumable_subagents "
            "(state TEXT,pinned INTEGER,stop_cause TEXT,owner_pid INTEGER,owner_started_at INTEGER,expires_at REAL);"
            "CREATE TABLE session_admissions (status TEXT, outcome TEXT);"
            "INSERT INTO session_admissions VALUES ('terminal','completed'), ('terminal','PRIVATE_OUTCOME');"
        )
        conn.executemany(
            "INSERT INTO resumable_subagents VALUES (?, ?, ?, ?, ?, ?)",
            [
                *([("completed", 0, None, None, None, _NOW - 1)] * 501),
                ("resumable", 1, "gateway_shutdown", 101, (_NOW - 10) * 100, _NOW + 1),
                ("running", 0, None, 101, (_NOW - 10) * 100, _NOW - 1),
                ("claimed", 0, None, 102, (_NOW - 40) * 100, _NOW - 1),
                ("claimed", 0, "PRIVATE_CAUSE", 103, None, _NOW - 1),
                ("expired", 0, None, None, None, None),
            ],
        )
    now = _NOW
    with closing(
        Collector(
            hermes_home,
            clock=lambda: now,
            pid_exists=lambda pid: True,
            process_start_times=lambda pids: {101: _NOW - 10, 102: _NOW - 10},
        )
    ) as collector:
        first = collector.collect()
        now += 1
        second = collector.collect()
    first_authority = first.session_coordination.authority
    auth = second.session_coordination.authority
    assert "authority" not in second.health.failed_sources
    assert first_authority.subagent_expired_count == 502
    assert auth.subagent_expired_count == 503
    assert auth.subagent_pinned_count == 1
    assert (
        auth.subagent_live_owner_count,
        auth.subagent_dead_owner_count,
        auth.subagent_unverified_owner_count,
    ) == (1, 1, 1)
    assert auth.admissions_by_outcome == {"completed": 1}
    assert auth.subagent_by_stop_cause == {"gateway_shutdown": 1}
    assert "PRIVATE_" not in auth.model_dump_json()
    panel = render_to_str(render_sessions(second, Theme(), detail=True), width=160, no_color=True)
    assert "owners unverified" in panel
    assert "completed:1" in panel
    assert "Subagent States" in panel
    assert "2 claimed · 501 completed" in panel


# 0: the listing itself fails. 0o444: the listing succeeds but every child
# stat fails, which Python 3.14's Path.is_dir() reports as False, not an error.
@pytest.mark.parametrize("mode", [0, 0o444], ids=["unlistable", "unsearchable"])
def test_unreadable_kanban_archive_discloses_failure_and_keeps_archived_count(
    hermes_home: Path, mode: int
) -> None:
    """A permission-denied ``_archived`` scan is a failed read, not "no archives"."""
    archive = hermes_home / "kanban" / "boards" / "_archived"
    for name in ("old-board-1800000000", "legacy-1800000000"):
        (archive / name).mkdir(parents=True)
    with closing(Collector(hermes_home)) as collector:
        good = collector.collect()
        assert good.kanban.archived_board_count == 2
        archive.chmod(mode)
        try:
            if os.access(archive, os.X_OK):
                pytest.skip("permission bits are not enforced for this user")
            degraded = collector.collect()
        finally:
            archive.chmod(0o755)
        assert "kanban" in degraded.health.failed_sources
        assert degraded.kanban.archived_board_count == 2

        recovered = collector.collect()
        assert "kanban" not in recovered.health.failed_sources
        assert recovered.kanban.archived_board_count == 2


def test_removed_kanban_archive_is_not_revived_by_a_later_read_failure(
    hermes_home: Path,
) -> None:
    archive = hermes_home / "kanban" / "boards" / "_archived"
    (archive / "old-board-1800000000").mkdir(parents=True)
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().kanban.archived_board_count == 1
        (archive / "old-board-1800000000").rmdir()
        archive.rmdir()
        removed = collector.collect()
        assert "kanban" not in removed.health.failed_sources
        assert removed.kanban.archived_board_count == 0
        archive.mkdir()
        archive.chmod(0)
        try:
            if os.access(archive, os.X_OK):
                pytest.skip("permission bits are not enforced for this user")
            degraded = collector.collect()
        finally:
            archive.chmod(0o755)
        assert "kanban" in degraded.health.failed_sources
        assert degraded.kanban.archived_board_count == 0


def test_kanban_archive_removed_mid_scan_is_absence_not_failure(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = hermes_home / "kanban" / "boards" / "_archived"
    (archive / "old-board-1800000000").mkdir(parents=True)
    (archive / "stray-file").write_text("not a board", encoding="utf-8")
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().kanban.archived_board_count == 1
        original = collector_module._bounded_directory_paths

        def vanishing(path: Path, limit: int):
            if path == archive:
                raise FileNotFoundError(path)
            return original(path, limit)

        monkeypatch.setattr(collector_module, "_bounded_directory_paths", vanishing)
        raced = collector.collect()
    assert "kanban" not in raced.health.failed_sources
    assert raced.kanban.archived_board_count == 0
