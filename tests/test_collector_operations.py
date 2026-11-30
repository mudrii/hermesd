"""Collection of verification evidence, projects, goals, git checkpoints,
MoA traces, and PR monitors."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

import hermesd.collect.operations as operations_module
import hermesd.collect.sqlite_util as sqlite_util_module
import hermesd.collector as collector_module
import hermesd.db as db_module
from hermesd.collector import (
    Collector,
    _git_checkpoint_summary,
)
from hermesd.models import PRMonitorSummary, WorkerIdentity
from hermesd.panels import render_panel
from hermesd.theme import Theme
from tests.conftest import (
    _init_shadow_checkpoint_repo,
    _skip_if_root,
    _unreadable,
    create_async_delegations_table,
    create_kanban_db_tables,
    create_state_db_tables,
    create_state_meta_table,
    insert_delegation,
    render_to_str,
)


def create_verification_evidence_db_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE verification_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            session_id TEXT NOT NULL,
            cwd TEXT NOT NULL,
            root TEXT NOT NULL,
            command TEXT NOT NULL,
            canonical_command TEXT NOT NULL,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL,
            status TEXT NOT NULL,
            exit_code INTEGER NOT NULL,
            output_summary TEXT NOT NULL
        );
        CREATE TABLE verification_state (
            session_id TEXT NOT NULL,
            root TEXT NOT NULL,
            last_event_id INTEGER,
            last_edit_at TEXT,
            changed_paths_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (session_id, root)
        );
        """
    )


def insert_verification_event(
    conn: sqlite3.Connection,
    *,
    event_id: int = 1,
    status: str = "passed",
    command: str = "uv run pytest",
    canonical_command: str = "pytest",
    kind: str = "test",
    scope: str = "full",
    output_summary: str = "12 passed",
) -> None:
    conn.execute(
        """
        INSERT INTO verification_events VALUES (
            ?, '2026-07-10T10:00:00Z', 'sess-a', '/repo', '/repo',
            ?, ?, ?, ?, ?, 0, ?
        )
        """,
        (event_id, command, canonical_command, kind, scope, status, output_summary),
    )


