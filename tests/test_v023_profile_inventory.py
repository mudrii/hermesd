from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from hermesd.collector import Collector
from tests.conftest import create_kanban_db_tables


def _sqlite_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA user_version = 1")


def test_disk_inventory_keeps_shared_and_scoped_databases_distinct(
    profiled_hermes_home: Path,
) -> None:
    root = profiled_hermes_home
    coding = root / "profiles" / "coding"
    for home, names in (
        (
            root,
            (
                "shared-state.db",
                "kanban.db",
                "kanban/boards/work/kanban.db",
                "cron/notepad.db",
                "response_store.db",
            ),
        ),
        (
            coding,
            (
                "cron/notepad.db",
                "runs_idempotency.db",
                "telemetry/shared_metrics/metrics.sqlite3",
                "kanban/boards/wrong-home/kanban.db",
            ),
        ),
    ):
        for name in names:
            _sqlite_file(home / name)
    with closing(Collector(root, profile_name="coding")) as collector:
        named = [db.name for db in collector.collect().disk.databases]
    with closing(Collector(root)) as collector:
        default = [db.name for db in collector.collect().disk.databases]

    assert set(named) >= {
        "state.db",
        "shared-state.db",
        "kanban.db",
        "kanban/boards/work/kanban.db",
        "cron/notepad.db",
        "profiles/coding/cron/notepad.db",
        "runs_idempotency.db",
        "telemetry/shared_metrics/metrics.sqlite3",
    }
    assert "response_store.db" not in named
    assert all("wrong-home" not in name for name in named)
    assert default.count("cron/notepad.db") == 1
    assert "response_store.db" in default
    assert "profiles/coding/cron/notepad.db" not in default


def test_disk_inventory_refuses_a_default_cron_alias_to_a_profile(
    profiled_hermes_home: Path,
) -> None:
    root = profiled_hermes_home
    profile_cron = root / "profiles" / "coding" / "cron"
    _sqlite_file(profile_cron / "notepad.db")
    (root / "cron").rename(root / "cron-original")
    (root / "cron").symlink_to(profile_cron, target_is_directory=True)
    with closing(Collector(root, profile_name="coding")) as collector:
        names = {db.name for db in collector.collect().disk.databases}
    assert "profiles/coding/cron/notepad.db" in names
    assert "cron/notepad.db" not in names


def test_profiles_and_kanban_notifiers_share_identity_and_tombstones(
    hermes_home: Path,
    tmp_path: Path,
) -> None:
    profiles = hermes_home / "profiles"
    for name in ("ops", "legacy", "ghost", "retired", "Bad!", "default", "linked-marker"):
        (profiles / name / "logs").mkdir(parents=True)
    for name in ("ops", "legacy", "Bad!", "default"):
        (profiles / name / "SOUL.md").write_text("identity\n", encoding="utf-8")
    (profiles / "linked-marker" / ".env").symlink_to(tmp_path / "unavailable-env")
    deleted = profiles / ".deleted"
    deleted.mkdir()
    for name in ("legacy", "retired", "Bad!"):
        (deleted / name).write_text("deleted\n", encoding="utf-8")
    (deleted / "explicit").write_text("incomplete\n", encoding="utf-8")
    with closing(sqlite3.connect(hermes_home / "kanban.db")) as conn, conn:
        create_kanban_db_tables(conn)
        conn.executemany(
            "INSERT INTO kanban_notify_subs (task_id, platform, chat_id, notifier_profile, created_at) "
            "VALUES (?, 'telegram', 'test-chat', ?, 1)",
            [
                (name, name)
                for name in ("ops", "legacy", "ghost", "retired", "default", "linked-marker")
            ],
        )
    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()

    assert [profile.name for profile in state.profiles.profiles] == ["linked-marker", "ops"]
    assert state.profiles.profiles[0].env_present
    assert state.profiles.deleted_tombstone_count == 3
    assert state.profiles.incomplete_delete_profiles == ["explicit", "legacy"]
    assert state.kanban.notify_orphan_profiles == ["ghost", "legacy", "retired"]
