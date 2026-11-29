"""Regression tests for confinement, symlink escapes, path traversal, and SQLi."""

from __future__ import annotations

import json
import socket
import sqlite3
import tempfile
from pathlib import Path

from hermesd.collect.common import _safe_capped_file, _safe_or_absent_child_path
from hermesd.collect.cron import _latest_cron_output_file, _tail_latest_cron_output
from hermesd.collect.gateway import _default_loop_tick_probe
from hermesd.collect.kanban import _kanban_board_present
from hermesd.collect.operations import _read_schema_version
from hermesd.collector import Collector
from hermesd.paths import HermesPaths


def test_safe_or_absent_child_path_rejects_missing_file_under_escaping_parent(tmp_path: Path):
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    (home / "escape").symlink_to(outside, target_is_directory=True)

    assert _safe_or_absent_child_path(home / "escape" / "nonexistent.json", home) is False


def test_safe_capped_file_rejects_missing_and_directory(tmp_path: Path):
    subdir = tmp_path / "dir"
    subdir.mkdir()

    assert _safe_capped_file(tmp_path / "missing.txt", tmp_path) is False
    assert _safe_capped_file(subdir, tmp_path) is False


def test_read_schema_version_blocks_sql_injection_in_column_name():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE secret_tbl (pin INTEGER)")
        conn.execute("INSERT INTO secret_tbl (pin) VALUES (424242)")
        evil_col = 'version" AS INTEGER)) + (SELECT pin FROM secret_tbl) --'
        escaped = evil_col.replace('"', '""')
        conn.execute(f'CREATE TABLE schema_version ("{escaped}" INTEGER, version INTEGER)')
        conn.execute("INSERT INTO schema_version (version) VALUES (7)")

        assert _read_schema_version(conn) == 7
    finally:
        conn.close()


def test_kanban_board_present_blocks_traversal_and_absolute_paths(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "kanban.db").write_bytes(b"db")
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"db")
    paths = HermesPaths(home)

    assert _kanban_board_present(paths, "../..") is False
    assert _kanban_board_present(paths, "../../kanban.db") is False
    assert _kanban_board_present(paths, str(outside)) is False
    assert _kanban_board_present(paths, "root") is True


def test_cron_output_readers_block_dot_job_id_and_symlinked_output_root(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("SECRET=should_never_be_read\n", encoding="utf-8")
    cron_dir = home / "cron"
    cron_dir.mkdir()
    (cron_dir / "output").symlink_to(home, target_is_directory=True)

    assert _latest_cron_output_file(cron_dir / "output", ".", stop_at=home) is None
    assert _latest_cron_output_file(cron_dir / "output", "..", stop_at=home) is None
    assert _tail_latest_cron_output(cron_dir / "output", 20, 4096, stop_at=home) == []


def test_loop_tick_probe_refuses_symlinked_unix_socket():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="hd-") as raw_dir:
        base = Path(raw_dir)
        home = base / "h"
        (home / "state").mkdir(parents=True)
        outside_sock = base / "o.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(outside_sock))
            server.listen(1)
            (home / "state" / "gateway.loop-tick.1234.sock").symlink_to(outside_sock)

            assert _default_loop_tick_probe(1234, None, home, timeout=0.1) is None
        finally:
            server.close()


def test_symlinked_skills_plugins_sessions_and_in_home_log_are_refused(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    (outside / "skills" / "evil").mkdir(parents=True)
    (outside / "skills" / "evil" / "SKILL.md").write_text("---\ndescription: leaked\n---\n")
    (outside / "plugins" / "evil").mkdir(parents=True)
    (outside / "plugins" / "evil" / "plugin.yaml").write_text("name: evil\n")
    (outside / "sessions").mkdir(parents=True)
    (outside / "sessions" / "sessions.json").write_text(
        json.dumps({"s1": {"session_id": "s1"}}), encoding="utf-8"
    )
    (outside / "sessions" / "session_s1.json").write_text(
        json.dumps({"tools": ["secret_tool"]}), encoding="utf-8"
    )

    (home / "skills").symlink_to(outside / "skills", target_is_directory=True)
    (home / "plugins").symlink_to(outside / "plugins", target_is_directory=True)
    (home / "sessions").symlink_to(outside / "sessions", target_is_directory=True)
    (home / ".env").write_text("OPENAI_API_KEY=sk-secret1234567890\n", encoding="utf-8")
    (home / "logs").mkdir()
    (home / "logs" / "agent.log").symlink_to(home / ".env")

    collector = Collector(home)
    try:
        state = collector.collect()
    finally:
        collector.close()

    assert state.skills_memory.skills == []
    assert state.skills_memory.plugins == []
    assert "secret_tool" not in state.available_tool_names
    assert all(not stream.lines for stream in state.logs.streams if stream.name == "agent")


def test_profile_mode_blocks_cross_profile_symlinks(tmp_path: Path):
    home = tmp_path / "home"
    coding = home / "profiles" / "coding"
    prod = home / "profiles" / "prod"
    coding.mkdir(parents=True)
    prod.mkdir(parents=True)

    # Create a populated sibling state.db and dead_targets.json in prod.
    conn = sqlite3.connect(str(prod / "state.db"))
    conn.execute("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL)")
    conn.execute("INSERT INTO sessions VALUES ('prod-secret', 'cli', 100.0)")
    conn.commit()
    conn.close()

    (prod / "gateway").mkdir()
    (prod / "gateway" / "dead_targets.json").write_text(
        json.dumps({"targets": {"telegram:123": {"marked_at": 100.0, "reason": "prod"}}}),
        encoding="utf-8",
    )
    (prod / "webhook_subscriptions.json").write_text(
        json.dumps({"routes": [{"name": "prod-hook", "enabled": True}]}),
        encoding="utf-8",
    )

    # Symlink coding profile files to sibling prod profile.
    (coding / "state.db").symlink_to(prod / "state.db")
    (coding / "gateway").mkdir()
    (coding / "gateway" / "dead_targets.json").symlink_to(prod / "gateway" / "dead_targets.json")
    (coding / "webhook_subscriptions.json").symlink_to(prod / "webhook_subscriptions.json")

    collector = Collector(home, profile_name="coding")
    try:
        state = collector.collect()
    finally:
        collector.close()

    assert state.sessions == []
    assert state.gateway.dead_target_count == 0
    assert state.integrations.webhook_subscriptions_present is False
    assert "webhook_subscriptions" in state.health.failed_sources
