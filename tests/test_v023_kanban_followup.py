from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from hermesd.collect import kanban as kanban_module
from hermesd.collector import Collector
from tests.conftest import create_kanban_db_tables

_NOW = 1_800_000_000


def test_legacy_claim_dates_match_epoch_dates_and_keep_strict_boundaries(hermes_home: Path) -> None:
    def iso(epoch: int) -> str:
        return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")

    offset = timezone(timedelta(hours=8))
    offset_deadline = datetime.fromtimestamp(_NOW + 40, offset).isoformat()
    naive_deadline = datetime.fromtimestamp(_NOW + 30).isoformat()
    with closing(sqlite3.connect(hermes_home / "kanban.db")) as db, db:
        create_kanban_db_tables(db)
        db.executemany(
            "INSERT INTO tasks (id, title, status, created_at, claim_expires, last_heartbeat_at) "
            "VALUES (?, ?, 'running', 1, ?, ?)",
            [
                ("fresh", "Fresh", offset_deadline, iso(_NOW - 3599)),
                ("local", "Local", naive_deadline, _NOW),
                ("boundary", "Boundary", iso(_NOW), iso(_NOW - 3600)),
                ("heartbeat", "Heartbeat", iso(_NOW + 1), iso(_NOW - 3601)),
                ("expired", "Expired", iso(_NOW - 1), str(_NOW - 1)),
                ("malformed", "Malformed", "2026-invalid", "2026-unparseable"),
            ],
        )
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        kanban = collector.collect().kanban

    for summary in (kanban, kanban.boards[0]):
        assert (
            summary.stale_claim_count,
            summary.expired_claim_count,
            summary.stale_heartbeat_count,
        ) == (
            2,
            1,
            1,
        )
    tasks = {task.task_id: task for task in kanban.active_tasks}
    assert tasks["fresh"].claim_expires == _NOW + 40
    assert tasks["fresh"].last_heartbeat_at == _NOW - 3599
    assert tasks["local"].claim_expires == _NOW + 30
    assert tasks["malformed"].claim_expires == 0


def test_kanban_orders_mixed_timestamps_before_limiting_rows(hermes_home: Path) -> None:
    older = datetime.fromtimestamp(_NOW - 7200, UTC).isoformat()
    heartbeats = [_NOW - index for index in range(10)] + [older]
    with closing(sqlite3.connect(hermes_home / "kanban.db")) as db, db:
        create_kanban_db_tables(db)
        db.executemany(
            "INSERT INTO tasks (id,title,status,created_at,last_heartbeat_at,"
            "consecutive_failures,completed_at) VALUES (?,?,'running',1,?,1,?)",
            [(f"task-{i}", "Task", stamp, stamp) for i, stamp in enumerate(heartbeats)],
        )
        db.executemany(
            "INSERT INTO task_runs (task_id,status,started_at,ended_at) VALUES (?,'done',?,?)",
            [(f"task-{i}", stamp, stamp) for i, stamp in enumerate(heartbeats)],
        )
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        kanban = collector.collect().kanban

    for rows in (
        kanban.active_tasks,
        kanban.problem_tasks,
        kanban.recent_tasks,
        kanban.recent_runs,
    ):
        assert [row.task_id for row in rows] == [f"task-{index}" for index in range(10)]