def create_projects_db_tables(conn: sqlite3.Connection, *, optional: bool = True) -> None:
    conn.executescript(
        """
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT,
            icon TEXT,
            color TEXT,
            board_slug TEXT,
            primary_path TEXT,
            created_at TEXT NOT NULL,
            archived INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    if optional:
        conn.executescript(
            """
            CREATE TABLE project_folders (
                project_id TEXT NOT NULL,
                path TEXT NOT NULL,
                label TEXT,
                is_primary INTEGER NOT NULL DEFAULT 0,
                added_at TEXT NOT NULL
            );
            CREATE TABLE discovered_repos (
                root TEXT PRIMARY KEY,
                label TEXT,
                last_seen TEXT NOT NULL
            );
            """
        )


def test_collect_operations_handles_empty_caches_and_corrupt_pr_monitor(hermes_home: Path):
    """An existing-but-empty model cache counts zero; a corrupt pr-monitor file is skipped."""
    (hermes_home / "models_dev_cache.json").write_text("{}")
    (hermes_home / "pr-monitor-corrupt.json").write_text("{not valid json")

    c = Collector(hermes_home)
    state = c.collect()

    assert "operations" not in state.health.failed_sources
    caches = {cache.name: cache for cache in state.operations.model_caches}
    assert caches["models_dev_cache.json"].provider_count == 0
    assert caches["models_dev_cache.json"].model_count == 0
    assert state.operations.pr_monitors == []
    assert state.operations.pr_monitor_scan_incomplete
    c.close()


def test_collect_pr_monitor_reads_live_key_shape(hermes_home: Path):
    """Live pr-monitor JSON uses tracked_numbers/prs/author_prs/checked_at."""
    (hermes_home / "pr-monitor-acme-widget.json").write_text(
        json.dumps(
            {
                "repo": "acme/widget",
                "checked_at": "2026-06-14T09:00:00Z",
                "tracked_numbers": [10, 11, 12],
                "prs": {"10": {}, "11": {}},
                "author_prs": {"99": {}},
            }
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    monitor = next(m for m in state.operations.pr_monitors if m.repo == "acme/widget")
    assert monitor.checked_at == "2026-06-14T09:00:00Z"
    assert monitor.tracked_count == 3
    assert monitor.monitored_count == 2
    assert monitor.author_pr_count == 1
    c.close()


def test_collect_verification_evidence_counts_latest_events_and_pending_roots(hermes_home: Path):
    db_path = hermes_home / "verification_evidence.db"
    conn = sqlite3.connect(str(db_path))
    create_verification_evidence_db_tables(conn)
    insert_verification_event(
        conn,
        event_id=1,
        command="uv run pytest tests/test_api.py",
        canonical_command="pytest",
        kind="test",
        scope="targeted",
        status="passed",
        output_summary="12 passed",
    )
    insert_verification_event(
        conn,
        event_id=2,
        command="uv run ruff check .",
        canonical_command="ruff check",
        kind="lint",
        scope="full",
        status="failed",
        output_summary="F401 unused import",
    )
    conn.execute(
        """
        INSERT INTO verification_state VALUES (
            'sess-a', '/repo', 2, '2026-07-10T10:06:00Z',
            '["hermesd/collector.py", "tests/test_collector_extended.py"]'
        )
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    state = c.collect()
    ops = state.operations

    assert ops.verification_db_present is True
    assert ops.verification_event_count == 2
    assert ops.verification_failed_count == 1
    assert ops.verification_state_count == 1
    latest = ops.verification_latest_events[0]
    assert latest.event_id == 2
    assert latest.root == "/repo"
    assert latest.command == "uv run ruff check ."
    assert latest.canonical_command == "ruff check"
    assert latest.kind == "lint"
    assert latest.scope == "full"
    assert latest.status == "failed"
    assert latest.output_summary == "F401 unused import"
    root = ops.verification_roots[0]
    assert root.session_id == "sess-a"
    assert root.root == "/repo"
    assert root.last_event_id == 2
    assert root.last_edit_at == "2026-07-10T10:06:00Z"
    assert root.changed_path_count == 2
    assert "operations" not in state.health.failed_sources
    c.close()


def test_collect_verification_evidence_preserves_last_good_on_corrupt_db(hermes_home: Path):
    db_path = hermes_home / "verification_evidence.db"
    conn = sqlite3.connect(str(db_path))
    create_verification_evidence_db_tables(conn)
    insert_verification_event(conn)
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    first = c.collect()
    db_path.write_bytes(b"not a sqlite database")
    second = c.collect()

    assert second.operations.verification_db_present is True
    assert second.operations.verification_event_count == first.operations.verification_event_count
    assert (
        second.operations.verification_latest_events == first.operations.verification_latest_events
    )
    assert "operations" in second.health.failed_sources
    c.close()


def test_collect_verification_evidence_preserves_last_good_on_unsafe_symlink(
    hermes_home: Path, tmp_path: Path
):
    db_path = hermes_home / "verification_evidence.db"
    conn = sqlite3.connect(str(db_path))
    create_verification_evidence_db_tables(conn)
    insert_verification_event(conn)
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    first = c.collect()
    assert first.operations.verification_event_count == 1

    outside_db = tmp_path / "verification_evidence.db"
    sqlite3.connect(str(outside_db)).close()
    db_path.unlink()
    db_path.symlink_to(outside_db)
    second = c.collect()

    assert second.operations == first.operations
    assert "operations" in second.health.failed_sources
    c.close()


def test_collect_verification_evidence_preserves_last_good_on_older_schema(
    hermes_home: Path,
):
    db_path = hermes_home / "verification_evidence.db"
    conn = sqlite3.connect(str(db_path))
    create_verification_evidence_db_tables(conn)
    insert_verification_event(conn)
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    first = c.collect()
    assert first.operations.verification_event_count == 1

    db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE verification_state (
            session_id TEXT NOT NULL,
            root TEXT NOT NULL,
            last_event_id INTEGER,
            last_edit_at TEXT,
            changed_paths_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (session_id, root)
        )
        """
    )
    conn.commit()
    conn.close()
    second = c.collect()

    assert second.operations == first.operations
    assert "operations" in second.health.failed_sources
    c.close()


def test_collect_moa_config_and_trace_inventory(hermes_home: Path):
    (hermes_home / "config.yaml").write_text(
        yaml.dump(
            {
                "moa": {
                    "default_preset": "council",
                    "active_preset": "council",
                    "save_traces": True,
                    "trace_dir": "",
                    "presets": {
                        "council": {
                            "reference_models": [
                                {"provider": "openai-codex", "model": "gpt-5.5"},
                                {"provider": "openrouter", "model": "deepseek-v4"},
                            ],
                            "aggregator": {"provider": "openrouter", "model": "claude-opus"},
                            "enabled": True,
                        }
                    },
                }
            }
        )
    )
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    (trace_dir / "sess-moa.jsonl").write_text(
        json.dumps({"session_id": "sess-moa", "preset": "council", "status": "ok"}) + "\n"
    )

    c = Collector(hermes_home)
    state = c.collect()

    assert state.config.moa_default_preset == "council"
    assert state.config.moa_active_preset == "council"
    assert state.config.moa_save_traces is True
    assert state.config.moa_preset_count == 1
    assert state.config.moa_reference_model_count == 2
    assert state.config.moa_aggregator_label == "openrouter/claude-opus"
    assert state.operations.moa_trace_count == 1
    assert state.operations.moa_trace_newest_session_id == "sess-moa"
    assert state.operations.moa_trace_size_bytes > 0
    assert state.operations.moa_trace_latest_record_summary == "ok council"
    assert state.operations.moa_trace_latest_record_keys == ["preset", "session_id", "status"]
    c.close()


def test_operations_discloses_capped_pr_monitor_and_moa_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitors = tmp_path / "pr-monitor"
    traces = tmp_path / "moa-traces"
    monitors.mkdir()
    traces.mkdir()
    monkeypatch.setattr(collector_module, "_BOUNDED_SCAN_LIMIT", 3)

    with closing(Collector(tmp_path)) as collector:
        empty = collector.collect()
        assert not empty.operations.pr_monitor_scan_incomplete
        assert empty.operations.moa_trace_scan_status == "complete"

        for index in range(4):
            (monitors / f"{index}.json").write_text(json.dumps({"repo": f"example/{index}"}))
            (traces / f"{index}.jsonl").write_text(json.dumps({"status": "ok"}) + "\n")

        capped = collector.collect()
        assert len(capped.operations.pr_monitors) == 3
        assert capped.operations.moa_trace_count == 3
        assert capped.operations.pr_monitor_scan_incomplete
        assert capped.operations.moa_trace_scan_status == "incomplete"
        compact = render_to_str(render_panel(12, capped, Theme()), no_color=True)
        assert "PR Monitors: 3 (incomplete)" in compact
        assert "MoA Traces: 3 (incomplete)" in compact

        for directory in (monitors, traces):
            for path in directory.iterdir():
                path.unlink()
            for index in range(3):
                (directory / f"{index}.txt").touch()

        capped_empty = collector.collect()
        assert capped_empty.operations.pr_monitors == []
        assert capped_empty.operations.moa_trace_count == 0
        assert capped_empty.operations.pr_monitor_scan_incomplete
        assert capped_empty.operations.moa_trace_scan_status == "incomplete"
        detail = render_to_str(render_panel(12, capped_empty, Theme(), detail=True), no_color=True)
        assert "PR monitor scan incomplete" in detail
        assert "MoA trace scan incomplete" in detail

        (monitors / "2.txt").unlink()
        (traces / "2.txt").unlink()
        complete_empty = collector.collect().operations
        assert complete_empty.pr_monitors == []
        assert complete_empty.moa_trace_count == 0
        assert not complete_empty.pr_monitor_scan_incomplete
        assert complete_empty.moa_trace_scan_status == "complete"


def test_pr_monitor_file_read_failure_preserves_rows_and_discloses_incomplete_scan(
    hermes_home: Path,
) -> None:
    path = hermes_home / "pr-monitor-demo.json"
    path.write_text('{"repo": "acme/widget"}')
    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert not first.operations.pr_monitor_scan_incomplete
        assert [monitor.repo for monitor in first.operations.pr_monitors] == ["acme/widget"]

        path.chmod(0)
        try:
            if not _unreadable(path):
                pytest.skip("cannot enforce file read permissions")
            degraded = collector.collect()
            with closing(Collector(hermes_home)) as cold:
                cold_state = cold.collect()
        finally:
            path.chmod(0o600)

        assert degraded.operations.pr_monitor_scan_incomplete
        assert degraded.operations.pr_monitors == first.operations.pr_monitors
        assert "operations" not in degraded.health.failed_sources
        assert cold_state.operations.pr_monitor_scan_incomplete
        assert cold_state.operations.pr_monitors == []

        assert not collector.collect().operations.pr_monitor_scan_incomplete
        path.write_text('{"repo":')
        torn = collector.collect()
        assert torn.operations.pr_monitor_scan_incomplete
        assert torn.operations.pr_monitors == first.operations.pr_monitors

        path.write_text('{"repo": "acme/recovered"}')
        recovered = collector.collect()
        assert not recovered.operations.pr_monitor_scan_incomplete
        assert [monitor.repo for monitor in recovered.operations.pr_monitors] == ["acme/recovered"]


@pytest.mark.parametrize("mode", [0, 0o600])
def test_pr_monitor_directory_read_failure_preserves_rows_and_discloses_incomplete_scan(
    hermes_home: Path, mode: int
) -> None:
    monitors = hermes_home / "pr-monitor"
    monitors.mkdir()
    (monitors / "a.json").write_text('{"repo": "acme/a"}')
    (monitors / "b.json").write_text('{"repo": "acme/b"}')
    (hermes_home / "pr-monitor-root.json").write_text('{"repo": "acme/root"}')
    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert [m.repo for m in first.operations.pr_monitors] == ["acme/a", "acme/b", "acme/root"]
        assert not first.operations.pr_monitor_scan_incomplete

        monitors.chmod(mode)
        try:
            if not _unreadable(monitors / "a.json"):
                pytest.skip("cannot enforce directory permissions")
            degraded = collector.collect()
            with closing(Collector(hermes_home)) as cold:
                cold_state = cold.collect()
        finally:
            monitors.chmod(0o700)

        assert degraded.operations.pr_monitor_scan_incomplete
        assert degraded.operations.pr_monitors == first.operations.pr_monitors
        assert "operations" not in degraded.health.failed_sources
        assert cold_state.operations.pr_monitor_scan_incomplete
        assert [m.repo for m in cold_state.operations.pr_monitors] == ["acme/root"]

        (monitors / "b.json").unlink()
        recovered = collector.collect()
        assert not recovered.operations.pr_monitor_scan_incomplete
        assert [m.repo for m in recovered.operations.pr_monitors] == ["acme/a", "acme/root"]

        shutil.rmtree(monitors)
        removed = collector.collect()
        assert not removed.operations.pr_monitor_scan_incomplete
        assert [m.repo for m in removed.operations.pr_monitors] == ["acme/root"]

        # A removed directory's rows must not be revived by a later failure.
        monitors.mkdir()
        (monitors / "c.json").write_text('{"repo": "acme/c"}')
        monitors.chmod(mode)
        try:
            revived = collector.collect()
        finally:
            monitors.chmod(0o700)
        assert revived.operations.pr_monitor_scan_incomplete
        assert [m.repo for m in revived.operations.pr_monitors] == ["acme/root"]


def test_moa_trace_rotated_after_listing_uses_the_next_newest_trace(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    older = trace_dir / "older.jsonl"
    older.write_text('{"status": "older"}\n')
    os.utime(older, (1_000, 1_000))
    newer = trace_dir / "newer.jsonl"
    newer.write_text('{"status": "newer"}\n')
    real_mtime = collector_module._safe_mtime

    def rotate_after_selection(path: Path) -> float:
        value = real_mtime(path)
        if path == newer and path.exists():
            path.unlink()
        return value

    with closing(Collector(hermes_home)) as collector:
        monkeypatch.setattr(collector_module, "_safe_mtime", rotate_after_selection)
        state = collector.collect()

    assert "moa_traces" not in state.health.failed_sources
    assert state.operations.moa_trace_scan_status == "complete"
    assert state.operations.moa_trace_count == 1
    assert state.operations.moa_trace_newest_session_id == "older"
    assert state.operations.moa_trace_latest_record_summary == "older"


def test_moa_traces_all_rotated_after_listing_report_only_the_scan_status(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    older = trace_dir / "older.jsonl"
    older.write_text('{"status": "older"}\n')
    os.utime(older, (1_000, 1_000))
    newer = trace_dir / "newer.jsonl"
    newer.write_text('{"status": "newer"}\n')
    real_mtime = collector_module._safe_mtime

    def rotate_everything_after_selection(path: Path) -> float:
        value = real_mtime(path)
        if path.parent == trace_dir:
            path.unlink(missing_ok=True)
        return value

    with closing(Collector(hermes_home)) as collector:
        monkeypatch.setattr(collector_module, "_safe_mtime", rotate_everything_after_selection)
        state = collector.collect()

    assert not older.exists() and not newer.exists()
    assert "moa_traces" not in state.health.failed_sources
    assert state.operations.moa_trace_scan_status == "complete"
    assert state.operations.moa_trace_count == 0
    assert state.operations.moa_trace_newest_session_id == ""
    assert state.operations.moa_trace_latest_record_summary == ""


def test_moa_latest_trace_read_failure_preserves_last_good_details(hermes_home: Path) -> None:
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    trace = trace_dir / "session.jsonl"
    trace.write_text('{"status": "ok"}\n{"torn":\n')
    build_stamp = hermes_home / "desktop-build-stamp.json"
    build_stamp.write_text('{"stamp": "old"}')

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert first.operations.moa_trace_latest_record_summary == "ok"
        assert first.operations.moa_trace_latest_record_keys == ["status"]
        assert first.operations.moa_trace_scan_status == "complete"

        build_stamp.write_text('{"stamp": "new"}')
        trace.chmod(0)
        try:
            if not _unreadable(trace):
                pytest.skip("cannot enforce file read permissions")
            degraded = collector.collect()
            with closing(Collector(hermes_home)) as cold:
                cold_state = cold.collect()
        finally:
            trace.chmod(0o600)

        assert degraded.operations.moa_trace_count == 1
        assert degraded.operations.moa_trace_latest_record_summary == "ok"
        assert degraded.operations.moa_trace_latest_record_keys == ["status"]
        assert degraded.operations.moa_trace_scan_status == "unreadable"
        assert degraded.operations.desktop_build_stamp == "new"
        assert "moa_traces" in degraded.health.failed_sources
        assert "operations" not in degraded.health.failed_sources
        assert cold_state.operations.moa_trace_scan_status == "unreadable"
        assert "moa_traces" in cold_state.health.failed_sources

        trace.write_text('{"event": "recovered"}\n')
        recovered = collector.collect()
        assert recovered.operations.moa_trace_latest_record_summary == "recovered"
        assert recovered.operations.moa_trace_scan_status == "complete"
        assert "moa_traces" not in recovered.health.failed_sources


def test_collect_moa_permission_failure_preserves_traces_and_updates_unrelated_operations(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    trace = trace_dir / "session.jsonl"
    trace.write_text('{"status": "ok"}\n')
    build_stamp = hermes_home / "desktop-build-stamp.json"
    build_stamp.write_text('{"stamp": "old"}')

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert first.operations.moa_trace_count == 1
        assert first.operations.desktop_build_stamp == "old"
        scandir = os.scandir

        def deny_trace_listing(path: Path):
            if path == trace_dir:
                raise PermissionError("fixture trace directory unavailable")
            return scandir(path)

        build_stamp.write_text('{"stamp": "new"}')
        with monkeypatch.context() as context:
            context.setattr(os, "scandir", deny_trace_listing)
            for _ in range(2):
                stale = collector.collect()
                assert stale.operations.moa_trace_count == 1
                assert stale.operations.moa_trace_latest_record_summary == "ok"
                assert stale.operations.moa_trace_scan_status == "unreadable"
                assert stale.operations.desktop_build_stamp == "new"
                assert "moa_traces" in stale.health.failed_sources
                assert "operations" not in stale.health.failed_sources

        for detail in (False, True):
            rendered = render_to_str(render_panel(12, stale, Theme(), detail=detail), no_color=True)
            assert "MoA trace scan unreadable" in rendered

        trace.unlink()
        recovered = collector.collect()
        assert recovered.operations.moa_trace_count == 0
        assert recovered.operations.moa_trace_scan_status == "complete"
        assert recovered.operations.desktop_build_stamp == "new"
        assert "moa_traces" not in recovered.health.failed_sources


def test_collect_moa_and_operations_keep_independent_last_good_state(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    trace = trace_dir / "session.jsonl"
    trace.write_text('{"status": "first"}\n')
    db_path = hermes_home / "projects.db"
    project_sql = "INSERT INTO projects (id, slug, name, created_at) VALUES (?, ?, ?, ?)"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        create_projects_db_tables(conn, optional=False)
        conn.execute(project_sql, ("p1", "old", "Old", "2026-07-10T00:00:00Z"))

    scandir = os.scandir

    def deny_trace_listing(path: Path):
        if path == trace_dir:
            raise PermissionError("fixture trace directory unavailable")
        return scandir(path)

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert first.operations.project_count == 1
        assert first.operations.moa_trace_latest_record_summary == "first"

        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(project_sql, ("p2", "new", "New", "2026-07-11T00:00:00Z"))
        with monkeypatch.context() as context:
            context.setattr(os, "scandir", deny_trace_listing)
            trace_failed = collector.collect()
        assert trace_failed.operations.project_count == 2
        assert trace_failed.operations.moa_trace_latest_record_summary == "first"
        assert trace_failed.operations.moa_trace_scan_status == "unreadable"
        assert "moa_traces" in trace_failed.health.failed_sources
        assert "operations" not in trace_failed.health.failed_sources

        db_path.unlink()
        trace.write_text('{"status": "recovered"}\n')
        projects_failed = collector.collect()
        assert projects_failed.operations.project_count == 2
        assert projects_failed.operations.moa_trace_latest_record_summary == "recovered"
        assert projects_failed.operations.moa_trace_scan_status == "complete"
        assert "operations" in projects_failed.health.failed_sources
        assert "moa_traces" not in projects_failed.health.failed_sources

        db_path.write_bytes(b"not a sqlite database")
        with monkeypatch.context() as context:
            context.setattr(os, "scandir", deny_trace_listing)
            both_failed = collector.collect()
        assert both_failed.operations.project_count == 2
        assert both_failed.operations.moa_trace_latest_record_summary == "recovered"
        assert both_failed.operations.moa_trace_scan_status == "unreadable"
        assert "operations" in both_failed.health.failed_sources
        assert "moa_traces" in both_failed.health.failed_sources


def test_operations_discloses_unreadable_metadata_in_listable_directories(
    hermes_home: Path,
) -> None:
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    (trace_dir / "session.jsonl").write_text('{"status": "ok"}\n')
    monitor_dir = hermes_home / "pr-monitor"
    monitor_dir.mkdir()
    (monitor_dir / "state.json").write_text('{"repo": "acme/widget"}')
    (hermes_home / "pr_monitor_root.json").write_text('{"repo": "acme/root"}')

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert first.operations.moa_trace_count == 1
        assert {monitor.repo for monitor in first.operations.pr_monitors} == {
            "acme/widget",
            "acme/root",
        }

        trace_dir.chmod(0o400)
        monitor_dir.chmod(0o400)
        try:
            if os.access(trace_dir, os.X_OK):
                pytest.skip("cannot enforce directory search permissions")
            with os.scandir(trace_dir) as entries:
                assert {entry.name for entry in entries} == {"session.jsonl"}
            degraded = collector.collect()
        finally:
            trace_dir.chmod(0o700)
            monitor_dir.chmod(0o700)

        assert degraded.operations.moa_trace_count == 1
        assert degraded.operations.moa_trace_latest_record_summary == "ok"
        assert degraded.operations.moa_trace_scan_status == "unreadable"
        assert degraded.operations.pr_monitor_scan_incomplete
        assert degraded.operations.pr_monitors == first.operations.pr_monitors
        assert "moa_traces" in degraded.health.failed_sources
        assert "operations" not in degraded.health.failed_sources

        recovered = collector.collect()
        assert recovered.operations.moa_trace_scan_status == "complete"
        assert not recovered.operations.pr_monitor_scan_incomplete
        assert len(recovered.operations.pr_monitors) == 2
        assert "moa_traces" not in recovered.health.failed_sources


def test_collect_projects_db_summary(hermes_home: Path):
    db_path = hermes_home / "projects.db"
    conn = sqlite3.connect(str(db_path))
    create_projects_db_tables(conn)
    conn.executescript(
        """
        INSERT INTO projects VALUES
            ('p1', 'hermesd', 'hermesd', '', '', '', 'main', '/repo/hermesd',
             '2026-07-10T00:00:00Z', 0),
            ('p2', 'archive', 'archive', '', '', '', '', '/repo/archive',
             '2026-07-09T00:00:00Z', 1),
            ('p3', 'missing', 'missing', '', '', '', '', '',
             '2026-07-08T00:00:00Z', 0);
        INSERT INTO project_folders VALUES
            ('p1', '/repo/hermesd', 'primary', 1, '2026-07-10T00:00:00Z'),
            ('p2', '/repo/archive', 'primary', 1, '2026-07-09T00:00:00Z');
        INSERT INTO discovered_repos VALUES
            ('/repo/hermes-agent', 'Hermes Agent', '2026-07-11T00:00:00Z'),
            ('/repo/hermesd', 'hermesd', '2026-07-12T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    state = c.collect()
    ops = state.operations

    assert ops.projects_db_present is True
    assert ops.project_count == 3
    assert ops.project_archived_count == 1
    assert ops.project_folder_count == 2
    assert ops.discovered_repo_count == 2
    assert ops.project_missing_primary_path_count == 1
    assert ops.projects[0].slug == "hermesd"
    assert ops.projects[0].board_slug == "main"
    assert ops.discovered_repos[0].root == "/repo/hermesd"
    c.close()


def test_project_correlations_require_safe_boards_and_path_boundaries(
    hermes_home: Path, tmp_path: Path
):
    verification_db = hermes_home / "verification_evidence.db"
    conn = sqlite3.connect(str(verification_db))
    create_verification_evidence_db_tables(conn)
    conn.executescript(
        """
        INSERT INTO verification_state VALUES
            ('sess-a', '/repo/app', 1, '2026-07-10T10:00:00Z', '[]'),
            ('sess-b', '/repo/application', 2, '2026-07-10T10:01:00Z', '[]');
        """
    )
    conn.commit()
    conn.close()

    outside_db = tmp_path / "kanban.db"
    conn = sqlite3.connect(str(outside_db))
    create_kanban_db_tables(conn)
    conn.close()
    (hermes_home / "kanban.db").symlink_to(outside_db)

    projects_db = hermes_home / "projects.db"
    conn = sqlite3.connect(str(projects_db))
    create_projects_db_tables(conn, optional=False)
    conn.executescript(
        """
        INSERT INTO projects VALUES (
            'p1', 'app', 'App', '', '', '', 'root', '/repo/app',
            '2026-07-10T00:00:00Z', 0
        );
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    state = c.collect()

    assert state.operations.projects[0].verification_root_count == 1
    assert state.operations.projects[0].kanban_board_present is False
    c.close()


def test_collect_moa_traces_preserves_last_good_when_trace_dir_disappears(
    hermes_home: Path,
):
    (hermes_home / "config.yaml").write_text(yaml.dump({"moa": {"save_traces": True}}))
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    (trace_dir / "sess-moa.jsonl").write_text(json.dumps({"status": "ok"}) + "\n")

    c = Collector(hermes_home)
    first = c.collect()
    assert first.operations.moa_trace_count == 1

    shutil.rmtree(trace_dir)
    second = c.collect()

    assert second.operations.moa_trace_count == first.operations.moa_trace_count
    assert second.operations.moa_trace_latest_record_summary == "ok"
    assert second.operations.moa_trace_scan_status == "unreadable"
    assert "moa_traces" in second.health.failed_sources
    assert "operations" not in second.health.failed_sources
    c.close()


def test_collect_moa_traces_preserves_last_good_when_trace_dir_becomes_unsafe_symlink(
    hermes_home: Path, tmp_path: Path
):
    (hermes_home / "config.yaml").write_text(yaml.dump({"moa": {"save_traces": True}}))
    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    (trace_dir / "sess-moa.jsonl").write_text(json.dumps({"status": "ok"}) + "\n")

    c = Collector(hermes_home)
    first = c.collect()
    assert first.operations.moa_trace_count == 1

    outside_trace_dir = tmp_path / "moa-traces"
    outside_trace_dir.mkdir()
    shutil.rmtree(trace_dir)
    trace_dir.symlink_to(outside_trace_dir)
    second = c.collect()

    assert second.operations.moa_trace_count == first.operations.moa_trace_count
    assert second.operations.moa_trace_latest_record_summary == "ok"
    assert second.operations.moa_trace_scan_status == "unreadable"
    assert "moa_traces" in second.health.failed_sources
    assert "operations" not in second.health.failed_sources
    c.close()


def test_collect_projects_preserves_last_good_when_projects_db_corrupts(hermes_home: Path):
    db_path = hermes_home / "projects.db"
    conn = sqlite3.connect(str(db_path))
    create_projects_db_tables(conn, optional=False)
    conn.executescript(
        """
        INSERT INTO projects VALUES (
            'p1', 'hermesd', 'hermesd', '', '', '', '', '/repo/hermesd',
            '2026-07-10T00:00:00Z', 0
        );
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    first = c.collect()
    assert first.operations.project_count == 1

    db_path.write_bytes(b"not a sqlite database")
    second = c.collect()

    assert second.operations == first.operations
    assert "operations" in second.health.failed_sources
    c.close()


def test_collect_projects_preserves_last_good_when_projects_db_becomes_unsafe_symlink(
    hermes_home: Path, tmp_path: Path
):
    db_path = hermes_home / "projects.db"
    conn = sqlite3.connect(str(db_path))
    create_projects_db_tables(conn, optional=False)
    conn.execute(
        """
        INSERT INTO projects VALUES (
            'p1', 'hermesd', 'hermesd', '', '', '', '', '/repo/hermesd',
            '2026-07-10T00:00:00Z', 0
        )
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    first = c.collect()
    assert first.operations.project_count == 1

    outside_db = tmp_path / "projects.db"
    sqlite3.connect(str(outside_db)).close()
    db_path.unlink()
    db_path.symlink_to(outside_db)
    second = c.collect()

    assert second.operations == first.operations
    assert "operations" in second.health.failed_sources
    c.close()


def test_collect_projects_tolerates_missing_optional_tables(hermes_home: Path):
    db_path = hermes_home / "projects.db"
    conn = sqlite3.connect(str(db_path))
    create_projects_db_tables(conn, optional=False)
    conn.execute(
        """
        INSERT INTO projects VALUES (
            'p1', 'hermesd', 'hermesd', '', '', '', '', '/repo/hermesd',
            '2026-07-10T00:00:00Z', 0
        )
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    state = c.collect()

    assert state.operations.project_count == 1
    assert state.operations.project_folder_count == 0
    assert state.operations.discovered_repo_count == 0
    assert state.operations.discovered_repos == []
    assert "operations" not in state.health.failed_sources
    c.close()


def test_collect_operations_visibility_renders_from_collected_state(hermes_home: Path):
    verification_db = hermes_home / "verification_evidence.db"
    conn = sqlite3.connect(str(verification_db))
    create_verification_evidence_db_tables(conn)
    insert_verification_event(
        conn,
        status="failed",
        command="uv run ruff check .",
        canonical_command="ruff check",
        kind="lint",
        scope="full",
        output_summary="F401 unused import",
    )
    conn.execute(
        """
        INSERT INTO verification_state VALUES (
            'sess-a', '/repo/hermesd', 1, '2026-07-10T10:06:00Z',
            '["hermesd/collector.py"]'
        )
        """
    )
    conn.commit()
    conn.close()

    state_db = hermes_home / "state.db"
    conn = sqlite3.connect(str(state_db))
    create_state_db_tables(conn)
    conn.executescript(
        """
        CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO state_meta VALUES (
            'goal:sess-goal',
            '{"goal":"Ship visibility","status":"active","turns_used":1,"max_turns":3,
              "contract":{"outcome":"green tests"}}'
        );
        """
    )
    conn.commit()
    conn.close()

    trace_dir = hermes_home / "moa-traces"
    trace_dir.mkdir()
    (trace_dir / "sess-moa.jsonl").write_text(json.dumps({"status": "ok"}) + "\n")

    projects_db = hermes_home / "projects.db"
    conn = sqlite3.connect(str(projects_db))
    create_projects_db_tables(conn)
    conn.executescript(
        """
        INSERT INTO projects VALUES (
            'p1', 'hermesd', 'hermesd', '', '', '', '', '/repo/hermesd',
            '2026-07-10T00:00:00Z', 0
        );
        INSERT INTO discovered_repos VALUES ('/repo/hermesd', 'hermesd', '2026-07-12T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    state = c.collect()
    text = render_to_str(render_panel(12, state, Theme(), detail=True), width=120, no_color=True)

    assert "Verification Evidence" in text
    assert "ruff check" in text
    assert "Ship visibility" in text
    assert "MoA Traces" in text
    assert "Newest Discovered Repos" in text
    c.close()


def test_collect_goal_state_from_state_meta(hermes_home: Path):
    state_db = hermes_home / "state.db"
    conn = sqlite3.connect(str(state_db))
    create_state_db_tables(conn)
    conn.executescript(
        """
        CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO state_meta VALUES (
            'goal:sess-goal',
            '{"goal":"Ship visibility","status":"active","turns_used":3,"max_turns":8,
              "waiting_on_pid":4242,"waiting_reason":"tests running",
              "subgoals":["finish docs"],"contract":{"outcome":"green tests"}}'
        );
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    state = c.collect()

    assert state.operations.goal_count == 1
    assert state.operations.active_goal_count == 1
    assert state.operations.waiting_goal_count == 1
    goal = state.operations.goals[0]
    assert goal.session_id == "sess-goal"
    assert goal.goal == "Ship visibility"
    assert goal.status == "active"
    assert goal.turns_used == 3
    assert goal.max_turns == 8
    assert goal.waiting_on_pid == 4242
    assert goal.waiting_reason == "tests running"
    assert goal.subgoal_count == 1
    assert goal.has_contract is True
    c.close()


def test_collect_goal_state_preserves_last_good_on_corrupt_state_db(hermes_home: Path):
    state_db = hermes_home / "state.db"
    conn = sqlite3.connect(str(state_db))
    create_state_db_tables(conn)
    conn.executescript(
        """
        CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO state_meta VALUES (
            'goal:sess-goal',
            '{"goal":"Ship visibility","status":"active","contract":{"outcome":"green tests"}}'
        );
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    first = c.collect()
    assert first.operations.goal_count == 1

    state_db.write_bytes(b"not a sqlite database")
    second = c.collect()

    assert second.operations == first.operations
    assert "operations" in second.health.failed_sources
    c.close()


def test_collect_pr_monitor_reads_underscore_and_subdir_families(hermes_home: Path):
    """pr_monitor_*.json (underscore) and pr_monitor/*.json (subdir) are also read."""
    (hermes_home / "pr_monitor_state.json").write_text(
        json.dumps(
            {
                "repo": "underscore/flat",
                "checked_at": "2026-06-14T01:00:00Z",
                "prs": {"1": {}},
                "tracked_numbers": [1],
            }
        )
    )
    subdir = hermes_home / "pr_monitor"
    subdir.mkdir()
    (subdir / "state.json").write_text(
        json.dumps({"repo": "subdir/under", "checked_at": "2026-06-14T02:00:00Z", "prs": {"7": {}}})
    )
    hyphen_subdir = hermes_home / "pr-monitor"
    hyphen_subdir.mkdir()
    (hyphen_subdir / "widget-prs.json").write_text(
        json.dumps(
            {"repo": "subdir/hyphen", "checked_at": "2026-06-14T03:00:00Z", "prs": {"9": {}}}
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    repos = {m.repo for m in state.operations.pr_monitors}
    assert {"underscore/flat", "subdir/under", "subdir/hyphen"} <= repos
    c.close()


def test_collect_pr_monitor_ignores_symlinked_files_outside_home(hermes_home: Path, tmp_path: Path):
    outside_monitor = tmp_path / "outside-pr.json"
    outside_monitor.write_text(
        json.dumps(
            {
                "repo": "outside/repo",
                "checked_at": "2026-06-14T01:00:00Z",
                "prs": {"1": {}},
            }
        )
    )
    (hermes_home / "pr-monitor-outside.json").symlink_to(outside_monitor)

    c = Collector(hermes_home)
    state = c.collect()

    assert [monitor.repo for monitor in state.operations.pr_monitors] == []
    c.close()


def test_collect_pr_monitor_dedupes_same_repo_keeping_newest(hermes_home: Path):
    """The same repo across multiple monitor files collapses to the newest checked_at."""
    (hermes_home / "pr-monitor-acme-widget.json").write_text(
        json.dumps({"repo": "acme/widget", "checked_at": "2026-06-10T00:00:00Z", "prs": {"1": {}}})
    )
    (hermes_home / "pr_monitor_acme_widget_state.json").write_text(
        json.dumps(
            {
                "repo": "acme/widget",
                "checked_at": "2026-06-14T00:00:00Z",
                "prs": {"1": {}, "2": {}, "3": {}},
            }
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    acme = [m for m in state.operations.pr_monitors if m.repo == "acme/widget"]
    assert len(acme) == 1
    assert acme[0].checked_at == "2026-06-14T00:00:00Z"
    assert acme[0].monitored_count == 3
    c.close()


def test_collect_operations_reads_camelcase_desktop_build_stamp(hermes_home: Path):
    """Live desktop-build-stamp.json uses camelCase builtAt/contentHash/sourceMode."""
    (hermes_home / "desktop-build-stamp.json").write_text(
        json.dumps(
            {
                "builtAt": "2026-06-14T08:00:00Z",
                "contentHash": "abcdef1234567890deadbeef",
                "sourceMode": "release",
            }
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    assert state.operations.desktop_build_stamp == "2026-06-14T08:00:00Z"
    c.close()


def test_collect_operations_falls_back_to_content_hash_when_no_built_at(hermes_home: Path):
    """With only contentHash present, a truncated hash represents the build."""
    (hermes_home / "desktop-build-stamp.json").write_text(
        json.dumps({"contentHash": "abcdef1234567890deadbeef"})
    )
    c = Collector(hermes_home)
    state = c.collect()
    assert state.operations.desktop_build_stamp == "abcdef123456"
    c.close()


def test_collect_checkpoints_ignores_symlinked_repo_dirs(hermes_home: Path, tmp_path: Path):
    checkpoints_dir = hermes_home / "checkpoints"
    checkpoints_dir.mkdir()
    external_repo = tmp_path / "external-repo"
    external_repo.mkdir()
    (external_repo / "HERMES_WORKDIR").write_text(str(tmp_path / "outside-workdir"))
    try:
        (checkpoints_dir / "escaped").symlink_to(external_repo, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks are not supported here: {exc}")

    c = Collector(hermes_home)
    state = c.collect()

    assert state.checkpoints == []
    c.close()


def test_git_checkpoint_summary_parses_latest_checkpoint(monkeypatch):
    def fake_run(*args, **kwargs):
        if "rev-list" in args[0]:
            return CompletedProcess(args[0], 0, stdout="3\n")
        return CompletedProcess(args[0], 0, stdout="1712345678\tcheckpoint reason\n")

    monkeypatch.setattr("hermesd.collector.subprocess.run", fake_run)

    commit_count, timestamp, reason = _git_checkpoint_summary(Path("/tmp/repo.git"))

    assert commit_count == 3
    assert timestamp == 1712345678.0
    assert reason == "checkpoint reason"


def test_git_checkpoint_summary_empty_repo_skips_log(monkeypatch):
    def fake_run(*args, **kwargs):
        return CompletedProcess(args[0], 0, stdout="0\n")

    monkeypatch.setattr("hermesd.collector.subprocess.run", fake_run)

    assert _git_checkpoint_summary(Path("/tmp/repo.git")) == (0, None, "")


def test_git_checkpoint_summary_handles_missing_git(monkeypatch):
    def fake_run(*args, **kwargs):
        raise OSError("git not found")

    monkeypatch.setattr("hermesd.collector.subprocess.run", fake_run)
    with pytest.raises(OSError, match="git not found"):
        _git_checkpoint_summary(Path("/tmp/repo.git"))


def test_git_checkpoint_summary_reports_log_io_error(monkeypatch):
    def fake_run(*args, **kwargs):
        if "rev-list" in args[0]:
            return CompletedProcess(args[0], 0, stdout="3\n")
        raise OSError("git log failed")

    monkeypatch.setattr("hermesd.collector.subprocess.run", fake_run)
    with pytest.raises(OSError, match="git log failed"):
        _git_checkpoint_summary(Path("/tmp/repo.git"))


def test_git_checkpoint_summary_reports_unsuccessful_log_command(monkeypatch):
    def fake_run(*args, **kwargs):
        if "rev-list" in args[0]:
            return CompletedProcess(args[0], 0, stdout="3\n")
        return CompletedProcess(args[0], 128, stdout="")

    monkeypatch.setattr("hermesd.collector.subprocess.run", fake_run)
    with pytest.raises(OSError, match="git log failed"):
        _git_checkpoint_summary(Path("/tmp/repo.git"))


def test_git_checkpoint_summary_log_without_tab_returns_raw_reason(monkeypatch):
    def fake_run(*args, **kwargs):
        if "rev-list" in args[0]:
            return CompletedProcess(args[0], 0, stdout="3\n")
        return CompletedProcess(args[0], 0, stdout="no tab here\n")

    monkeypatch.setattr("hermesd.collector.subprocess.run", fake_run)
    assert _git_checkpoint_summary(Path("/tmp/repo.git")) == (3, None, "no tab here")


def test_collect_pr_monitor_repoless_files_stay_distinct(hermes_home: Path):
    """Monitor files without a repo key are kept separate, keyed by filename."""
    (hermes_home / "pr-monitor-one.json").write_text(
        json.dumps({"checked_at": "2026-06-14T01:00:00Z", "prs": {"1": {}}})
    )
    (hermes_home / "pr-monitor-two.json").write_text(
        json.dumps({"checked_at": "2026-06-14T02:00:00Z", "prs": {"2": {}, "3": {}}})
    )
    c = Collector(hermes_home)
    state = c.collect()
    repoless = [m for m in state.operations.pr_monitors if not m.repo]
    assert len(repoless) == 2
    assert {m.filename for m in repoless} == {"pr-monitor-one.json", "pr-monitor-two.json"}
    c.close()


def _commit_raw_subject(repo_dir: Path, subject: bytes) -> None:
    """Append a commit whose subject is stored verbatim (no re-encoding).

    Modern git re-encodes `git commit -m` input to UTF-8, so the only way to
    get raw non-UTF-8 bytes into a commit object is the hash-object plumbing.
    """
    tree = subprocess.run(
        ["git", "--git-dir", str(repo_dir), "rev-parse", "HEAD^{tree}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    parent = subprocess.run(
        ["git", "--git-dir", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    body = (
        (
            f"tree {tree}\nparent {parent}\n"
            "author Hermesd Tests <tests@example.com> 1788608000 +0000\n"
            "committer Hermesd Tests <tests@example.com> 1788608000 +0000\n"
            "\n"
        ).encode()
        + subject
        + b"\n"
    )
    commit = (
        subprocess.run(
            ["git", "--git-dir", str(repo_dir), "hash-object", "-t", "commit", "-w", "--stdin"],
            check=True,
            capture_output=True,
            input=body,
        )
        .stdout.decode()
        .strip()
    )
    subprocess.run(
        ["git", "--git-dir", str(repo_dir), "update-ref", "HEAD", commit],
        check=True,
        capture_output=True,
    )


def test_git_checkpoint_summary_tolerates_non_utf8_subject(tmp_path: Path):
    repo_dir = tmp_path / "checkpoints" / "abc123def4567890"
    workdir = tmp_path / "workspaces" / "project-alpha"
    _init_shadow_checkpoint_repo(repo_dir, workdir, ["initial checkpoint"])
    _commit_raw_subject(repo_dir, b"non-utf8 subject \xff\xfe")

    commit_count, _timestamp, _reason = _git_checkpoint_summary(repo_dir)

    assert commit_count == 2


@_skip_if_root
def test_checkpoint_unreadable_workdir_file_blanks_workdir(hermes_home: Path):
    repo_dir = hermes_home / "checkpoints" / "deadbeefcafe0001"
    repo_dir.mkdir(parents=True)
    workdir_file = repo_dir / "HERMES_WORKDIR"
    workdir_file.write_text("/tmp/project")
    os.chmod(workdir_file, 0o000)
    try:
        if not _unreadable(workdir_file):
            pytest.skip("filesystem allowed read despite chmod 000")
        c = Collector(hermes_home)
        try:
            state = c.collect()
            assert "checkpoints" not in state.health.failed_sources
            cp = next(c for c in state.checkpoints if c.repo_id == "deadbeefcafe0001")
            # Unreadable HERMES_WORKDIR falls back to "" rather than crashing.
            assert cp.workdir == ""
            assert cp.workdir_name == ""
        finally:
            c.close()
    finally:
        os.chmod(workdir_file, 0o644)


def test_pr_monitors_read_cron_state_directory(hermes_home: Path):
    state_dir = hermes_home / "cron" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "pr_monitor.json").write_text(
        json.dumps(
            {
                "repo": "NousResearch/hermes-agent",
                "checked_at": "2026-09-01T00:00:00Z",
                "prs": {"1": {}, "2": {}, "3": {}},
                "tracked_numbers": [1, 2, 3],
            }
        )
    )
    (state_dir / "pr_monitor.json.bak").write_text(json.dumps({"repo": "stale/backup"}))
    (state_dir / "pr_monitor.json.lock").write_text("")

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    monitors = state.operations.pr_monitors
    assert [m.filename for m in monitors] == ["pr_monitor.json"]
    assert monitors[0].repo == "NousResearch/hermes-agent"
    assert monitors[0].monitored_count == 3
    assert monitors[0].tracked_count == 3


def _write_pr_keyed_monitor(hermes_home: Path, payload: object) -> None:
    state_dir = hermes_home / "cron" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "pr_monitor.json").write_text(json.dumps(payload))


def _pr_keyed_monitor(hermes_home: Path, payload: object) -> PRMonitorSummary:
    _write_pr_keyed_monitor(hermes_home, payload)
    c = Collector(hermes_home)
    try:
        monitors = c.collect().operations.pr_monitors
    finally:
        c.close()
    assert len(monitors) == 1
    return monitors[0]


_LIVE_PR_KEYED_PAYLOAD = {
    "25137": {
        "number": 25137,
        "title": "fix: persist CLI model runtime state",
        "state": "CLOSED",
        "mergeable": "UNKNOWN",
        "reviewDecision": "",
        "updatedAt": "2026-07-20T09:26:06Z",
    },
    "57327": {
        "number": 57327,
        "title": "fix(auth): shared provider alias normalization",
        "state": "OPEN",
        "mergeable": "CONFLICTING",
        "reviewDecision": "",
        "updatedAt": "2026-07-15T15:22:51Z",
    },
}


def test_pr_monitor_reads_live_pr_keyed_shape(hermes_home: Path):
    """The live cron/state/pr_monitor.json is a dict keyed by PR number."""
    monitor = _pr_keyed_monitor(hermes_home, _LIVE_PR_KEYED_PAYLOAD)

    assert monitor.monitored_count == 2
    assert monitor.tracked_count == 2
    assert monitor.open_count == 1
    assert monitor.conflicting_count == 1
    assert monitor.checked_at == "2026-07-20T09:26:06Z"
    assert monitor.repo == ""


def test_pr_monitor_pr_keyed_shape_tolerates_missing_fields(hermes_home: Path):
    monitor = _pr_keyed_monitor(hermes_home, {"1": {}, "2": {"state": "open"}})

    assert monitor.monitored_count == 2
    assert monitor.tracked_count == 2
    assert monitor.open_count == 1
    assert monitor.conflicting_count == 0
    assert monitor.checked_at == ""


def test_pr_monitor_mixed_keys_are_not_treated_as_pr_keyed(hermes_home: Path):
    """A repo/prs document keeps the legacy reading even with digit siblings."""
    monitor = _pr_keyed_monitor(
        hermes_home,
        {"repo": "acme/widget", "checked_at": "2026-01-01T00:00:00Z", "prs": {"7": {}}},
    )

    assert monitor.repo == "acme/widget"
    assert monitor.monitored_count == 1
    assert monitor.open_count == 0
    assert monitor.conflicting_count == 0


def test_pr_monitor_digit_keys_with_non_dict_values_use_legacy_reading(hermes_home: Path):
    monitor = _pr_keyed_monitor(hermes_home, {"1": "OPEN", "2": "MERGED"})

    assert monitor.monitored_count == 0
    assert monitor.open_count == 0


def _count_sqlite_connects(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every real SQLite open, so a second state.db copy cannot hide."""
    original = sqlite3.connect
    seen: list[str] = []

    def counting(target, *args, **kwargs):
        seen.append(str(target))
        return original(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    return seen


def _state_db_opens(connects: list[str]) -> int:
    return sum(1 for target in connects if "state.db" in target)


def test_goal_state_is_cached_while_state_db_is_unchanged(
    hermes_home: Path, sample_db: Path, monkeypatch: pytest.MonkeyPatch
):
    connects = _count_sqlite_connects(monkeypatch)

    c = Collector(hermes_home)
    try:
        c.collect()
        c.collect()
    finally:
        c.close()

    assert _state_db_opens(connects) == 1


def test_goal_state_recomputed_when_state_db_changes(
    hermes_home: Path, sample_db: Path, monkeypatch: pytest.MonkeyPatch
):
    connects = _count_sqlite_connects(monkeypatch)

    c = Collector(hermes_home)
    try:
        c.collect()
        bumped = sample_db.stat().st_mtime + 10
        os.utime(sample_db, (bumped, bumped))
        c.collect()
    finally:
        c.close()

    assert _state_db_opens(connects) == 2


def _count_git_summaries(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    original = collector_module._git_checkpoint_summary
    seen: list[Path] = []

    def counting(repo_dir: Path):
        seen.append(repo_dir)
        return original(repo_dir)

    monkeypatch.setattr(collector_module, "_git_checkpoint_summary", counting)
    return seen


def test_git_checkpoint_summary_is_cached_while_refs_are_unchanged(
    hermes_home: Path, sample_checkpoints: Path, monkeypatch: pytest.MonkeyPatch
):
    summaries = _count_git_summaries(monkeypatch)

    c = Collector(hermes_home)
    try:
        first = c.collect()
        second = c.collect()
    finally:
        c.close()

    assert len(summaries) == 1
    assert first.checkpoints[0].commit_count == 2
    assert second.checkpoints[0].commit_count == 2
    assert second.checkpoints[0].last_reason == first.checkpoints[0].last_reason


def test_git_checkpoint_summary_recomputed_after_new_commit(
    hermes_home: Path, sample_checkpoints: Path, monkeypatch: pytest.MonkeyPatch
):
    summaries = _count_git_summaries(monkeypatch)
    repo_dir = next(p for p in sample_checkpoints.iterdir() if p.is_dir())
    workdir = Path((repo_dir / "HERMES_WORKDIR").read_text().strip())

    c = Collector(hermes_home)
    try:
        first = c.collect()
        _commit(repo_dir, workdir, "Third checkpoint")
        second = c.collect()
    finally:
        c.close()

    assert len(summaries) == 2
    assert first.checkpoints[0].commit_count == 2
    assert second.checkpoints[0].commit_count == 3
    assert second.checkpoints[0].last_reason == "Third checkpoint"


def _commit(repo_dir: Path, workdir: Path, message: str) -> None:
    (workdir / "tracked.txt").write_text(f"{message}\n")
    git = ["git", "--git-dir", str(repo_dir), "--work-tree", str(workdir)]
    subprocess.run([*git, "add", "tracked.txt"], check=True, capture_output=True, text=True)
    subprocess.run([*git, "commit", "-m", message], check=True, capture_output=True, text=True)


# ---------------------------------------------------------------------------
# Async delegations, state.db maintenance, snapshot backups, web UI stamp
# ---------------------------------------------------------------------------

_FIXED_NOW = 1_800_000_000.0


def _fixed_clock() -> float:
    return _FIXED_NOW


def _collect_ops(home: Path, **kwargs: object):
    """One collect pass with a fixed clock, closing the collector afterwards."""
    c = Collector(home, clock=_fixed_clock, **kwargs)  # type: ignore[arg-type]
    try:
        return c.collect()
    finally:
        c.close()


def _open_state_db(home: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(home / "state.db"))


def test_delegations_happy_path(hermes_home: Path, sample_db: Path):
    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_count == 3
    assert ops.delegation_running_count == 1
    assert ops.delegation_failed_count == 1
    assert ops.delegation_undelivered_count == 0
    assert [d.delegation_id for d in ops.delegations] == [
        "deleg_running",
        "deleg_failed",
        "deleg_done",
    ]
    running = ops.delegations[0]
    assert running.state == "running"
    assert running.goal == "crawl the docs"
    failed = ops.delegations[1]
    assert failed.result_status == "error"
    assert failed.error_excerpt == "boom in the worker"
    assert failed.delivery_attempts == 3
    assert failed.duration_seconds is not None and failed.duration_seconds > 0


def test_delegation_counts_follow_upstream_live_and_failed_states(hermes_home: Path):
    """Active is upstream's _LIVE_STATES only (tools/async_delegation.py:68);
    every persisted non-success terminal state counts as failed — including
    the ``unknown`` written by abandoned-owner recovery (:274), the ``stalled``
    stall finalization (:894,927) and a child's own ``timeout``/``interrupted``."""
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    states = {
        "running": "pending",
        "stalling": "pending",
        "finalizing": "pending",
        "completed": "delivered",
        "cancelled": "delivered",
        "error": "pending",
        "failed": "delivered",
        "timeout": "delivered",
        "stalled": "pending",
        "unknown": "pending",
        "interrupted": "delivered",
    }
    for index, (state, delivery) in enumerate(states.items()):
        insert_delegation(
            conn,
            f"deleg_{state}",
            state=state,
            delivery_state=delivery,
            dispatched_at=1775791400.0 + index,
        )
    conn.commit()
    conn.close()
    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_count == len(states)
    assert ops.delegation_running_count == 3
    assert ops.delegation_failed_count == 6


def test_delegation_owner_alive_uses_injected_pid_exists(hermes_home: Path, sample_db: Path):
    ops = _collect_ops(hermes_home, pid_exists=lambda pid: False).operations
    assert all(not d.owner_alive for d in ops.delegations)


def test_delegation_owner_identity_refreshes_and_renders(hermes_home: Path) -> None:
    birth = 1_775_791_399
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    for delegation_id, pid, started in (
        ("matched", 4101, birth * 100),
        ("replaced", 4101, (birth - 100) * 100),
        ("unobservable", 4102, birth * 100),
        ("departed", 4103, birth * 100),
        ("legacy", 4104, None),
        ("unrecorded", 4105, 0),
        ("malformed", 4101, f"unexpected|{birth * 100}"),
    ):
        insert_delegation(
            conn, delegation_id, state="running", owner_pid=pid, owner_started_at=started
        )
    conn.commit()
    conn.close()

    actual_starts = {4101: birth + 1.0}
    probes: list[tuple[int, ...]] = []

    def process_start_times(pids: Sequence[int]) -> dict[int, float]:
        if any(4101 <= pid <= 4105 for pid in pids):
            probes.append(tuple(pids))
        return {pid: actual_starts[pid] for pid in pids if pid in actual_starts}

    collector = Collector(
        hermes_home,
        clock=_fixed_clock,
        pid_exists=lambda pid: pid in {4101, 4102, 4104, 4105},
        process_start_times=process_start_times,
    )
    try:
        state = collector.collect()
        by_id = {row.delegation_id: row for row in state.operations.delegations}
        assert by_id["replaced"].owner_alive is False
        assert {key: (row.owner_identity, row.owner_alive) for key, row in by_id.items()} == {
            "matched": (WorkerIdentity.LIVE, True),
            "replaced": (WorkerIdentity.REUSED, False),
            "unobservable": (WorkerIdentity.UNVERIFIED, False),
            "departed": (WorkerIdentity.DEAD, False),
            "legacy": (WorkerIdentity.LEGACY, True),
            "unrecorded": (WorkerIdentity.UNVERIFIED, False),
            "malformed": (WorkerIdentity.UNVERIFIED, False),
        }
        assert probes == [(4101, 4102)]

        text = render_to_str(render_panel(12, state, Theme(), detail=True), width=160)
        for delegation_id, label in (
            ("matched", "alive"),
            ("replaced", "reused"),
            ("unobservable", "unverified"),
            ("departed", "gone"),
            ("legacy", "PID only"),
        ):
            assert any(delegation_id in line and label in line for line in text.splitlines())
        assert str(birth * 100) not in state.operations.model_dump_json()

        actual_starts[4101] += 100.0
        refreshed = collector.collect()
        refreshed_match = next(
            row for row in refreshed.operations.delegations if row.delegation_id == "matched"
        )
        assert refreshed_match.owner_identity == WorkerIdentity.REUSED
        assert refreshed_match.owner_alive is False
        assert probes == [(4101, 4102), (4101, 4102)]
    finally:
        collector.close()


def test_delegation_legacy_schema_keeps_pid_only_liveness(hermes_home: Path) -> None:
    conn = _open_state_db(hermes_home)
    conn.execute(
        "CREATE TABLE async_delegations (delegation_id TEXT, state TEXT, delivery_state TEXT, "
        "dispatched_at REAL, owner_pid INTEGER)"
    )
    conn.execute(
        "INSERT INTO async_delegations VALUES (?, ?, ?, ?, ?)",
        ("legacy-schema", "running", "pending", _FIXED_NOW - 10, 4104),
    )
    conn.commit()
    conn.close()

    state = _collect_ops(hermes_home, pid_exists=lambda pid: pid == 4104)
    entry = state.operations.delegations[0]
    assert entry.owner_alive is True
    assert entry.owner_identity == WorkerIdentity.LEGACY
    text = render_to_str(render_panel(12, state, Theme(), detail=True), width=160)
    assert any("legacy-schema" in line and "PID only" in line for line in text.splitlines())


def test_delegation_table_absent_leaves_counts_at_zero(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn)
    conn.commit()
    conn.close()
    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_count == 0
    assert ops.delegations == []


def test_delegation_null_columns_coerce_to_defaults(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    conn.execute(
        "INSERT INTO async_delegations "
        "(delegation_id, state, dispatched_at, updated_at, delivery_state) "
        "VALUES (?, ?, ?, ?, ?)",
        ("deleg_null", "queued", 0.0, 0.0, "pending"),
    )
    conn.commit()
    conn.close()
    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert entry.origin_session == ""
    assert entry.delivery_attempts == 0
    assert entry.goal == ""
    assert entry.result_status == ""
    assert entry.error_excerpt == ""
    assert entry.completed_at is None
    assert entry.duration_seconds is None
    assert entry.owner_alive is False


def test_delegation_garbage_json_columns_are_ignored(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(conn, "deleg_garbage", task_json="{not json", result_json="[[[")
    conn.commit()
    conn.close()
    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert entry.goal == ""
    assert entry.result_status == ""


def test_delegation_oversized_json_columns_are_capped(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(
        conn,
        "deleg_big",
        task_json=json.dumps({"goal": "x" * 70_000}),
        result_json=json.dumps({"results": [{"status": "ok", "error": "y" * 70_000}]}),
    )
    conn.commit()
    conn.close()
    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert entry.goal == ""
    assert entry.result_status == ""


def test_delegation_json_columns_under_the_cap_are_decoded(hermes_home: Path):
    """The 4 KiB cap blanked realistic delegation payloads; 64 KiB does not."""
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(
        conn,
        "deleg_medium",
        task_json=json.dumps({"goal": "ship it", "context": "c" * 8000}),
        result_json=json.dumps({"results": [{"status": "ok", "summary": "s" * 8000}]}),
    )
    conn.commit()
    conn.close()
    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert entry.goal == "ship it"
    assert entry.result_status == "ok"


def test_delegation_text_fields_clip_to_80_chars(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(
        conn,
        "deleg_long",
        task_json=json.dumps({"goal": "g" * 300}),
        result_json=json.dumps({"results": [{"status": "error", "error": "e" * 300}]}),
    )
    conn.commit()
    conn.close()
    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert len(entry.goal) == 80
    assert len(entry.error_excerpt) == 80


def test_delegation_error_excerpt_falls_back_to_summary(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(
        conn,
        "deleg_summary",
        result_json=json.dumps({"results": [{"status": "ok", "summary": "all\n  done"}]}),
    )
    conn.commit()
    conn.close()
    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert entry.error_excerpt == "all done"


def test_delegation_detail_rows_capped_at_ten_newest(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    for index in range(15):
        insert_delegation(conn, f"deleg_{index:02d}", dispatched_at=1000.0 + index)
    conn.commit()
    conn.close()
    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_count == 15
    assert len(ops.delegations) == 10
    assert ops.delegations[0].delegation_id == "deleg_14"


def test_delegation_process_accounting_counts_across_result_entries(hermes_home: Path):
    """Per-child background-process accounting is summed across the payload.

    Upstream stamps each child entry with ``handed_off_processes``,
    ``orphaned_processes`` and ``unread_completions`` before the result is
    persisted (``tools/delegate_tool_child_run.py:744-762``), and the combined
    result lands in ``result_json`` (``tools/async_delegation.py:198-205``).
    """
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    result = {
        "results": [
            {
                "status": "ok",
                "handed_off_processes": [{"session_id": "proc_a", "command": "sleep 100"}],
                "orphaned_processes": [
                    {"session_id": "proc_b", "command": "watch", "runtime_seconds": 12}
                ],
                "unread_completions": [
                    {
                        "session_id": "proc_c",
                        "command": "build",
                        "exit_code": 3,
                        "output_tail": "error: boom",
                    }
                ],
            },
            {
                "status": "error",
                "orphaned_processes": [
                    {"session_id": "proc_d", "command": "tail -f", "runtime_seconds": 1},
                    {"session_id": "proc_e", "command": "top", "runtime_seconds": 2},
                ],
            },
        ],
        "process_notes": ["Handed off to you: proc_a (sleep 100) — you own it now."],
    }
    insert_delegation(conn, "deleg_procs", result_json=json.dumps(result))
    conn.commit()
    conn.close()

    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert entry.handed_off_count == 1
    assert entry.orphaned_count == 3
    assert entry.unread_completion_count == 1


def test_delegation_process_accounting_counts_partial_rows(hermes_home: Path):
    """A still-running unit's mid-flight row counts the same shape.

    ``record_unit_child`` persists ``{"results": [...], "partial": true}``
    (``tools/async_delegation.py:208-225``); the counts must survive the join.
    """
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(
        conn,
        "deleg_partial",
        state="running",
        result_json=json.dumps(
            {
                "results": [
                    {
                        "status": "ok",
                        "unread_completions": [
                            {"session_id": "proc_x", "exit_code": 0, "output_tail": "done"}
                        ],
                    }
                ],
                "partial": True,
            }
        ),
    )
    conn.commit()
    conn.close()

    entry = _collect_ops(hermes_home).operations.delegations[0]
    assert entry.handed_off_count == 0
    assert entry.orphaned_count == 0
    assert entry.unread_completion_count == 1


def test_delegation_process_accounting_defaults_to_zero(hermes_home: Path):
    """Payloads without the accounting keys — and unparseable ones — read as 0."""
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(conn, "deleg_plain")
    insert_delegation(conn, "deleg_junk", result_json="[[[")
    conn.commit()
    conn.close()

    by_id = {d.delegation_id: d for d in _collect_ops(hermes_home).operations.delegations}
    for delegation_id in ("deleg_plain", "deleg_junk"):
        entry = by_id[delegation_id]
        assert entry.handed_off_count == 0
        assert entry.orphaned_count == 0
        assert entry.unread_completion_count == 0


def test_delegation_undelivered_counts_only_completed_rows(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_async_delegations_table(conn)
    insert_delegation(conn, "a", state="completed", delivery_state="pending")
    insert_delegation(conn, "b", state="completed", delivery_state="delivered")
    insert_delegation(conn, "c", state="error", delivery_state="pending")
    conn.commit()
    conn.close()
    assert _collect_ops(hermes_home).operations.delegation_undelivered_count == 1


def test_delegation_live_logs_counted(
    hermes_home: Path, sample_db: Path, sample_delegation_live_logs: Path
):
    assert _collect_ops(hermes_home).operations.delegation_live_log_count == 2


def test_delegation_live_log_dir_absent(hermes_home: Path, sample_db: Path):
    assert _collect_ops(hermes_home).operations.delegation_live_log_count == 0


def test_delegation_live_log_symlinked_dir_is_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "task-0.log").write_text("nope\n")
    live = hermes_home / "cache" / "delegation" / "live"
    live.mkdir(parents=True)
    (live / "deleg_evil").symlink_to(outside, target_is_directory=True)
    assert _collect_ops(hermes_home).operations.delegation_live_log_count == 0


def test_delegation_live_log_scan_is_bounded(hermes_home: Path, sample_db: Path):
    live = hermes_home / "cache" / "delegation" / "live"
    live.mkdir(parents=True)
    for index in range(260):
        run_dir = live / f"deleg_{index:04d}"
        run_dir.mkdir()
        (run_dir / "task-0.log").write_text("x\n")
    count = _collect_ops(hermes_home).operations.delegation_live_log_count
    assert 0 < count <= 200


def test_delegation_live_run_dir_escaping_home_is_not_counted(
    hermes_home: Path, sample_db: Path, tmp_path: Path, monkeypatch
):
    """A run directory that resolves outside the home is skipped, contained ones are not."""
    live = hermes_home / "cache" / "delegation" / "live"
    live.mkdir(parents=True)
    inside = live / "deleg_inside"
    inside.mkdir()
    (inside / "task-0.log").write_text("kept\n")

    escaped = live / "deleg_escaped"
    escaped.mkdir()
    (escaped / "task-0.log").write_text("dropped\n")
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    real_resolve = Path.resolve

    def escaping_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        # Simulate a directory swapped for an out-of-home target between the
        # listing and the containment check.
        if self == escaped:
            return outside
        return real_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", escaping_resolve)

    ops = _collect_ops(hermes_home).operations

    assert ops.delegation_live_log_count == 1


def test_unknown_table_name_is_refused_by_the_allow_list():
    """The identifier interpolation guard must reject anything off the allow-list."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE projects (id TEXT)")
        assert sqlite_util_module._table_count(conn, "projects") == 0
        with pytest.raises(ValueError, match="unknown table name"):
            sqlite_util_module._table_count(conn, "projects; DROP TABLE projects")
        with pytest.raises(ValueError, match="unknown table name"):
            sqlite_util_module._table_count_or_zero(conn, "projects; DROP TABLE projects")
        with pytest.raises(ValueError, match="unknown table name"):
            sqlite_util_module._column_exists(conn, "sessions", "id")
    finally:
        conn.close()


def test_table_count_or_zero_returns_zero_for_a_missing_table():
    """A table the agent has not created yet legitimately counts as zero."""
    conn = sqlite3.connect(":memory:")
    try:
        assert sqlite_util_module._table_count_or_zero(conn, "task_links") == 0
    finally:
        conn.close()


def test_count_helpers_propagate_errors_on_a_dead_connection():
    """A transient read error must propagate so the source falls back to last-good."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE projects (id TEXT)")
    conn.close()

    with pytest.raises(sqlite3.Error):
        sqlite_util_module._table_count_or_zero(conn, "projects")
    with pytest.raises(sqlite3.Error):
        sqlite_util_module._count_rows(conn, "SELECT COUNT(*) FROM projects")
    with pytest.raises(sqlite3.Error):
        sqlite_util_module._column_exists(conn, "projects", "id")


def test_column_exists_propagates_pragma_failure():
    """A denied PRAGMA on a present table is an error, not 'column absent'."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE tasks (id TEXT, block_kind TEXT)")
        conn.set_authorizer(
            lambda action, *_: (
                sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_PRAGMA else sqlite3.SQLITE_OK
            )
        )
        with pytest.raises(sqlite3.DatabaseError):
            sqlite_util_module._column_exists(conn, "tasks", "block_kind")
    finally:
        conn.close()


def test_column_exists_false_for_absent_column_or_table():
    """Missing columns and genuinely absent tables legitimately read as False."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE tasks (id TEXT)")
        assert sqlite_util_module._column_exists(conn, "tasks", "id") is True
        assert sqlite_util_module._column_exists(conn, "tasks", "block_kind") is False
        # PRAGMA table_info on an absent table legitimately yields no rows.
        assert sqlite_util_module._column_exists(conn, "task_runs", "id") is False
    finally:
        conn.close()


def test_connect_readonly_sqlite_cleans_up_snapshot_when_close_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failing conn.close() must still release the cached WAL snapshot.

    Snapshots are reused across refreshes, so release (not deletion) happens on
    exit; a released snapshot is then deleted when the cache is cleared.
    """
    db_path = tmp_path / "kanban.db"
    db_path.write_bytes(b"")
    db_path.with_name("kanban.db-wal").write_bytes(b"")

    cleaned_up = False

    class _FakeSnapshotDir:
        def cleanup(self) -> None:
            nonlocal cleaned_up
            cleaned_up = True

    class _CloseRaisingConnection:
        def execute(self, *args: object, **kwargs: object) -> None:
            return None

        def close(self) -> None:
            raise RuntimeError("close failed")

    monkeypatch.setattr(
        sqlite_util_module,
        "snapshot_wal_database",
        lambda path, **kwargs: (_FakeSnapshotDir(), path),
    )
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: _CloseRaisingConnection())

    with (
        pytest.raises(RuntimeError, match="close failed"),
        sqlite_util_module._connect_readonly_sqlite(db_path),
    ):
        pass
    assert not cleaned_up, "an idle snapshot stays cached for the next refresh"
    sqlite_util_module.clear_snapshot_cache()
    assert cleaned_up, "the released snapshot is deleted, not leaked as in-use"


def test_state_snapshots_root_symlinked_outside_home_is_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    """A state-snapshots/ symlink escaping the home must contribute no sizes."""
    outside = tmp_path / "snaps"
    outside.mkdir()
    snapshot = outside / "20260907-143350-pre-update"
    snapshot.mkdir()
    (snapshot / "state.db").write_bytes(b"x" * 2048)
    (hermes_home / "state-snapshots").symlink_to(outside, target_is_directory=True)

    ops = _collect_ops(hermes_home).operations

    assert ops.snapshot_count == 0
    assert ops.snapshot_total_bytes == 0
    assert ops.newest_snapshot_age_seconds is None


def test_delegation_live_root_symlinked_outside_home_is_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    """A cache/delegation/live symlink escaping the home must count no transcripts."""
    outside = tmp_path / "live"
    outside.mkdir()
    run_dir = outside / "deleg_done"
    run_dir.mkdir()
    (run_dir / "task-0.log").write_text("subagent transcript\n")
    cache = hermes_home / "cache" / "delegation"
    cache.mkdir(parents=True)
    (cache / "live").symlink_to(outside, target_is_directory=True)

    ops = _collect_ops(hermes_home).operations

    assert ops.delegation_live_log_count == 0
    # The rest of the operations source still collects.
    assert ops.delegation_count == 3


def test_state_db_maintenance_happy_path(hermes_home: Path, sample_db: Path):
    # sample_db seeds state_meta from the wall clock; re-anchor the maintenance
    # epochs to _FIXED_NOW so the ages stay positive whatever today's date is.
    conn = _open_state_db(hermes_home)
    conn.execute(
        "UPDATE state_meta SET value = ? WHERE key = 'last_auto_prune'", (_FIXED_NOW - 7200,)
    )
    conn.execute(
        "UPDATE state_meta SET value = ? WHERE key = 'last_auto_archive'", (_FIXED_NOW - 86400,)
    )
    conn.commit()
    conn.close()

    ops = _collect_ops(hermes_home).operations
    assert ops.state_db_schema_version == 6
    assert ops.state_db_file_generation == "3"
    assert ops.state_db_fts_storage_version == "2"
    assert ops.last_auto_prune_age_seconds == pytest.approx(7200.0)
    assert ops.last_auto_archive_age_seconds == pytest.approx(86400.0)
    assert ops.state_db_size_bytes > 0
    assert ops.state_db_wal_size_bytes == 0


def test_state_db_maintenance_tolerates_missing_tables(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn, include_schema_version=False)
    conn.commit()
    conn.close()
    ops = _collect_ops(hermes_home).operations
    assert ops.state_db_schema_version == 0
    assert ops.last_auto_prune_age_seconds is None
    assert ops.last_auto_archive_age_seconds is None
    assert ops.state_db_file_generation == ""


def test_state_db_maintenance_null_and_garbage_meta_values(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn, include_schema_version=False)
    create_state_meta_table(conn, {"db_file_generation": "7"})
    conn.execute("INSERT INTO state_meta VALUES ('last_auto_prune', NULL)")
    conn.execute("INSERT INTO state_meta VALUES ('last_auto_archive', 'not-a-number')")
    conn.commit()
    conn.close()
    ops = _collect_ops(hermes_home).operations
    assert ops.last_auto_prune_age_seconds is None
    assert ops.last_auto_archive_age_seconds is None
    assert ops.state_db_file_generation == "7"


def test_state_db_schema_version_takes_max_of_version_column(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn, include_schema_version=False)
    conn.executescript(
        "CREATE TABLE schema_version (version INTEGER, applied_at TEXT);"
        "INSERT INTO schema_version VALUES (4, 'a');"
        "INSERT INTO schema_version VALUES (9, 'b');"
    )
    conn.commit()
    conn.close()
    assert _collect_ops(hermes_home).operations.state_db_schema_version == 9


def test_state_db_wal_size_reported(hermes_home: Path, sample_db: Path):
    conn = _open_state_db(hermes_home)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE wal_probe (x INTEGER)")
    conn.commit()
    try:
        assert _collect_ops(hermes_home).operations.state_db_wal_size_bytes > 0
    finally:
        conn.close()


def test_state_snapshots_happy_path(
    hermes_home: Path, sample_db: Path, sample_state_snapshots: Path
):
    ops = _collect_ops(hermes_home).operations
    assert ops.snapshot_count == 2
    assert ops.snapshot_total_bytes == 2048 + 512 + 4096
    assert ops.newest_snapshot_age_seconds is not None


@pytest.mark.parametrize("fail_at_reader", [False, True])
def test_state_snapshot_failure_preserves_latest_count_and_fresh_operations(
    hermes_home: Path, sample_db: Path, sample_state_snapshots: Path, monkeypatch, fail_at_reader
):
    c = Collector(hermes_home)
    try:
        before = c.collect()
        assert before.operations.snapshot_count > 0
        (hermes_home / "web-ui-build-stamp.json").write_text('{"contentHash": "new-build"}')

        def fail_scan(*args, **kwargs):
            raise OSError("temporary snapshot scan failure")

        if fail_at_reader:
            monkeypatch.setattr(collector_module, "_read_state_snapshots", fail_scan)
        else:
            original = os.scandir

            def fail_directory(path):
                if path == sample_state_snapshots:
                    raise OSError("temporary snapshot directory failure")
                return original(path)

            monkeypatch.setattr(os, "scandir", fail_directory)
        after = c.collect()
        assert "state_snapshots" in after.health.failed_sources
        assert after.operations.snapshot_count == before.operations.snapshot_count
        assert after.operations.snapshot_total_bytes == before.operations.snapshot_total_bytes
        assert after.operations.web_ui_build_hash == "new-build"
    finally:
        c.close()


def test_state_snapshot_entry_vanishing_mid_scan_is_not_an_error(
    hermes_home: Path, sample_db: Path, monkeypatch: pytest.MonkeyPatch
):
    root = hermes_home / "state-snapshots"
    nested = root / "snap-dir"
    nested.mkdir(parents=True)
    (nested / "kept.db").write_bytes(b"k" * 100)
    # A file vanishing inside a snapshot dir is covered by the walker's own
    # test (test_disk_usage.py::test_walker_tolerates_entries_vanishing).
    racing_entry = root / "gone-file.db"
    racing_entry.write_bytes(b"x" * 10)
    original_is_file = Path.is_file

    def racing_is_file(path: Path) -> bool:
        result = original_is_file(path)
        if path == racing_entry:
            path.unlink()  # deleted between the type check and the stat
        return result

    monkeypatch.setattr(Path, "is_file", racing_is_file)

    snapshots = operations_module._read_state_snapshots(root, hermes_home, now=time.time())

    assert snapshots["snapshot_count"] == 2
    assert snapshots["snapshot_total_bytes"] == 100
    assert snapshots["newest_snapshot_age_seconds"] is not None


def test_state_snapshots_directory_absent(hermes_home: Path, sample_db: Path):
    ops = _collect_ops(hermes_home).operations
    assert ops.snapshot_count == 0
    assert ops.snapshot_total_bytes == 0
    assert ops.newest_snapshot_age_seconds is None


def test_state_snapshots_symlinked_entries_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"q" * 9999)
    root = hermes_home / "state-snapshots"
    root.mkdir()
    (root / "state-linked.db").symlink_to(outside)
    ops = _collect_ops(hermes_home).operations
    assert ops.snapshot_count == 0
    assert ops.snapshot_total_bytes == 0


def test_state_snapshots_scan_is_bounded(hermes_home: Path, sample_db: Path):
    root = hermes_home / "state-snapshots"
    root.mkdir()
    for index in range(260):
        (root / f"state-{index:04d}.db").write_bytes(b"z")
    assert _collect_ops(hermes_home).operations.snapshot_count == 200


def test_state_snapshot_failure_is_its_own_source_and_keeps_operations(
    hermes_home: Path, sample_db: Path, monkeypatch: pytest.MonkeyPatch
):
    def boom(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise OSError("snapshot scan exploded")

    monkeypatch.setattr(collector_module, "_read_state_snapshots", boom)
    state = _collect_ops(hermes_home)
    assert "state_snapshots" in state.health.failed_sources
    assert state.operations.delegation_count == 3


def test_web_ui_build_stamp_read(hermes_home: Path, sample_web_ui_stamp: Path):
    ops = _collect_ops(hermes_home).operations
    assert ops.web_ui_build_hash == "314422207985"
    assert ops.web_ui_built_age_seconds is not None


def test_web_ui_build_stamp_absent(hermes_home: Path):
    ops = _collect_ops(hermes_home).operations
    assert ops.web_ui_build_hash == ""
    assert ops.web_ui_built_age_seconds is None


def test_web_ui_build_stamp_garbage_timestamp(hermes_home: Path):
    (hermes_home / "web-ui-build-stamp.json").write_text(
        json.dumps({"contentHash": "abcdef0123456789", "builtAt": "not-a-date"})
    )
    ops = _collect_ops(hermes_home).operations
    assert ops.web_ui_build_hash == "abcdef012345"
    assert ops.web_ui_built_age_seconds is None


def test_background_processes_from_spawn_ledger_carry_liveness(
    hermes_home: Path, sample_spawn_ledger: Path
):
    processes = _collect_ops(hermes_home, pid_exists=lambda pid: pid == 4242)
    by_purpose = {p.purpose: p for p in processes.background_processes}
    dashboard = by_purpose["dashboard"]
    assert dashboard.port == 9119
    assert dashboard.profile == "coding"
    assert dashboard.alive is True
    helper = by_purpose["mcp-helper"]
    assert helper.port == 0
    assert helper.profile == ""
    assert helper.alive is False


def test_background_processes_from_legacy_registry_carry_liveness(
    hermes_home: Path, sample_processes: Path
):
    processes = _collect_ops(hermes_home, pid_exists=lambda pid: pid == 4242)
    by_id = {p.session_id: p for p in processes.background_processes}
    assert by_id["proc_alpha"].alive is True
    assert by_id["proc_beta"].alive is False
    assert by_id["proc_alpha"].purpose == ""
    assert by_id["proc_alpha"].port == 0


def test_web_ui_build_stamp_naive_timestamp_is_treated_as_utc(hermes_home: Path):
    (hermes_home / "web-ui-build-stamp.json").write_text(
        json.dumps({"contentHash": "0123456789abcdef", "builtAt": "2026-09-07T14:08:09"})
    )
    ops = _collect_ops(hermes_home).operations
    assert ops.web_ui_built_age_seconds is not None
    assert ops.web_ui_built_age_seconds > 0


def test_delegation_live_log_symlinked_file_is_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside.log"
    outside.write_text("nope\n")
    run_dir = hermes_home / "cache" / "delegation" / "live" / "deleg_a"
    run_dir.mkdir(parents=True)
    (run_dir / "task-0.log").symlink_to(outside)
    assert _collect_ops(hermes_home).operations.delegation_live_log_count == 0


def _write_blocked_scripts(home: Path, names_to_age: dict[str, float]) -> Path:
    root = home / "cache" / "blocked-scripts"
    root.mkdir(parents=True, exist_ok=True)
    for name, age in names_to_age.items():
        path = root / name
        path.write_text("#!/bin/sh\nrm -rf /  # secret payload\n")
        os.utime(path, (_FIXED_NOW - age, _FIXED_NOW - age))
    return root


def test_blocked_scripts_counted_with_newest_names(hermes_home: Path, sample_db: Path):
    _write_blocked_scripts(
        hermes_home,
        {
            "blocked-1788689099-90533172.sh": 7200.0,
            "blocked-1788794341-ed4ffaed.sh": 600.0,
            "blocked-1788794977-dcea0931.sh": 60.0,
            "blocked-old.sh": 90000.0,
        },
    )

    ops = _collect_ops(hermes_home).operations

    assert ops.blocked_script_count == 4
    assert ops.newest_blocked_script_age_seconds == 60.0
    assert ops.blocked_script_names == [
        "blocked-1788794977-dcea0931.sh",
        "blocked-1788794341-ed4ffaed.sh",
        "blocked-1788689099-90533172.sh",
    ]


def test_blocked_scripts_never_read_file_contents(hermes_home: Path, sample_db: Path):
    _write_blocked_scripts(hermes_home, {"blocked-a.sh": 10.0})

    payload = json.dumps(_collect_ops(hermes_home).operations.model_dump(mode="json"))

    assert "secret payload" not in payload
    assert "rm -rf" not in payload


def test_blocked_scripts_names_are_sanitized_and_capped(hermes_home: Path, sample_db: Path):
    _write_blocked_scripts(hermes_home, {"[bold]blocked-" + "x" * 60 + ".sh": 5.0})

    names = _collect_ops(hermes_home).operations.blocked_script_names

    assert len(names[0]) <= 40
    assert "\x1b" not in names[0]


def test_blocked_scripts_absent_directory_is_zero(hermes_home: Path, sample_db: Path):
    ops = _collect_ops(hermes_home).operations

    assert ops.blocked_script_count == 0
    assert ops.newest_blocked_script_age_seconds is None
    assert ops.blocked_script_names == []


def test_blocked_scripts_age_is_clamped_at_zero(hermes_home: Path, sample_db: Path):
    _write_blocked_scripts(hermes_home, {"blocked-future.sh": -600.0})

    assert _collect_ops(hermes_home).operations.newest_blocked_script_age_seconds == 0.0


def test_blocked_scripts_scan_is_bounded(hermes_home: Path, sample_db: Path):
    _write_blocked_scripts(hermes_home, {f"blocked-{i:04d}.sh": float(i) for i in range(260)})

    assert _collect_ops(hermes_home).operations.blocked_script_count == 200


def test_blocked_scripts_scan_cap_applies_before_sort(
    hermes_home: Path, sample_db: Path, monkeypatch: pytest.MonkeyPatch
):
    _write_blocked_scripts(hermes_home, {f"blocked-{i:04d}.sh": float(i) for i in range(260)})

    sorted_sizes: list[int] = []
    real_sorted = sorted

    def _spy_sorted(iterable, *args: object, **kwargs: object) -> list:
        items = list(iterable)
        sorted_sizes.append(len(items))
        return real_sorted(items, *args, **kwargs)

    monkeypatch.setattr(collector_module, "sorted", _spy_sorted, raising=False)

    ops = _collect_ops(hermes_home).operations

    assert ops.blocked_script_count == 200
    assert sorted_sizes
    assert max(sorted_sizes) <= 200


def test_blocked_scripts_symlinked_entries_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside.sh"
    outside.write_text("nope\n")
    root = hermes_home / "cache" / "blocked-scripts"
    root.mkdir(parents=True)
    (root / "blocked-linked.sh").symlink_to(outside)

    assert _collect_ops(hermes_home).operations.blocked_script_count == 0


@_skip_if_root
def test_blocked_scripts_unreadable_dir_keeps_last_good_and_names_source(
    hermes_home: Path, sample_db: Path
):
    root = _write_blocked_scripts(hermes_home, {"blocked-a.sh": 30.0})
    c = Collector(hermes_home, clock=_fixed_clock)
    try:
        first = c.collect()
        assert first.operations.blocked_script_count == 1

        os.chmod(root, 0o000)
        if not _unreadable(root / "blocked-a.sh"):
            pytest.skip("filesystem ignores directory permissions")
        second = c.collect()
    finally:
        os.chmod(root, 0o755)
        c.close()

    assert "blocked_scripts" in second.health.failed_sources
    assert second.operations.blocked_script_count == 1
    assert second.operations.blocked_script_names == ["blocked-a.sh"]
    assert second.operations.delegation_count == 3


def test_oversized_goal_json_is_refused(hermes_home: Path):
    """Goal records share the delegation JSON cap instead of decoding unbounded."""
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn)
    create_state_meta_table(
        conn,
        {
            "goal:sess-small": json.dumps({"goal": "ship it", "status": "active"}),
            "goal:sess-huge": json.dumps({"goal": "x" * 70_000, "status": "active"}),
        },
    )
    conn.commit()
    conn.close()

    ops = _collect_ops(hermes_home).operations

    assert [goal.session_id for goal in ops.goals] == ["sess-small"]
    assert ops.goal_count == 1


def test_goal_json_under_the_cap_is_decoded(hermes_home: Path):
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn)
    create_state_meta_table(
        conn,
        {"goal:sess-a": json.dumps({"goal": "ship it", "notes": "n" * 8000, "status": "active"})},
    )
    conn.commit()
    conn.close()

    ops = _collect_ops(hermes_home).operations

    assert [goal.goal for goal in ops.goals] == ["ship it"]


def test_state_db_wal_snapshot_is_shared_and_reused_until_change(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """All state.db consumers share one private copy per source generation."""
    db_path = hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    create_state_db_tables(conn)
    create_state_meta_table(conn, {"goal:sess-a": json.dumps({"goal": "g", "status": "active"})})
    conn.commit()

    snapshots: list[Path] = []
    original = db_module.snapshot_wal_database

    def counting(target: Path, **kwargs):
        snapshots.append(Path(target))
        return original(target, **kwargs)

    monkeypatch.setattr(db_module, "snapshot_wal_database", counting)
    monkeypatch.setattr(sqlite_util_module, "snapshot_wal_database", counting)

    c = Collector(hermes_home)
    try:
        assert c.collect().operations.goal_count == 1
        assert snapshots == [db_path]
        c.collect()
        assert snapshots == [db_path]

        conn.execute(
            "INSERT INTO state_meta VALUES (?, ?)",
            ("goal:sess-b", json.dumps({"goal": "g2", "status": "active"})),
        )
        conn.commit()
        assert c.collect().operations.goal_count == 2
    finally:
        c.close()
        conn.close()

    assert snapshots == [db_path, db_path]


def test_corrupt_state_db_keeps_last_good_operations_rows(hermes_home: Path, sample_db: Path):
    """The shared readout raises; every state.db-backed source falls back."""
    c = Collector(hermes_home)
    try:
        first = c.collect()
        assert first.operations.delegation_count > 0

        sample_db.write_bytes(b"not a sqlite database")
        second = c.collect()
    finally:
        c.close()

    assert second.operations.delegations == first.operations.delegations
    assert second.operations.delegation_count == first.operations.delegation_count
    assert "operations" in second.health.failed_sources


def test_symlinked_build_stamps_outside_home_read_as_absent(hermes_home: Path, tmp_path: Path):
    outside_desktop = tmp_path / "desktop-build-stamp.json"
    outside_desktop.write_text(json.dumps({"version": "9.9.9"}))
    outside_web = tmp_path / "web-ui-build-stamp.json"
    outside_web.write_text(json.dumps({"contentHash": "deadbeefcafe", "builtAt": "2026-01-01Z"}))
    (hermes_home / "desktop-build-stamp.json").symlink_to(outside_desktop)
    (hermes_home / "web-ui-build-stamp.json").symlink_to(outside_web)

    state = _collect_ops(hermes_home)

    assert state.operations.desktop_build_stamp == ""
    assert state.operations.web_ui_build_hash == ""
    assert state.operations.web_ui_built_age_seconds is None
    assert "operations" not in state.health.failed_sources


def test_delegation_rows_read_error_fails_source_and_keeps_last_good(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failing async_delegations read is a source failure, not an empty list."""
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn)
    create_async_delegations_table(conn)
    insert_delegation(conn, "deleg_keep")
    conn.commit()
    conn.close()

    c = Collector(hermes_home, clock=_fixed_clock)
    try:
        first = c.collect()
        assert [d.delegation_id for d in first.operations.delegations] == ["deleg_keep"]
        assert "operations" not in first.health.failed_sources

        real_query_rows = operations_module._query_rows

        def flaky_query_rows(conn, sql, *args):
            if "FROM async_delegations ORDER BY" in sql:
                raise sqlite3.OperationalError("simulated delegation read failure")
            return real_query_rows(conn, sql, *args)

        # The state.db readout is cached by mtime; bump it to force a re-read.
        bumped = (hermes_home / "state.db").stat().st_mtime + 10
        os.utime(hermes_home / "state.db", (bumped, bumped))

        monkeypatch.setattr(operations_module, "_query_rows", flaky_query_rows)
        second = c.collect()
        assert "operations" in second.health.failed_sources
        assert second.operations == first.operations

        monkeypatch.setattr(operations_module, "_query_rows", real_query_rows)
        bumped = (hermes_home / "state.db").stat().st_mtime + 10
        os.utime(hermes_home / "state.db", (bumped, bumped))
        third = c.collect()
        assert "operations" not in third.health.failed_sources
        assert [d.delegation_id for d in third.operations.delegations] == ["deleg_keep"]
    finally:
        c.close()


def test_state_meta_read_error_fails_source_and_keeps_last_good(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failing state_meta maintenance read is a source failure, not empty meta."""
    conn = _open_state_db(hermes_home)
    create_state_db_tables(conn)
    create_state_meta_table(conn, {"db_file_generation": "3"})
    conn.commit()
    conn.close()

    c = Collector(hermes_home, clock=_fixed_clock)
    try:
        first = c.collect()
        assert first.operations.state_db_file_generation == "3"
        assert "operations" not in first.health.failed_sources

        real_query_rows = operations_module._query_rows

        def flaky_query_rows(conn, sql, *args):
            if "FROM state_meta WHERE key IN" in sql:
                raise sqlite3.OperationalError("simulated state_meta read failure")
            return real_query_rows(conn, sql, *args)

        # The state.db readout is cached by mtime; bump it to force a re-read.
        bumped = (hermes_home / "state.db").stat().st_mtime + 10
        os.utime(hermes_home / "state.db", (bumped, bumped))

        monkeypatch.setattr(operations_module, "_query_rows", flaky_query_rows)
        second = c.collect()
        assert "operations" in second.health.failed_sources
        assert second.operations == first.operations

        monkeypatch.setattr(operations_module, "_query_rows", real_query_rows)
        bumped = (hermes_home / "state.db").stat().st_mtime + 10
        os.utime(hermes_home / "state.db", (bumped, bumped))
        third = c.collect()
        assert "operations" not in third.health.failed_sources
        assert third.operations.state_db_file_generation == "3"
    finally:
        c.close()


def test_schema_version_introspection_error_propagates():
    """A PRAGMA failure on a present schema_version table must not read as 0."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        conn.set_authorizer(
            lambda action, *_: (
                sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_PRAGMA else sqlite3.SQLITE_OK
            )
        )
        with pytest.raises(sqlite3.DatabaseError):
            operations_module._read_schema_version(conn)
    finally:
        conn.close()


def test_schema_version_absent_table_reads_zero():
    """A genuinely absent schema_version table legitimately reports 0."""
    conn = sqlite3.connect(":memory:")
    try:
        assert operations_module._read_schema_version(conn) == 0
    finally:
        conn.close()


def test_project_summaries_read_error_fails_source_and_keeps_last_good(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failing projects read is a source failure, not an empty project list."""
    conn = sqlite3.connect(str(hermes_home / "projects.db"))
    create_projects_db_tables(conn)
    conn.execute(
        """
        INSERT INTO projects VALUES (
            'p1', 'hermesd', 'hermesd', '', '', '', 'board-a', '/repo/hermesd',
            '2026-07-10T00:00:00Z', 0
        )
        """
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    try:
        first = c.collect()
        assert [p.slug for p in first.operations.projects] == ["hermesd"]
        assert "operations" not in first.health.failed_sources

        real_query_rows = operations_module._query_rows

        def flaky_query_rows(conn, sql, *args):
            if "FROM projects ORDER BY" in sql:
                raise sqlite3.OperationalError("simulated projects read failure")
            return real_query_rows(conn, sql, *args)

        monkeypatch.setattr(operations_module, "_query_rows", flaky_query_rows)
        second = c.collect()
        assert "operations" in second.health.failed_sources
        assert second.operations == first.operations

        monkeypatch.setattr(operations_module, "_query_rows", real_query_rows)
        third = c.collect()
        assert "operations" not in third.health.failed_sources
        assert [p.slug for p in third.operations.projects] == ["hermesd"]
    finally:
        c.close()


def test_discovered_repos_read_error_fails_source_and_keeps_last_good(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failing discovered_repos read is a source failure, not an empty list."""
    conn = sqlite3.connect(str(hermes_home / "projects.db"))
    create_projects_db_tables(conn)
    conn.execute(
        "INSERT INTO discovered_repos VALUES ('/repo/hermesd', 'hermesd', '2026-07-12T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home)
    try:
        first = c.collect()
        assert [r.root for r in first.operations.discovered_repos] == ["/repo/hermesd"]
        assert "operations" not in first.health.failed_sources

        real_query_rows = operations_module._query_rows

        def flaky_query_rows(conn, sql, *args):
            if "FROM discovered_repos" in sql:
                raise sqlite3.OperationalError("simulated discovered_repos read failure")
            return real_query_rows(conn, sql, *args)

        monkeypatch.setattr(operations_module, "_query_rows", flaky_query_rows)
        second = c.collect()
        assert "operations" in second.health.failed_sources
        assert second.operations == first.operations

        monkeypatch.setattr(operations_module, "_query_rows", real_query_rows)
        third = c.collect()
        assert "operations" not in third.health.failed_sources
        assert [r.root for r in third.operations.discovered_repos] == ["/repo/hermesd"]
    finally:
        c.close()


# --- live delegation manifests (item 12) ------------------------------------


def _write_live_delegation(
    live: Path,
    delegation_id: str,
    manifest: dict[str, object],
    *,
    logs: dict[str, str] | None = None,
) -> Path:
    run_dir = live / delegation_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps(manifest))
    for name, content in (logs or {}).items():
        (run_dir / name).write_text(content)
    return run_dir


def _sample_manifest(**overrides: object) -> dict[str, object]:
    manifest: dict[str, object] = {
        "delegation_id": "deleg_live01",
        "started": "2026-07-10 10:00:00",
        "task_count": 2,
        "model": "Hermes-4.5",
        "provider": "nous",
        "tasks": [
            {"index": 0, "goal": "crawl the docs", "status": "completed", "log": "x"},
            {
                "index": 1,
                "goal": "summarize",
                "status": "max_iterations",
                "exit_reason": "max_iterations",
                "log": "y",
            },
        ],
    }
    manifest.update(overrides)
    return manifest


def test_delegation_live_manifests_are_parsed(hermes_home: Path, sample_db: Path):
    live = hermes_home / "cache" / "delegation" / "live"
    _write_live_delegation(
        live,
        "deleg_live01",
        _sample_manifest(),
        logs={"task-0.log": "line one\n", "task-1.log": "12:00:00 assistant | working\n"},
    )
    c = Collector(hermes_home, clock=_fixed_clock)
    try:
        state = c.collect()
    finally:
        c.close()
    ops = state.operations

    assert "delegation_live" not in state.health.failed_sources
    assert ops.delegation_live_manifest_count == 1
    assert len(ops.delegation_live_manifests) == 1
    manifest = ops.delegation_live_manifests[0]
    assert manifest.delegation_id == "deleg_live01"
    assert manifest.model == "Hermes-4.5"
    assert manifest.provider == "nous"
    assert manifest.task_count == 2
    assert manifest.manifest_present is True
    assert manifest.started == "2026-07-10 10:00:00"
    assert manifest.dir_age_seconds is not None
    assert [task.status for task in manifest.tasks] == ["completed", "max_iterations"]
    assert manifest.tasks[1].exit_reason == "max_iterations"
    assert manifest.running_task_count == 0
    # The task-0 tail was read; the manifest's opaque "log" path is not carried.
    assert manifest.tasks[0].log_name == "task-0.log"
    assert manifest.tasks[0].log_tail == ["line one"]
    assert manifest.tasks[1].log_name == "task-1.log"
    assert manifest.tasks[1].log_tail == ["12:00:00 assistant | working"]


def test_delegation_live_manifest_absent_dirs_and_files_are_healthy(
    hermes_home: Path, sample_db: Path
):
    live = hermes_home / "cache" / "delegation" / "live"
    live.mkdir(parents=True)
    (live / "deleg_nomanifest").mkdir()  # dir without a manifest: not counted

    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_live_manifest_count == 0
    assert ops.delegation_live_manifests == []


def test_delegation_live_manifest_junk_json_is_healthy(hermes_home: Path, sample_db: Path):
    """A torn manifest still marks a live delegation dir (presence count) but
    yields no card; it must never fail the source."""
    live = hermes_home / "cache" / "delegation" / "live"
    run_dir = live / "deleg_junk"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text("{not json")

    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_live_manifest_count == 1
    assert ops.delegation_live_manifests == []


def test_delegation_live_manifest_dir_absent_is_healthy(hermes_home: Path, sample_db: Path):
    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_live_manifest_count == 0
    assert ops.delegation_live_manifests == []


@pytest.fixture
def recursion_error_json(monkeypatch: pytest.MonkeyPatch) -> str:
    """JSON marker whose decode simulates a platform recursion refusal."""
    marker = "__json_recursion_error__"
    real_loads = json.loads

    def loads(value, *args, **kwargs):
        if isinstance(value, str) and marker in value:
            raise RecursionError("simulated JSON nesting limit")
        return real_loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)
    return marker


def test_delegation_live_manifest_json_recursion_error_is_healthy(
    hermes_home: Path, sample_db: Path, recursion_error_json: str
):
    """A decoder recursion refusal is junk, not a broken source."""
    live = hermes_home / "cache" / "delegation" / "live"
    run_dir = live / "deleg_nested"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(f'{{"tasks": "{recursion_error_json}"}}')

    state = _collect_ops(hermes_home)
    assert "delegation_live" not in state.health.failed_sources
    assert state.operations.delegation_live_manifest_count == 1
    assert state.operations.delegation_live_manifests == []


def test_delegation_live_log_tail_is_redacted_and_clipped(hermes_home: Path, sample_db: Path):
    live = hermes_home / "cache" / "delegation" / "live"
    tail = "\n".join(f"12:00:0{i} assistant | line {i}" for i in range(6))
    _write_live_delegation(
        live,
        "deleg_secret",
        _sample_manifest(delegation_id="deleg_secret"),
        logs={
            "task-0.log": (
                tail + "\n"
                "12:00:06 assistant | export API_TOKEN=sk-super-secret-123\n"
                "12:09:99 assistant | [bold]styled[/bold] output\n"
            )
        },
    )
    ops = _collect_ops(hermes_home).operations
    manifest = ops.delegation_live_manifests[0]
    task = manifest.tasks[0]
    joined = "\n".join(task.log_tail)
    assert "sk-super-secret-123" not in joined
    assert "REDACTED" in joined
    # Only the newest lines survive the cap.
    assert len(task.log_tail) <= 4
    assert "line 5" in joined
    assert "line 0" not in joined


def test_delegation_live_manifest_symlinked_run_dir_is_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside-live"
    outside.mkdir()
    manifest_path = outside / "manifest.json"
    manifest_path.write_text(json.dumps(_sample_manifest()))
    live = hermes_home / "cache" / "delegation" / "live"
    live.mkdir(parents=True)
    (live / "deleg_evil").symlink_to(outside, target_is_directory=True)

    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_live_manifest_count == 0
    assert ops.delegation_live_manifests == []


def test_delegation_live_manifest_scan_is_bounded(hermes_home: Path, sample_db: Path):
    live = hermes_home / "cache" / "delegation" / "live"
    live.mkdir(parents=True)
    for index in range(30):
        _write_live_delegation(live, f"deleg_{index:02d}", _sample_manifest())
    ops = _collect_ops(hermes_home).operations
    # Newest manifests first, and the rendered list is capped below the count.
    assert ops.delegation_live_manifest_count == 30
    assert len(ops.delegation_live_manifests) == 5
    assert {m.delegation_id for m in ops.delegation_live_manifests} <= {
        f"deleg_{index:02d}" for index in range(30)
    }


def test_delegation_live_counts_older_unparsed_manifests_without_tailing_hidden_cards(
    hermes_home: Path, sample_db: Path
):
    live = hermes_home / "cache" / "delegation" / "live"
    for index in range(6):
        run_dir = _write_live_delegation(
            live,
            f"deleg_valid_{index}",
            _sample_manifest(tasks=[{"index": 0, "status": "completed"}]),
            logs={"task-0.log": "done\n"},
        )
        stamp = _FIXED_NOW - index
        os.utime(run_dir, (stamp, stamp))
    for index in range(2):
        run_dir = live / f"deleg_junk_{index}"
        run_dir.mkdir()
        (run_dir / "manifest.json").write_text("{not json")
        stamp = _FIXED_NOW - 100 - index
        os.utime(run_dir, (stamp, stamp))

    tailed: list[Path] = []

    def counting_tail(path: Path, home: Path) -> list[str]:
        tailed.append(path)
        return operations_module._live_log_tail(path, home)

    state = _collect_ops(hermes_home, live_log_tail=counting_tail)
    ops = state.operations

    assert ops.delegation_live_manifest_count == 8
    assert len(ops.delegation_live_manifests) == operations_module._MAX_LIVE_MANIFESTS
    assert ops.delegation_live_unparsed_count == 2
    assert len(tailed) == operations_module._MAX_LIVE_MANIFESTS


def test_delegation_live_manifest_task_list_is_capped(hermes_home: Path, sample_db: Path):
    live = hermes_home / "cache" / "delegation" / "live"
    tasks = [{"index": index, "goal": f"g{index}", "status": "running"} for index in range(12)]
    _write_live_delegation(live, "deleg_many", _sample_manifest(task_count=12, tasks=tasks))
    ops = _collect_ops(hermes_home).operations
    manifest = ops.delegation_live_manifests[0]
    assert manifest.task_count == 12
    assert len(manifest.tasks) < 12
    assert manifest.running_task_count == 12  # counted over every entry, not the cap


def test_live_manifest_task_count_derives_from_the_entries(hermes_home: Path, sample_db: Path):
    """The card's own count is the list it holds, not the file's self-report.

    ``_truncation_label(shown, total)`` renders "showing 8 of 3" when the two
    disagree, and upstream always writes ``task_count: len(task_list)``
    (``tools/delegation_live_log.py:261``), so only a torn or doctored manifest
    can differ — in which case the list is the trustworthy half.
    """
    live = hermes_home / "cache" / "delegation" / "live"
    tasks = [{"index": index, "goal": f"g{index}", "status": "running"} for index in range(4)]
    _write_live_delegation(live, "deleg_lying", _sample_manifest(task_count=3, tasks=tasks))

    manifest = _collect_ops(hermes_home).operations.delegation_live_manifests[0]

    assert manifest.task_count == 4


def test_delegation_live_manifest_tails_only_the_displayed_tasks(
    hermes_home: Path, sample_db: Path
):
    """Log tails are read for the displayed slice only; counts still cover all."""
    live = hermes_home / "cache" / "delegation" / "live"
    cap = operations_module._MAX_LIVE_TASKS
    total = cap + 4
    tasks = [
        {
            "index": index,
            "goal": f"g{index}",
            # Every task past the display cut is running, so a running count
            # taken from the slice alone would read 0.
            "status": "completed" if index < cap else "running",
        }
        for index in range(total)
    ]
    _write_live_delegation(
        live,
        "deleg_many_tasks",
        _sample_manifest(task_count=total, tasks=tasks),
        logs={f"task-{index}.log": f"log line {index}\n" for index in range(total)},
    )

    calls: list[Path] = []
    real_tail = operations_module._live_log_tail

    def counting_tail(path: Path, home: Path) -> list[str]:
        calls.append(path)
        return real_tail(path, home)

    # Injected through the collector rather than patched onto the module: the
    # property is a read *count*, which no fixture can observe from outside.
    c = Collector(hermes_home, clock=_fixed_clock, live_log_tail=counting_tail)
    try:
        ops = c.collect().operations
    finally:
        c.close()
    card = ops.delegation_live_manifests[0]

    assert len(calls) == cap
    assert len(card.tasks) == cap
    assert [task.status for task in card.tasks] == ["completed"] * cap
    assert card.tasks_truncated is True
    assert card.task_count == total
    assert card.running_task_count == total - cap


def test_delegation_live_task_goal_is_redacted(hermes_home: Path, sample_db: Path):
    """The goal sits beside an already-redacted tail but is free text of its
    own, and it reaches --snapshot-format json."""
    live = hermes_home / "cache" / "delegation" / "live"
    _write_live_delegation(
        live,
        "deleg_goal_secret",
        _sample_manifest(
            delegation_id="deleg_goal_secret",
            task_count=1,
            tasks=[
                {
                    "index": 0,
                    "goal": "deploy with token=sk-live-abc123",
                    "status": "running",
                }
            ],
        ),
    )

    state = _collect_ops(hermes_home)
    assert "sk-live-abc123" not in json.dumps(state.model_dump(mode="json"))
    goal = state.operations.delegation_live_manifests[0].tasks[0].goal
    assert "[REDACTED]" in goal
    assert goal.startswith("deploy with token=")


# --- process completion receipts (item 13) -----------------------------------


def _write_receipt(home: Path, name: str, record: dict[str, object]) -> Path:
    receipts_dir = home / "logs" / "process-results"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    path = receipts_dir / name
    path.write_text(json.dumps(record))
    return path


def _receipt_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "id": "proc_abc123",
        "command": "curl -H 'Authorization: Bearer sk-live-token-9' https://api.example.dev",
        "exit_code": 2,
        "completion_reason": "exited",
        "termination_source": "",
        "started_at": time.time() - 300,
        "output": "building...\nAUTH Bearer sk-super-secret-77\ndone, exit 2\n",
    }
    record.update(overrides)
    return record


def test_process_receipts_are_parsed_and_redacted(hermes_home: Path, sample_db: Path):
    _write_receipt(hermes_home, "proc_abc123.json", _receipt_record())
    _write_receipt(
        hermes_home,
        "proc_def456.json",
        _receipt_record(id="proc_def456", exit_code=0, completion_reason="completed"),
    )

    c = Collector(hermes_home, clock=_fixed_clock)
    try:
        state = c.collect()
    finally:
        c.close()

    assert "process_receipts" not in state.health.failed_sources
    receipts = state.operations.process_receipts
    assert receipts.dir_present is True
    assert receipts.receipt_count == 2
    assert receipts.newest_receipt_age_seconds is not None
    assert receipts.receipts_truncated is False
    by_id = {r.process_id: r for r in receipts.receipts}
    abc = by_id["proc_abc123"]
    assert abc.exit_code == 2
    assert abc.completion_reason == "exited"
    assert abc.started_age_seconds is not None and abc.started_age_seconds > 0
    tail = abc.output_tail
    assert "sk-super-secret-77" not in tail
    assert "REDACTED" in tail
    assert "sk-live-token-9" not in abc.command
    assert "REDACTED" in abc.command


def test_process_receipt_redacts_before_slicing_the_tail(hermes_home: Path, sample_db: Path):
    """Slicing first can cut a credential's prefix off and leave the token raw.

    ``output`` is remote-controlled log text: with the tail taken before
    redaction, a token whose ``Bearer ``/``key=`` marker falls outside the cap
    keeps 400 raw characters, because the redactor has nothing left to key on.
    """
    _write_receipt(
        hermes_home,
        "proc_tail.json",
        _receipt_record(output="build log line\nBearer " + "T" * 900),
    )

    receipt = _collect_ops(hermes_home).operations.process_receipts.receipts[0]

    assert "TTTT" not in receipt.output_tail
    assert "[REDACTED]" in receipt.output_tail
    assert len(receipt.output_tail) <= 400


def test_process_receipts_newest_first_and_truncation_flag(hermes_home: Path, sample_db: Path):
    for index in range(11):
        path = _write_receipt(
            hermes_home,
            f"proc_{index:02d}.json",
            _receipt_record(id=f"proc_{index:02d}"),
        )
        stamp = time.time() - (20 - index) * 60
        os.utime(path, (stamp, stamp))

    ops = _collect_ops(hermes_home).operations
    receipts = ops.process_receipts
    assert receipts.receipt_count == 11
    assert len(receipts.receipts) == 8
    assert receipts.receipts_truncated is True
    # Newest mtime first.
    assert receipts.receipts[0].process_id == "proc_10"
    assert receipts.receipts[-1].process_id == "proc_03"


def test_process_receipts_absent_dir_is_healthy(hermes_home: Path, sample_db: Path):
    ops = _collect_ops(hermes_home).operations
    receipts = ops.process_receipts
    assert receipts.dir_present is False
    assert receipts.receipt_count == 0
    assert receipts.receipts == []


def test_process_receipts_junk_and_oversized_are_counted_not_listed(
    hermes_home: Path, sample_db: Path
):
    receipts_dir = hermes_home / "logs" / "process-results"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / "proc_junk.json").write_text("{not json")
    oversized = receipts_dir / "proc_big.json"
    oversized.write_text(json.dumps({"id": "proc_big", "output": "x" * 300_000}))

    # A legitimately large receipt (upstream allows ~200 KiB of output) still parses.
    _write_receipt(
        hermes_home,
        "proc_mid.json",
        _receipt_record(id="proc_mid", output="y" * 100_000),
    )

    ops = _collect_ops(hermes_home).operations
    receipts = ops.process_receipts
    # Presence count includes unreadable/oversized files; only parseable ones list.
    assert receipts.receipt_count == 3
    assert [r.process_id for r in receipts.receipts] == ["proc_mid"]
    assert len(receipts.receipts[0].output_tail) <= 400


def test_process_receipts_json_recursion_error_is_healthy(
    hermes_home: Path, sample_db: Path, recursion_error_json: str
):
    """A refused receipt is counted, listed nowhere, and keeps the source healthy."""
    receipts_dir = hermes_home / "logs" / "process-results"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / "proc_nested.json").write_text(f'{{"output": "{recursion_error_json}"}}')

    state = _collect_ops(hermes_home)
    assert "process_receipts" not in state.health.failed_sources
    assert state.operations.process_receipts.receipt_count == 1
    assert state.operations.process_receipts.receipts == []


def test_json_decode_helpers_treat_recursion_error_as_junk(
    tmp_path: Path, recursion_error_json: str
):
    """The recursion guard covers a DB JSON column and an MoA trace line."""
    assert operations_module._json_list_count(f'["{recursion_error_json}"]') == 0
    trace = tmp_path / "trace.jsonl"
    trace.write_text(f'{{"event": "x", "payload": "{recursion_error_json}"}}\n')
    assert operations_module._moa_latest_record_summary(trace, 64_000) == ("", [])


def test_process_receipts_symlinked_dir_reads_as_absent(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside-receipts"
    outside.mkdir()
    _write_receipt(outside, "proc_out.json", _receipt_record(id="proc_out"))
    receipts_dir = hermes_home / "logs" / "process-results"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    try:
        (receipts_dir / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are not supported here")

    ops = _collect_ops(hermes_home).operations
    assert ops.process_receipts.dir_present is True  # the real dir exists
    assert ops.process_receipts.receipt_count == 0  # symlinked children are skipped
    assert ops.process_receipts.receipts == []


# --- checkpoint prune marker (item 22) + corrupt ledger marker (item 24) -----


def test_checkpoint_prune_marker_age_and_overdue_threshold(hermes_home: Path, sample_db: Path):
    """A marker older than 48h (2x the 24h interval) flags overdue.

    Marker content is a bare epoch written by ``maybe_auto_prune_checkpoints``
    (``tools/checkpoint_manager.py:1106-1116``).
    """
    checkpoints = hermes_home / "checkpoints"
    checkpoints.mkdir(parents=True)
    marker = checkpoints / ".last_prune"

    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_marker_present is False
    assert ops.checkpoint_prune_marker_age_seconds is None
    assert ops.checkpoint_prune_overdue is False

    marker.write_text(str(_FIXED_NOW - 3600))
    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_marker_present is True
    assert ops.checkpoint_prune_marker_age_seconds == pytest.approx(3600)
    assert ops.checkpoint_prune_overdue is False

    marker.write_text(str(_FIXED_NOW - 50 * 3600))
    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_marker_age_seconds == pytest.approx(50 * 3600)
    assert ops.checkpoint_prune_overdue is True


def test_checkpoint_prune_marker_junk_content_falls_back_to_mtime(
    hermes_home: Path, sample_db: Path
):
    """Upstream treats a corrupt marker as "no prior run"; hermesd falls back to
    the file mtime so an unreadable stamp still shows staleness."""
    marker = hermes_home / "checkpoints" / ".last_prune"
    marker.parent.mkdir(parents=True)
    marker.write_text("not-a-number")
    stamp = _FIXED_NOW - 60 * 3600
    os.utime(marker, (stamp, stamp))

    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_marker_present is True
    assert ops.checkpoint_prune_marker_age_seconds == pytest.approx(60 * 3600)
    assert ops.checkpoint_prune_overdue is True


def test_spawn_ledger_corrupt_marker_presence_and_age(hermes_home: Path, sample_db: Path):
    """The parking bay is created by ``_read_ledger_or_quarantine``
    (``hermes_cli/process_identity.py:160-171``) next to the ROOT ledger."""
    ops = _collect_ops(hermes_home).operations
    assert ops.spawn_ledger_corrupt_present is False
    assert ops.spawn_ledger_corrupt_age_seconds is None

    marker = hermes_home / "spawn-ledger.json.corrupt"
    marker.write_text("[{corrupt ledger contents")
    stamp = _FIXED_NOW - 7200
    os.utime(marker, (stamp, stamp))

    ops = _collect_ops(hermes_home).operations
    assert ops.spawn_ledger_corrupt_present is True
    assert ops.spawn_ledger_corrupt_age_seconds == pytest.approx(7200)


def test_spawn_ledger_corrupt_symlink_is_ignored(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside-corrupt.json"
    outside.write_text("nope")
    marker = hermes_home / "spawn-ledger.json.corrupt"
    marker.symlink_to(outside)

    ops = _collect_ops(hermes_home).operations
    assert ops.spawn_ledger_corrupt_present is False


def test_checkpoint_prune_interval_follows_the_configured_wrapper_cadence(
    hermes_home: Path, sample_db: Path
):
    """The overdue window follows ``checkpoints.min_interval_hours``.

    Upstream resolves the wrapper's cadence from config
    (``checkpoints.min_interval_hours``, ``hermes_cli/cli.py:1133``,
    ``gateway/run.py:3671``, default 24h), so a slower policy must not be
    reported as overdue — and a faster one must not hide a missed pass.
    """
    checkpoints = hermes_home / "checkpoints"
    checkpoints.mkdir(parents=True)
    (checkpoints / ".last_prune").write_text(str(_FIXED_NOW - 72 * 3600))

    # Default cadence: 72h is overdue.
    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_interval_seconds == pytest.approx(24 * 3600)
    assert ops.checkpoint_prune_overdue is True

    # A weekly policy: the same marker is not overdue.
    (hermes_home / "config.yaml").write_text("checkpoints:\n  min_interval_hours: 168\n")
    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_interval_seconds == pytest.approx(168 * 3600)
    assert ops.checkpoint_prune_overdue is False

    # A faster policy: an 8h cadence makes 17h overdue.
    (checkpoints / ".last_prune").write_text(str(_FIXED_NOW - 17 * 3600))
    (hermes_home / "config.yaml").write_text("checkpoints:\n  min_interval_hours: 8\n")
    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_interval_seconds == pytest.approx(8 * 3600)
    assert ops.checkpoint_prune_overdue is True


@pytest.mark.parametrize("value", ["junk", 0, -5, True, None])
def test_checkpoint_prune_interval_ignores_unusable_config_values(
    hermes_home: Path, sample_db: Path, value: object
):
    """Only a positive real number counts; anything else keeps the 24h default."""
    (hermes_home / "config.yaml").write_text(f"checkpoints:\n  min_interval_hours: {value!r}\n")
    ops = _collect_ops(hermes_home).operations
    assert ops.checkpoint_prune_interval_seconds == pytest.approx(24 * 3600)


@pytest.mark.parametrize(
    "yaml_value",
    [".nan", ".inf", "-.inf", "1.0e+308", str(10**400)],
)
def test_checkpoint_prune_interval_ignores_non_finite_values_when_rendering(
    hermes_home: Path, sample_db: Path, yaml_value: str
):
    marker = hermes_home / "checkpoints" / ".last_prune"
    marker.parent.mkdir(parents=True)
    marker.write_text(str(_FIXED_NOW - 3600))
    (hermes_home / "config.yaml").write_text(f"checkpoints:\n  min_interval_hours: {yaml_value}\n")

    state = _collect_ops(hermes_home)

    assert state.operations.checkpoint_prune_interval_seconds == pytest.approx(24 * 3600)
    text = render_to_str(render_panel(12, state, Theme(), detail=True), width=200, no_color=True)
    assert "Checkpoint Prune" in text
    assert "interval 1d" in text


def test_process_receipts_symlinked_root_reads_as_absent(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    """The receipts *directory itself* replaced by a symlink is not followed."""
    outside = tmp_path / "outside-results"
    outside.mkdir()
    _write_receipt(outside, "proc_out.json", _receipt_record(id="proc_out"))
    logs = hermes_home / "logs"
    logs.mkdir(exist_ok=True)
    try:
        (logs / "process-results").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are not supported here")

    ops = _collect_ops(hermes_home).operations

    assert ops.process_receipts.dir_present is False
    assert ops.process_receipts.receipt_count == 0


def test_delegation_live_manifest_reader_ignores_a_symlinked_live_root(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    """The manifest reader shares the count reader's escape guard."""
    outside = tmp_path / "live"
    run_dir = outside / "deleg_done"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps({"tasks": [{"index": 0, "status": "done"}]}))
    cache = hermes_home / "cache" / "delegation"
    cache.mkdir(parents=True)
    (cache / "live").symlink_to(outside, target_is_directory=True)

    ops = _collect_ops(hermes_home).operations

    assert ops.delegation_live_manifest_count == 0
    assert ops.delegation_live_manifests == []


def test_delegation_live_manifest_caps_are_literal(hermes_home: Path, sample_db: Path):
    """A 70 KiB manifest is counted but not parsed; a 300 KiB one is not counted.

    The parse cap is 64 KiB and the shared file cap 256 KiB; asserting both with
    literal sizes keeps a widened cap from passing unnoticed.
    """
    live = hermes_home / "cache" / "delegation" / "live"
    big = live / "deleg_big"
    big.mkdir(parents=True)
    payload = {"tasks": [{"index": 0, "status": "done"}]}
    filler = {"index": 0, "status": "done", "goal": "x" * 900}
    while True:
        payload["tasks"].append(dict(filler))
        encoded = json.dumps(payload)
        if len(encoded) > 70 * 1024:
            break
    (big / "manifest.json").write_text(encoded)

    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_live_manifest_count == 1
    assert ops.delegation_live_manifests == []
    # The counted-but-unreadable manifest is reported, not silently dropped.
    assert ops.delegation_live_unparsed_count == 1

    huge = live / "deleg_huge"
    huge.mkdir()
    (huge / "manifest.json").write_text(json.dumps({"tasks": []}) + " " * (300 * 1024))
    ops = _collect_ops(hermes_home).operations
    assert ops.delegation_live_manifest_count == 1  # only the 70 KiB one qualifies
    assert ops.delegation_live_manifests == []
    assert ops.delegation_live_unparsed_count == 1


def test_live_manifest_counted_but_unparsed_is_explained(hermes_home: Path, sample_db: Path):
    """A counted manifest with no card must be explained, not just omitted.

    The scan counts every run dir holding a capped ``manifest.json`` while the
    card parser refuses anything past 64 KiB, so a home whose only manifest is
    oversized renders nothing at all — the count survived only in the JSON
    snapshot, and in a mixed home the "showing N of M — newest first" label
    blamed ordering instead of the parse cap.
    """
    live = hermes_home / "cache" / "delegation" / "live"
    big = live / "deleg_oversized"
    big.mkdir(parents=True)
    (big / "manifest.json").write_text("{not json" + " " * (70 * 1024))

    c = Collector(hermes_home, clock=_fixed_clock)
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.operations.delegation_live_manifest_count == 1
    text = render_to_str(render_panel(12, state, Theme(), detail=True), width=200, no_color=True)
    assert "1 manifest" in text
    assert "too large" in text


def test_corrupt_ledger_marker_never_reads_the_parked_bytes(hermes_home: Path, sample_db: Path):
    """The parking bay is stat'd for its mtime; its contents are corrupt bytes.

    The file is made unreadable, which is the strongest available fixture: the
    row is still reported with its age, so the bytes were never opened — a read
    would have failed on the permission bits (and the byte count is never
    surfaced either way).
    """
    path = hermes_home / "spawn-ledger.json.corrupt"
    path.write_text("SECRET-PARKED-BYTES")
    path.chmod(0o000)

    try:
        ops = _collect_ops(hermes_home).operations
    finally:
        path.chmod(0o600)

    assert ops.spawn_ledger_corrupt_present is True
    assert ops.spawn_ledger_corrupt_age_seconds is not None


def test_curator_paused_flag_is_read_strictly(hermes_home: Path):
    """``.curator_state`` is machine-written: a stringified flag is not truth.

    Upstream stores ``"paused": bool(paused)`` (``agent/curator.py:44,65``), so
    ``bool("false")`` would report the scheduler as paused. The paired
    ``projects.archived`` read is INTEGER-affinity safe — SQLite converts a TEXT
    ``'0'`` on insert — and is asserted here as the reason it is left alone.
    """
    db_path = hermes_home / "projects.db"
    conn = sqlite3.connect(str(db_path))
    create_projects_db_tables(conn)
    conn.execute(
        "INSERT INTO projects VALUES ('p1','live','live','','','','main','/repo/live',"
        "'2026-07-10T00:00:00Z','0')"
    )
    conn.commit()
    conn.close()
    skills = hermes_home / "skills"
    skills.mkdir(exist_ok=True)
    (skills / ".curator_state").write_text(json.dumps({"paused": "false", "run_count": 2}))

    state = _collect_ops(hermes_home)

    assert state.operations.project_archived_count == 0
    assert state.operations.projects[0].archived is False
    assert state.curator.scheduler_state_present is True
    assert state.curator.scheduler_paused is False


def test_delegation_task_log_symlinked_outside_home_is_never_read(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "outside-task.log"
    outside.write_text("OUTSIDE-SENTINEL leaked line\n")
    live = hermes_home / "cache" / "delegation" / "live"
    run_dir = _write_live_delegation(
        live, "deleg_live01", _sample_manifest(), logs={"task-1.log": "inside line\n"}
    )
    (run_dir / "task-0.log").symlink_to(outside)

    state = _collect_ops(hermes_home)

    manifest = state.operations.delegation_live_manifests[0]
    task0 = next(task for task in manifest.tasks if task.index == 0)
    assert task0.log_tail == []
    assert task0.log_name == ""
    assert "OUTSIDE-SENTINEL" not in state.model_dump_json()


def test_process_receipt_symlinked_outside_home_is_never_read(
    hermes_home: Path, sample_db: Path, tmp_path: Path
):
    outside = tmp_path / "proc_outside.json"
    outside.write_text(json.dumps(_receipt_record(id="OUTSIDE-SENTINEL")))
    _write_receipt(hermes_home, "proc_inside.json", _receipt_record(id="proc_inside"))
    (hermes_home / "logs" / "process-results" / "proc_linked.json").symlink_to(outside)

    state = _collect_ops(hermes_home)

    receipts = state.operations.process_receipts
    assert [receipt.process_id for receipt in receipts.receipts] == ["proc_inside"]
    assert receipts.receipt_count == 1
    assert "OUTSIDE-SENTINEL" not in state.model_dump_json()
