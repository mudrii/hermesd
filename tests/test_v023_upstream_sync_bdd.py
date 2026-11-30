"""BDD/TDD scenarios for the Hermes Agent v0.21.6 -> v0.23.5 upstream sync.

Organized by milestone (Phase 0A, Phase 0B, Phase 1A, Phase 1B, Phase 2A, Phase 2B).
Every scenario follows Given / When / Then structure and tests both real collector
integration and panel rendering with zero mutations to ~/.hermes.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml

from hermesd.collect import cron as cron_collect
from hermesd.collect import curator as curator_collect
from hermesd.collector import Collector
from hermesd.file_cache import JsonMapping, LastGoodFileCache
from hermesd.panels import curator_panel, memory_panel, profiles, sessions, tools
from hermesd.theme import Theme
from tests.conftest import create_kanban_db_tables, create_state_db_tables, render_to_str

# ---------------------------------------------------------------------------
# Phase 0A — Checkpoints v2, Cron, Curator, Sessions, Kanban, Profiles, Memory
# ---------------------------------------------------------------------------


def _init_checkpoints_v2_store(
    hermes_home: Path,
    projects: list[tuple[str, str, list[str]]],
    *,
    gc_pending: bool = False,
    legacy_dirs: list[str] | None = None,
) -> Path:
    """Create a real v2 shared git checkpoint store at <hermes_home>/checkpoints/store."""
    git = shutil.which("git")
    assert git is not None, "Git is required for the checkpoint fixture"
    git = str(Path(git).absolute())
    checkpoints_dir = hermes_home / "checkpoints"
    store = checkpoints_dir / "store"
    store.mkdir(parents=True, exist_ok=True)
    projects_dir = store / "projects"

    git_env = {
        "GIT_AUTHOR_NAME": "Hermes",
        "GIT_AUTHOR_EMAIL": "hermes@example.com",
        "GIT_COMMITTER_NAME": "Hermes",
        "GIT_COMMITTER_EMAIL": "hermes@example.com",
    }
    subprocess.run(
        [git, "init", "--bare", str(store)], check=True, capture_output=True, env=git_env
    )
    projects_dir.mkdir(exist_ok=True)
    for hash16, workdir, messages in projects:
        (projects_dir / f"{hash16}.json").write_text(
            json.dumps(
                {"workdir": workdir, "created_at": 1700000000.0, "last_touch": 1700000100.0}
            ),
            encoding="utf-8",
        )
        parent: str | None = None
        for idx, msg in enumerate(messages):
            blob = subprocess.check_output(
                [git, "--git-dir", str(store), "hash-object", "-w", "--stdin"],
                input=f"content-{hash16}-{idx}\n",
                text=True,
                env=git_env,
            ).strip()
            tree = subprocess.check_output(
                [git, "--git-dir", str(store), "mktree"],
                input=f"100644 blob {blob}\tfile.txt\n",
                text=True,
                env=git_env,
            ).strip()
            cmd = [git, "--git-dir", str(store), "commit-tree", tree, "-m", msg]
            if parent is not None:
                cmd.extend(["-p", parent])
            parent = subprocess.check_output(cmd, text=True, env=git_env).strip()
        if parent is not None:
            subprocess.run(
                [
                    git,
                    "--git-dir",
                    str(store),
                    "update-ref",
                    f"refs/hermes/{hash16}",
                    parent,
                ],
                check=True,
                capture_output=True,
                env=git_env,
            )

    if gc_pending:
        (store / ".gc-pending").write_text("1\n", encoding="utf-8")
    for legacy_name in legacy_dirs or ():
        legacy_dir = checkpoints_dir / legacy_name
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "payload.bin").write_bytes(b"x" * 2048)
    return store


def test_bdd_checkpoints_v2_shared_store_enumerates_projects_gc_and_legacy(
    hermes_home: Path,
) -> None:
    """Given an upstream v2 shared checkpoint store at checkpoints/store/,
    When Collector collects checkpoints and disk usage,
    Then every refs/hermes/<hash16> project is summarized (not a bogus 'store' row),
    gc_pending is surfaced, and legacy-* archive bytes are measured.
    """
    _init_checkpoints_v2_store(
        hermes_home,
        [
            ("aaaa1111bbbb2222", "/tmp/work/alpha-app", ["Initial turn", "Refactor auth"]),
            ("cccc3333dddd4444", "/tmp/work/beta-svc", ["Fix parser"]),
        ],
        gc_pending=True,
        legacy_dirs=["legacy-20261101"],
    )

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert "checkpoints" not in state.health.failed_sources
    by_id = {cp.repo_id: cp for cp in state.checkpoints}
    assert "store" not in by_id
    assert set(by_id) == {"aaaa1111bbbb2222", "cccc3333dddd4444"}
    assert by_id["aaaa1111bbbb2222"].workdir_name == "alpha-app"
    assert by_id["aaaa1111bbbb2222"].commit_count == 2
    assert by_id["aaaa1111bbbb2222"].last_reason == "Refactor auth"
    assert by_id["aaaa1111bbbb2222"].storage_version == 2
    assert by_id["aaaa1111bbbb2222"].gc_pending is True
    assert by_id["cccc3333dddd4444"].commit_count == 1
    assert by_id["cccc3333dddd4444"].last_reason == "Fix parser"
    assert state.disk.checkpoint_gc_pending is True
    assert state.disk.checkpoint_legacy_count == 1
    assert state.disk.checkpoint_legacy_bytes >= 2048

    rendered = render_to_str(
        tools.render_tools(state, Theme(), detail=True), width=140, no_color=True
    )
    assert "alpha-app" in rendered
    assert "Refactor auth" in rendered
    assert "GC pending" in rendered


def test_bdd_cron_ticker_heartbeat_parses_epoch_and_pid_format(hermes_home: Path) -> None:
    """Given cron/ticker_heartbeat written in v0.23 '<epoch> <pid>' format,
    When Collector collects cron state,
    Then ticker_health resolves to OK (not UNKNOWN) and surfaces writer PID liveness.
    """
    now = 1_795_895_600.0
    cron_dir = hermes_home / "cron"
    cron_dir.mkdir(parents=True, exist_ok=True)
    (cron_dir / "ticker_heartbeat").write_text(f"{now - 12.5} 42424\n", encoding="utf-8")
    (cron_dir / "ticker_last_success").write_text(f"{now - 10.0}\n", encoding="utf-8")

    c = Collector(hermes_home, clock=lambda: now, pid_exists=lambda pid: pid == 42424)
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.cron.ticker_health.value == "ok"
    assert state.cron.ticker_heartbeat_age_seconds == 12.5
    assert state.cron.ticker_heartbeat_pid == 42424
    assert state.cron.ticker_heartbeat_pid_alive is True


def test_bdd_cron_executions_recognizes_cancelled_missed_and_progress_at(
    hermes_home: Path,
) -> None:
    """Given cron/executions.db with v0.23 'cancelled' and 'missed' terminal rows plus progress_at,
    When cron_executions collects,
    Then cancelled and missed are tracked cleanly (not unknown_24h anomalies), count toward
    retention, and a silent legacy claim lacks the evidence required to call it wedged.
    """
    now = 1_795_895_600.0
    cron_dir = hermes_home / "cron"
    cron_dir.mkdir(parents=True, exist_ok=True)
    db_path = cron_dir / "executions.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE executions (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            status TEXT NOT NULL,
            claimed_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            progress_at TEXT,
            error TEXT
        );
    """)
    from datetime import UTC, datetime

    def iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=UTC).isoformat()

    conn.executemany(
        "INSERT INTO executions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "e1",
                "job1",
                "completed",
                iso(now - 600),
                iso(now - 599),
                iso(now - 590),
                iso(now - 590),
                "",
            ),
            (
                "e2",
                "job1",
                "cancelled",
                iso(now - 500),
                iso(now - 499),
                iso(now - 495),
                iso(now - 495),
                "",
            ),
            ("e3", "job1", "missed", iso(now - 400), None, iso(now - 400), None, ""),
            ("e4", "job1", "running", iso(now - 9000), iso(now - 9000), None, iso(now - 8000), ""),
        ],
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    ex = state.cron_executions
    assert ex.db_present is True
    assert ex.retained_terminal_count == 3  # completed + cancelled + missed
    assert ex.wedged_claim_count == 0
    assert ex.silent_claim_count == 1
    stats = {s.job_id: s for s in ex.job_stats}["job1"]
    assert stats.completed_24h == 1
    assert stats.cancelled_24h == 1
    assert stats.missed_24h == 1
    assert stats.running_24h == 1
    assert stats.unknown_24h == 0


def test_bdd_cron_suggestions_counts_only_pending_records(hermes_home: Path) -> None:
    """Given cron/suggestions.json with permanently-retained dismissed/accepted records,
    When suggestion_count is collected,
    Then only pending (or legacy status-less) suggestions are counted.
    """
    data = {
        "suggestions": [
            {"id": "s1", "status": "pending"},
            {"id": "s2", "status": "dismissed"},
            {"id": "s3", "status": "accepted"},
            {"id": "s4"},  # legacy entry with no status field
        ]
    }
    assert cron_collect._suggestion_count_from_data(data) == 2


def test_bdd_curator_json_lock_locked_skills_threshold_floor_and_prompt_v5(
    hermes_home: Path,
) -> None:
    """Given v0.23 JSON skills/.locks/curator-run, locked skills in .usage.json,
    curator threshold 0 in config.yaml, and v5 .skills_prompt_snapshot.json with desc_limit,
    When Collector collects curator and skills_prompt,
    Then the JSON lock pid is recognized as live, locked skills are counted and rendered,
    thresholds < 1 floor to defaults, and desc_limit is surfaced.
    """
    now = 1_795_895_600.0
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump({"curator": {"stale_after_days": 0, "archive_after_days": -3}}),
        encoding="utf-8",
    )
    skills_dir = hermes_home / "skills"
    locks_dir = skills_dir / ".locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_file = locks_dir / "curator-run"
    lock_file.write_text(
        json.dumps({"pid": 51515, "start": 123456, "machine": "host-a", "image": "abc"}),
        encoding="utf-8",
    )
    (skills_dir / ".usage.json").write_text(
        json.dumps(
            {
                "handcrafted": {
                    "state": "active",
                    "pinned": False,
                    "locked": True,
                    "last_used_at": "2026-11-28T00:00:00+00:00",
                },
                "regular": {"state": "active", "pinned": True, "locked": False},
            }
        ),
        encoding="utf-8",
    )
    (hermes_home / ".skills_prompt_snapshot.json").write_text(
        json.dumps({"version": 5, "desc_limit": 180, "skills": ["handcrafted", "regular"]}),
        encoding="utf-8",
    )

    c = Collector(hermes_home, clock=lambda: now, pid_exists=lambda pid: pid == 51515)
    try:
        state = c.collect()
    finally:
        c.close()

    assert curator_collect._claim_owner(lock_file.read_text())[0] == 51515
    assert state.curator.run_claim_present is True
    assert state.curator.run_claim_pid == 51515
    assert state.curator.run_claim_live is True
    assert state.curator.stale_after_days == 14
    assert state.curator.archive_after_days == 30
    assert state.curator.locked_count == 1
    assert any(w.name == "handcrafted" and w.locked for w in state.curator.skill_windows)
    assert state.skills_prompt.snapshot_version == 5
    assert state.skills_prompt.desc_limit == 180

    cur_rendered = render_to_str(
        curator_panel.render_curator(state, Theme(), detail=True), width=140, no_color=True
    )
    assert "Locked" in cur_rendered
    assert "🔒" in cur_rendered


