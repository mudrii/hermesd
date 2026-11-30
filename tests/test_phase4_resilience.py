"""Phase 4 audit regression tests: resilience, numeric/typing bounds, caches, and collectors."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

import pytest

from hermesd.collect.api_runs import _read_api_run_readout
from hermesd.collect.common import _coerce_bool, _coerce_finite_float_or_none, _coerce_pid
from hermesd.collect.config import (
    _absolute_timestamp,
    _active_model_cooldowns,
    _config_backup_stamp_epoch,
    _env_platform_credential_keys,
)
from hermesd.collect.cron import (
    _claim_owner_pid,
    _read_cron_bot_chat,
    _read_cron_delivery_readout,
)
from hermesd.collect.curator import _claim_owner, _days_remaining, _duration_or_none
from hermesd.collect.gateway import (
    _dead_target_marked_at,
    _loop_tick_probe_plan,
    _receipt_looks_unfinished,
    _restart_loop_boots,
    _restart_loop_policy,
    _restart_notice_fields,
    _serve_obligation_row,
)
from hermesd.collect.kanban import _read_kanban_notify_fields
from hermesd.collect.logs import (
    LOG_HEALTH_SPECS,
    IncrementalLogScanner,
    _latest_log_mtime,
    _parse_gateway_error,
)
from hermesd.collect.migration import _manifest_schema_valid
from hermesd.collect.operations import (
    _first_delegation_result,
    _json_list_count,
    _read_journal_mode,
    _same_path_or_descendant,
    _verification_failed_count,
)
from hermesd.collect.plugins import normalize_repo
from hermesd.collect.recovery import _read_db_recovery
from hermesd.collect.sessions import _holder_pid, _url_origin
from hermesd.collect.skills import _assess_mcp_cache_entry
from hermesd.collect.sqlite_util import _count_by
from hermesd.collect.system import _fingerprint_start_epoch, _observed_process_start_times
from hermesd.collector import Collector
from hermesd.db import HermesDB
from hermesd.file_cache import _MAX_CACHED_PATHS, LastGoodFileCache
from hermesd.models import MCPCacheEntryState


def test_huge_int_overflow_immunity_across_collectors() -> None:
    """AUD-009: arbitrary-precision JSON ints (10**400) never raise OverflowError."""
    huge = 10**400
    assert _coerce_bool(huge) is True
    assert _coerce_bool(-huge) is True
    assert _coerce_finite_float_or_none(huge) is None
    assert _coerce_finite_float_or_none(True) is None
    assert _coerce_finite_float_or_none(float("nan")) is None
    assert _coerce_finite_float_or_none(float("inf")) is None
    assert _fingerprint_start_epoch(f"1|{huge}") is None
    assert _absolute_timestamp(huge) is None
    assert _active_model_cooldowns([{"model_cooldowns": {"m": huge}}], now=1_700_000_000.0) == []
    assert _duration_or_none(huge) is None
    assert _days_remaining(100.0, huge) is None
    assert _coerce_finite_float_or_none(huge) is None
    assert _dead_target_marked_at({"marked_at": huge}) is None
    assert _restart_loop_boots({"boots": [huge, 1_700_000_000.0]}) == [1_700_000_000.0]
    assert (
        _restart_notice_fields({"requested_at": huge}, now=1_700_000_000.0)[
            "restart_notice_requested_age_seconds"
        ]
        is None
    )
    assert _serve_obligation_row({"kind": "serve", "pid": 123, "create_time": huge}) is None
    assert _config_backup_stamp_epoch("999999999999999999999") is None


def test_nan_and_inf_rejected_in_cooldowns_and_mcp_cache() -> None:
    """AUD-019: NaN/±inf must not erase active cooldowns or corrupt MCP freshness."""
    now = 1_700_000_000.0
    cooldowns = _active_model_cooldowns(
        [
            {"model_cooldowns": {"m": float("nan")}},
            {"model_cooldowns": {"m": now + 120.0}},
            {"model_cooldowns": {"inf-model": float("inf")}},
        ],
        now=now,
    )
    assert len(cooldowns) == 1
    assert cooldowns[0].model == "m"
    assert math.isfinite(cooldowns[0].remaining_seconds)

    entry = _assess_mcp_cache_entry(
        "srv",
        {"fingerprint": "abc123", "written_at": float("nan"), "ttl_ms": 0},
        now=now,
    )
    assert entry.age_seconds is None
    assert entry.remaining_seconds is None

    inf_entry = _assess_mcp_cache_entry(
        "srv2",
        {"fingerprint": "abc123", "written_at": float("inf"), "ttl_ms": float("inf")},
        now=now,
    )
    assert inf_entry.state is MCPCacheEntryState.VALID
    assert inf_entry.ttl_ms is None
    assert inf_entry.age_seconds is None
    assert inf_entry.remaining_seconds is None
    json.dumps(inf_entry.model_dump(), allow_nan=False)


def test_bool_values_rejected_as_pids_policy_and_manifest_version(hermes_home: Path) -> None:
    """AUD-020 / AUD-042: JSON booleans must not map to PID 1 or disable breakers."""
    assert _coerce_pid(True) == 0
    assert _coerce_pid(False) == 0
    assert _coerce_pid(-5) == 0
    assert _coerce_pid(2**40) == 0
    assert _coerce_pid(1234) == 1234

    policy = _restart_loop_policy(
        {"gateway": {"restart_loop": {"max_restarts": False, "window_seconds": True}}}
    )
    assert policy.max_restarts > 0
    assert policy.window_seconds > 1

    assert _receipt_looks_unfinished({"exit_code": False}) is True
    assert _manifest_schema_valid({"manifest_version": True, "entries": []}) is False

    runtime = hermes_home / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "active_sessions.json").write_text(
        json.dumps({"entries": [{"session_id": "s1", "surface": "cli", "pid": True}]})
    )
    (hermes_home / "spawn-ledger.json").write_text(
        json.dumps([{"pid": True, "purpose": "gateway"}])
    )
    probed: list[int] = []
    collector = Collector(hermes_home, pid_exists=lambda p: probed.append(p) or True)
    try:
        state = collector.collect()
    finally:
        collector.close()
    assert probed == []
    assert state.active_surfaces[0].pid == 0
    assert state.active_surfaces[0].alive is False
    assert state.background_processes == []


def test_disarmed_loop_tick_never_invokes_probe(hermes_home: Path) -> None:
    """AUD-021: disarmed heartbeat must not probe arbitrary TCP ports or sockets."""
    state_dir = hermes_home / "state"
    state_dir.mkdir(exist_ok=True)
    now = 1_700_000_000.0
    (hermes_home / "gateway_state.json").write_text(
        json.dumps({"pid": 4242, "state": "running", "updated_at": now})
    )
    (state_dir / "gateway.heartbeat").write_text(
        json.dumps(
            {
                "pid": 4242,
                "ts": now,
                "loop_tick_socket": False,
                "loop_tick_tcp_port": 22,
            }
        )
    )
    plan = _loop_tick_probe_plan(
        {"pid": 4242, "loop_tick_socket": False, "loop_tick_tcp_port": 22},
        4242,
        running=True,
    )
    assert plan is not None
    assert plan.armed is False
    assert plan.tcp_port is None

    calls: list[tuple[int, int | None]] = []
    collector = Collector(
        hermes_home,
        pid_exists=lambda p: p == 4242,
        clock=lambda: now,
        loop_tick_probe=lambda pid, port: calls.append((pid, port)) or False,
    )
    try:
        collector.collect()
    finally:
        collector.close()
    assert calls == []


def test_signature_cached_not_poisoned_by_transient_permission_error(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AUD-010: transient EACCES on journal_mode / curator suppressed must not poison cache."""
    db_path = hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(OSError):
        _read_journal_mode(hermes_home / "missing.db", raise_io_error=True)

    suppressed = hermes_home / "skills" / ".curator_suppressed"
    suppressed.parent.mkdir(parents=True, exist_ok=True)
    suppressed.write_text("my-skill\n")

    from hermesd.collect import common as common_module

    real_open = common_module._open_regular_file
    fail_once = {"fail": True}

    def flaky_open(path: Path, *, follow_symlinks: bool = False):
        if path == suppressed and fail_once["fail"]:
            fail_once["fail"] = False
            raise PermissionError("transient")
        return real_open(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(common_module, "_open_regular_file", flaky_open)
    collector = Collector(hermes_home, clock=lambda: 1_700_000_100.0)
    try:
        first = collector.collect()
        assert "curator_activity" in first.health.failed_sources
        second = collector.collect()
        assert "curator_activity" not in second.health.failed_sources
        assert second.curator.suppressed_count == 1
    finally:
        collector.close()


def test_sql_and_aggregation_edge_cases(tmp_path: Path) -> None:
    """AUD-026: NULL kanban cursor, NULL verification status, api_runs created_at=0, multi-child delegation."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE kanban_notify_subs (task_id TEXT, platform TEXT, last_event_id INTEGER)"
        )
        conn.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT)")
        conn.execute("INSERT INTO kanban_notify_subs VALUES ('t1', 'discord', NULL)")
        conn.execute("INSERT INTO task_events VALUES (1, 't1'), (2, 't1')")
        fields = _read_kanban_notify_fields(conn, known_profiles=frozenset())
        assert fields["notify_backlog_total"] == 2
        assert fields["notify_backlog_sub_count"] == 1

        conn.execute("CREATE TABLE verification_events (status TEXT)")
        conn.execute("INSERT INTO verification_events VALUES (NULL), ('passed'), ('failed')")
        assert _verification_failed_count(conn) == 2

        conn.execute("CREATE TABLE mixed (k TEXT)")
        conn.execute("INSERT INTO mixed VALUES ('1'), (1), (NULL)")
        counts = _count_by(conn, "SELECT k, COUNT(*) FROM mixed GROUP BY k")
        assert counts["1"] == 2
        assert counts["unknown"] == 1
    finally:
        conn.close()

    # api_runs MIN(created_at) ignores 0 / TEXT
    api_db = tmp_path / "runs_idempotency.db"
    conn = sqlite3.connect(str(api_db))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE run_idempotency (scope TEXT, run_id TEXT, created_at ANY, updated_at REAL)"
        )
        conn.execute("INSERT INTO run_idempotency VALUES ('s', 'r0', 0, 1000.0)")
        conn.execute("INSERT INTO run_idempotency VALUES ('s', 'r1', 900.0, 1000.0)")
        conn.commit()
        res = _read_api_run_readout(conn, now=1100.0, db_size_bytes=api_db.stat().st_size).at(
            1100.0, lambda _p: False, _observed_process_start_times
        )
    finally:
        conn.close()
    assert res.oldest_age_seconds == pytest.approx(200.0)

    # _first_delegation_result surfaces child-1 error when child-0 succeeded
    picked = _first_delegation_result(
        {
            "results": [
                {"status": "completed", "error": ""},
                {"status": "failed", "error": "child boom"},
            ]
        }
    )
    assert picked["status"] == "failed"
    assert picked["error"] == "child boom"


def test_cron_delivery_and_bot_chat_counts_independent_of_8_key_cap(tmp_path: Path) -> None:
    """AUD-026: pending_count / unsettled_count stay exact even when >8 status keys exist."""
    db_path = tmp_path / "deliveries.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE deliveries (execution_id TEXT, status TEXT, for_failure INTEGER, "
            "created_at TEXT, updated_at TEXT, finished_at TEXT, error TEXT)"
        )
        # 9 high-count foreign statuses push 'pending' out of the 8-key status_counts map.
        for idx in range(9):
            for n in range(3):
                conn.execute(
                    "INSERT INTO deliveries VALUES (?, ?, 0, '2026-11-28T00:00:00Z', "
                    "'2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z', '')",
                    (f"ex-{idx}-{n}", f"custom_{idx}"),
                )
        conn.execute(
            "INSERT INTO deliveries VALUES ('ex-p', 'pending', 0, '2026-11-28T00:00:00Z', "
            "'2026-11-28T00:00:00Z', NULL, '')"
        )
        conn.commit()
    finally:
        conn.close()
    summary = _read_cron_delivery_readout(db_path, now=1_795_824_100.0).at(1_795_824_100.0)
    assert len(summary.status_counts) == 8
    assert summary.pending_count == 1

    bot_dir = tmp_path / "cron" / "bot_chat_pending"
    bot_dir.mkdir(parents=True)
    for idx in range(9):
        (bot_dir / f"a-{idx:02d}.json").write_text(
            json.dumps({"receipt_id": f"r-{idx}", "status": f"custom_{idx}"})
        )
    (bot_dir / "z-queued.json").write_text(json.dumps({"receipt_id": "r-p", "status": "queued"}))
    bot_summary = _read_cron_bot_chat(bot_dir, now=1_795_824_100.0, cache={})
    assert len(bot_summary.status_counts) == 8
    assert bot_summary.unsettled_count == 1


def test_logs_scanner_exit_interrupt_and_oversized_carry(tmp_path: Path) -> None:
    """AUD-027: SystemExit/KeyboardInterrupt matched, oversized carry skips partial line."""
    spec = dict(LOG_HEALTH_SPECS)["gateway.error.log"]
    probe = IncrementalLogScanner(spec)
    probe._now = 1000.0
    probe._live = True
    _parse_gateway_error(probe, "SystemExit: 1")
    _parse_gateway_error(probe, "KeyboardInterrupt")
    assert len(probe._events["gateway_errors"]) == 2

    scanner = IncrementalLogScanner(spec)
    log_file = tmp_path / "gateway.error.log"
    # Huge single line without newline followed by a real error line on next append
    log_file.write_text("x" * 70_000)
    first = scanner.scan(log_file, tmp_path, now=1000.0)
    assert first is not None
    assert first.counters[0].last_24h == 0
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write("RuntimeError: tail-of-partial\nRuntimeError: real-next-line\n")
    second = scanner.scan(log_file, tmp_path, now=1005.0)
    assert second is not None
    assert second.counters[0].last_24h == 1
    assert any("real-next-line" in t.signature for t in second.top)

    # Out-of-order clock does not crash or corrupt prune
    third = scanner.scan(log_file, tmp_path, now=900.0)
    assert third is not None
    assert third.counters[0].last_24h == 1

    # Symlinked file in logs dir ignored by _latest_log_mtime
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    outside = tmp_path / "outside.log"
    outside.write_text("hello")
    (logs_dir / "sym.log").symlink_to(outside)
    assert _latest_log_mtime(logs_dir) is None


def test_misc_phase4_fixes(tmp_path: Path) -> None:
    """AUD-017, AUD-018, AUD-025, AUD-028, AUD-041."""
    # AUD-017: _json_list_count caps large payloads
    huge_json = "[" + ",".join("1" for _ in range(40_000)) + "]"
    assert _json_list_count(huge_json) == 0
    assert _json_list_count("[1, 2, 3]") == 3

    # AUD-018: malformed IPv6 URL & 5000-digit PIDs never raise
    assert _url_origin("http://[invalid") == ""
    assert _holder_pid("pid=" + "9" * 5000) == 0
    assert _claim_owner_pid({"host": "h", "pid": "0"}, "h") is None
    assert _claim_owner_pid({"host": "h", "pid": "9" * 5000}, "h") is None
    assert _claim_owner("9" * 5000)[0] is None

    # AUD-028: recovery finds exact ledger/locks even with >200 sibling files
    rec_home = tmp_path / "rec_home"
    rec_home.mkdir()
    for i in range(210):
        (rec_home / f"000_junk_{i:03d}.txt").write_text("x")
    db_file = rec_home / "state.db"
    db_file.write_bytes(b"")
    (rec_home / "state.db.repair-attempts.json").write_text(
        json.dumps({"attempts": [{"timestamp": 1000.0, "status": "ok"}]})
    )
    (rec_home / "state.db.repair.lock").write_text("1")
    rec = _read_db_recovery(db_file, rec_home, now=1010.0)
    assert rec.repair_ledger_present is True
    assert rec.repair_lock_file_present is True

    # AUD-028 / v0.23: normalize_repo canonicalizes scheme, www., uppercase .GIT and slashes
    assert normalize_repo("https://GitHub.com/Org/Repo.GIT/") == "github.com/org/repo"

    # AUD-028: _same_path_or_descendant handles root "/" and ".."
    assert _same_path_or_descendant("/a/b", "/") is True
    assert _same_path_or_descendant("/a/b/../c", "/a/c") is True
    assert _same_path_or_descendant("/a/b/../c", "/a/b") is False

    # AUD-028: .env quoted values containing '#'
    keys = _env_platform_credential_keys(
        'TELEGRAM_BOT_TOKEN="abc#def" # comment\nSLACK_BOT_TOKEN=""\n'
    )
    assert "TELEGRAM_BOT_TOKEN" in keys
    assert "SLACK_BOT_TOKEN" not in keys

    # AUD-025: LastGoodFileCache evicts beyond _MAX_CACHED_PATHS
    cache = LastGoodFileCache()
    for i in range(_MAX_CACHED_PATHS + 10):
        cache._json_values[str(tmp_path / f"f_{i}.json")] = {"i": i}
    cache._trim_dict(cache._json_values)
    assert len(cache._json_values) <= _MAX_CACHED_PATHS

    # AUD-025: HermesDB handles partial session_model_usage schema & resets _consecutive_errors
    db_path = tmp_path / "partial.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE session_model_usage (model TEXT, billing_provider TEXT, "
            "api_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER, last_seen REAL)"
        )
        conn.execute("INSERT INTO session_model_usage VALUES ('m1', 'p1', 2, 10, 20, 1000.0)")
        conn.commit()
    finally:
        conn.close()
    db = HermesDB(db_path)
    try:
        usage = db.read_model_usage(now=1010.0)
        assert len(usage["all"]) == 1
        assert usage["all"][0]["api_calls"] == 2
        db._consecutive_errors = 3
        val = db.run_readout(lambda _c: "ok")
        assert val == "ok"
        assert db._consecutive_errors == 0
    finally:
        db.close()
