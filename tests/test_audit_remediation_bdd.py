"""BDD/TDD behavioral tests verifying every audit remediation branch and edge case.

Each scenario follows Given / When / Then structure and directly exercises the
hardened security, confinement, cache-eviction, numeric-bounds, TUI lifecycle,
and panel rendering behaviors introduced on release/2026.11.28.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hermesd import __main__ as main_module
from hermesd import app as app_module
from hermesd import collector as collector_module
from hermesd import file_cache as file_cache_module
from hermesd.collect import config as config_collect
from hermesd.collect import cron as cron_collect
from hermesd.collect import gateway as gateway_collect
from hermesd.collect import kanban as kanban_collect
from hermesd.collect import logs as logs_collect
from hermesd.collect import operations as ops_collect
from hermesd.collect import redaction as redaction_collect
from hermesd.collect import skills as skills_collect
from hermesd.collect import sqlite_util
from hermesd.collect import system as system_collect
from hermesd.collector import Collector
from hermesd.db import HermesDB, snapshot_wal_database
from hermesd.models import (
    DashboardState,
    LogHealthCounter,
    LogLine,
    LogState,
    LogStreamHealth,
    SessionInfo,
)
from hermesd.panels import formatting, overview, sessions
from hermesd.panels.logs import max_detail_scroll_offset
from hermesd.paths import HermesPaths
from hermesd.theme import Theme
from tests.conftest import render_to_str

# ---------------------------------------------------------------------------
# CLI & TUI Lifecycle BDD Scenarios (AUD-011, AUD-024)
# ---------------------------------------------------------------------------


def test_bdd_cli_snapshot_file_rejects_symlink_target_in_process(
    hermes_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Given a symlink --snapshot-file target outside ~/.hermes,
    When main() runs,
    Then it exits non-zero without overwriting the symlink target.
    """
    victim = tmp_path / "victim.txt"
    victim.write_text("UNTOUCHED", encoding="utf-8")
    link = tmp_path / "out.txt"
    link.symlink_to(victim)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hermesd",
            "--hermes-home",
            str(hermes_home),
            "--snapshot",
            "--no-color",
            "--snapshot-file",
            str(link),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main_module.main()

    assert exc.value.code == 1
    assert "must not be a symlink" in capsys.readouterr().err
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED"