def test_bdd_sessions_created_source_overload_streak_and_auto_archived(
    hermes_home: Path,
) -> None:
    """Given v0.23 sessions with source='local' + created_source='tui'/'desktop',
    compression_overload_streak > 0, and auto_archived = 1,
    When Collector collects sessions and analytics,
    Then effective_source preserves 'tui'/'desktop' across Sessions and Tokens panels,
    source:tui filtering matches, and overload streaks appear in compression warnings.
    """
    now = 1_800_000_000.0
    db_path = hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    create_state_db_tables(conn)
    conn.execute("ALTER TABLE sessions ADD COLUMN archived INTEGER DEFAULT 0")
    conn.execute("ALTER TABLE sessions ADD COLUMN created_source TEXT DEFAULT ''")
    conn.execute("ALTER TABLE sessions ADD COLUMN auto_archived INTEGER DEFAULT 0")
    conn.execute("ALTER TABLE sessions ADD COLUMN compression_overload_streak INTEGER DEFAULT 0")
    conn.execute(
        "INSERT INTO sessions (id, source, created_source, model, started_at, input_tokens, "
        "output_tokens, compression_overload_streak, archived, auto_archived) "
        "VALUES ('s_tui', 'local', 'tui', 'gpt-6', ?, 5000, 1000, 3, 0, 0)",
        (now - 60,),
    )
    conn.execute(
        "INSERT INTO sessions (id, source, created_source, model, started_at, ended_at, "
        "input_tokens, output_tokens, archived, auto_archived) "
        "VALUES ('s_desk', 'local', 'desktop', 'gpt-6', ?, ?, 2000, 500, 1, 1)",
        (now - 120, now - 30),
    )
    conn.commit()
    conn.close()

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    by_id = {s.session_id: s for s in state.sessions}
    assert by_id["s_tui"].source == "local"
    assert by_id["s_tui"].created_source == "tui"
    assert by_id["s_tui"].effective_source == "tui"
    assert by_id["s_tui"].compression_overload_streak == 3
    assert by_id["s_desk"].auto_archived is True

    by_src = {entry.label: entry.session_count for entry in state.usage_analytics.by_source_7d}
    assert by_src["tui"] == 1
    assert by_src["desktop"] == 1
    assert "local" not in by_src

    filtered = sessions._filter_sessions(state.sessions, "source:tui")
    assert [s.session_id for s in filtered] == ["s_tui"]

    sess_out = render_to_str(
        sessions.render_sessions(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "tui" in sess_out
    assert "overload" in sess_out.lower()


def test_bdd_kanban_900s_ttl_archived_tombstones_and_block_columns(hermes_home: Path) -> None:
    """Given Kanban tasks with a 600s heartbeat (valid under 900s TTL), block_kind/recurrences,
    an archived board tombstone, and an _archived/ directory,
    When Collector collects kanban,
    Then the 600s worker is NOT flagged stale, archived tombstones are excluded from active boards
    and counted in archived_board_count, and block_kind/recurrences surface on root & tasks.
    """
    now = 1_800_000_000
    root_db = hermes_home / "kanban.db"
    conn = sqlite3.connect(str(root_db))
    create_kanban_db_tables(conn)
    conn.execute("ALTER TABLE tasks ADD COLUMN block_kind TEXT")
    conn.execute("ALTER TABLE tasks ADD COLUMN block_recurrences INTEGER DEFAULT 0")
    conn.execute(
        "INSERT INTO tasks (id, title, status, created_at, last_heartbeat_at) "
        "VALUES ('t-live', 'Long turn', 'running', ?, ?)",
        (now - 700, now - 600),
    )
    conn.execute(
        "INSERT INTO tasks (id, title, status, created_at, block_kind, block_recurrences) "
        "VALUES ('t-blk', 'Blocked task', 'blocked', ?, 'needs_input', 2)",
        (now - 500,),
    )
    conn.commit()
    conn.close()

    # Archived tombstone board & _archived dir
    boards = hermes_home / "kanban" / "boards"
    tomb = boards / "old-board"
    tomb.mkdir(parents=True)
    (tomb / "board.json").write_text(json.dumps({"slug": "old-board", "archived": True}))
    c2 = sqlite3.connect(str(tomb / "kanban.db"))
    create_kanban_db_tables(c2)
    c2.commit()
    c2.close()
    (boards / "_archived" / f"old-board-{now}").mkdir(parents=True)
    (hermes_home / "kanban" / "current").write_text("old-board\n")

    c = Collector(hermes_home, clock=lambda: float(now))
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.kanban.claim_ttl_seconds == 900
    assert state.kanban.stale_claim_count == 0
    assert state.kanban.archived_board_count == 1
    assert state.kanban.current_board_archived is True
    assert [b.slug for b in state.kanban.boards] == ["root"]
    assert state.kanban.boards[0].block_kind_counts == {"needs_input": 1}
    blocked = {t.task_id: t for t in state.kanban.problem_tasks}["t-blk"]
    assert blocked.block_kind == "needs_input"
    assert blocked.block_recurrences == 2


def test_bdd_profiles_filters_deleted_tombstones_and_reads_profile_yaml(
    hermes_home: Path,
) -> None:
    """Given profiles/ containing a live profile with profile.yaml, a deleted profile with
    profiles/.deleted/<name>, an incomplete deletion tombstone, and a staging dot-dir,
    When Collector collects profiles,
    Then only the live profile appears, incomplete deletions warn, and display_name surfaces.
    """
    profs = hermes_home / "profiles"
    live = profs / "work"
    live.mkdir(parents=True)
    (live / "config.yaml").write_text("model: gpt-6\n")
    (live / "profile.yaml").write_text(
        yaml.safe_dump({"display_name": "Work Bot", "description": "Primary engineering bot"})
    )

    gone = profs / "old-bot"
    gone.mkdir()
    (gone / "config.yaml").write_text("model: old\n")

    deleted_dir = profs / ".deleted"
    deleted_dir.mkdir()
    (deleted_dir / "old-bot").write_text("deleted\n")
    (deleted_dir / "stuck-bot").write_text("incomplete\n")
    (profs / ".work.staging-123").mkdir()

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert [p.name for p in state.profiles.profiles] == ["work"]
    assert state.profiles.profiles[0].display_name == "Work Bot"
    assert state.profiles.profiles[0].description == "Primary engineering bot"
    assert state.profiles.deleted_tombstone_count == 2
    assert state.profiles.incomplete_delete_profiles == ["old-bot", "stuck-bot"]

    rendered = render_to_str(
        profiles.render_profiles(state, Theme(), detail=True), width=140, no_color=True
    )
    assert "Work Bot" in rendered
    assert "stuck-bot" in rendered


def test_bdd_memory_excludes_drift_backups_tracks_char_budgets_and_migration_failures(
    hermes_home: Path,
) -> None:
    """Given memories/ with MEMORY.md.bak.<ts> drift backups, configured char limits,
    and a migrated memory provider with cache/left-core-<provider>.failed,
    When Collector collects memory,
    Then drift backups are excluded from active docs and surfaced separately,
    char budgets are computed, and migration failure / disabled provider state is flagged.
    """
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "memory": {
                    "provider": "honcho",
                    "memory_char_limit": 2000,
                    "user_char_limit": 1000,
                },
                "plugins": {"disabled": ["honcho"]},
            }
        )
    )
    mem_dir = hermes_home / "memories"
    mem_dir.mkdir(exist_ok=True)
    (mem_dir / "MEMORY.md").write_text("A" * 500, encoding="utf-8")
    (mem_dir / "USER.md").write_text("B" * 250, encoding="utf-8")
    (mem_dir / "MEMORY.md.bak.1795800000").write_text("old snapshot", encoding="utf-8")
    cache_dir = hermes_home / "cache"
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "left-core-honcho.failed").write_text("4\n", encoding="utf-8")

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    mem = state.memory
    assert mem.memory_files == ["MEMORY.md", "USER.md"]
    assert mem.memory_file_count == 2
    assert mem.drift_backup_count == 1
    assert mem.memory_char_count == 500
    assert mem.memory_char_limit == 2000
    assert mem.user_char_count == 250
    assert mem.user_char_limit == 1000
    assert mem.provider_disabled is True
    assert mem.provider_migration_failures == 4

    rendered = render_to_str(
        memory_panel.render_memory(state, Theme(), detail=True), width=140, no_color=True
    )
    assert "500 / 2000" in rendered
    assert "drift backup" in rendered.lower()
    assert "disabled" in rendered.lower()


# ---------------------------------------------------------------------------
# Phase 0B: DRIFT-03 & DRIFT-04 — source-checks/, behind==-1, pm.receipt
# ---------------------------------------------------------------------------


def test_bdd_source_check_and_pm_receipt_discrimination(hermes_home: Path) -> None:
    """Given source-checks/<id>.json with behind=-1 and a pm.receipt in latest.json,
    When collected,
    Then update_available is surfaced cleanly without '-1 behind', PM sync state is
    recorded, and update receipt fields fall back to the newest update_*.json archive."""
    from datetime import UTC, datetime

    from hermesd.panels import gateway as gateway_panel

    now = 1_800_000_000.0
    iso_recent = datetime.fromtimestamp(now - 120.0, tz=UTC).isoformat()

    (hermes_home / "gateway_state.json").write_text(
        json.dumps(
            {
                "pid": 22222,
                "gateway_state": "running",
                "code_sha": "aaa111",
                "platforms": {},
            }
        ),
        encoding="utf-8",
    )
    (hermes_home / "hermes-agent").mkdir(exist_ok=True)
    (hermes_home / "hermes-agent" / "pyproject.toml").write_text(
        '[project]\nname = "hermes-agent"\nversion = "0.23.4"\n', encoding="utf-8"
    )
    (hermes_home / "hermes-agent" / "install-stamp.json").write_text(
        json.dumps({"displayVersion": "0.23.4", "commit": "aaa1111"}), encoding="utf-8"
    )

    sc_dir = hermes_home / "source-checks"
    sc_dir.mkdir(exist_ok=True)
    (sc_dir / "release-runtime.json").write_text(
        json.dumps({"ts": now, "status": {"behind": 0}}), encoding="utf-8"
    )
    (sc_dir / "install1234567890.json").write_text(
        json.dumps(
            {
                "ts": now - 60.0,
                "identity": {
                    "root": str((hermes_home / "hermes-agent").resolve()),
                    "home": str(hermes_home.resolve()),
                    "head": "aaa1111",
                },
                "status": {
                    "supported": True,
                    "behind": -1,
                    "updateAvailable": True,
                    "channel": "stable",
                    "sourceVersion": "0.23.5",
                    "aheadOfRelease": False,
                    "rollback": False,
                    "held": "downgrade",
                    "dirty": True,
                },
            }
        ),
        encoding="utf-8",
    )

    receipts = hermes_home / "logs" / "update_receipts"
    receipts.mkdir(parents=True, exist_ok=True)
    # latest.json overwritten by a pm sync receipt
    (receipts / "latest.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "kind": "sync",
                "outcome": "ok",
                "finished_at": iso_recent,
                "steps": [],
            }
        ),
        encoding="utf-8",
    )
    # New v0.23 UUID-suffixed archive filename with interrupted outcome & carried_manual_serves
    (receipts / "update_20261128_120000_999_ab12cd34.json").write_text(
        json.dumps(
            {
                "outcome": "interrupted",
                "finished_at": iso_recent,
                "pre_update": {"version": "0.23.4"},
                "post_update": {"version": "0.23.5"},
                "carried_manual_serves": [{"kind": "serve", "profile": "default", "pid": 777}],
                "steps": [{"name": "venv_sync", "ok": False}],
            }
        ),
        encoding="utf-8",
    )

    c = Collector(hermes_home, clock=lambda: now, pid_exists=lambda p: p == 22222)
    try:
        state = c.collect()
    finally:
        c.close()

    gw = state.gateway
    assert gw.update_available is True
    assert gw.updates_behind == 0
    assert gw.update_channel == "stable"
    assert gw.update_source_version == "0.23.5"
    assert gw.update_held == "downgrade"
    assert gw.update_dirty is True
    assert gw.pm_receipt_kind == "sync"
    assert gw.pm_receipt_outcome == "ok"
    assert gw.pm_receipt_age_seconds is not None
    # Fell back to archived update receipt despite pm.receipt in latest.json
    assert gw.last_update_outcome == "interrupted"
    assert gw.update_receipt_unfinished is True
    assert gw.update_pending_manual_serve_count == 1
    assert gw.update_history_scanned == 1
    assert gw.update_history_failed == 1

    compact = render_to_str(
        gateway_panel.render_gateway(state, Theme(), detail=False), width=140, no_color=True
    )
    detail = render_to_str(
        gateway_panel.render_gateway(state, Theme(), detail=True), width=140, no_color=True
    )
    assert "-1 behind" not in compact
    assert "update available" in compact.lower()
    assert "update available" in detail.lower()
    assert "sync" in detail.lower()


# ---------------------------------------------------------------------------
# Phase 0B: DRIFT-06 — Hosted Rooms WA-19 dual-store & 4 new event kinds
# ---------------------------------------------------------------------------


