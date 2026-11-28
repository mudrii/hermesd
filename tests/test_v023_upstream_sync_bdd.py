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

    sc_dir = hermes_home / "source-checks"
    sc_dir.mkdir(exist_ok=True)
    (sc_dir / "release-runtime.json").write_text(
        json.dumps({"ts": now, "status": {"behind": 0}}), encoding="utf-8"
    )
    (sc_dir / "install1234567890.json").write_text(
        json.dumps(
            {
                "ts": now - 60.0,
                "identity": {"head": "aaa111"},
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
                "start_time": 98765,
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
    logs_dir = profiled_hermes_home / "logs"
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
        process_start_times=lambda pids: {55555: now - 100.0},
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

    assert MigrationProfileRecord(profile="a", service_kind="s6").service_label == "s6"
    assert MigrationProfileRecord(profile="b", service_kind="windows").service_label == "windows"
    assert _is_dashboard_process("hermes serve --port 8080") is True
    for name in (
        "dashboard-auth.log",
        "tool_calls.log",
        "gateway.stdout.log",
        "gateway.error.log",
        "desktop.log",
        "container-boot.log",
        "managed-worker.log",
    ):
        assert name in _UPSTREAM_ROTATED_LOGS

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
    assert state.migration.default_profile.service_label == "s6"
    assert state.migration.secondaries[0].service_label == "windows"
