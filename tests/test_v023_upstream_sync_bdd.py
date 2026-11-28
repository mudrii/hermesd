"""BDD/TDD scenarios for the Hermes Agent v0.21.6 -> v0.23.5 upstream sync.

Organized by milestone (Phase 0A, Phase 0B, Phase 1A, Phase 1B, Phase 2A, Phase 2B).
Every scenario follows Given / When / Then structure and tests both real collector
integration and panel rendering with zero mutations to ~/.hermes.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from pathlib import Path

import yaml

from hermesd.collect import cron as cron_collect
from hermesd.collect import curator as curator_collect
from hermesd.collector import Collector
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
    checkpoints_dir = hermes_home / "checkpoints"
    store = checkpoints_dir / "store"
    store.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", str(store)], check=True, capture_output=True)
    projects_dir = store / "projects"
    projects_dir.mkdir(exist_ok=True)

    git_env = {
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
        "GIT_AUTHOR_NAME": "Hermes",
        "GIT_AUTHOR_EMAIL": "hermes@example.com",
        "GIT_COMMITTER_NAME": "Hermes",
        "GIT_COMMITTER_EMAIL": "hermes@example.com",
    }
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
                ["git", "--git-dir", str(store), "hash-object", "-w", "--stdin"],
                input=f"content-{hash16}-{idx}\n",
                text=True,
                env=git_env,
            ).strip()
            tree = subprocess.check_output(
                ["git", "--git-dir", str(store), "mktree"],
                input=f"100644 blob {blob}\tfile.txt\n",
                text=True,
                env=git_env,
            ).strip()
            cmd = ["git", "--git-dir", str(store), "commit-tree", tree, "-m", msg]
            if parent is not None:
                cmd.extend(["-p", parent])
            parent = subprocess.check_output(cmd, text=True, env=git_env).strip()
        if parent is not None:
            subprocess.run(
                [
                    "git",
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
    retention, and stale running claims (>2h without progress_at) flag wedged_claim_count.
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
    assert ex.wedged_claim_count == 1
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

    assert curator_collect._claim_pid(lock_file.read_text()) == 51515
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
    now = time.time()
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

    c = Collector(hermes_home)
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
    now = int(time.time())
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
    (boards / "_archived" / "old-board-20261101").mkdir(parents=True)
    (hermes_home / "kanban" / "current").write_text("old-board\n")

    c = Collector(hermes_home, clock=lambda: float(now))
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.kanban.claim_ttl_seconds == 900
    assert state.kanban.stale_claim_count == 0
    assert state.kanban.archived_board_count == 2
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
    assert state.profiles.incomplete_delete_profiles == ["stuck-bot"]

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