def test_bdd_app_run_handles_keyboard_interrupt_during_initial_collect(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given initial collect() raises KeyboardInterrupt,
    When DashboardApp.run() executes,
    Then it returns cleanly and closes resources.
    """
    app = app_module.DashboardApp(hermes_home, no_color=True)
    monkeypatch.setattr(
        app._collector,
        "collect",
        lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    app.run()
    assert app._closed.is_set()


def test_bdd_app_live_loop_exits_when_running_cleared_during_wait(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given _running is cleared while _stop_requested.wait() times out,
    When DashboardApp.run() ticks inside Live,
    Then the render loop exits without invoking live.update().
    """
    app = app_module.DashboardApp(hermes_home, no_color=True)
    updates: list[object] = []

    class _FakeLive:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeLive:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def update(self, renderable: object) -> None:
            updates.append(renderable)

    def _clear_running(_timeout: float) -> bool:
        app._running.clear()
        return False

    monkeypatch.setattr(app_module, "Live", _FakeLive)
    monkeypatch.setattr(app._stop_requested, "wait", _clear_running)
    monkeypatch.setattr(app, "_collector_loop", lambda: None)
    monkeypatch.setattr(app, "_input_loop", lambda: None)

    app.run()
    assert updates == []


def test_bdd_input_loop_discards_stale_csi_and_clears_transient_errors(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a transient read error followed by an incomplete CSI, idle timeout, and key,
    When _input_loop polls,
    Then the stale CSI is flushed and _input_error clears on recovery.
    """
    import select
    import termios
    import tty

    app = app_module.DashboardApp(hermes_home, no_color=True)
    app._running.set()

    # Phase 1: transient OSError -> partial CSI -> timeout (discards pending & clears error) -> 'q'
    select_seq = iter([[0], [0], [], [0]])
    read_calls = 0

    def _fake_read(_fd: int, _n: int) -> bytes:
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            raise OSError("temporary hiccup")
        if read_calls == 2:
            return b"\x1b[1"
        return b"q"

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdin, "fileno", lambda: 0)
    monkeypatch.setattr(termios, "tcgetattr", lambda _fd: [0])
    monkeypatch.setattr(termios, "tcsetattr", lambda _fd, _when, _attr: None)
    monkeypatch.setattr(tty, "setcbreak", lambda _fd: None)
    monkeypatch.setattr(select, "select", lambda *_a: (next(select_seq), [], []))
    monkeypatch.setattr(os, "read", _fake_read)

    app._input_loop()
    assert app._input_error is None
    assert not app._running.is_set()

    # Phase 2: transient OSError followed immediately by non-quit key 'r' clears _input_error
    app._running.set()
    app._input_error = None
    select_seq2 = iter([[0], [0], [0]])
    read_calls2 = 0

    def _fake_read2(_fd: int, _n: int) -> bytes:
        nonlocal read_calls2
        read_calls2 += 1
        if read_calls2 == 1:
            raise OSError("another hiccup")
        if read_calls2 == 2:
            return b"r"
        return b"q"

    monkeypatch.setattr(select, "select", lambda *_a: (next(select_seq2), [], []))
    monkeypatch.setattr(os, "read", _fake_read2)
    app._input_loop()
    assert app._input_error is None
    app.close()


def test_bdd_decode_oversized_csi_with_terminator_preserves_following_key() -> None:
    """Given an oversized CSI sequence terminated by 'm' followed by 'q',
    When decoded,
    Then the entire oversized sequence (including 'm') is dropped and 'q' is returned.
    """
    keys, rem = app_module._decode_input_keys_with_remainder(b"\x1b[" + b"1" * 40 + b"mq")
    assert keys == ["q"]
    assert rem == b""


# ---------------------------------------------------------------------------
# Redaction Engine BDD Scenarios (AUD-001, AUD-003, AUD-029)
# ---------------------------------------------------------------------------


def test_bdd_redaction_covers_encoded_nested_url_fragments_malformed_and_memo_eviction() -> None:
    """Given percent-encoded nested URLs, mixed fragments, malformed bare query tokens, and
    memo overflow,
    When redacted,
    Then secrets are scrubbed and the memo stays strictly bounded.
    """
    # Percent-encoded nested URL with credentials
    enc = "https://proxy.example/go?next=https%3A%2F%2Falice%3As3cr3tpass%40db.internal%2Fapi"
    redacted_enc = redaction_collect._redact_secret_text(enc)
    assert "s3cr3tpass" not in redacted_enc
    assert "[REDACTED]@db.internal" in redacted_enc

    # Fragment with secret pair, non-secret pair, and bare credential token
    frag = "https://app.example/cb#mode=live&access_token=topsecret&sk-1234567890abcdef"
    redacted_frag = redaction_collect._redact_secret_text(frag)
    assert "topsecret" not in redacted_frag
    assert "sk-1234567890abcdef" not in redacted_frag
    assert "mode=live" in redacted_frag

    # Malformed URL with bare credential token in query (no '=' separator)
    malformed = "https://[::1/path?sk-1234567890abcdef"
    redacted_mal = redaction_collect._redact_secret_text(malformed)
    assert "sk-1234567890abcdef" not in redacted_mal
    assert "[REDACTED]" in redacted_mal

    # Bounded memo eviction
    memo = redaction_collect._DigestRedactionMemo(maxsize=2)
    assert memo("alpha") == "alpha"
    assert memo("beta") == "beta"
    assert memo("gamma") == "gamma"
    assert memo.cache_info().currsize == 2


# ---------------------------------------------------------------------------
# Cache Lifecycle & SQLite BDD Scenarios (AUD-007, AUD-025, AUD-029)
# ---------------------------------------------------------------------------


def test_bdd_file_cache_trims_oldest_paths_and_stale_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given many files, the cache retains only the newest values and failure markers."""
    monkeypatch.setattr(file_cache_module, "_MAX_CACHED_PATHS", 2)
    cache = file_cache_module.LastGoodFileCache()
    for i in range(4):
        p = tmp_path / f"f{i}.json"
        p.write_text(f'{{"n": {i}}}', encoding="utf-8")
        assert cache.read_json_mapping(p) == {"n": i}
    assert len(cache._json_values) <= 2

    paths = [tmp_path / f"invalid-{i}.json" for i in range(4)]
    for path in paths:
        path.write_text("[")
        assert cache.read_json_mapping(path) == {}
        assert cache.last_read_failed(path)
    assert not any(cache.last_read_failed(path) for path in paths[:2])
    assert all(cache.last_read_failed(path) for path in paths[2:])


def test_bdd_db_missing_model_column_and_non_regular_wal_snapshot(tmp_path: Path) -> None:
    """Given a session_model_usage table missing 'model', and a directory passed as DB,
    When HermesDB.read_model_usage() and snapshot_wal_database() run,
    Then missing column degrades to [] and non-regular DB raises OSError.
    """
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE session_model_usage (session_id TEXT, api_calls INTEGER)")
    conn.commit()
    conn.close()

    db = HermesDB(db_path)
    try:
        usage = db.read_model_usage(now=time.time())
        assert usage == {"all": [], "24h": [], "7d": []}
    finally:
        db.close()

    not_a_file = tmp_path / "dir.db"
    not_a_file.mkdir()
    with pytest.raises(OSError, match="not a regular file"):
        snapshot_wal_database(not_a_file, prefix="hermesd-test-")


def test_bdd_snapshot_cache_retires_entry_when_wal_disappears_after_checkpoint(
    tmp_path: Path,
) -> None:
    """Given a WAL database cached in _SnapshotCache whose -wal sidecar is removed,
    When acquire() is called again,
    Then the stale temp snapshot is retired and None is returned.
    """
    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()

    cache = sqlite_util._SnapshotCache()
    try:
        snap = cache.acquire(db_path)
        assert snap is not None
        snap_dir = snap.path.parent
        assert snap_dir.exists()
        cache.release(snap)

        # Close writer so SQLite checkpoints and removes -wal
        conn.close()
        assert not Path(f"{db_path}-wal").exists()

        assert cache.acquire(db_path) is None
        assert not snap_dir.exists()
    finally:
        cache.clear()


# ---------------------------------------------------------------------------
# Confinement, Symlink & Collector Resilience BDD Scenarios
# ---------------------------------------------------------------------------


def test_bdd_cron_output_confinement_oserror_and_marker_toctou(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given symlinked cron/output, OSError during scans, and marker vanish TOCTOU,
    When cron helpers execute,
    Then symlinks are refused and transient disappearances degrade cleanly.
    """
    home = tmp_path / "hermes"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "job1").mkdir()
    (outside / "job1" / "out.txt").write_text("secret", encoding="utf-8")

    # Symlinked output_root refused
    out_link = home / "cron_out_link"
    out_link.symlink_to(outside)
    assert cron_collect._latest_cron_output_file(out_link, "job1", stop_at=home) is None

    # Regular output_root outside stop_at refused
    assert cron_collect._latest_cron_output_file(outside, "job1", stop_at=home) is None

    # OSError during iterdir in _latest_cron_output_file and _tail_latest_cron_output
    real_out = home / "cron" / "output"
    job_dir = real_out / "job1"
    job_dir.mkdir(parents=True)
    f1 = job_dir / "run.log"
    f1.write_text("line\n", encoding="utf-8")

    orig_iterdir = Path.iterdir

    def _boom_iterdir(self: Path) -> Any:
        if self in (job_dir, real_out):
            raise OSError("unreadable dir")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _boom_iterdir)
    assert cron_collect._latest_cron_output_file(real_out, "job1", stop_at=home) is None
    assert cron_collect._tail_latest_cron_output(real_out, 10, 1024, stop_at=home) == []

    # Per-job iterdir OSError inside _tail_latest_cron_output
    def _boom_job_iterdir(self: Path) -> Any:
        if self == job_dir:
            raise OSError("unreadable job dir")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _boom_job_iterdir)
    assert cron_collect._tail_latest_cron_output(real_out, 10, 1024, stop_at=home) == []

    # Marker vanish TOCTOU (FileNotFoundError after presence check)
    marker_a = home / "cron" / "catch_up_occurrences"
    marker_a.write_text("3", encoding="utf-8")
    marker_b = home / "cron" / "ticker_last_error"
    marker_b.write_text("oops", encoding="utf-8")
    monkeypatch.setattr(
        cron_collect,
        "_read_cron_marker_text_strict",
        lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("vanished")),
    )
    assert cron_collect._cron_catch_up_occurrences(home / "cron", root=home) == (0, False)
    assert cron_collect._cron_ticker_last_error(home / "cron", now=100.0, root=home) == ("", None)


def test_bdd_gateway_kanban_skills_config_logs_system_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given edge cases across gateway, kanban, skills, config, logs, and system helpers,
    When each helper runs,
    Then invalid ports, non-sockets, scan caps, symlinks, comments, and overflows degrade safely.
    """
    home = tmp_path / "hermes"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    # Gateway: armed heartbeat with invalid tcp_port (>65535) skips tcp_port
    plan = gateway_collect._loop_tick_probe_plan(
        {
            "pid": 123,
            "loop_tick_socket": True,
            "loop_tick_tcp_port": 70000,
        },
        123,
        running=True,
    )
    assert plan is not None and plan.armed is True and plan.tcp_port is None

    # Gateway: non-socket regular file at loop-tick witness path returns None
    fake_sock = home / "state" / "gateway.loop-tick.123.sock"
    fake_sock.parent.mkdir(parents=True)
    fake_sock.write_text("not a socket", encoding="utf-8")
    assert gateway_collect._default_loop_tick_probe(123, None, home, timeout=0.1) is None

    # Gateway: _serve_obligation_paths truncates after max_scanned non-json files
    oblig_dir = home / "serve_restart_pending"
    oblig_dir.mkdir()
    monkeypatch.setattr(gateway_collect, "_SERVE_OBLIGATION_SCAN_LIMIT", 1)
    for i in range(6):
        (oblig_dir / f"junk_{i}.txt").write_text("x", encoding="utf-8")
    paths, truncated = gateway_collect._serve_obligation_paths(oblig_dir, home)
    assert paths == [] and truncated is True

    # Kanban: symlinked boards dir returns False
    (home / "kanban").mkdir()
    (home / "kanban" / "boards").symlink_to(outside)
    assert kanban_collect._kanban_board_present(HermesPaths(home), "main") is False

    # Skills: symlinked SKILL.md returns empty frontmatter
    ext_skill = outside / "SKILL.md"
    ext_skill.write_text("---\nname: evil\n---\n", encoding="utf-8")
    skill_link = home / "SKILL.md"
    skill_link.symlink_to(ext_skill)
    assert skills_collect._skill_frontmatter(skill_link, root=home) == {}

    # Config: .env value starting with '#' is treated as blank; overflow backup stamp -> None
    assert (
        config_collect._env_platform_credential_keys("SLACK_BOT_TOKEN=#comment only\n")
        == frozenset()
    )
    monkeypatch.setattr(
        config_collect,
        "datetime",
        type(
            "_BadDT",
            (),
            {
                "strptime": staticmethod(
                    lambda *_a: (_ for _ in ()).throw(OverflowError("out of range"))
                )
            },
        ),
    )
    assert config_collect._config_backup_stamp_epoch("20261128-010203") is None

    # Logs: _latest_log_mtime ignores OSError entries; IncrementalLogScanner handles out-of-order
    logs_dir = home / "logs"
    logs_dir.mkdir()
    f_log = logs_dir / "a.log"
    f_log.write_text("hi\n", encoding="utf-8")
    orig_lstat = Path.lstat

    def _boom_lstat(self: Path) -> os.stat_result:
        if self == f_log:
            raise OSError("stat failed")
        return orig_lstat(self)

    monkeypatch.setattr(Path, "lstat", _boom_lstat)
    assert logs_collect._latest_log_mtime(home) is None
    monkeypatch.undo()

    now = time.time()
    scanner = logs_collect.IncrementalLogScanner(logs_collect.LOG_HEALTH_SPECS[0][1])
    scanner._now = now
    scanner._stamp_epoch = now - 10
    scanner.record("mcp_server_starts", "sig-a")
    scanner._stamp_epoch = now - 100
    scanner.record("mcp_server_starts", "sig-a")  # out of order -> sets _out_of_order
    assert scanner._out_of_order is True
    scanner._prune(now)

    # System: _git_ref_signature respects _GIT_REF_SCAN_LIMIT; _fingerprint_start_epoch overflow
    repo_dir = home / "repo.git"
    refs_dir = repo_dir / "refs" / "heads"
    refs_dir.mkdir(parents=True)
    for i in range(5):
        (refs_dir / f"b{i}").write_text("0" * 40, encoding="utf-8")
    monkeypatch.setattr(system_collect, "_GIT_REF_SCAN_LIMIT", 2)
    sig = system_collect._git_ref_signature(repo_dir)
    assert len(sig) == 3

    monkeypatch.setattr(system_collect, "_proc_boot_epoch", lambda: 1e308)
    monkeypatch.setattr(os, "sysconf", lambda _name: 1)
    # 1e308 + 10**400 / 1 triggers OverflowError on int/int -> float conversion
    monkeypatch.setattr(system_collect, "_EPOCH_CENTISECONDS_FLOOR", 10**401)
    assert system_collect._fingerprint_start_epoch(f"linux|1|{10**400}") is None


def test_bdd_operations_helpers_cover_error_eviction_and_boundary_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given OSErrors, cache-size caps, walk budget exhaustion, long commands, and symlinks,
    When operations helpers run,
    Then every guard degrades cleanly without crashing or leaking memory.
    """
    home = tmp_path / "hermes"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    # _count_delegation_live_logs and _read_delegation_live_manifests handle iterdir OSError
    live_root = home / "cache" / "delegation" / "live"
    live_root.mkdir(parents=True)
    orig_iterdir = Path.iterdir

    def _boom_live(self: Path) -> Any:
        if self == live_root:
            raise OSError("cannot list live")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _boom_live)
    assert ops_collect._count_delegation_live_logs(live_root, home) == 0
    assert ops_collect._read_delegation_live_manifests(live_root, home, now=100.0) == {
        "delegation_live_manifests": [],
        "delegation_live_manifest_count": 0,
        "delegation_live_unparsed_count": 0,
    }
    monkeypatch.undo()

    # _read_process_receipts iterdir OSError, uncached path, unreadable cached hit, cache clear
    rec_dir = home / "logs" / "process-results"
    rec_dir.mkdir(parents=True)
    bad_rec = rec_dir / "proc_bad.json"
    bad_rec.write_text("{broken", encoding="utf-8")
    good_rec = rec_dir / "proc_ok.json"
    good_rec.write_text('{"id": "p1", "command": "echo hi", "exit_code": 0}', encoding="utf-8")

    assert ops_collect._cached_process_receipt(good_rec, home, mtime=10.0, now=20.0, cache=None)
    assert ops_collect._process_receipt_from_file(bad_rec, home, mtime=10.0, now=20.0) is None

    rcache: ops_collect.ProcessReceiptCache = {}
    assert (
        ops_collect._cached_process_receipt(bad_rec, home, mtime=10.0, now=20.0, cache=rcache)
        is None
    )
    # Cached None hit (L714-715)
    assert (
        ops_collect._cached_process_receipt(bad_rec, home, mtime=10.0, now=20.0, cache=rcache)
        is None
    )
    # Eviction when len(cache) >= _MAX_PROCESS_RECEIPT_CACHE
    monkeypatch.setattr(ops_collect, "_MAX_PROCESS_RECEIPT_CACHE", 1)
    assert (
        ops_collect._cached_process_receipt(good_rec, home, mtime=10.0, now=20.0, cache=rcache)
        is not None
    )
    assert len(rcache) == 1

    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda self: (
            (_ for _ in ()).throw(OSError("no perms")) if self == rec_dir else orig_iterdir(self)
        ),
    )
    res_rec = ops_collect._read_process_receipts(rec_dir, home, now=20.0)
    assert res_rec.dir_present is True and res_rec.receipt_count == 0
    monkeypatch.undo()

    # _cached_tree_bytes eviction at 256 & _read_state_snapshots walk_budget exhaustion (>16 dirs)
    snaps_root = home / "state-snapshots"
    snaps_root.mkdir()
    for i in range(18):
        d = snaps_root / f"snap-{i:02d}"
        d.mkdir()
        (d / "f.bin").write_bytes(b"abc")
    tcache: ops_collect.TreeSizeCache = {f"fake-{i}": ((0, 0), 0.0, 0, False) for i in range(256)}
    ops_collect._cached_tree_bytes(snaps_root / "snap-00", now=100.0, cache=tcache, may_walk=True)
    assert len(tcache) == 1

    snaps_res = ops_collect._read_state_snapshots(snaps_root, home, now=100.0, size_cache={})
    assert snaps_res["snapshot_count"] == 18
    assert snaps_res["snapshot_total_bytes"] == 16 * 3

    # _same_path_or_descendant empty inputs & _is_dashboard_process long command (>512)
    assert ops_collect._same_path_or_descendant("", "/a") is False
    assert ops_collect._is_dashboard_process("python " + ("x" * 600)) is False

    # _read_pending_actions skips non-.json and handles OSError from created_at callback
    pend_sub = home / "pending" / "skills"
    pend_sub.mkdir(parents=True)
    (pend_sub / "ignore.txt").write_text("x", encoding="utf-8")
    (pend_sub / "item.json").write_text("{}", encoding="utf-8")
    pend_res = ops_collect._read_pending_actions(
        home / "pending",
        home,
        now=100.0,
        created_at=lambda *_a: (_ for _ in ()).throw(OSError("denied")),
    )
    assert pend_res["pending_action_total"] == 1
    assert pend_res["pending_actions"][0].unreadable_count == 1

    # _read_databases skips symlinked kanban board dir
    boards = home / "kanban" / "boards"
    boards.mkdir(parents=True)
    (boards / "linked-board").symlink_to(outside)
    dbs = ops_collect._read_databases(home, ops_collect._read_journal_mode)
    assert all("linked-board" not in d.name for d in dbs)


def test_bdd_collector_confinement_and_transient_error_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given symlinked blocked-scripts/memories/ledger/model-cache/skills and OSErrors,
    When Collector methods run,
    Then symlinks are refused and transient OSErrors do not poison caches.
    """
    home = tmp_path / "hermes"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.json").write_text("{}", encoding="utf-8")

    # _read_blocked_scripts symlinked root: False returns zeros, True raises RuntimeError
    blocked = home / "cache" / "blocked-scripts"
    blocked.parent.mkdir(parents=True)
    blocked.symlink_to(outside)
    assert (
        collector_module._read_blocked_scripts(blocked, home, now=100.0, had_last_good=False)[
            "blocked_script_count"
        ]
        == 0
    )
    with pytest.raises(RuntimeError, match="unsafe"):
        collector_module._read_blocked_scripts(blocked, home, now=100.0, had_last_good=True)

    # The memory listing rejects a symlinked memories/ directory.
    mem_link = home / "memories"
    mem_link.symlink_to(outside)
    assert collector_module._scan_memory_dir(mem_link, root=home) == ([], [])

    # Collector helpers refuse symlinked spawn-ledger, model cache, skills/
    (home / "spawn-ledger.json").symlink_to(outside / "s.json")
    (home / "models_dev_cache.json").symlink_to(outside / "s.json")
    (home / "skills").symlink_to(outside)
    col = Collector(home)
    try:
        assert col._with_process_identity([]) == []
        assert col._collect_model_caches() == []
        assert col._read_skill_description("", "anything") == ""

        # Stale update receipt in update_receipts/ skips caching _update_history_cache
        rec_dir = home / "logs" / "update_receipts"
        rec_dir.mkdir(parents=True)
        rec_file = rec_dir / "update_20261128_010203_1.json"
        rec_file.write_text('{"outcome": "failed", "failed_step": "pip"}', encoding="utf-8")
        from hermesd.models import GatewayState

        col._with_update_history(GatewayState())
        assert col._update_history_cache is not None
        rec_file.write_text("{broken", encoding="utf-8")
        col._update_history_cache = None
        col._with_update_history(GatewayState())
        assert col._update_history_cache is None

        # _cached_pending_created_at and _cached_journal_mode catch OSError cleanly
        monkeypatch.setattr(
            col,
            "_signature_cached",
            lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("denied")),
        )
        assert col._cached_pending_created_at(home / "a.json", home) is None
        mode, err = col._cached_journal_mode(home / "state.db")
        assert mode == "" and "denied" in err
    finally:
        col.close()


# ---------------------------------------------------------------------------
# Panel Formatting, Logs, Overview & Sessions BDD Scenarios
# ---------------------------------------------------------------------------


def test_bdd_panel_formatting_logs_overview_and_sessions_boundaries() -> None:
    """Given boundary inputs across formatting, logs, overview, and sessions panels,
    When rendered,
    Then bounds, caps, and non-finite guards hold cleanly.
    """
    # formatting.py boundaries
    assert formatting.sanitize_single_line_text("") == ""
    assert formatting.truncate_terminal_text("hello", 0) == ""
    assert formatting.tail_terminal_text("hello", 0) == ""
    assert formatting.fmt_bytes(1024**5) == ">=1024 TB"
    assert formatting.fmt_bytes(int(1023.96 * (1024**4))) == ">=1024 TB"

    # logs.py: max_detail_scroll_offset with detail_height=None, and with health + filter_query
    log_lines = [
        LogLine(timestamp="12:00:00", level="ERROR", message=f"err {i}") for i in range(25)
    ]
    log_state = DashboardState(
        logs=LogState(
            agent_lines=log_lines,
            health=[
                LogStreamHealth(
                    stream="agent",
                    counters=[LogHealthCounter(key="e", label="Errors", last_1h=2, last_24h=5)],
                )
            ],
        )
    )
    assert max_detail_scroll_offset(log_state, "agent", "", detail_height=None) == 15
    offset_with_chrome = max_detail_scroll_offset(
        log_state, "agent", "err", detail_height=18, detail_width=80
    )
    assert offset_with_chrome > 0

    # overview.py & sessions.py non-finite durations
    assert overview._duration_label(float("nan")) == "—"
    assert overview._duration_label(-5.0) == "—"
    assert sessions._duration_label(float("inf")) == "—"
    assert sessions._duration_label(-1.0) == "—"

    # sessions.py: >10 compression errors and >10 active recoveries cap cleanly at 10 rows
    many_sessions = [
        SessionInfo(
            session_id=f"s_err_{i:02d}",
            compression_failure_count=1,
            compression_failure_error=f"fail-{i:02d}",
            compression_recovery_active=True,
        )
        for i in range(15)
    ]
    sess_state = DashboardState(sessions=many_sessions)
    rendered = render_to_str(
        sessions.render_sessions(sess_state, Theme(), detail=True),
        width=160,
        no_color=True,
    )
    assert "fail-14" in rendered
    assert sum(1 for i in range(15) if f"fail-{i:02d}" in rendered) == 10


# ---------------------------------------------------------------------------
# Re-Audit Regression BDD Scenarios (Second-Pass Hardening)
# ---------------------------------------------------------------------------


def test_bdd_recursive_url_redaction_and_attached_flag_equals_and_multiword_auth() -> None:
    """Given deeply nested URLs, attached short flags with '=', and multi-word bare-cred auth,
    When redacted,
    Then recursion terminates without RecursionError and every secret is scrubbed.
    """
    for payload in (
        "a://b?x=" * 400 + "c",
        "a://b#x=" * 400 + "c",
        "a://[::1?x=" * 400 + "c",
    ):
        result = redaction_collect._redact_secret_text(payload)
        assert isinstance(result, str)

    # Attached short flags whose secret contains '='
    assert "dXNlcjpwYXNz==" not in redaction_collect._redact_command_string(
        'curl -H"Authorization: Basic dXNlcjpwYXNz==" https://example.com'
    )
    assert "mysecret" not in redaction_collect._redact_command_string(
        'curl -H"Cookie: sid=mysecret" https://example.com'
    )
    assert "MyP=ss123" not in redaction_collect._redact_command_string("mysql -pMyP=ss123")
    assert "p=ass" not in redaction_collect._redact_command_string(
        "curl -uadmin:p=ass https://example.com"
    )

    # Compound auth=sk-...:secret is redacted completely while preserving whitespace delimiters
    compound = redaction_collect._redact_secret_text("auth=sk-abcdef123456:my_real_secret_key")
    assert "my_real_secret_key" not in compound
    assert "sk-abcdef123456" not in compound


def test_bdd_receipt_and_snapshot_manifest_transient_permission_errors_never_poison_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a transient PermissionError on a process receipt or snapshot manifest,
    When permissions recover with identical (mtime_ns, size),
    Then subsequent reads succeed instead of returning poisoned empty results.
    """
    home = tmp_path / "hermes"
    rec_dir = home / "logs" / "process-results"
    rec_dir.mkdir(parents=True)
    rec = rec_dir / "proc_01.json"
    rec.write_text('{"id": "p1", "command": "echo ok", "exit_code": 0}', encoding="utf-8")

    rcache: ops_collect.ProcessReceiptCache = {}
    orig_strict = ops_collect._read_text_capped_strict
    fail_once = True

    def _flaky_strict(path: Path, root: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise PermissionError("transient chmod 000")
        return orig_strict(path, root, *args, **kwargs)

    monkeypatch.setattr(ops_collect, "_read_text_capped_strict", _flaky_strict)
    assert (
        ops_collect._cached_process_receipt(rec, home, mtime=10.0, now=20.0, cache=rcache) is None
    )
    recovered = ops_collect._cached_process_receipt(rec, home, mtime=10.0, now=20.0, cache=rcache)
    assert recovered is not None and recovered.process_id == "p1"
    monkeypatch.undo()

    # State snapshot manifest recovery
    snap_dir = home / "state-snapshots" / "snap1"
    snap_dir.mkdir(parents=True)
    (snap_dir / "manifest.json").write_text(
        '{"label": "pre-upgrade", "file_count": 2}', encoding="utf-8"
    )
    col = Collector(home)
    try:
        fail_snap = True

        def _flaky_snap(path: Path, root: Path, *args: Any, **kwargs: Any) -> str:
            nonlocal fail_snap
            if fail_snap:
                fail_snap = False
                raise PermissionError("transient chmod 000")
            return orig_strict(path, root, *args, **kwargs)

        monkeypatch.setattr(ops_collect, "_read_text_capped_strict", _flaky_snap)
        assert col._cached_snapshot_manifest(snap_dir, home) == {}
        recovered_manifest = col._cached_snapshot_manifest(snap_dir, home)
        assert recovered_manifest["manifest_present"] is True
        assert recovered_manifest["label"] == "pre-upgrade"
    finally:
        col.close()


def test_bdd_log_scanner_prune_sorts_out_of_order_events_before_clearing_flag() -> None:
    """Given out-of-order events recorded in IncrementalLogScanner,
    When _prune runs twice as time advances past the older event's 24h window,
    Then the older event is evicted cleanly rather than pinned behind the newer one.
    """
    scanner = logs_collect.IncrementalLogScanner(logs_collect.LOG_HEALTH_SPECS[0][1])
    scanner._now = 1050.0
    scanner._stamp_epoch = 1000.0
    scanner.record("mcp_server_starts", "srv")
    scanner._stamp_epoch = 900.0
    scanner.record("mcp_server_starts", "srv")
    assert scanner._out_of_order is True

    scanner._prune(1050.0)
    assert scanner._out_of_order is False
    assert list(scanner._events["mcp_server_starts"]) == [900.0, 1000.0]

    # Advance past 900.0 + 24h while keeping 1000.0 inside the 24h window
    scanner._prune(910.0 + 86_400.0)
    assert list(scanner._events["mcp_server_starts"]) == [1000.0]
    assert list(scanner._signatures["srv"]) == [1000.0]


def test_bdd_gateway_lifecycle_rejects_bool_pid_and_file_cache_uses_lstat(tmp_path: Path) -> None:
    """Given pid=True in gateway.lifecycle.json and a symlink swap in LastGoodFileCache,
    When evaluated,
    Then PID 1 is never probed and LastGoodFileCache preserves last-good state via lstat.
    """
    probed: list[int] = []
    status = gateway_collect._lifecycle_status(
        {"phase": "running", "pid": True},
        lambda pid: probed.append(pid) or True,
    )
    assert probed == []
    assert status.unclean_previous_exit is False

    # LastGoodFileCache preserves last-good when a file is swapped for a dangling symlink
    cache = file_cache_module.LastGoodFileCache()
    target = tmp_path / "data.json"
    target.write_text('{"v": 1}', encoding="utf-8")
    assert cache.read_json_mapping(target) == {"v": 1}
    target.unlink()
    target.symlink_to(tmp_path / "does-not-exist.json")
    assert cache.read_json_mapping(target) == {"v": 1}
    assert cache.last_read_was_stale(target) is True


def test_bdd_identity_memo_hits_for_epoch_ints_and_wide_terminals() -> None:
    """Given realistic epoch int(now) (~1.79e9) and wide terminal inner_width > 256,
    When IdentityMemo.get() runs twice with equal int values,
    Then both return cached objects without recomputing (and never conflate True == 1).
    """
    memo: formatting.IdentityMemo[object] = formatting.IdentityMemo()
    calls = 0

    def _compute() -> object:
        nonlocal calls
        calls += 1
        return object()

    epoch_a = int(1_795_880_000.5)
    epoch_b = int(1_795_880_000.5)
    first = memo.get(("k", epoch_a), _compute)
    second = memo.get(("k", epoch_b), _compute)
    assert first is second and calls == 1

    # Bool vs int must not collide
    third = memo.get(("b", 1), _compute)
    fourth = memo.get(("b", True), _compute)
    assert third is not fourth and calls == 3

    # Sessions compact memo and logs wrapped-height memo hit on realistic values
    sess_list = [SessionInfo(session_id="s1", is_active=True)]
    r1 = sessions._compact_session_totals(sess_list, 1_795_880_000.5)
    r2 = sessions._compact_session_totals(sess_list, 1_795_880_000.9)
    assert r1 is r2

    from hermesd.panels import logs as logs_panel

    lines = [LogLine(timestamp="12:00:00", level="INFO", message="hello world")]
    h1 = logs_panel._line_row_heights(lines, 300)
    h2 = logs_panel._line_row_heights(lines, 300)
    assert h1 is h2


def test_bdd_logs_small_wrapped_header_and_kanban_nan_backslash_and_panel_nonfinite() -> None:
    """Given small wrapped-header logs, Kanban NaN collected_at + odd trailing backslashes,
    and non-finite floats in Tokens/Sessions/Cron/Curator,
    When rendered,
    Then Logs never clips TAIL_MARKER, Kanban never crashes or corrupts markup, and no 'nan'/'~—' appears.
    """
    from rich.console import Console
    from rich.layout import Layout

    from hermesd.models import (
        CronJob,
        CronJobUsage,
        CronState,
        CronUsageState,
        CuratorRun,
        KanbanState,
        KanbanTaskSummary,
        TokenAnalytics,
        TokenWindowSummary,
    )
    from hermesd.panels import cron as cron_panel
    from hermesd.panels import curator_panel, kanban, tokens
    from hermesd.panels.logs import render_logs

    theme = Theme()

    # Logs: height=11..12 with Health + Filter never clips TAIL_MARKER inside a Layout
    lines = [LogLine(timestamp="12:00:00", level="ERROR", message=f"line {i}") for i in range(20)]
    lines.append(LogLine(timestamp="12:00:01", level="ERROR", message="TAIL_MARKER"))
    log_state = DashboardState(
        logs=LogState(
            agent_lines=lines,
            health=[
                LogStreamHealth(
                    stream="agent",
                    counters=[LogHealthCounter(key="e", label="Errors", last_1h=1, last_24h=2)],
                )
            ],
        )
    )
    for height in (11, 12):
        max_off = max_detail_scroll_offset(
            log_state, "agent", "12:00", detail_height=height, detail_width=60
        )
        panel = render_logs(
            log_state,
            theme,
            detail=True,
            sub_view="agent",
            scroll_offset=max_off,
            filter_query="12:00",
            detail_height=height,
            detail_width=60,
        )
        layout = Layout(panel)
        con = Console(width=60, height=height, no_color=True)
        with con.capture() as cap:
            con.print(layout)
        assert "TAIL_MARKER" in cap.get()

    # Kanban: NaN collected_at does not raise ValueError; odd trailing backslashes stay literal
    kb_state = DashboardState(
        collected_at=float("nan"),
        kanban=KanbanState(
            db_present=True,
            active_tasks=[
                KanbanTaskSummary(
                    task_id="T-1",
                    status="in_progress",
                    last_heartbeat_at=1_700_000_000,
                    title="foo\\",
                    last_failure_error="err\\\\\\",
                )
            ],
        ),
    )
    kb_out = render_to_str(
        kanban.render_kanban(kb_state, theme, detail=True), width=160, no_color=True
    )
    assert "[/]" not in kb_out
    assert "foo\\" in kb_out
    assert "err\\\\\\" in kb_out

    # Tokens, Sessions, Cron, Curator non-finite display guards
    assert tokens._fmt_cost(float("nan"), estimated=True) == "—"
    tok_state = DashboardState(
        token_analytics=TokenAnalytics(
            windows=[
                TokenWindowSummary(
                    label="7d",
                    session_count=1,
                    cache_ratio=float("nan"),
                    total_cost_usd=float("inf"),
                )
            ]
        )
    )
    tok_out = render_to_str(
        tokens.render_tokens(tok_state, theme, detail=True), width=160, no_color=True
    )
    assert "nan" not in tok_out.lower()
    assert "~—" not in tok_out

    sess_nan = DashboardState(
        sessions=[SessionInfo(session_id="s_nan", estimated_cost_usd=float("nan"))]
    )
    sess_out = render_to_str(
        sessions.render_sessions(sess_nan, theme, detail=True), width=160, no_color=True
    )
    assert "~—" not in sess_out

    cron_nan = DashboardState(
        cron=CronState(
            jobs=[
                CronJob(
                    job_id="j1",
                    name="j1",
                    dispatch_kind="late",
                    dispatch_lateness_seconds=float("nan"),
                )
            ]
        ),
        cron_usage=CronUsageState(
            present=True,
            jobs=[
                CronJobUsage(
                    job_id="j1",
                    job_name="j1",
                    last_fire_age_seconds=10.0,
                    last_duration_seconds=float("inf"),
                )
            ],
        ),
    )
    cron_out = render_to_str(
        cron_panel.render_cron(cron_nan, theme, detail=True), width=160, no_color=True
    )
    assert "nan" not in cron_out.lower()
    assert "inf" not in cron_out.lower()

    cur_nan = DashboardState(
        curator=CuratorRun(
            run_present=True,
            duration_seconds=float("nan"),
            scheduler_state_present=True,
            last_run_duration_seconds=float("inf"),
        )
    )
    cur_out = render_to_str(
        curator_panel.render_curator(cur_nan, theme, detail=True), width=160, no_color=True
    )
    assert "nan" not in cur_out.lower()
    assert "inf" not in cur_out.lower()


def test_bdd_cli_snapshot_file_oserror_exits_cleanly(
    hermes_home: Path,
    tmp_path: Path,
) -> None:
    """Given --snapshot-file pointing under a non-directory path (triggering OSError),
    When python -m hermesd runs,
    Then it prints a single-line error to stderr and exits 1 without a traceback.
    """
    import subprocess

    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    bad_target = blocker / "snap.txt"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hermesd",
            "--hermes-home",
            str(hermes_home),
            "--snapshot",
            "--no-color",
            "--snapshot-file",
            str(bad_target),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "Error:" in proc.stderr
    assert "Traceback" not in proc.stderr


# ---------------------------------------------------------------------------
# Follow-up Audit Findings BDD/TDD Scenarios (M-1..M-4, L-1..L-5)
# ---------------------------------------------------------------------------


def test_bdd_message_search_propagates_sqlite_interrupt_without_running_like_scan(
    tmp_path: Path,
) -> None:
    """Given an FTS5-backed messages table,
    When conn.interrupt() interrupts the FTS query (SQLITE_INTERRUPT),
    Then search_session_ids_by_message stops immediately without starting the LIKE scan
    and does not cache a partial result under the current data_version.
    """
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL)")
    conn.execute(
        "CREATE TABLE messages ("
        "id INTEGER PRIMARY KEY, session_id TEXT, content TEXT, tool_name TEXT, active INTEGER DEFAULT 1)"
    )
    conn.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(content, session_id UNINDEXED)")
    conn.execute("INSERT INTO messages (id, session_id, content) VALUES (1, 's1', 'needle')")
    conn.execute("INSERT INTO messages_fts (rowid, content, session_id) VALUES (1, 'needle', 's1')")
    conn.commit()
    conn.close()

    db = HermesDB(db_path, allowed_root=tmp_path)
    try:
        like_called = False

        def interrupted_fts(_conn: sqlite3.Connection, _query: str) -> set[str]:
            err = sqlite3.OperationalError("interrupted")
            err.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
            raise err

        def forbidden_like(_conn: sqlite3.Connection, _query: str) -> set[str]:
            nonlocal like_called
            like_called = True
            return {"s1"}

        db._search_session_ids_by_fts = interrupted_fts  # type: ignore[method-assign]
        db._search_session_ids_by_like = forbidden_like  # type: ignore[method-assign]

        result = db.search_session_ids_by_message("needle")
        assert result == set()
        assert like_called is False
        assert db._cached_message_search_version is None
    finally:
        db.close()


def test_bdd_sqlite_connections_enforce_memory_temp_store(tmp_path: Path) -> None:
    """Given read-only SQLite connections opened by HermesDB and sqlite_util,
    When PRAGMA temp_store is queried,
    Then both report 2 (MEMORY) so temp B-trees never spill into TMPDIR / HERMES_HOME.
    """
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL)")
    conn.commit()
    conn.close()

    db = HermesDB(db_path, allowed_root=tmp_path)
    try:
        db_temp_store = db.run_readout(lambda c: c.execute("PRAGMA temp_store").fetchone()[0])
        assert db_temp_store == 2
    finally:
        db.close()

    with sqlite_util._connect_readonly_sqlite(db_path, protected_home=tmp_path) as util_conn:
        assert util_conn.execute("PRAGMA temp_store").fetchone()[0] == 2


def test_bdd_db_source_signature_tracks_rollback_journal_sidecar(tmp_path: Path) -> None:
    """Given a rollback-journal database whose main file stat has not changed within a tick,
    When an active -journal sidecar appears beside it,
    Then HermesDB detects the source change, refuses uncommitted reads, and preserves last-good rows.
    """
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, started_at REAL)")
    conn.execute("INSERT INTO sessions VALUES ('s1', 'committed', 1.0)")
    conn.commit()
    conn.close()

    db = HermesDB(db_path, allowed_root=tmp_path)
    try:
        assert [row["title"] for row in db.read_sessions()] == ["committed"]
        assert db.last_read_sessions_stale is False

        st_before = db_path.stat()
        journal = tmp_path / "state.db-journal"
        journal.write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\x00" * 504)
        os.utime(db_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

        assert db._source_changed() is True
        assert [row["title"] for row in db.read_sessions()] == ["committed"]
        assert db.last_read_sessions_stale is True
    finally:
        db.close()


def test_bdd_symlink_loop_converts_runtime_error_to_oserror_cleanly(
    hermes_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Given symlink loops in --snapshot-file, kanban board dirs, or HermesDB paths,
    When hermesd resolves those paths,
    Then RuntimeError (ELOOP) is converted into OSError and handled cleanly without tracebacks.
    """
    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    # 1. CLI --snapshot-file through symlink loop exits 1 with clean stderr message
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hermesd",
            "--hermes-home",
            str(hermes_home),
            "--snapshot",
            "--no-color",
            "--snapshot-file",
            str(loop_a / "snap.txt"),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main_module.cli()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Error:" in err
    assert "Traceback" not in err

    # 2. _SnapshotCache.acquire converts RuntimeError to OSError
    real_db = tmp_path / "real.db"
    conn = sqlite3.connect(real_db)
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(OSError, match="Unable to resolve"):
        sqlite_util._SNAPSHOTS.acquire(real_db, protected_home=loop_a)

    # 3. HermesDB with symlink-loop allowed_root or db path fails closed without crashing init
    db_bad_root = HermesDB(real_db, allowed_root=loop_a)
    try:
        assert db_bad_root.read_sessions() == []
        assert db_bad_root.last_read_sessions_stale is True
    finally:
        db_bad_root.close()

    # 4. HermesDB._open_target converts Path.resolve RuntimeError to OSError (db.py:197-198)
    orig_resolve = Path.resolve

    def loop_on_real_db(self: Path, strict: bool = False) -> Path:
        if self == real_db:
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", loop_on_real_db)
    db_loop_target = HermesDB(real_db, allowed_root=tmp_path)
    try:
        assert db_loop_target.read_sessions() == []
        assert db_loop_target.last_read_sessions_stale is True
    finally:
        db_loop_target.close()


def test_bdd_corrupt_checkpoint_isolated_from_healthy_repos_and_symlink_head_rejected(
    hermes_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given one healthy git checkpoint alongside a corrupt checkpoint dir or symlinked HEAD,
    When Collector collects checkpoints,
    Then the healthy checkpoint is still returned while health flags checkpoints as degraded.
    """
    import subprocess

    checkpoints_dir = hermes_home / "checkpoints"
    checkpoints_dir.mkdir(parents=True, exist_ok=True)

    good = checkpoints_dir / "aaa-good"
    good.mkdir()
    subprocess.run(["git", "init", "--bare", str(good)], check=True, capture_output=True)
    (good / "HERMES_WORKDIR").write_text("/tmp/good-project", encoding="utf-8")

    corrupt = checkpoints_dir / "bbb-corrupt"
    corrupt.mkdir()
    (corrupt / "HEAD").write_text("not a git ref\n", encoding="utf-8")

    sym_repo = checkpoints_dir / "ccc-symlink-head"
    sym_repo.mkdir()
    outside_head = tmp_path / "outside_HEAD"
    outside_head.write_text("ref: refs/heads/main\n", encoding="utf-8")
    (sym_repo / "HEAD").symlink_to(outside_head)

    collector = Collector(hermes_home)
    try:
        state = collector.collect()
        repo_ids = [cp.repo_id for cp in state.checkpoints]
        assert "aaa-good" in repo_ids
        assert "bbb-corrupt" not in repo_ids
        assert "ccc-symlink-head" not in repo_ids
        assert "checkpoints" in state.health.failed_sources
    finally:
        collector.close()

    # Non-integer git rev-list stdout converts ValueError to OSError
    class _BadCountResult:
        returncode = 0
        stdout = "not-a-number\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _BadCountResult())
    with pytest.raises(OSError, match="invalid count"):
        system_collect._git_checkpoint_summary(good)


def test_bdd_model_usage_totals_falls_back_when_window_columns_absent() -> None:
    """Given non-empty model usage rows lacking SQL window total keys,
    When _model_usage_totals runs,
    Then it returns None so the Tokens panel falls back to summing the visible rows.
    """
    from hermesd.models import ModelUsage, TokenAnalytics
    from hermesd.panels.tokens import render_tokens

    legacy_rows = [
        {"model": "gpt-5.4", "input_tokens": 1200, "output_tokens": 300},
        {"model": "gpt-5.4", "input_tokens": 800, "output_tokens": 200},
    ]
    assert collector_module._model_usage_totals(legacy_rows) is None
    assert collector_module._model_usage_totals([]) == collector_module.ModelUsageTotals(
        model_count=0, token_count=0
    )

    state = DashboardState(
        token_analytics=TokenAnalytics(
            usage_source="session_model_usage",
            model_usage_all=[ModelUsage(model="gpt-5.4", input_tokens=2000, output_tokens=500)],
            model_usage_24h=[
                ModelUsage(model="gpt-5.4", provider="a", input_tokens=1200, output_tokens=300),
                ModelUsage(model="gpt-5.4", provider="b", input_tokens=800, output_tokens=200),
            ],
            model_usage_24h_totals=None,
            model_usage_7d=[
                ModelUsage(model="gpt-5.4", provider="a", input_tokens=1200, output_tokens=300),
                ModelUsage(model="claude", provider="b", input_tokens=500, output_tokens=500),
            ],
            model_usage_7d_totals=None,
        )
    )
    rendered = render_to_str(render_tokens(state, Theme(), detail=True), width=160, no_color=True)
    assert "24h 1 models  2.5K tok" in rendered
    assert "7d 2 models  2.5K tok" in rendered


def test_bdd_model_usage_window_totals_survive_int64_sum_overflow(tmp_path: Path) -> None:
    """Given two valid int64 session_model_usage rows whose sum exceeds INT64_MAX,
    When HermesDB.read_model_usage queries 24h/7d windows,
    Then TOTAL(...) OVER () avoids SQLite integer overflow and returns non-stale results.
    """
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL)")
    conn.execute(
        "CREATE TABLE session_model_usage ("
        "id INTEGER PRIMARY KEY, model TEXT, provider TEXT, task TEXT, api_call_count INTEGER, "
        "input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, "
        "cache_write_tokens INTEGER, reasoning_tokens INTEGER, estimated_cost_usd REAL, "
        "actual_cost_usd REAL, cost_status TEXT, last_seen REAL)"
    )
    conn.execute(
        "INSERT INTO session_model_usage VALUES "
        "(1, 'm1', 'p', '', 1, 5000000000000000000, 0, 0, 0, 0, 0.0, 0.0, 'reported', 1000.0)"
    )
    conn.execute(
        "INSERT INTO session_model_usage VALUES "
        "(2, 'm2', 'p', '', 1, 5000000000000000000, 0, 0, 0, 0, 0.0, 0.0, 'reported', 1000.0)"
    )
    conn.commit()
    conn.close()

    db = HermesDB(db_path, allowed_root=tmp_path)
    try:
        usage = db.read_model_usage(now=1100.0)
        assert db.last_read_model_usage_stale is False
        assert len(usage["24h"]) == 2
        assert usage["24h"][0]["window_model_count"] == 2
        assert usage["24h"][0]["window_token_count"] >= 9_000_000_000_000_000_000
    finally:
        db.close()


def test_bdd_cli_entry_point_handles_success_and_oserror_in_process(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Given cli() wrapping main(),
    When main() succeeds it returns cleanly, and when main() raises OSError it exits 1 with stderr.
    """
    called = False

    def ok_main() -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(main_module, "main", ok_main)
    main_module.cli()
    assert called is True

    def failing_main() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(main_module, "main", failing_main)
    with pytest.raises(SystemExit) as exc:
        main_module.cli()
    assert exc.value.code == 1
    assert "Error: disk full" in capsys.readouterr().err


def test_bdd_db_edge_paths_missing_messages_and_no_writable_temp_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a DB without a messages table or an environment with no writable temp dir outside home,
    When LIKE search or _snapshot_temp_parent runs,
    Then LIKE search returns empty set and _snapshot_temp_parent raises OSError cleanly.
    """
    import tempfile

    from hermesd.db import _snapshot_temp_parent

    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL)")
    conn.commit()
    conn.close()

    db = HermesDB(db_path, allowed_root=tmp_path)
    try:
        assert db.search_session_ids_by_message("anything") == set()
        assert db.last_message_search_stale is False
    finally:
        db.close()

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.setattr(os, "access", lambda *_a, **_kw: False)
    with pytest.raises(OSError, match="No writable SQLite snapshot directory"):
        _snapshot_temp_parent(tmp_path)