def test_modern_worker_fingerprint_requires_the_current_boot(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermesd.collector as collector_module

    monkeypatch.setattr(collector_module, "_current_instantiation_epoch", lambda: "boot:current")
    with closing(sqlite3.connect(hermes_home / "kanban.db")) as db, db:
        create_kanban_db_tables(db)
        db.execute("ALTER TABLE tasks ADD COLUMN worker_started_at INTEGER")
        db.executemany(
            "INSERT INTO tasks (id,title,status,created_at,worker_pid,worker_started_at) "
            "VALUES (?,?,'running',1,?,?)",
            [
                ("matching", "Current", 101, f"boot:current|{_NOW * 100}"),
                ("reused", "Prior", 102, f"boot:prior|{_NOW * 100}"),
            ],
        )
    with closing(
        Collector(
            hermes_home,
            clock=lambda: _NOW,
            pid_exists=lambda pid: pid in {101, 102},
            process_start_times=lambda pids: dict.fromkeys(pids, float(_NOW)),
        )
    ) as collector:
        kanban = collector.collect().kanban

    assert {row.task_id: row.worker_identity for row in kanban.active_tasks} == {
        "matching": "live",
        "reused": "reused",
    }
    assert kanban.worker_pid_reused_count == 1


def _create_board_logs(hermes_home: Path, name: str, byte_count: int) -> Path:
    board = hermes_home / "kanban" / "boards" / name
    logs = board / "logs"
    logs.mkdir(parents=True)
    (board / "board.json").write_text("{}")
    (logs / "worker.log").write_bytes(b"x" * byte_count)
    return logs


def test_unreadable_worker_logs_keep_last_good_without_freezing_kanban(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = _create_board_logs(hermes_home, "alpha", 3)
    original_scandir = kanban_module.os.scandir

    def blocked_scan(path):
        if path in (logs, str(logs)):
            raise PermissionError("fixture log directory denied")
        return original_scandir(path)

    with (
        closing(sqlite3.connect(hermes_home / "kanban.db")) as db,
        closing(Collector(hermes_home)) as collector,
    ):
        create_kanban_db_tables(db)
        db.execute(
            "INSERT INTO tasks (id,title,status,created_at) VALUES ('first','First','todo',1)"
        )
        db.commit()
        first = collector.collect()
        assert first.kanban.task_count == 1
        assert first.kanban.task_log_bytes == 3

        (logs / "worker.log").write_bytes(b"larger log")
        db.execute("INSERT INTO tasks (id,title,status,created_at) VALUES ('next','Next','todo',2)")
        db.commit()
        with monkeypatch.context() as patch:
            patch.setattr(kanban_module.os, "scandir", blocked_scan)
            stale = collector.collect()
        assert stale.kanban.task_count == 2
        assert stale.kanban.task_log_count == 1
        assert stale.kanban.task_log_bytes == 3
        assert "kanban_artifacts" in stale.health.failed_sources
        assert "kanban" not in stale.health.failed_sources

        recovered = collector.collect()
        assert recovered.kanban.task_log_bytes == 10
        assert "kanban_artifacts" not in recovered.health.failed_sources


def test_worker_log_board_budget_is_independent_of_listing_order(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create_board_logs(hermes_home, "alpha", 1)
    _create_board_logs(hermes_home, "beta", 5)
    root = hermes_home / "kanban"
    original_scandir = kanban_module.os.scandir
    monkeypatch.setattr(kanban_module, "_WORKER_LOG_BOARD_LIMIT", 1)

    @contextmanager
    def reversed_scan(path):
        with original_scandir(path) as entries:
            if path == root / "boards":
                yield iter(sorted(entries, key=lambda item: item.name, reverse=True))
            else:
                yield entries

    monkeypatch.setattr(kanban_module.os, "scandir", reversed_scan)
    log_fields = kanban_module._read_kanban_dir_depth(root, hermes_home)

    assert log_fields["task_log_count"] == 1
    assert log_fields["task_log_bytes"] == 1


def test_root_block_kind_summary_reuses_board_connection(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = hermes_home / "kanban.db"
    with closing(sqlite3.connect(path)) as db, db:
        create_kanban_db_tables(db)
        db.execute("ALTER TABLE tasks ADD COLUMN block_kind TEXT")
        db.execute(
            "INSERT INTO tasks (id,title,status,created_at,block_kind) "
            "VALUES ('blocked','Blocked','blocked',1,'dependency')"
        )
    original = kanban_module._connect_readonly_sqlite
    opens: list[Path] = []

    def track_connect(db_path: Path, **kwargs):
        opens.append(db_path)
        return original(db_path, **kwargs)

    monkeypatch.setattr(kanban_module, "_connect_readonly_sqlite", track_connect)
    with closing(Collector(hermes_home)) as collector:
        board = collector.collect().kanban.boards[0]

    assert board.block_kind_counts == {"dependency": 1}
    assert opens == [path, path]  # Board summary and isolated notifier read.