def test_bdd_hosted_rooms_wa19_dual_store_and_new_event_kinds(
    profiled_hermes_home: Path,
) -> None:
    """Given live WA-19 rooms in <profile>/state.db and standalone + handed-off +
    fenced rooms in <root>/shared-state.db,
    When collected under --profile coding,
    Then active rooms from both stores merge cleanly without double-counting handed-off
    or ':gateway-store' fenced rows, and the 4 new event kinds are recognized."""
    from tests.test_collector_hosted_rooms import (
        create_shared_state_db,
        insert_hosted_room,
        insert_hosted_room_event,
    )

    now = 1_800_000_000.0
    profile_state = profiled_hermes_home / "profiles" / "coding" / "state.db"
    conn = sqlite3.connect(str(profile_state))
    try:
        create_shared_state_db(conn, with_policy_tables=False)
        insert_hosted_room(conn, "room-gw", name="Gateway Room", next_seq=5, event_bytes=512)
        for idx, kind in enumerate(
            ("room.context_set", "room.assignment", "room.routed", "room.continued"), start=1
        ):
            insert_hosted_room_event(conn, "room-gw", idx, kind, created_at=now - 60.0 + idx)
        conn.commit()
    finally:
        conn.close()

    shared_db = profiled_hermes_home / "shared-state.db"
    sconn = sqlite3.connect(str(shared_db))
    try:
        create_shared_state_db(sconn, with_policy_tables=False)
        sconn.execute(
            "CREATE TABLE hosted_room_gateway_handoffs ("
            "room_id TEXT PRIMARY KEY, handed_at REAL NOT NULL)"
        )
        insert_hosted_room(sconn, "room-standalone", name="Standalone Room", event_bytes=256)
        insert_hosted_room(sconn, "room-handed", name="Already Handed", event_bytes=128)
        sconn.execute(
            "INSERT INTO hosted_room_gateway_handoffs (room_id, handed_at) VALUES (?, ?)",
            ("room-handed", now - 30.0),
        )
        insert_hosted_room(sconn, "room-fenced", name="Fenced Room", event_bytes=64)
        sconn.execute(
            "UPDATE hosted_rooms SET authority_gateway_id = 'inst1:gateway-store' "
            "WHERE room_id = 'room-fenced'"
        )
        sconn.commit()
    finally:
        sconn.close()

    c = Collector(profiled_hermes_home, profile_name="coding", clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    hr = state.operations.hosted_rooms
    assert hr.db_present is True
    assert hr.active_room_count == 2
    assert {r.room_id for r in hr.rooms} == {"room-gw", "room-standalone"}
    assert hr.event_count == 4
    assert hr.unknown_event_kind_count == 0
    for kind in ("room.context_set", "room.assignment", "room.routed", "room.continued"):
        assert hr.event_kind_counts.get(kind) == 1
    assert hr.accounted_event_bytes == 512 + 256


# ---------------------------------------------------------------------------
# Phase 0B: DRIFT-15 — response_store.db profile-scoped + idem: & closed tombstones
# ---------------------------------------------------------------------------


def test_bdd_response_store_profile_scoped_and_api_runs_closed_tombstones(
    profiled_hermes_home: Path,
) -> None:
    """Given profile response_store.db with idem: rows and profile runs_idempotency.db
    with fingerprint='closed' tombstones,
    When collected under --profile coding,
    Then profile response_store.db is read (not root), idem: rows are excluded from
    chained response_count, and closed tombstones are excluded from api_runs."""
    now = 1_800_000_000.0
    coding = profiled_hermes_home / "profiles" / "coding"

    # Root decoy response_store.db with 10 rows (must NOT be read under --profile coding)
    rconn = sqlite3.connect(str(profiled_hermes_home / "response_store.db"))
    try:
        rconn.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY)")
        rconn.execute("CREATE TABLE responses (id TEXT PRIMARY KEY)")
        for i in range(10):
            rconn.execute("INSERT INTO responses (id) VALUES (?)", (f"root_{i}",))
        rconn.commit()
    finally:
        rconn.close()

    # Profile response_store.db with 2 real + 3 idem: rows
    pconn = sqlite3.connect(str(coding / "response_store.db"))
    try:
        pconn.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY)")
        pconn.execute("CREATE TABLE responses (id TEXT PRIMARY KEY)")
        pconn.execute("INSERT INTO conversations (id) VALUES ('conv_1')")
        pconn.execute("INSERT INTO responses (id) VALUES ('resp_1')")
        pconn.execute("INSERT INTO responses (id) VALUES ('resp_2')")
        for i in range(3):
            pconn.execute("INSERT INTO responses (id) VALUES (?)", (f"idem:k{i}",))
        pconn.commit()
    finally:
        pconn.close()

    # Profile runs_idempotency.db with 1 live reservation + 2 closed tombstones
    aconn = sqlite3.connect(str(coding / "runs_idempotency.db"))
    try:
        aconn.execute(
            """
            CREATE TABLE run_idempotency (
                scope TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                run_id TEXT NOT NULL,
                status_json TEXT NOT NULL,
                owner_pid INTEGER,
                owner_started INTEGER,
                retention_until REAL,
                acknowledged_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope, idempotency_key)
            )
            """
        )
        aconn.execute(
            "INSERT INTO run_idempotency VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "tenant-a",
                "key-1",
                "CANARY_SECRET_FP",
                "run-live-1",
                '{"status":"running"}',
                1234,
                100,
                now + 3600,
                None,
                now - 30,
                now - 10,
            ),
        )
        for i in range(2):
            aconn.execute(
                "INSERT INTO run_idempotency VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "tenant-closed",
                    f"closed-{i}",
                    "closed",
                    f"run-closed-{i}",
                    '{"status":"completed"}',
                    0,
                    0,
                    now + 3600,
                    now - 20,
                    now - 50,
                    now - 20,
                ),
            )
        aconn.commit()
    finally:
        aconn.close()

    c = Collector(profiled_hermes_home, profile_name="coding", clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    ops = state.operations
    assert ops.response_store_present is True
    assert ops.conversation_count == 1
    assert ops.response_count == 2
    assert ops.response_idem_count == 3
    assert ops.api_runs.db_present is True
    assert ops.api_runs.reservation_count == 1
    assert ops.api_runs.closed_tombstone_count == 2
    assert ops.api_runs.scope_count == 1
    assert [r.run_id for r in ops.api_runs.reservations] == ["run-live-1"]
    dumped = json.dumps(state.model_dump(mode="json"))
    assert "CANARY_SECRET_FP" not in dumped


# ---------------------------------------------------------------------------
# Phase 0B: DRIFT-07 — Plugins 16 MiB, 24h TTL, SSH/HTTPS norm, provenance
# ---------------------------------------------------------------------------


def test_bdd_plugin_catalog_16mib_24h_ttl_ssh_norm_and_provenance(hermes_home: Path) -> None:
    """Given a >24h stale catalog cache, SSH-installed plugin with authoritative
    .install-metadata.json keyed by dir name, dual-listed plugin, disabled_by_update,
    cron_scheduler kind, foreign harness dirs, and a >8 MiB JSON catalog,
    When collected,
    Then stale cache suppresses update alerts while keeping SSH->HTTPS kill-list active,
    authoritative metadata beats sidecar, new kinds & conflicts work, and 16 MiB loads."""
    import os

    from hermesd.collect.plugins import detect_kind_from_source, normalize_repo
    from hermesd.file_cache import LastGoodFileCache
    from hermesd.models import PluginActivation

    assert normalize_repo("git@github.com:Evil/Bad-Plugin.git") == "github.com/evil/bad-plugin"
    assert (
        normalize_repo("ssh://git@github.com/Evil/Bad-Plugin.git") == "github.com/evil/bad-plugin"
    )
    assert normalize_repo("https://www.GitHub.com/Evil/Bad-Plugin/") == "github.com/evil/bad-plugin"
    assert detect_kind_from_source("ctx.register_cron_scheduler(x)") == "exclusive"
    assert detect_kind_from_source("class MyCU(ComputerUseProvider): pass") == "exclusive"

    # 16 MiB cap override on LastGoodFileCache (9 MiB succeeds with 16 MiB, rejected at default)
    big_json = hermes_home / "big_catalog.json"
    big_json.write_text('{"entries": [], "pad": "' + ("x" * (9 * 1024 * 1024)) + '"}')
    fc = LastGoodFileCache()
    assert fc.read_json_mapping(big_json) == {}
    loaded = fc.read_json_mapping(big_json, max_bytes=16 * 1024 * 1024)
    assert isinstance(loaded.get("entries"), list)

    now = 1_800_000_000.0
    old_sha = "a" * 40
    new_sha = "b" * 40
    (hermes_home / "config.yaml").write_text(
        yaml.dump(
            {
                "plugins": {
                    "enabled": ["cool-display-name", "dual-plug"],
                    "disabled": ["dual-plug", "upd-disabled"],
                    "disabled_by_update": ["upd-disabled"],
                }
            }
        ),
        encoding="utf-8",
    )

    plugins_dir = hermes_home / "plugins"
    plugins_dir.mkdir(exist_ok=True)
    # Foreign harness dir and __pycache__ must be skipped
    (plugins_dir / ".claude-plugin").mkdir()
    (plugins_dir / ".claude-plugin" / "plugin.yaml").write_text("name: foreign\n")
    (plugins_dir / "__pycache__").mkdir()
    (plugins_dir / "__pycache__" / "plugin.yaml").write_text("name: dunder\n")

    # Authoritative .install-metadata.json keyed by directory name
    p1 = plugins_dir / "my-cool-dir"
    p1.mkdir()
    (p1 / "plugin.yaml").write_text("name: cool-display-name\nversion: '1.0'\n")
    (p1 / ".hermes-catalog.json").write_text(
        json.dumps({"catalog_name": "spoofed", "sha": old_sha, "tier": "community"})
    )

    p2 = plugins_dir / "dual-plug"
    p2.mkdir()
    (p2 / "plugin.yaml").write_text("name: dual-plug\n")

    p3 = plugins_dir / "upd-disabled"
    p3.mkdir()
    (p3 / "plugin.yaml").write_text("name: upd-disabled\n")

    p4 = plugins_dir / "cron-prov"
    p4.mkdir()
    (p4 / "plugin.yaml").write_text("name: cron-prov\n")
    (p4 / "__init__.py").write_text("def register(ctx): ctx.register_cron_scheduler(None)\n")

    (plugins_dir / ".install-metadata.json").write_text(
        json.dumps(
            {
                "my-cool-dir": {
                    "pinned": True,
                    "revision": old_sha,
                    "source": "git@github.com:Evil/Bad-Plugin.git",
                    "catalog": {
                        "name": "cool-plugin",
                        "repo": "git@github.com:Evil/Bad-Plugin.git",
                        "sha": old_sha,
                        "tier": "verified",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    # Stale (>24h) plugin catalog cache
    cache_dir = hermes_home / "cache"
    cache_dir.mkdir(exist_ok=True)
    cat_path = cache_dir / "plugin-catalog.json"
    cat_path.write_text(
        json.dumps(
            {
                "entries": [
                    {"name": "cool-plugin", "sha": new_sha, "repo": "https://github.com/x/y"}
                ],
                "removed": [
                    {
                        "name": "evil-entry",
                        "repo": "https://github.com/evil/bad-plugin",
                        "reason": "compromised",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    stale_mtime = now - 90_000.0
    os.utime(cat_path, (stale_mtime, stale_mtime))

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    sm = state.skills_memory
    by_name = {p.name: p for p in sm.plugins}
    assert "foreign" not in by_name
    assert "dunder" not in by_name
    assert sm.plugin_catalog_cache_stale is True
    assert sm.plugin_catalog_update_count == 0
    assert sm.plugin_catalog_removed_count == 1

    cool = by_name["cool-display-name"]
    assert cool.catalog_name == "cool-plugin"
    assert cool.catalog_tier == "verified"
    assert cool.catalog_update_available is False
    assert cool.catalog_removed is True
    assert cool.catalog_removed_reason == "compromised"

    dual = by_name["dual-plug"]
    assert dual.activation is PluginActivation.DISABLED
    assert dual.in_both_lists is True

    upd = by_name["upd-disabled"]
    assert upd.disabled_by_update is True

    cron_p = by_name["cron-prov"]
    assert cron_p.kind == "exclusive"
    assert cron_p.activation is PluginActivation.CATEGORY_OWNED


# ---------------------------------------------------------------------------
# Phase 0B: DRIFT-18 — Expanded bundled-platform credential env keys
# ---------------------------------------------------------------------------


def test_bdd_bundled_platform_credential_keys_duplicate_detection(
    profiled_hermes_home: Path,
) -> None:
    """Given root and coding profile .env files sharing v0.23 bundled-platform credentials,
    When collected,
    Then duplicate platform credential warnings cover all new platforms without leaking values."""
    env_body = "\n".join(
        [
            "TEAMS_CLIENT_ID=secret_teams_id",
            "PHOTON_PROJECT_ID=secret_photon_proj",
            "BUZZ_PRIVATE_KEY=secret_buzz_key",
            "LINE_CHANNEL_ACCESS_TOKEN=secret_line_tok",
            "GOOGLE_CHAT_SERVICE_ACCOUNT_JSON=secret_gchat_json",
            "SLACK_APP_TOKEN=secret_slack_app",
            "TWILIO_AUTH_TOKEN=secret_twilio_auth",
        ]
    )
    (profiled_hermes_home / ".env").write_text(env_body + "\n", encoding="utf-8")
    (profiled_hermes_home / "profiles" / "coding" / ".env").write_text(
        env_body + "\n", encoding="utf-8"
    )

    c = Collector(profiled_hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    dup_keys = {d.key: d.platform for d in state.profiles.duplicate_platform_credentials}
    assert dup_keys["TEAMS_CLIENT_ID"] == "teams"
    assert dup_keys["PHOTON_PROJECT_ID"] == "photon"
    assert dup_keys["BUZZ_PRIVATE_KEY"] == "buzz"
    assert dup_keys["LINE_CHANNEL_ACCESS_TOKEN"] == "line"
    assert dup_keys["GOOGLE_CHAT_SERVICE_ACCOUNT_JSON"] == "google_chat"
    assert dup_keys["SLACK_APP_TOKEN"] == "slack"
    assert dup_keys["TWILIO_AUTH_TOKEN"] == "sms"
    dumped = json.dumps(state.model_dump(mode="json"))
    assert "secret_teams_id" not in dumped
    assert "secret_buzz_key" not in dumped


# ---------------------------------------------------------------------------
# Phase 0B: DRIFT-09, DRIFT-10, DRIFT-14 — Gateway liveness, drain TTL,
# relay mirror, OOM/watchdog, unit serve restart, host-gateway.json rendezvous
# ---------------------------------------------------------------------------


def test_bdd_gateway_draining_stale_drain_relay_oom_unit_serve_and_rendezvous(
    profiled_hermes_home: Path, tmp_path: Path
) -> None:
    """Given a v0.23 gateway launched from a non-default profile via host-gateway.json
    in draining state with an expired drain marker, relay mirror, OOM/watchdog lifecycle,
    and a systemd unit serve restart obligation,
    When collected,
    Then liveness, stale drain expiry, relay mirroring, OOM evidence, unit restart flag,
    and rendezvous home resolution all behave per v0.23 semantics."""
    from datetime import UTC, datetime

    from hermesd.collect.config import _platform_is_relay_only
    from hermesd.panels import gateway as gateway_panel

    assert _platform_is_relay_only("relay") is True

    now = 1_800_000_000.0
    coding = profiled_hermes_home / "profiles" / "coding"
    (coding / "state").mkdir(parents=True, exist_ok=True)
    (coding / "gateway_state.json").write_text(
        json.dumps(
            {
                "pid": 54321,
                "start_time": int((now - 90.0) * 100),
                "gateway_state": "draining",
                "served_profiles": ["default", "coding"],
                "platforms": {
                    "relay": {
                        "state": "disconnected",
                        "listener_base": "https://relay.example.com",
                        "updated_at": datetime.fromtimestamp(now - 5, tz=UTC).isoformat(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (coding / "state" / "gateway.heartbeat").write_text(
        json.dumps(
            {
                "pid": 54321,
                "updated_at": datetime.fromtimestamp(now - 5, tz=UTC).isoformat(),
                "oom": {"host_oom_kills": 3, "cgroup_oom_kills": 1},
            }
        ),
        encoding="utf-8",
    )
    (coding / "state" / "gateway.lifecycle.json").write_text(
        json.dumps(
            {
                "phase": "running",
                "pid": 54321,
                "prior_unclean_exit": True,
                "prior_oom_kill_seen": True,
                "prior_oom_kill_scope": "cgroup",
                "prior_exit_reason": "loop_liveness_watchdog",
                "prior_host_memory_pressure": "critical",
            }
        ),
        encoding="utf-8",
    )
    # Expired drain marker (> 1h old)
    (profiled_hermes_home / ".drain_request.json").write_text(
        json.dumps(
            {
                "action": "drain",
                "requested_at": datetime.fromtimestamp(now - 4000.0, tz=UTC).isoformat(),
                "principal": "stale-op",
            }
        ),
        encoding="utf-8",
    )
    # Forensic companion & exit-diag with watchdog exit
    logs_dir = coding / "logs"
    logs_dir.mkdir(exist_ok=True)
    (logs_dir / "gateway-shutdown-watchdog.log").write_text("watchdog dump\n", encoding="utf-8")
    (logs_dir / "gateway-exit-diag.log").write_text(
        json.dumps(
            {
                "ts": datetime.fromtimestamp(now - 60.0, tz=UTC).isoformat(),
                "tag": "gateway.previous_watchdog_exit",
            }
        )
        + "\n"
        + json.dumps(
            {
                "ts": datetime.fromtimestamp(now - 30.0, tz=UTC).isoformat(),
                "tag": "gateway.state_db_integrity",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    # Unit-owned serve restart pending
    srp = profiled_hermes_home / "serve_restart_pending"
    srp.mkdir(exist_ok=True)
    (srp / "55555-1.json").write_text(
        json.dumps(
            {
                "kind": "serve",
                "profile": "default",
                "pid": 55555,
                "create_time": now - 100.0,
                "restart": ["systemctl", "--user", "restart", "hermes-serve.service"],
            }
        ),
        encoding="utf-8",
    )

    # Host rendezvous record pointing at coding profile
    rendezvous = tmp_path / "host-gateway.json"
    rendezvous.write_text(
        json.dumps(
            {
                "role": "gateway",
                "pid": 54321,
                "protocolVersion": 1,
                "startTime": int((now - 90.0) * 100),
                "home": str(coding),
                "profiles": ["default", "coding"],
            }
        ),
        encoding="utf-8",
    )

    c = Collector(
        profiled_hermes_home,
        clock=lambda: now,
        pid_exists=lambda p: p in (54321, 55555),
        process_start_times=lambda pids: {54321: now - 90.0, 55555: now - 100.0},
        host_rendezvous_path=rendezvous,
    )
    try:
        state = c.collect()
    finally:
        c.close()

    gw = state.gateway
    assert gw.running is True
    assert gw.state == "draining"
    assert gw.pid == 54321
    assert gw.gateway_launch_profile == "coding"
    assert gw.drain_active is False
    assert gw.drain_stale is True
    assert gw.prior_oom_kill_seen is True
    assert gw.prior_oom_kill_scope == "cgroup"
    assert gw.prior_exit_reason == "loop_liveness_watchdog"
    assert gw.prior_host_memory_pressure == "critical"
    assert gw.heartbeat_host_oom_kills == 3
    assert gw.heartbeat_cgroup_oom_kills == 1
    assert gw.exit_diag_unclean_24h == 1
    assert any(f.name == "gateway-shutdown-watchdog.log" for f in gw.forensic_files)
    relay = next(p for p in gw.platforms if p.name == "relay")
    assert "coding" in relay.mirror_urls
    assert len(gw.serve_restart_pending) == 1
    assert gw.serve_restart_pending[0].managed_restart is True

    rendered = render_to_str(
        gateway_panel.render_gateway(state, Theme(), detail=True), width=140, no_color=True
    )
    assert "cgroup" in rendered.lower()
    assert "unit" in rendered.lower()


# ---------------------------------------------------------------------------
# Phase 0B: DRIFT-19 & DRIFT-20 — Migration shims, s6/windows, serve/logs
# ---------------------------------------------------------------------------


def test_bdd_migration_standalone_s6_windows_and_log_supervisor_rotation(
    hermes_home: Path,
) -> None:
    """Given gateway.standalone/auto_multiplex_migration config and s6/windows service
    records, plus hermes serve command, rotated log list, and new MCP supervisor errors,
    When evaluated,
    Then all v0.23 migration shims, service labels, dashboard process match, rotated logs,
    and supervisor error patterns are handled."""
    from hermesd.collect.logs import LOG_HEALTH_SPECS, IncrementalLogScanner
    from hermesd.collect.operations import _UPSTREAM_ROTATED_LOGS, _is_dashboard_process
    from hermesd.models import MigrationProfileRecord

    assert MigrationProfileRecord(profile="a", service_kind="s6").service_label == "s6 slot"
    assert (
        MigrationProfileRecord(profile="b", service_kind="windows").service_label
        == "Windows scheduled task"
    )
    assert _is_dashboard_process("hermes serve --port 8080") is True
    for name in (
        "dashboard-auth.log",
        "tool_calls.log",
        "desktop.log",
        "container-boot.log",
        "managed-worker.log",
    ):
        assert name in _UPSTREAM_ROTATED_LOGS
    assert _UPSTREAM_ROTATED_LOGS.isdisjoint({"gateway.stdout.log", "gateway.error.log"})

    mcp_spec = dict(LOG_HEALTH_SPECS)["mcp-stderr.log"]
    scanner = IncrementalLogScanner(mcp_spec)
    log_path = hermes_home / "logs" / "mcp-stderr.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "process_identity.py: error: unrecognized arguments: --foo\n"
        "process_supervisor.sh: error: invalid pid\n",
        encoding="utf-8",
    )
    health = scanner.scan(log_path, hermes_home, now=1_800_000_000.0)
    assert health is not None
    sup_counter = next(c for c in health.counters if c.key == "mcp_supervisor_arg_errors")
    assert sup_counter.undated == 2

    (hermes_home / "config.yaml").write_text(
        yaml.dump({"gateway": {"standalone": True, "auto_multiplex_migration": False}}),
        encoding="utf-8",
    )
    (hermes_home / "gateway_migration.json").write_text(
        json.dumps(
            {
                "version": 1,
                "migrated_at": "2026-11-28T10:00:00+0000",
                "flag_was": False,
                "default": {"profile": "default", "service": {"kind": "s6", "system": False}},
                "secondaries": [
                    {"profile": "coding", "service": {"kind": "windows", "system": False}}
                ],
            }
        ),
        encoding="utf-8",
    )
    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.migration.standalone_shim is True
    assert state.migration.auto_multiplex_migration_disabled is True
    assert state.migration.default_profile.service_label == "s6 slot"
    assert state.migration.secondaries[0].service_label == "Windows scheduled task"


# ---------------------------------------------------------------------------
# Phase 1A (P1-1 + P1-2) BDD Tests
# ---------------------------------------------------------------------------


def test_bdd_p1_1_unified_authority_workers_subagents_and_managed_worker_log(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a v0.23 state.db with runtime_epoch, session_admissions, worker_executions,
    worker_receipts, resumable_subagents, plus profile worker-outboxes/ and logs/managed-worker.log,
    When Collector collects state (tracing all SQL statements),
    Then authority/worker/subagent counts and liveness are surfaced on SessionCoordinationState,
    NEVER selecting payload_json/lineage_json/adoption_digest/result_json/record_json,
    logs/managed-worker.log appears as a PROFILE log stream, and Sessions/Operations panels render it.
    """
    from hermesd.panels import operations, sessions

    now = 1_800_000_000.0
    db_path = hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    create_state_db_tables(conn)
    conn.executescript(
        """
        CREATE TABLE runtime_epoch (
            singleton INTEGER PRIMARY KEY,
            epoch INTEGER NOT NULL,
            instance_id TEXT NOT NULL
        );
        CREATE TABLE session_admissions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            admission_id TEXT NOT NULL UNIQUE,
            request_id TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            target_session_id TEXT NOT NULL,
            lineage_json TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            payload_digest TEXT NOT NULL,
            intent TEXT NOT NULL,
            status TEXT NOT NULL,
            outcome TEXT,
            owner_epoch INTEGER,
            generation INTEGER
        );
        CREATE TABLE worker_executions (
            execution_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            owner_epoch INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            status TEXT NOT NULL,
            adoption_digest TEXT NOT NULL,
            last_sequence INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE worker_receipts (
            execution_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            payload_digest TEXT NOT NULL,
            result_json TEXT NOT NULL,
            PRIMARY KEY (execution_id, sequence)
        );
        CREATE TABLE resumable_subagents (
            subagent_id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 0,
            stop_cause TEXT,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            record_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            expires_at REAL
        );
        """
    )
    conn.execute("INSERT INTO runtime_epoch VALUES (1, 7, 'inst-alpha-01')")
    conn.execute(
        "INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id, "
        "lineage_json, payload_json, payload_digest, intent, status) VALUES "
        "('a1', 'r1', 'user', 's1', '[\"SECRET_LINEAGE\"]', '{\"prompt\":\"SECRET_PAYLOAD\"}', 'd1', 'queue', 'queued'),"
        "('a2', 'r2', 'user', 's1', '[]', '{}', 'd2', 'steer', 'started'),"
        "('a3', 'r3', 'cron', 's2', '[]', '{}', 'd3', 'redirect', 'unknown')"
    )
    conn.execute(
        "INSERT INTO worker_executions VALUES "
        "('w1', 's1', 'cron', 7, 1, 'running', 'SECRET_DIGEST', 2),"
        "('w2', 's2', 'kanban', 6, 1, 'unknown', 'SECRET_DIGEST_2', 0),"
        "('w3', 's3', 'child', 7, 1, 'terminal', 'SECRET_DIGEST_3', 5)"
    )
    conn.execute(
        "INSERT INTO worker_receipts VALUES ('w1', 1, 'pd1', '{\"secret\":\"RECEIPT_SECRET\"}')"
    )
    conn.execute(
        "INSERT INTO resumable_subagents VALUES "
        "('sub1', 'claimed', 1, 'gateway_shutdown', 4201, ?, '{\"secret\":\"RECORD_SECRET\"}', ?, ?, ?),"
        "('sub2', 'running', 0, NULL, 9999, 1000, '{\"secret\":\"RECORD_SECRET_2\"}', ?, ?, ?)",
        (int((now - 300) * 100), now - 300, now - 60, now + 3600, now - 600, now - 300, now - 10),
    )
    conn.commit()
    conn.close()

    outbox_dir = hermes_home / "worker-outboxes"
    outbox_dir.mkdir(parents=True)
    (outbox_dir / "w1.json").write_text('{"body": "OUTBOX_SECRET"}', encoding="utf-8")
    (outbox_dir / "w2.json").write_text('{"body": "OUTBOX_SECRET_2"}', encoding="utf-8")

    worker_log = hermes_home / "logs" / "managed-worker.log"
    worker_log.parent.mkdir(parents=True, exist_ok=True)
    worker_log.write_text("2026-11-28 12:00:00 INFO managed worker w1 started\n", encoding="utf-8")

    traced_sql: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        c_obj = real_connect(*args, **kwargs)
        c_obj.set_trace_callback(traced_sql.append)
        return c_obj

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)

    c = Collector(
        hermes_home,
        clock=lambda: now,
        pid_exists=lambda p: p == 4201,
        process_start_times=lambda pids: {4201: now - 300},
    )
    try:
        state = c.collect()
    finally:
        c.close()

    # Secret blocklist enforcement on SQL & dumped state
    for sql in traced_sql:
        low = sql.lower()
        for forbidden in (
            "payload_json",
            "lineage_json",
            "adoption_digest",
            "result_json",
            "record_json",
        ):
            assert forbidden not in low, f"forbidden column {forbidden} queried in: {sql}"
    dumped = json.dumps(state.model_dump(mode="json"))
    for canary in (
        "SECRET_LINEAGE",
        "SECRET_PAYLOAD",
        "SECRET_DIGEST",
        "RECEIPT_SECRET",
        "RECORD_SECRET",
        "OUTBOX_SECRET",
    ):
        assert canary not in dumped

    auth = state.session_coordination.authority
    assert auth.present is True
    assert auth.runtime_epoch == 7
    assert auth.instance_id == "inst-alpha-01"
    assert auth.admissions_queued == 1
    assert auth.admissions_started == 1
    assert auth.admissions_unknown == 1
    assert auth.admissions_by_intent == {"queue": 1, "redirect": 1, "steer": 1}
    assert auth.workers_active == 1
    assert auth.workers_unknown == 1
    assert auth.workers_by_kind == {"child": 1, "cron": 1, "kanban": 1}
    assert auth.worker_receipt_count == 1
    assert auth.worker_outbox_count == 2
    assert auth.subagent_total == 2
    assert auth.subagent_pinned_count == 1
    assert auth.subagent_expired_count == 0
    assert auth.subagent_live_owner_count == 1
    assert auth.subagent_dead_owner_count == 1

    stream_names = {s.name: s for s in state.logs.streams}
    assert "managed.worker" in stream_names
    assert stream_names["managed.worker"].scope.value == "profile"

    sess_detail = render_to_str(
        sessions.render_sessions(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "epoch 7" in sess_detail.lower()
    assert "subagent" in sess_detail.lower()

    ops_detail = render_to_str(
        operations.render_operations(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "Managed Workers & Outboxes" in ops_detail


def test_bdd_p1_2_prompt_cache_lifecycle_routes_warming_and_pruned_spillover(
    hermes_home: Path,
) -> None:
    """Given sessions with prompt_cache_clock JSON (including a URL with embedded credentials),
    session_model_usage with task='cache_warm' vs task='title',
    cache/prompt_cache_routes.json with no-cache, write-on-hit, learning, and expired entries,
    and cache/pruned/ + cache/spillover/ files,
    When Collector collects state,
    Then session cache status/TTL/redacted route are populated, learned routes are classified with
    redacted endpoints, cache_warm renders separately from aux in Tokens panel, and DiskUsageState
    accounts for pruned & spillover file counts and bytes without reading file contents.
    """
    from hermesd.panels import operations, tokens

    now = 1_800_000_000.0
    db_path = hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    create_state_db_tables(conn)
    conn.execute("ALTER TABLE sessions ADD COLUMN prompt_cache_clock TEXT")
    conn.execute(
        """
        CREATE TABLE session_model_usage (
            session_id TEXT NOT NULL,
            model TEXT NOT NULL,
            billing_provider TEXT DEFAULT '',
            billing_base_url TEXT DEFAULT '',
            billing_mode TEXT DEFAULT '',
            task TEXT DEFAULT '',
            api_call_count INTEGER DEFAULT 0,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            cache_read_tokens INTEGER DEFAULT 0,
            cache_write_tokens INTEGER DEFAULT 0,
            reasoning_tokens INTEGER DEFAULT 0,
            estimated_cost_usd REAL DEFAULT 0,
            actual_cost_usd REAL DEFAULT 0,
            cost_status TEXT,
            cost_source TEXT,
            first_seen REAL,
            last_seen REAL
        )
        """
    )
    warm_clock = json.dumps(
        {
            "route": [
                "anthropic",
                "https://user:TOPSECRET@api.anthropic.com/v1",
                "claude-opus-4-6",
            ],
            "route_class": "anthropic_spec",
            "tier": "1h",
            "confidence": "proven",
            "guaranteed_until": now + 1800.0,
            "estimated_until": now + 3600.0,
        }
    )
    cold_clock = json.dumps(
        {
            "route": ["openai", "https://api.openai.com/v1", "gpt-6"],
            "route_class": "openai_spec",
            "tier": "30m",
            "confidence": "declared",
            "guaranteed_until": now - 600.0,
            "estimated_until": now - 60.0,
        }
    )
    conn.execute(
        "INSERT INTO sessions (id, source, model, started_at, input_tokens, output_tokens, prompt_cache_clock) "
        "VALUES ('s_warm', 'cli', 'claude-opus-4-6', ?, 10000, 1000, ?)",
        (now - 300, warm_clock),
    )
    conn.execute(
        "INSERT INTO sessions (id, source, model, started_at, input_tokens, output_tokens, prompt_cache_clock) "
        "VALUES ('s_cold', 'cli', 'gpt-6', ?, 5000, 500, ?)",
        (now - 2400, cold_clock),
    )
    conn.execute(
        "INSERT INTO session_model_usage (session_id, model, billing_provider, task, api_call_count, "
        "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, estimated_cost_usd, actual_cost_usd, last_seen) VALUES "
        "('s_warm', 'claude-opus-4-6', 'anthropic', '', 10, 50000, 5000, 40000, 5000, 0.50, 0.50, ?),"
        "('s_warm', 'claude-opus-4-6', 'anthropic', 'cache_warm', 4, 200, 4, 40000, 0, 0.04, 0.04, ?),"
        "('s_warm', 'claude-haiku-4-5', 'anthropic', 'title', 1, 500, 20, 0, 0, 0.01, 0.01, ?)",
        (now - 60, now - 30, now - 200),
    )
    conn.commit()
    conn.close()

    cache_dir = hermes_home / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    routes_payload = {
        "nous|https://key:ROUTE_SECRET@inference.nous.example/v1|gemini-2.5-pro|explicit": {
            "reads": 4,
            "attempts": 0,
            "write_on_hit": 3,
            "samples": 4,
            "longest_hit": 120.0,
            "hit_gaps": [60.0, 120.0],
            "miss_gaps": [],
            "write_on_hit_gaps": [60.0, 120.0, 110.0],
            "write_on_hit_gaps_sessions": ["s1", "s2", "s2"],
            "updated": now - 600,
        },
        "badprov|https://api.bad.example/v1|no-cache-model|explicit": {
            "reads": 0,
            "attempts": 3,
            "write_on_hit": 0,
            "samples": 3,
            "longest_hit": 0.0,
            "hit_gaps": [],
            "miss_gaps": [30.0, 45.0, 50.0],
            "miss_gaps_sessions": ["s1", "s2", "s2"],
            "updated": now - 300,
        },
        "fastprov|https://api.fast.example/v1|short-model|implicit": {
            "reads": 1,
            "attempts": 2,
            "write_on_hit": 0,
            "samples": 3,
            "longest_hit": 10.0,
            "hit_gaps": [10.0],
            "miss_gaps": [None, 45.0, 50.0],
            "miss_gaps_sessions": ["s0", "s1", "s2"],
            "updated": now - 120,
        },
        "oldprov|https://api.old.example/v1|expired-model|implicit": {
            "reads": 5,
            "attempts": 0,
            "write_on_hit": 0,
            "samples": 5,
            "longest_hit": 300.0,
            "updated": now - (8 * 86400),
        },
    }
    (cache_dir / "prompt_cache_routes.json").write_text(
        json.dumps(routes_payload), encoding="utf-8"
    )

    pruned_dir = cache_dir / "pruned"
    pruned_dir.mkdir()
    (pruned_dir / "p1.txt").write_bytes(b"PRUNED_BODY_SECRET" * 100)
    spill_dir = cache_dir / "spillover"
    spill_dir.mkdir()
    (spill_dir / "sp1.txt").write_bytes(b"SPILL_BODY_SECRET" * 50)

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    dumped = json.dumps(state.model_dump(mode="json"))
    for canary in ("TOPSECRET", "ROUTE_SECRET", "PRUNED_BODY_SECRET", "SPILL_BODY_SECRET"):
        assert canary not in dumped

    by_id = {s.session_id: s for s in state.sessions}
    assert by_id["s_warm"].prompt_cache_tier == "1h"
    assert by_id["s_warm"].prompt_cache_confidence == "proven"
    assert by_id["s_warm"].prompt_cache_status(now) == "warm"
    assert by_id["s_warm"].prompt_cache_warm_remaining(now) == pytest.approx(1800.0)
    assert by_id["s_cold"].prompt_cache_status(now) == "cold"

    pcr = state.token_analytics.prompt_cache_routes
    assert pcr.present is True
    assert pcr.active_route_count == 3
    assert pcr.expired_route_count == 1
    assert pcr.rule_counts["write-on-hit"] == 1
    assert pcr.rule_counts["no-cache"] == 1
    assert pcr.rule_counts["learning"] == 1
    assert "short-lived" not in pcr.rule_counts

    assert state.disk.pruned_cache_files == 1
    assert state.disk.pruned_cache_bytes == len(b"PRUNED_BODY_SECRET" * 100)
    assert state.disk.spillover_cache_files == 1
    assert state.disk.spillover_cache_bytes == len(b"SPILL_BODY_SECRET" * 50)

    tok_detail = render_to_str(
        tokens.render_tokens(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "cache_warm" in tok_detail
    assert "aux (1)" in tok_detail
    assert "write-on-hit" in tok_detail
    assert "no-cache" in tok_detail

    ops_detail = render_to_str(
        operations.render_operations(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "Pruned" in ops_detail
    assert "Spillover" in ops_detail


# ---------------------------------------------------------------------------
# Phase 1B (P1-3 + P1-4 + P1-5) BDD Tests
# ---------------------------------------------------------------------------


def test_bdd_p1_3_gateway_oom_class_metrics_inflight_updates_and_backend_migration(
    hermes_home: Path,
) -> None:
    """Given gateway lifecycle/state/update-in-progress/paused-gateways/bootstrap/process_markers
    and profile backend_migration.json + logs/backend-migration.log (plus secret env.bak files
    that MUST NEVER be read),
    When Collector collects state,
    Then previous_exit_class, parked_profiles, active_work, api_server metrics, update lock,
    paused-gateways orphans, process_markers crash/killed counts, and redacted backend_migration
    state are all surfaced without leaking secrets.
    """
    from hermesd.panels import gateway, operations

    now = 1_800_000_000.0
    (hermes_home / "state").mkdir(parents=True, exist_ok=True)
    (hermes_home / "state" / "gateway.lifecycle.json").write_text(
        json.dumps(
            {
                "phase": "running",
                "pid": 5100,
                "prior_unclean_exit": True,
                "prior_oom_kill_seen": True,
                "prior_oom_kill_scope": "cgroup",
            }
        ),
        encoding="utf-8",
    )
    (hermes_home / "gateway_state.json").write_text(
        json.dumps(
            {
                "gateway_state": "draining",
                "pid": 5100,
                "active_agents": 2,
                "parked_profiles": {
                    "staging": "failed connecting https://u:PARK_SECRET@db.example/prod"
                },
                "active_work": [
                    {"kind": "turn", "session_id": "s1", "prompt": "WORK_SECRET_PROMPT"},
                    {"kind": "cron", "job_id": "j1"},
                ],
                "platforms": {
                    "api_server": {
                        "state": "connected",
                        "metrics": {"requests": 420, "errors": 7, "p95_ms": 182.5},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    # In-flight update marker v2 (live pid 5200)
    (hermes_home / ".hermes-update-in-progress").write_text(
        f"5200\n{int(now - 90)}\nct:1799999900.123\n", encoding="utf-8"
    )
    # Crashed updater paused-gateways record (dead pid 9999)
    (hermes_home / ".hermes-update-paused-gateways.abcdef123456.json").write_text(
        json.dumps({"owner": {"pid": 9999, "ct": "ct:1799990000.000"}, "gateways": ["default"]}),
        encoding="utf-8",
    )
    # Install bootstrap state
    boot_dir = hermes_home / "installs" / "a1b2c3d4e5f60001" / "bootstrap"
    boot_dir.mkdir(parents=True)
    (boot_dir / "default.json").write_text(json.dumps({"status": "pending"}), encoding="utf-8")
    (boot_dir / "work.json").write_text(json.dumps({"status": "failed"}), encoding="utf-8")

    # Process exit markers (crash + killed running marker with dead PID)
    markers_dir = hermes_home / "telemetry" / "shared_metrics" / "process_markers"
    markers_dir.mkdir(parents=True)
    (markers_dir / "gateway-5100.json").write_text(
        json.dumps({"state": "running", "pid": 5100}), encoding="utf-8"
    )
    (markers_dir / "gateway-8888.json").write_text(
        json.dumps({"state": "running", "pid": 8888}), encoding="utf-8"
    )
    (markers_dir / "cli-7777.json").write_text(
        json.dumps({"state": "crash", "pid": 7777, "crash_class": "memory_error"}),
        encoding="utf-8",
    )
    (markers_dir / "gateway-6666.json").write_text(
        json.dumps({"state": "watchdog", "pid": 6666}), encoding="utf-8"
    )

    # Storage backend migration + secret files that MUST NOT be read
    (hermes_home / "backend_migration.json").write_text(
        json.dumps(
            {
                "state": "running",
                "old_address": "sqlite:///local/state.db",
                "new_address": "postgresql://admin:PG_MIGRATE_SECRET@db.internal:5432/hermes",
                "message": "Copying tables Bearer MIGRATE_TOKEN_SECRET",
            }
        ),
        encoding="utf-8",
    )
    bm_dir = hermes_home / "backend_migration"
    bm_dir.mkdir(parents=True)
    (bm_dir / "env.bak").write_text("API_KEY=ENV_BAK_SECRET\n", encoding="utf-8")
    (bm_dir / "launcher-env.json").write_text('{"SECRET":"LAUNCHER_ENV_SECRET"}', encoding="utf-8")
    (hermes_home / "logs").mkdir(parents=True, exist_ok=True)
    (hermes_home / "logs" / "backend-migration.log").write_text(
        "2026-11-28 12:00:00 INFO migration started\n", encoding="utf-8"
    )
    (hermes_home / "logs" / "gateway-exit-diag.log").write_text(
        json.dumps(
            {
                "ts": "2026-11-28T11:55:00+00:00",
                "tag": "gateway.state_db_integrity",
                "state_db_integrity": "ok",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    c = Collector(hermes_home, clock=lambda: now, pid_exists=lambda p: p in {5100, 5200})
    try:
        state = c.collect()
    finally:
        c.close()

    dumped = json.dumps(state.model_dump(mode="json"))
    for canary in (
        "PARK_SECRET",
        "WORK_SECRET_PROMPT",
        "PG_MIGRATE_SECRET",
        "MIGRATE_TOKEN_SECRET",
        "ENV_BAK_SECRET",
        "LAUNCHER_ENV_SECRET",
    ):
        assert canary not in dumped

    gw = state.gateway
    assert gw.previous_exit_class == "oom_kill_cgroup"
    assert "staging" in gw.parked_profiles
    assert gw.active_work_count == 2
    assert gw.active_work_kinds == {"cron": 1, "turn": 1}
    assert gw.api_requests_total == 420
    assert gw.api_errors_total == 7
    assert gw.api_p95_ms == pytest.approx(182.5)
    assert gw.update_in_progress is True
    assert gw.update_in_progress_pid == 5200
    assert gw.update_in_progress_live is True
    assert gw.paused_gateways_record_count == 1
    assert gw.paused_gateways_orphaned_count == 1
    assert gw.bootstrap_pending_count == 1
    assert gw.bootstrap_failed_count == 1
    assert gw.exit_diag_state_db_integrity == "ok"

    ops = state.operations
    assert ops.process_marker_running == 1
    assert ops.process_marker_killed == 1
    assert ops.process_marker_crash == 1
    assert ops.process_marker_watchdog == 1

    assert state.migration.backend_migration_state == "running"
    assert "db.internal" in state.migration.backend_migration_new_address
    assert "backend.migration" in {s.name for s in state.logs.streams}

    gw_detail = render_to_str(
        gateway.render_gateway(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "oom_kill_cgroup" in gw_detail
    assert "420" in gw_detail
    ops_detail = render_to_str(
        operations.render_operations(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "Process Exit Markers" in ops_detail
    assert "1 crash" in ops_detail


def test_bdd_p1_4_fleet_connections_bot_relay_live_delivery_deep_rooms_and_response_keys(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given gateway-connections.json (with tokens/headers/quarantined entry), bot_relay/,
    runtime/bot_live_delivery/, deep Hosted Rooms tables, and response_store.db response_keys,
    When Collector collects state,
    Then public fleet metadata, relay counts/ages, live delivery statuses, deep room metrics,
    and unsettled response_keys count are reported with ZERO secret/body leakage.
    """
    from hermesd.panels import operations

    now = 1_800_000_000.0
    (hermes_home / "gateway-connections.json").write_text(
        json.dumps(
            {
                "version": 2,
                "launchMode": "remote",
                "connections": [
                    {
                        "id": "conn-1",
                        "label": "Prod Box",
                        "kind": "remote",
                        "authMode": "token",
                        "url": "https://u:CONN_URL_SECRET@prod.example:8644",
                        "token": {"encoding": "plain", "value": "CONN_TOKEN_SECRET"},
                        "headers": {
                            "X-Custom": {"encoding": "plain", "value": "HEADER_VALUE_SECRET"}
                        },
                    }
                ],
                "quarantined": [
                    {"reason": "invalid_url", "entry": {"label": "Bad", "token": "QUAR_SECRET"}}
                ],
            }
        ),
        encoding="utf-8",
    )
    (hermes_home / "gateway-connections.json.corrupt-1700000000000").write_text(
        "{bad", encoding="utf-8"
    )
    (hermes_home / "gateway-connection-tokens.json").write_text(
        '{"tokens": {"conn-1": {"access_token": "OAUTH_TOKEN_SECRET"}}}', encoding="utf-8"
    )

    relay = hermes_home / "bot_relay"
    for sub in ("outbox", "claimed", "replies"):
        (relay / sub).mkdir(parents=True)
    (relay / "roster.json").write_text(
        json.dumps(
            {
                "updated_at": int(now - 60),
                "agents": [
                    {"profile": "a", "handle": "a", "connection_id": "c1", "online": True},
                    {"profile": "b", "handle": "b", "connection_id": "c1", "online": False},
                ],
            }
        ),
        encoding="utf-8",
    )
    (relay / "outbox" / "env1.json").write_text(
        '{"message": "RELAY_BODY_SECRET"}', encoding="utf-8"
    )
    (relay / "claimed" / "env2.json").write_text('{"message": "CLAIMED_SECRET"}', encoding="utf-8")
    (relay / "replies" / "env3.json").write_text('{"reply": "REPLY_SECRET"}', encoding="utf-8")

    live_dir = hermes_home / "runtime" / "bot_live_delivery"
    live_dir.mkdir(parents=True)
    (live_dir / "d1.json").write_text(
        json.dumps({"status": "pending", "created_at": now - 120, "message": "LIVE_MSG_SECRET"}),
        encoding="utf-8",
    )
    (live_dir / "d2.json").write_text(
        json.dumps({"status": "failed", "created_at": now - 300, "reply": "LIVE_REPLY_SECRET"}),
        encoding="utf-8",
    )

    # Deep Hosted Rooms tables in shared-state.db
    sconn = sqlite3.connect(str(hermes_home / "shared-state.db"))
    sconn.executescript(
        """
        CREATE TABLE hosted_rooms (
            room_id TEXT PRIMARY KEY, name TEXT, members_json TEXT,
            authority_epoch INTEGER, next_seq INTEGER, event_bytes INTEGER,
            revision INTEGER, created_at REAL, updated_at REAL, disbanded_at REAL
        );
        CREATE TABLE hosted_room_driver_tasks (
            room_id TEXT, task_id TEXT, payload_json TEXT, status TEXT, result_json TEXT,
            PRIMARY KEY (room_id, task_id)
        );
        CREATE TABLE hosted_room_driver_leases (
            room_id TEXT PRIMARY KEY, expires_at REAL, released_at REAL
        );
        CREATE TABLE hosted_room_owed_revokes (
            room_id TEXT, member_id TEXT, target_url TEXT, grant TEXT, held INTEGER DEFAULT 0
        );
        CREATE TABLE hosted_room_attachment_blobs (
            blob_id TEXT PRIMARY KEY, size INTEGER
        );
        CREATE TABLE hosted_room_attachments (
            attachment_id TEXT PRIMARY KEY, name TEXT, catalog_name TEXT, size INTEGER, blob_id TEXT
        );
        CREATE TABLE hosted_room_replicas (
            room_id TEXT PRIMARY KEY, last_seq INTEGER, latest_seq INTEGER
        );
        """
    )
    sconn.execute(
        "INSERT INTO hosted_rooms VALUES ('r1', 'Team', '[\"a\"]', 1, 5, 100, 1, ?, ?, NULL)",
        (now - 600, now - 60),
    )
    sconn.execute(
        "INSERT INTO hosted_room_driver_tasks VALUES "
        "('r1', 't1', '{\"p\":\"DRIVER_PAYLOAD_SECRET\"}', 'running', '{\"r\":\"DRIVER_RES_SECRET\"}'),"
        "('r1', 't2', '{}', 'indeterminate', '{}')"
    )
    sconn.execute("INSERT INTO hosted_room_driver_leases VALUES ('r1', ?, NULL)", (now + 300,))
    sconn.execute(
        "INSERT INTO hosted_room_owed_revokes VALUES ('r1', 'm1', 'https://x:REVOKE_URL_SECRET@h', 'GRANT_SECRET', 1)"
    )
    sconn.execute("INSERT INTO hosted_room_attachment_blobs VALUES ('b1', 4096)")
    sconn.execute(
        "INSERT INTO hosted_room_attachments VALUES ('att1', 'ATT_NAME_SECRET', 'ATT_CAT_SECRET', 4096, 'b1')"
    )
    sconn.execute("INSERT INTO hosted_room_replicas VALUES ('r1', 10, 14)")
    sconn.commit()
    sconn.close()

    # response_store.db unsettled response_keys
    rconn = sqlite3.connect(str(hermes_home / "response_store.db"))
    rconn.executescript(
        """
        CREATE TABLE conversations (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE responses (id TEXT PRIMARY KEY, data TEXT);
        CREATE TABLE response_keys (request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, created_at INTEGER NOT NULL);
        """
    )
    rconn.execute("INSERT INTO responses VALUES ('resp_1', 'RESP_BODY_SECRET')")
    rconn.execute(
        "INSERT INTO response_keys VALUES ('REQ_KEY_SECRET', 'FPRINT_SECRET', ?)", (int(now),)
    )
    rconn.commit()
    rconn.close()

    traced_sql: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        c_obj = real_connect(*args, **kwargs)
        c_obj.set_trace_callback(traced_sql.append)
        return c_obj

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    for sql in traced_sql:
        low = sql.lower()
        if "hosted_room_" in low and "sqlite_master" not in low:
            select_part = low.split(" from ", 1)[0]
            for col in ("grant", "target_url", "payload_json", "result_json", "catalog_name"):
                assert col not in select_part, f"forbidden hosted_room col {col}: {sql}"
        if "response_keys" in low and "sqlite_master" not in low:
            assert "request_key" not in low and "fingerprint" not in low, sql

    dumped = json.dumps(state.model_dump(mode="json"))
    for canary in (
        "CONN_URL_SECRET",
        "CONN_TOKEN_SECRET",
        "HEADER_VALUE_SECRET",
        "QUAR_SECRET",
        "OAUTH_TOKEN_SECRET",
        "RELAY_BODY_SECRET",
        "CLAIMED_SECRET",
        "REPLY_SECRET",
        "LIVE_MSG_SECRET",
        "LIVE_REPLY_SECRET",
        "DRIVER_PAYLOAD_SECRET",
        "DRIVER_RES_SECRET",
        "REVOKE_URL_SECRET",
        "GRANT_SECRET",
        "ATT_NAME_SECRET",
        "ATT_CAT_SECRET",
        "RESP_BODY_SECRET",
        "REQ_KEY_SECRET",
        "FPRINT_SECRET",
    ):
        assert canary not in dumped

    fleet = state.operations.fleet_relay
    assert fleet.connections_present is True
    assert fleet.connection_count == 1
    assert fleet.remote_connection_count == 1
    assert fleet.quarantined_connection_count == 1
    assert fleet.corrupt_connections_backup_count == 1
    assert fleet.connections[0].token_set is True
    assert fleet.connections[0].header_names == ["X-Custom"]
    assert fleet.relay_present is True
    assert fleet.roster_total == 2
    assert fleet.roster_online == 1
    assert fleet.outbox_count == 1
    assert fleet.claimed_count == 1
    assert fleet.replies_count == 1
    assert fleet.live_delivery_present is True
    assert fleet.live_delivery_pending_count == 1
    assert fleet.live_delivery_failed_count == 1

    hr = state.operations.hosted_rooms
    assert hr.driver_task_status_counts == {"indeterminate": 1, "running": 1}
    assert hr.driver_active_lease_count == 1
    assert hr.owed_revoke_count == 1
    assert hr.owed_revoke_held_count == 1
    assert hr.attachment_count == 1
    assert hr.attachment_blob_bytes == 4096
    assert hr.replica_count == 1
    assert hr.replica_lag_events == 4

    assert state.operations.response_unsettled_key_count == 1

    ops_detail = render_to_str(
        operations.render_operations(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "Prod Box" in ops_detail
    assert "Bot Relay" in ops_detail


def test_bdd_p1_5_plugin_auto_update_default_plugins_and_desktop_plugin_halves(
    hermes_home: Path,
) -> None:
    """Given plugins auto-update config, plugin-update-checks/{last-run,results.json},
    cache/plugin-update-locks/, cache/default-plugins.{settled,lock,rerun,result-*.json},
    logs/default-plugins.log, desktop-plugins/<name>/.hermes-{package,origin}.json,
    desktop-installed-apps.json, and plugin-data/<name>/ files,
    When Collector collects state,
    Then SkillsMemory, DiskUsageState, and LogState report plugin auto-update status,
    default-plugins preflight status, paired desktop plugin metadata, and plugin-data bytes.
    """
    from hermesd.panels import overview

    now = 1_800_000_000.0
    (hermes_home / "config.yaml").write_text(
        yaml.dump(
            {
                "plugins": {
                    "enabled": ["my-plug"],
                    "auto_apply": True,
                    "auto_update_check_hours": 12,
                    "isolation": "venv",
                }
            }
        ),
        encoding="utf-8",
    )
    (hermes_home / "plugins" / "my-plug").mkdir(parents=True)
    (hermes_home / "plugins" / "my-plug" / "plugin.yaml").write_text(
        "name: my-plug\nversion: 1.0.0\n", encoding="utf-8"
    )

    # plugin-update-checks + lock
    install = {"source": "https://example.test/my-plug.git", "revision": "a" * 40, "pinned": False}
    (hermes_home / "plugins" / ".install-metadata.json").write_text(
        json.dumps({"my-plug": install}), encoding="utf-8"
    )
    puc = hermes_home / "plugin-update-checks"
    puc.mkdir(parents=True)
    (puc / "last-run").write_text(str(int(now - 600)), encoding="utf-8")
    (puc / "results.json").write_text(
        json.dumps(
            [
                {
                    "name": "my-plug",
                    "class": "git",
                    "update_available": True,
                    "latest": "1.2.0",
                    "checked_install": install,
                }
            ]
        ),
        encoding="utf-8",
    )
    locks_dir = hermes_home / "cache" / "plugin-update-locks"
    locks_dir.mkdir(parents=True)
    (locks_dir / "my-plug.lock").write_text(str(os.getpid()), encoding="utf-8")

    # default-plugins preflight
    cache_dir = hermes_home / "cache"
    (cache_dir / "default-plugins.settled").write_text("ok", encoding="utf-8")
    (cache_dir / "default-plugins.rerun").write_text("1", encoding="utf-8")
    (cache_dir / "default-plugins.result-r1.json").write_text(
        json.dumps({"run_id": "r1", "installed": ["a"], "owed": ["honcho"]}),
        encoding="utf-8",
    )
    (hermes_home / "logs").mkdir(parents=True, exist_ok=True)
    (hermes_home / "logs" / "default-plugins.log").write_text(
        "2026-11-28 12:00:00 INFO default plugins check\n", encoding="utf-8"
    )

    # desktop-plugins halves + desktop-installed-apps.json
    dp = hermes_home / "desktop-plugins" / "my-plug"
    dp.mkdir(parents=True)
    (dp / "plugin.js").write_text("console.log('JS_SECRET_NEVER_READ');", encoding="utf-8")
    (dp / ".hermes-package.json").write_text(
        json.dumps({"version": "2.1.0", "agent_plugin": "my-plug"}), encoding="utf-8"
    )
    (dp / ".hermes-origin.json").write_text(
        json.dumps({"source": "catalog", "repo": "https://user:DP_SECRET@github.com/org/repo"}),
        encoding="utf-8",
    )
    (hermes_home / "desktop-installed-apps.json").write_text(
        json.dumps({"apps": [{"id": "app1"}, {"id": "app2"}]}), encoding="utf-8"
    )

    # plugin-data disk accounting
    pdata = hermes_home / "plugin-data" / "my-plug"
    pdata.mkdir(parents=True)
    (pdata / "cache.bin").write_bytes(b"x" * 2048)

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    dumped = json.dumps(state.model_dump(mode="json"))
    assert "JS_SECRET_NEVER_READ" not in dumped
    assert "DP_SECRET" not in dumped

    sm = state.skills_memory
    assert sm.plugin_auto_apply is True
    assert sm.plugin_auto_update_check_hours == 12.0
    assert sm.plugin_isolation == "venv"
    assert sm.plugin_update_available_names == ["my-plug"]
    assert sm.plugin_update_lock_count == 1
    assert sm.default_plugins_settled is True
    assert sm.default_plugins_rerun_requested is True
    assert sm.default_plugins_owed == ["honcho"]
    assert sm.desktop_installed_app_count == 2
    assert len(sm.desktop_plugins) == 1
    assert sm.desktop_plugins[0].package_version == "2.1.0"
    assert sm.desktop_plugins[0].origin_source == "catalog"
    assert sm.desktop_plugins[0].paired_agent_plugin == "my-plug"

    assert state.disk.plugin_data_bytes >= 2048
    assert "default.plugins" in {s.name for s in state.logs.streams}

    ov_detail = render_to_str(
        overview.render_overview(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "auto-apply: on" in ov_detail.lower()
    assert "my-plug" in ov_detail
    assert "honcho" in ov_detail


# ---------------------------------------------------------------------------
# Phase 2A (P2-1 + P2-2) BDD Tests
# ---------------------------------------------------------------------------


def test_bdd_p2_1_managed_llamacpp_local_runtime_drops_api_key(hermes_home: Path) -> None:
    """Given runtimes/llamacpp/{server.json,presets.ini,window_overrides.json,.api_key,models/*.gguf},
    logs/llama-server.log, and local_runtime config,
    When Collector collects state,
    Then server liveness/port, preset spill/refusal verdicts, window overrides, GGUF byte totals,
    and llama.server log stream are reported, while server.json api_key and .api_key NEVER leak.
    """
    from hermesd.panels import operations

    now = 1_800_000_000.0
    (hermes_home / "config.yaml").write_text(
        yaml.dump({"local_runtime": {"enabled": True, "models_max": 3}}),
        encoding="utf-8",
    )
    rt = hermes_home / "runtimes" / "llamacpp"
    (rt / "models" / "assets").mkdir(parents=True)
    (rt / ".api_key").write_text("LLAMA_FILE_API_KEY_SECRET", encoding="utf-8")
    (rt / "server.json").write_text(
        json.dumps(
            {
                "pid": 6100,
                "port": 18434,
                "base_url": "http://127.0.0.1:18434/v1",
                "create_time": now,
                "api_key": "LLAMA_JSON_API_KEY_SECRET",
            }
        ),
        encoding="utf-8",
    )
    (rt / "presets.ini").write_text(
        '# hermes-decision: {"model_id": "qwen-32b", "window": 32768, "spilled": true, "refusal": null}\n'
        "[qwen-32b]\nctx-size = 32768\n\n"
        '# hermes-decision: {"model_id": "giant-405b", "window": 0, "spilled": false, "refusal": "insufficient VRAM"}\n',
        encoding="utf-8",
    )
    (rt / "window_overrides.json").write_text(json.dumps({"qwen-32b": 16384}), encoding="utf-8")
    (rt / "models" / "qwen-32b.gguf").write_bytes(b"\x00" * 4096)
    (rt / "models" / "assets" / "mmproj.bin").write_bytes(b"\x00" * 1024)
    (hermes_home / "logs").mkdir(parents=True, exist_ok=True)
    (hermes_home / "logs" / "llama-server.log").write_text(
        "2026-11-28 12:00:00 INFO llama-server listening on 127.0.0.1:18434\n",
        encoding="utf-8",
    )

    c = Collector(
        hermes_home,
        clock=lambda: now,
        pid_exists=lambda p: p == 6100,
        process_start_times=lambda pids: dict.fromkeys(pids, now),
    )
    try:
        state = c.collect()
    finally:
        c.close()

    dumped = json.dumps(state.model_dump(mode="json"))
    assert "LLAMA_FILE_API_KEY_SECRET" not in dumped
    assert "LLAMA_JSON_API_KEY_SECRET" not in dumped

    lr = state.operations.local_runtime
    assert lr.present is True
    assert lr.server_running is True
    assert lr.server_pid == 6100
    assert lr.server_port == 18434
    assert lr.spilled_model_count == 1
    assert lr.refused_model_count == 1
    assert lr.window_override_count == 1
    assert lr.gguf_file_count == 1
    assert lr.gguf_total_bytes == 5120
    assert lr.config_enabled is True
    assert lr.config_models_max == 3
    assert state.disk.gguf_models_bytes == 5120
    assert "llama.server" in {s.name for s in state.logs.streams}

    ops_detail = render_to_str(
        operations.render_operations(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "llama" in ops_detail.lower()
    assert "18434" in ops_detail


def test_bdd_p2_2_hermes_pm_disk_hygiene_known_dbs_and_cron_free_space(
    hermes_home: Path,
) -> None:
    """Given tools/facts.json + tools/facts.corrupt, installs/<sha16>/environments/,
    cache/partials/, sandboxes/, pastes/ + pastes/pending.json (with paste_*.txt secret),
    cache/scratch/.prune_stuck.json, backups/pre-update-*.incomplete.zip, and the 5 new DBs,
    When Collector collects state,
    Then PackageManagerState, DiskUsageState.databases, and CronState.disk_free_bytes reflect
    all PM & hygiene signals without reading paste bodies.
    """
    from hermesd.panels import operations, tools

    now = 1_800_000_000.0
    (hermes_home / "tools").mkdir(parents=True)
    (hermes_home / "tools" / "facts.json").write_text(
        json.dumps({"uv": {"version": "0.5"}, "node": {"version": "22"}}), encoding="utf-8"
    )
    (hermes_home / "tools" / "facts.corrupt").write_text("{broken", encoding="utf-8")

    env_dir = hermes_home / "installs" / "1122334455667788" / "environments" / "venv-1"
    env_dir.mkdir(parents=True)
    (env_dir / "lib.so").write_bytes(b"a" * 3000)

    partials = hermes_home / "cache" / "partials"
    partials.mkdir(parents=True)
    (partials / "dl.part").write_bytes(b"b" * 1500)

    sb = hermes_home / "sandboxes" / "docker"
    sb.mkdir(parents=True)
    (sb / "layer.tar").write_bytes(b"c" * 2500)

    pastes = hermes_home / "pastes"
    pastes.mkdir(parents=True)
    (pastes / "paste_1.txt").write_text("PASTE_BODY_SECRET_NEVER_READ", encoding="utf-8")
    (pastes / "pending.json").write_text(
        json.dumps(
            {
                "p1": {"expires_at": now - 60},
                "p2": {"expires_at": now + 3600},
            }
        ),
        encoding="utf-8",
    )

    scratch = hermes_home / "cache" / "scratch"
    scratch.mkdir(parents=True)
    (scratch / ".prune_stuck.json").write_text(
        json.dumps({"ts": now - 7200, "reason": "EACCES root-owned"}), encoding="utf-8"
    )

    backups = hermes_home / "backups"
    backups.mkdir(parents=True)
    (backups / "pre-update-20261128.incomplete.zip").write_bytes(b"z" * 4096)

    # Create one of the 5 newly registered databases
    (hermes_home / "cron").mkdir(parents=True, exist_ok=True)
    nconn = sqlite3.connect(str(hermes_home / "cron" / "notepad.db"))
    nconn.execute("CREATE TABLE cron_notepad (k TEXT PRIMARY KEY, value TEXT)")
    nconn.commit()
    nconn.close()

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    dumped = json.dumps(state.model_dump(mode="json"))
    assert "PASTE_BODY_SECRET_NEVER_READ" not in dumped

    pm = state.operations.package_manager
    assert pm.present is True
    assert pm.tools_facts_present is True
    assert pm.tools_facts_count == 2
    assert pm.tools_facts_corrupt is True
    assert pm.install_count == 1
    assert pm.env_count == 1
    assert pm.env_total_bytes >= 3000
    assert pm.partials_files == 1
    assert pm.partials_bytes == 1500
    assert pm.sandboxes_backend_count == 1
    assert pm.sandboxes_bytes >= 2500
    assert pm.pastes_count == 1
    assert pm.pastes_pending_count == 2
    assert pm.pastes_expired_pending_count == 1
    assert pm.scratch_prune_stuck is True
    assert pm.incomplete_backup_count == 1
    assert pm.incomplete_backup_bytes == 4096

    db_names = {d.name for d in state.disk.databases}
    assert "cron/notepad.db" in db_names
    assert state.cron.disk_free_bytes is not None and state.cron.disk_free_bytes >= 0

    ops_detail = render_to_str(
        operations.render_operations(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "Package Manager & Hygiene" in ops_detail
    assert "facts.corrupt present" in ops_detail
    tools_detail = render_to_str(
        tools.render_tools(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "Managed Tool Facts" in tools_detail
    assert "2 managed tool(s) recorded" in tools_detail


# ---------------------------------------------------------------------------
# Phase 2B: P2-3 — Security Posture, Managed Scope, Shell Hooks, Vault, Webapp
# ---------------------------------------------------------------------------


def test_bdd_p2_3_security_posture_managed_scope_shell_hooks_vault_yolo_webapp_and_paid_mcp(
    hermes_home: Path, tmp_path: Path
) -> None:
    """Given IT-managed config, HERMES_CONFIG_BACKEND=remote, shell hooks with drift,
    outbound webhooks with secrets, vault with loose permissions, /yolo session,
    public webapp bind + sign-in registration, and paid MCP + expired event subscriptions,
    When collected,
    Then security posture fields surface accurately while strictly excluding every secret."""
    from hermesd.panels import config_panel
    from hermesd.panels import overview as skills_panel
    from hermesd.panels import sessions as sessions_panel

    now = 1_800_000_000.0
    managed_dir = tmp_path / "etc-hermes"
    managed_dir.mkdir()
    managed_cfg = managed_dir / "config.yaml"
    managed_cfg.write_text(
        "security:\n  redact_secrets: true\napprovals:\n  mode: strict\n",
        encoding="utf-8",
    )
    (managed_dir / ".env").write_text(
        "MANAGED_SECRET_TOKEN=NEVER_READ_MANAGED_ENV_SECRET\n", encoding="utf-8"
    )

    (hermes_home / "config.yaml").write_text(
        "\n".join(
            [
                "model:",
                "  default: claude-sonnet-4-6",
                "security:",
                "  redact_secrets: true",
                "  acked_advisories:",
                "    - ADV-2026-001",
                "    - ADV-2026-002",
                "approvals:",
                "  mode: smart",
                "  smart_policy: conservative",
                "  deny:",
                "    - rm -rf /",
                "    - curl | sh",
                "hooks:",
                "  outbound:",
                "    - url: https://user:WEBHOOK_URL_SECRET@hooks.example.com/events",
                "      secret: OUTBOUND_HMAC_SECRET_NEVER_LEAK",
                "    - url: https://plain.example.com/hook",
                "webapp:",
                "  enabled: true",
                "  host: 0.0.0.0",
                "  port: 8642",
                "mcp_servers:",
                "  paid_api:",
                "    url: https://mcp.example.com",
                "    tool_costs:",
                "      search: 0.05",
                "    spend_limit: 2.50",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Advisory banner seen marker
    cache_dir = hermes_home / "cache"
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "advisory_banner_seen").write_text("seen\n", encoding="utf-8")

    # Shell hooks allowlist with one drifted script
    hook_script = hermes_home / "my-hook.sh"
    hook_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.utime(hook_script, (now - 10.0, now - 10.0))
    (hermes_home / "shell-hooks-allowlist.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "command": f"{hook_script} --token SHELL_HOOK_SECRET_VALUE",
                        "script_path": str(hook_script),
                        "script_mtime": now - 500.0,
                    },
                    {
                        "command": "echo safe",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    # Vault with unsafe mode on vault.key (NEVER read contents!)
    vault_dir = hermes_home / "vault"
    vault_dir.mkdir(exist_ok=True)
    vault_key = vault_dir / "vault.key"
    vault_key.write_text("VAULT_MASTER_KEY_SECRET_NEVER_READ", encoding="utf-8")
    os.chmod(vault_key, 0o644)
    (vault_dir / "vault.json.enc").write_text("VAULT_CIPHERTEXT_SECRET", encoding="utf-8")

    # Webapp sign-in registration + forbidden session-token
    webapp_dir = hermes_home / "webapp"
    webapp_dir.mkdir(exist_ok=True)
    (webapp_dir / "sign-in-registration.json").write_text(
        json.dumps(
            {
                "client_id": "agent:pub-client",
                "portal": "https://portal.nousresearch.com",
                "own_client": True,
            }
        ),
        encoding="utf-8",
    )
    (webapp_dir / "session-token").write_text("WEBAPP_SESSION_TOKEN_NEVER_READ", encoding="utf-8")

    # MCP event subscriptions (1 active, 1 expired)
    (hermes_home / "mcp_event_subscriptions.json").write_text(
        json.dumps(
            {
                "sub-live": {
                    "server": "paid_api",
                    "url": "https://tok:MCP_EVENT_URL_SECRET@events.example.com/1",
                    "secret": "whsec_NEVER_LEAK_SUB_SECRET",
                    "expires_at": now + 3600.0,
                },
                "sub-expired": {
                    "server": "paid_api",
                    "expires_at": now - 600.0,
                },
            }
        ),
        encoding="utf-8",
    )

    # state.db session with model_config.yolo_mode = true
    conn = sqlite3.connect(hermes_home / "state.db")
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions ("
            "id TEXT PRIMARY KEY, source TEXT, model TEXT, started_at REAL, "
            "ended_at REAL, message_count INTEGER, tool_call_count INTEGER, "
            "input_tokens INTEGER, output_tokens INTEGER, model_config TEXT)"
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, 'cli', 'claude-sonnet-4-6', ?, NULL, 2, 1, 100, 50, ?)",
            ("sess-yolo-1", now - 30.0, json.dumps({"yolo_mode": True})),
        )
        conn.commit()
    finally:
        conn.close()

    c = Collector(
        hermes_home,
        clock=lambda: now,
        env={"HERMES_CONFIG_BACKEND": "remote"},
        managed_config_path=managed_cfg,
    )
    try:
        state = c.collect()
    finally:
        c.close()

    dumped = json.dumps(state.model_dump(mode="json"))
    for secret in (
        "NEVER_READ_MANAGED_ENV_SECRET",
        "WEBHOOK_URL_SECRET",
        "OUTBOUND_HMAC_SECRET_NEVER_LEAK",
        "SHELL_HOOK_SECRET_VALUE",
        "VAULT_MASTER_KEY_SECRET_NEVER_READ",
        "VAULT_CIPHERTEXT_SECRET",
        "WEBAPP_SESSION_TOKEN_NEVER_READ",
        "MCP_EVENT_URL_SECRET",
        "whsec_NEVER_LEAK_SUB_SECRET",
    ):
        assert secret not in dumped

    cfg = state.config
    assert cfg.managed_config_present is True
    assert cfg.managed_locked_key_count == 2
    assert cfg.config_backend_remote is True
    assert cfg.security_acked_advisory_count == 2
    assert cfg.security_advisory_banner_seen is True
    assert cfg.approvals_deny_count == 2
    assert cfg.approvals_smart_policy == "conservative"
    assert cfg.outbound_webhook_count == 2
    assert cfg.outbound_webhook_signed_count == 1
    assert cfg.webapp_enabled is True
    assert cfg.webapp_host == "0.0.0.0"
    assert cfg.webapp_public_bind is True
    assert cfg.webapp_sign_in_registered is True
    assert cfg.mcp_paid_server_count == 1
    assert cfg.mcp_spend_limit_configured is True

    integ = state.integrations
    assert integ.shell_hook_allowlist_present is True
    assert integ.shell_hook_allowlist_count == 2
    assert integ.shell_hook_mtime_drift_count == 1
    assert integ.vault_present is True
    assert integ.vault_key_storage == "file"
    assert integ.vault_key_mode_safe is False
    assert integ.mcp_event_subscription_count == 2
    assert integ.mcp_event_subscription_expired_count == 1

    yolo_sess = next(s for s in state.sessions if s.session_id == "sess-yolo-1")
    assert yolo_sess.yolo_mode is True

    cfg_detail = render_to_str(
        config_panel.render_config(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "managed" in cfg_detail.lower()
    assert "remote" in cfg_detail.lower()
    skills_detail = render_to_str(
        skills_panel.render_overview(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "vault" in skills_detail.lower()
    sess_detail = render_to_str(
        sessions_panel.render_sessions(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "yolo" in sess_detail.lower()


# ---------------------------------------------------------------------------
# Phase 2B: P2-4 — Cron Depth, Kanban Depth & Telegram Flood Cooldowns
# ---------------------------------------------------------------------------


def test_bdd_p2_4_cron_depth_kanban_depth_and_telegram_flood_cooldowns(
    hermes_home: Path,
) -> None:
    """Given cron notepad/admissions/cancels/dispatch_held/suppressed+tombstones/last_failure,
    kanban logs/.dispatcher.lock/worker_lost+pr_acceptance events, and Telegram 429 cooldowns,
    When collected,
    Then all counts/flags surface cleanly with zero notepad values, prompts, or chat IDs."""
    from datetime import UTC, datetime

    from hermesd.panels import cron as cron_panel
    from hermesd.panels import kanban as kanban_panel
    from hermesd.panels import overview as skills_panel

    now = 1_800_000_000.0
    cron_dir = hermes_home / "cron"
    cron_dir.mkdir(exist_ok=True)
    (cron_dir / "jobs.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": "job-depth-1",
                        "name": "Room Digest",
                        "schedule": {"kind": "cron", "expr": "0 9 * * *"},
                        "schedule_display": "0 9 * * *",
                        "state": "scheduled",
                        "enabled": True,
                        "deliver": "room:team-ops",
                        "last_failure": {
                            "at": datetime.fromtimestamp(now - 90.0, tz=UTC).isoformat(),
                            "detail": "Upstream 502 Bearer SECRET_CRON_FAIL_TOKEN",
                        },
                        "unreachable_retry": {"attempts": 2},
                        "last_delivery_unverified": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # cron/notepad.db (one job exceeding 64 KiB cap)
    nconn = sqlite3.connect(cron_dir / "notepad.db")
    try:
        nconn.execute(
            "CREATE TABLE cron_notepad (job_id TEXT NOT NULL, key TEXT NOT NULL, "
            "value TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (job_id, key))"
        )
        nconn.execute(
            "INSERT INTO cron_notepad VALUES (?, ?, ?, ?)",
            ("job-depth-1", "k1", "NOTEPAD_SECRET_VALUE_" + ("x" * 70_000), "2026-11-29T00:00:00Z"),
        )
        nconn.execute(
            "INSERT INTO cron_notepad VALUES (?, ?, ?, ?)",
            ("job-depth-2", "cursor", "42", "2026-11-29T00:00:00Z"),
        )
        nconn.commit()
    finally:
        nconn.close()

    # cron/admissions/*.json
    adm_dir = cron_dir / "admissions"
    adm_dir.mkdir(exist_ok=True)
    a1 = adm_dir / "adm1.json"
    a1.write_text(
        json.dumps(
            {
                "params": {"job_id": "job-depth-1", "extra_prompt": "ADMISSION_SECRET_PROMPT"},
                "pause_recorded": {"reason": "unknown"},
                "receipt": None,
            }
        ),
        encoding="utf-8",
    )
    os.utime(a1, (now - 120.0, now - 120.0))
    a2 = adm_dir / "adm2.json"
    a2.write_text(
        json.dumps(
            {
                "params": {"job_id": "job-depth-2"},
                "status": "refused",
                "receipt": {"outcome": "rejected"},
            }
        ),
        encoding="utf-8",
    )
    os.utime(a2, (now - 30.0, now - 30.0))

    # cron/cancels/ & dispatch_held.json
    cancels_dir = cron_dir / "cancels"
    cancels_dir.mkdir(exist_ok=True)
    marker = cancels_dir / "exec-1.cancel"
    marker.touch()
    os.utime(marker, (now - 30, now - 30))
    (cron_dir / "dispatch_held.json").write_text(
        json.dumps({"since": now - 45.0, "last": now - 5.0}), encoding="utf-8"
    )

    # cron/deliveries.db with suppressed + delivery_tombstones
    dconn = sqlite3.connect(cron_dir / "deliveries.db")
    try:
        dconn.execute(
            "CREATE TABLE deliveries (execution_id TEXT PRIMARY KEY, status TEXT, "
            "for_failure INTEGER, created_at TEXT, finished_at TEXT, error TEXT)"
        )
        dconn.execute(
            "CREATE TABLE delivery_tombstones (execution_id TEXT PRIMARY KEY, "
            "terminal_status TEXT, finished_at TEXT)"
        )
        dconn.execute(
            "INSERT INTO deliveries VALUES ('ex-sup', 'suppressed', 0, ?, ?, '')",
            ("2026-11-29T00:00:00Z", "2026-11-29T00:01:00Z"),
        )
        dconn.execute(
            "INSERT INTO delivery_tombstones VALUES ('ex-old', 'delivered', '2026-11-28T00:00:00Z')"
        )
        dconn.commit()
    finally:
        dconn.close()

    # Kanban logs, dispatcher lock, and task_events (worker_lost + pr_acceptance)
    kanban_logs = hermes_home / "kanban" / "logs"
    kanban_logs.mkdir(parents=True, exist_ok=True)
    (kanban_logs / "task-1.log").write_bytes(b"l" * 2048)
    board = hermes_home / "kanban" / "boards" / "support"
    (board / "logs").mkdir(parents=True)
    (board / "board.json").write_text("{}", encoding="utf-8")
    (board / "logs" / "task-1.log").write_bytes(b"n" * 1024)
    (board / "logs" / "ignored.log").symlink_to(kanban_logs / "task-1.log")
    stub = hermes_home / "kanban" / "boards" / "stub"
    (stub / "logs").mkdir(parents=True)
    (stub / "logs" / "ignored.log").write_bytes(b"x")
    (hermes_home / "kanban" / ".dispatcher.lock").write_text("1234\n", encoding="utf-8")
    kconn = sqlite3.connect(hermes_home / "kanban.db")
    try:
        kconn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT, "
            "priority INTEGER, consecutive_failures INTEGER, worker_pid INTEGER, session_id TEXT, "
            "last_failure_error TEXT, last_heartbeat_at INTEGER, claim_expires INTEGER, "
            "current_run_id INTEGER, started_at INTEGER, created_at INTEGER)"
        )
        kconn.execute(
            "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, profile TEXT, "
            "status TEXT, outcome TEXT, worker_pid INTEGER, started_at INTEGER, ended_at INTEGER, "
            "error TEXT, summary TEXT)"
        )
        kconn.execute(
            "CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, event_type TEXT)"
        )
        kconn.execute("CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT)")
        kconn.execute("INSERT INTO task_events VALUES (1, 't1', 'worker_lost')")
        kconn.execute("INSERT INTO task_events VALUES (2, 't1', 'worker_lost')")
        kconn.execute("INSERT INTO task_events VALUES (3, 't2', 'pr_acceptance')")
        kconn.commit()
    finally:
        kconn.close()

    # Telegram 429 flood cooldown file (NEVER leak chat_id!)
    (hermes_home / "telegram_flood_cooldown_998877.json").write_text(
        json.dumps(
            {
                "until": {
                    "-100999888777": now + 180.0,
                    "-100111222333": now - 10.0,
                    "-100444555666": now + 60.0,
                }
            }
        ),
        encoding="utf-8",
    )

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    dumped = json.dumps(state.model_dump(mode="json"))
    for secret in (
        "SECRET_CRON_FAIL_TOKEN",
        "NOTEPAD_SECRET_VALUE_",
        "ADMISSION_SECRET_PROMPT",
        "-100999888777",
        "-100444555666",
    ):
        assert secret not in dumped

    cr = state.cron
    assert cr.notepad_present is True
    assert cr.notepad_job_count == 2
    assert cr.notepad_key_count == 2
    assert cr.notepad_bytes >= 70_000
    assert cr.notepad_over_cap_count == 1
    assert cr.admission_count == 2
    assert cr.admission_paused_count == 1
    assert cr.admission_refused_count == 1
    assert cr.admission_oldest_age_seconds == pytest.approx(120.0, abs=2.0)
    assert cr.cancel_pending_count == 1
    assert cr.dispatch_held is True
    assert cr.dispatch_held_age_seconds == pytest.approx(45.0, abs=2.0)

    job = cr.jobs[0]
    assert job.delivery_target_label == "room:team-ops"
    assert "Upstream 502" in job.last_failure_detail
    assert job.unreachable_retry_count == 2
    assert job.last_delivery_unverified is True

    assert state.cron_deliveries.suppressed_count == 1
    assert state.cron_deliveries.tombstone_count == 1

    kb = state.kanban
    assert kb.task_log_count == 2
    assert kb.task_log_bytes == 3072
    assert kb.dispatcher_lock_present is True
    assert kb.worker_lost_event_count == 2
    assert kb.pr_accepted_event_count == 1

    assert state.integrations.telegram_flood_active_count == 2
    assert state.integrations.telegram_flood_max_remaining_seconds == pytest.approx(180.0, abs=2.0)

    cron_detail = render_to_str(
        cron_panel.render_cron(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "notepad" in cron_detail.lower()
    assert "dispatch held" in cron_detail.lower()
    kb_detail = render_to_str(
        kanban_panel.render_kanban(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "2 worker lost" in kb_detail
    skills_detail = render_to_str(
        skills_panel.render_overview(state, Theme(), detail=True), width=160, no_color=True
    )
    assert "telegram" in skills_detail.lower()


# ---------------------------------------------------------------------------
# Phase 2B: P2-5 — LSP, FTS Health, Model Caches, Idle Tasks, Logs & Doctor
# ---------------------------------------------------------------------------


def test_bdd_p2_5_lsp_fts_health_model_caches_idle_tasks_logs_and_doctor_parity(
    hermes_home: Path,
) -> None:
    """Given LSP binaries, state.db FTS stale/rebuild/trash markers + recovery files,
    v0.23 profile model caches, plugin idle tasks, shared_metrics consent windows,
    new log streams + subagent timeout logs, and doctor config drift,
    When collected,
    Then all diagnostics surface accurately and render across panels."""
    from hermesd.panels import config_panel
    from hermesd.panels import logs as logs_panel
    from hermesd.panels import operations as operations_panel
    from hermesd.panels import overview as skills_panel
    from hermesd.panels import tools as tools_panel

    now = 1_800_000_000.0
    (hermes_home / "config.yaml").write_text(
        "\n".join(
            [
                "model:",
                "  provider: openai",
                "  default: gpt-5",
                "providers:",
                "  openai:",
                "    base_url: https://proxy.example.com/v1",
                "session_reset:",
                "  mode: idle",
                "update:",
                "  installs:",
                "    deadbeef01234567:",
                f"      path: {hermes_home / 'nonexistent-install'}",
                "lsp:",
                "  enabled: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # LSP installed binaries
    lsp_bin = hermes_home / "lsp" / "bin"
    lsp_bin.mkdir(parents=True, exist_ok=True)
    (lsp_bin / "pyright-langserver").write_text("#!/bin/sh\n", encoding="utf-8")
    (lsp_bin / "gopls").write_text("#!/bin/sh\n", encoding="utf-8")

    # state.db FTS markers + trash table + sibling lock & pre-update-emergency backup
    sconn = sqlite3.connect(hermes_home / "state.db")
    try:
        sconn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT)")
        sconn.execute("INSERT INTO state_meta VALUES ('fts_stale', '1')")
        sconn.execute("INSERT INTO state_meta VALUES ('fts_rebuild_progress', '420')")
        sconn.execute("INSERT INTO state_meta VALUES ('fts_rebuild_high_water', '1000')")
        sconn.execute("INSERT INTO state_meta VALUES ('fts_rebuild_deferral', 'busy_gateway')")
        sconn.execute("CREATE TABLE fts_v22_trash_messages_fts_data (id INTEGER)")
        sconn.commit()
    finally:
        sconn.close()
    (hermes_home / "state.db.fts_rebuild.lock").write_text("", encoding="utf-8")
    (hermes_home / "state.db.pre-update-emergency-20261128.bak").write_bytes(b"b" * 128)

    # New v0.23 profile model caches
    cache_dir = hermes_home / "cache"
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "model_catalog.json").write_text(
        json.dumps({"openai": {"models": ["gpt-5", "gpt-5-mini"]}}), encoding="utf-8"
    )
    (cache_dir / "nous_recommended_cache.json").write_text(
        json.dumps({"nous": {"models": ["hermes-4"]}}), encoding="utf-8"
    )

    # Plugin idle tasks
    idle_dir = hermes_home / "plugin-data" / "digest-plug" / "idle-tasks"
    idle_dir.mkdir(parents=True, exist_ok=True)
    (idle_dir / "task-1.json").write_text("{}", encoding="utf-8")
    (idle_dir / "task-2.json").write_text("{}", encoding="utf-8")

    # shared_metrics send_consent_windows
    sm_dir = hermes_home / "telemetry" / "shared_metrics"
    sm_dir.mkdir(parents=True, exist_ok=True)
    mconn = sqlite3.connect(sm_dir / "metrics.sqlite3")
    try:
        mconn.execute("CREATE TABLE send_consent_windows (id INTEGER PRIMARY KEY, opened_at TEXT)")
        mconn.execute("INSERT INTO send_consent_windows VALUES (1, '2026-11-01T00:00:00Z')")
        mconn.execute("INSERT INTO send_consent_windows VALUES (2, '2026-11-15T00:00:00Z')")
        mconn.commit()
    finally:
        mconn.close()

    # New log streams + subagent timeout logs
    logs_dir = hermes_home / "logs"
    logs_dir.mkdir(exist_ok=True)
    (logs_dir / "desktop-update-handoff.log").write_text("handoff started\n", encoding="utf-8")
    (logs_dir / "gateway.stdout.log").write_text("gateway booted\n", encoding="utf-8")
    (logs_dir / "tool_calls.log").write_text("tool_call terminal ok\n", encoding="utf-8")
    (logs_dir / "subagent-timeout-abc.log").write_text("timeout dump\n", encoding="utf-8")
    (logs_dir / "subagent-timeout-def.log").write_text("timeout dump\n", encoding="utf-8")

    c = Collector(hermes_home, clock=lambda: now)
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.config.lsp_enabled is True
    assert state.config.lsp_installed_servers == ["gopls", "pyright-langserver"]
    assert "openai" in state.config.shadowed_builtin_providers
    assert "session_reset" in state.config.retired_session_reset_warning
    assert state.config.stale_update_installs_count == 0

    ops = state.operations
    assert ops.state_db_fts_stale is True
    assert ops.state_db_fts_rebuild_progress == 420
    assert ops.state_db_fts_rebuild_high_water == 1000
    assert ops.state_db_fts_rebuild_deferral == "busy_gateway"
    assert ops.state_db_fts_trash_count == 1
    assert ops.db_recovery.fts_rebuild_lock_present is True
    assert ops.db_recovery.pre_update_emergency_backup_count == 1
    assert ops.subagent_timeout_log_count == 2

    cache_names = {mc.name for mc in ops.model_caches}
    assert "model_catalog.json" in cache_names
    assert "nous_recommended_cache.json" in cache_names

    assert state.skills_memory.plugin_idle_task_count == 2
    assert state.integrations.shared_metrics_consent_windows == 2

    stream_names = {s.name for s in state.logs.streams}
    assert {"desktop.update", "gateway.stdout", "tool.calls"}.issubset(stream_names)

    for render_text, needle in (
        (
            render_to_str(
                tools_panel.render_tools(state, Theme(), detail=True), width=160, no_color=True
            ),
            "pyright",
        ),
        (
            render_to_str(
                config_panel.render_config(state, Theme(), detail=True), width=160, no_color=True
            ),
            "session_reset",
        ),
        (
            render_to_str(
                operations_panel.render_operations(state, Theme(), detail=True),
                width=160,
                no_color=True,
            ),
            "fts",
        ),
        (
            render_to_str(
                skills_panel.render_overview(state, Theme(), detail=True), width=160, no_color=True
            ),
            "idle",
        ),
        (
            render_to_str(
                logs_panel.render_logs(state, Theme(), detail=True), width=160, no_color=True
            ),
            "tool.calls",
        ),
    ):
        assert needle in render_text.lower()


# ---------------------------------------------------------------------------
# Independent Audit Regression Guards (H1-H4, M1-M7, L1-L4)
# ---------------------------------------------------------------------------


def test_bdd_audit_hardening_markup_redaction_cache_hygiene_and_edge_coercions(
    hermes_home: Path,
) -> None:
    """Pin audit fixes: Rich markup escape in authority panel, URL/SCP/SQLite redaction,
    zero secret retention in LastGoodFileCache, NUL/NaN/Overflow safety, FTS empty-string
    coercion, and Operations _has_no_artifacts completeness."""
    from hermesd.collect.common import _coerce_finite_float_or_none
    from hermesd.collect.redaction import _redact_url_capped
    from hermesd.models import (
        AuthorityState,
        DashboardState,
        OperationsState,
        SessionCoordinationState,
    )
    from hermesd.panels import operations as ops_panel

    # H1: Malicious closing markup tag in runtime_epoch.instance_id must not crash rendering.
    malicious_state = DashboardState(
        session_coordination=SessionCoordinationState(
            authority=AuthorityState(
                present=True,
                runtime_epoch=3,
                instance_id="gw[/red][bold]PWNED",
                workers_active=1,
            )
        )
    )
    rendered_sess = render_to_str(
        sessions.render_sessions(malicious_state, Theme(), detail=True), width=160, no_color=True
    )
    assert "gw[/red][bold]PWNED" in rendered_sess
    # M4: Operations detail must not print "No operations artifacts found" when workers exist.
    rendered_ops = render_to_str(
        ops_panel.render_operations(malicious_state, Theme(), detail=True), width=160, no_color=True
    )
    assert "No operations artifacts found" not in rendered_ops
    for fields in (
        OperationsState(state_db_fts_rebuild_progress=0),
        OperationsState(state_db_fts_rebuild_deferral="busy"),
    ):
        detail = render_to_str(
            ops_panel.render_operations(DashboardState(operations=fields), Theme(), detail=True),
            width=160,
            no_color=True,
        )
        assert "No operations artifacts found" not in detail

    # H2: URL redaction handles sqlite:/// query secrets, SCP userinfo, bare tokens, and ANSI escapes.
    for raw, forbidden in (
        ("sqlite:///tmp/a.db?api_key=SQLITE_SECRET_123", "SQLITE_SECRET_123"),
        ("alice:SCP_PASS_999@github.com:org/repo.git", "SCP_PASS_999"),
        ("https://example.com/hook\x1b[31mINJECT", "\x1b"),
        ("sk-ant-api03-SECRETTOKENVALUE1234567890", "SECRETTOKENVALUE1234567890"),
    ):
        redacted = _redact_url_capped(raw, 200)
        assert forbidden not in redacted

    # H4: Huge int overflow & NaN/inf never raise or leak.
    assert _coerce_finite_float_or_none(10**400) is None
    assert _coerce_finite_float_or_none(float("nan")) is None
    assert _coerce_finite_float_or_none(float("inf")) is None

    # M1 + H4 + M6: End-to-end collector run with secrets, NUL bytes, NaN, and empty FTS meta.
    now = 1_800_000_000.0
    rt_dir = hermes_home / "runtimes" / "llamacpp"
    rt_dir.mkdir(parents=True, exist_ok=True)
    (rt_dir / "server.json").write_text(
        json.dumps({"pid": 4321, "port": 8080, "api_key": "LLAMA_CACHE_SECRET_DO_NOT_RETAIN"}),
        encoding="utf-8",
    )
    (hermes_home / "gateway-connections.json").write_text(
        json.dumps(
            {
                "connections": [
                    {
                        "id": "r1",
                        "kind": "remote",
                        "url": "https://gw.example.com",
                        "token": "CONN_CACHE_SECRET_DO_NOT_RETAIN",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (hermes_home / "shell-hooks-allowlist.json").write_text(
        json.dumps({"entries": [{"script_path": "/tmp/bad\x00path", "script_mtime": 1.0}]}),
        encoding="utf-8",
    )
    (hermes_home / "config.yaml").write_text(
        "memory:\n  provider: 'bad\\0prov'\n"
        "plugins:\n  auto_update_check_hours: .inf\n"
        "update:\n  installs:\n    abc:\n      path: '/tmp/bad\\0install'\n",
        encoding="utf-8",
    )
    conn = sqlite3.connect(hermes_home / "state.db")
    try:
        conn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO state_meta VALUES ('fts_stale', '')")
        conn.execute("INSERT INTO state_meta VALUES ('fts_rebuild_progress', '')")
        conn.commit()
    finally:
        conn.close()

    class TrackingFileCache(LastGoodFileCache):
        def __init__(self) -> None:
            super().__init__()
            self.read_paths: set[Path] = set()

        def read_json_mapping(self, path: Path, *, max_bytes: int | None = None) -> JsonMapping:
            self.read_paths.add(path)
            return super().read_json_mapping(path, max_bytes=max_bytes)

    cache = TrackingFileCache()
    c = Collector(hermes_home, clock=lambda: now, pid_exists=lambda p: p == 4321, file_cache=cache)
    try:
        state = c.collect()
    finally:
        c.close()

    assert rt_dir / "server.json" not in cache.read_paths
    assert hermes_home / "gateway-connections.json" not in cache.read_paths
    snapshot = state.model_dump_json()
    assert "LLAMA_CACHE_SECRET_DO_NOT_RETAIN" not in snapshot
    assert "CONN_CACHE_SECRET_DO_NOT_RETAIN" not in snapshot
    assert state.integrations.shell_hook_allowlist_count == 1
    assert state.integrations.shell_hook_mtime_drift_count == 0
    assert state.skills_memory.plugin_auto_update_check_hours is None
    assert state.operations.state_db_fts_stale is False
    assert state.operations.state_db_fts_rebuild_progress is None
