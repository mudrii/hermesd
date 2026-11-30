from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from rich.console import Console

from hermesd.collect.sqlite_util import clear_snapshot_cache
from hermesd.collector import Collector

if TYPE_CHECKING:
    from hermesd.models import DashboardState

_AMBIENT_RUNTIME_ENV = ("HERMES_HOME", "HERMES_PROFILE", "NO_COLOR", "FORCE_COLOR")
# A developer's global/system git config (commit signing, hooks, templates,
# default branch) must not change what fixture repos look like or whether
# fixture commits succeed.
_ISOLATED_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


@pytest.fixture(autouse=True)
def isolate_runtime_environment(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Keep runtime environment variables from leaking into otherwise isolated tests."""
    preserve_live_home = (
        request.node.name == "test_live_hermes_home_has_no_drifted_blank_fields"
        and os.environ.get("HERMESD_CONTRACT_TEST") == "1"
    )
    for name in _AMBIENT_RUNTIME_ENV:
        if name != "HERMES_HOME" or not preserve_live_home:
            monkeypatch.delenv(name, raising=False)
    for name, value in _ISOLATED_GIT_ENV.items():
        monkeypatch.setenv(name, value)


@pytest.fixture(autouse=True)
def release_cached_sqlite_snapshots() -> Iterator[None]:
    """Drop WAL snapshots a test left cached, so no temp dir outlives its test."""
    yield
    clear_snapshot_cache()


@pytest.fixture(autouse=True)
def no_host_process_probing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off the host process table.

    The default start-time probe shells out to ``ps``, so a Collector built
    without an injected ``process_start_times`` would make results depend on which
    processes happen to be running — and would spawn a subprocess per pass. Tests
    that exercise identity matching inject their own probe; everything else
    observes no start time, which reads as unverifiable rather than dead.
    """
    monkeypatch.setattr("hermesd.collector._observed_process_start_times", lambda pids: {})


def render_to_str(panel, width: int = 120, no_color: bool = False) -> str:
    """Render a Rich renderable to a string for assertion."""
    console = Console(width=width, height=80, force_terminal=True, no_color=no_color)
    with console.capture() as cap:
        console.print(panel)
    return cap.get()


@pytest.fixture
def restore_signal_handlers():
    """Save SIGINT/SIGTERM handlers and restore them after the test."""
    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGINT, old_int)
    signal.signal(signal.SIGTERM, old_term)


@pytest.fixture
def hermes_home(tmp_path: Path) -> Path:
    """Create a mock ~/.hermes directory with all expected files."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "logs").mkdir()
    (home / "sessions").mkdir()
    (home / "skills").mkdir()
    (home / "memories").mkdir()
    (home / "cron").mkdir()
    (home / "cron" / "output").mkdir()
    return home


SESSION_V021_COLUMNS_SQL = """,
            git_branch TEXT,
            chat_type TEXT,
            display_name TEXT,
            title_source TEXT,
            profile_name TEXT,
            pinned INTEGER DEFAULT 0,
            hidden INTEGER DEFAULT 0,
            last_activity_at REAL,
            last_activity_description TEXT,
            compression_failure_error TEXT"""

# The durable half of the compressor's anti-thrash guard
# (hermes_state_common.py:375-379). Split out from SESSION_V021_COLUMNS_SQL so a
# fixture can build an early-0.21 database that has `compression_failure_error`
# but none of these, exercising the availability filter's degraded path.
SESSION_COMPRESSION_COLUMNS_SQL = """,
            compression_failure_cooldown_until REAL,
            compression_fallback_streak INTEGER NOT NULL DEFAULT 0,
            compression_ineffective_count INTEGER NOT NULL DEFAULT 0,
            compression_recovery_deadline REAL"""

SESSION_MODEL_USAGE_SQL = """
        CREATE TABLE session_model_usage (
            session_id TEXT NOT NULL,
            model TEXT NOT NULL,
            billing_provider TEXT NOT NULL DEFAULT '',
            billing_base_url TEXT NOT NULL DEFAULT '',
            billing_mode TEXT NOT NULL DEFAULT '',
            task TEXT NOT NULL DEFAULT '',
            api_call_count INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_write_tokens INTEGER,
            reasoning_tokens INTEGER,
            estimated_cost_usd REAL,
            actual_cost_usd REAL,
            cost_status TEXT,
            cost_source TEXT,
            first_seen REAL,
            last_seen REAL,
            PRIMARY KEY (
                session_id, model, billing_provider, billing_base_url, billing_mode, task
            )
        );
"""


def insert_model_usage(
    conn: sqlite3.Connection,
    session_id: str,
    model: str,
    *,
    provider: str = "",
    task: str = "",
    base_url: str = "",
    billing_mode: str = "",
    api_call_count: int = 0,
    input_tokens: int | None = 0,
    output_tokens: int | None = 0,
    cache_read_tokens: int | None = 0,
    cache_write_tokens: int | None = 0,
    reasoning_tokens: int | None = 0,
    estimated_cost_usd: float | None = 0.0,
    actual_cost_usd: float | None = 0.0,
    cost_status: str | None = None,
    last_seen: float | None = None,
) -> None:
    """Insert one session_model_usage row (test helper)."""
    seen = last_seen if last_seen is not None else time.time()
    conn.execute(
        "INSERT INTO session_model_usage ("
        "session_id, model, billing_provider, billing_base_url, billing_mode, task, "
        "api_call_count, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
        "reasoning_tokens, estimated_cost_usd, actual_cost_usd, cost_status, cost_source, "
        "first_seen, last_seen"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            session_id,
            model,
            provider,
            base_url,
            billing_mode,
            task,
            api_call_count,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            reasoning_tokens,
            estimated_cost_usd,
            actual_cost_usd,
            cost_status or ("exact" if actual_cost_usd else "estimated"),
            "provider" if actual_cost_usd else "pricing",
            seen,
            seen,
        ),
    )


def create_state_db_tables(
    conn: sqlite3.Connection,
    *,
    include_schema_version: bool = True,
    source_required: bool = True,
    include_v021_columns: bool = False,
    include_compression_columns: bool = True,
    include_session_key: bool = False,
) -> None:
    """Create the session/message tables used by collector and DB tests.

    ``include_v021_columns`` adds the hermes-agent 0.21 session columns and the
    ``session_model_usage`` table; legacy-schema tests keep the default.
    ``include_compression_columns`` adds the four durable anti-thrash columns on
    top of the 0.21 set — set it False to build an early-0.21 database that has
    ``compression_failure_error`` but no cooldown, streak, strike-count or
    recovery-deadline column, which is the shape the availability filter has to
    degrade over rather than fail on.
    """
    schema_version_sql = (
        "CREATE TABLE schema_version (version INTEGER NOT NULL);\n"
        "INSERT INTO schema_version VALUES (6);\n"
        if include_schema_version
        else ""
    )
    source_column = "source TEXT NOT NULL" if source_required else "source TEXT"
    extra_session_columns = SESSION_V021_COLUMNS_SQL if include_v021_columns else ""
    if include_v021_columns and include_compression_columns:
        extra_session_columns += SESSION_COMPRESSION_COLUMNS_SQL
    if include_session_key:
        # Gateway chats carry a rotation-stable session_key (written by the
        # repair/recovery paths in hermes_state_gateway.py); the hygiene and
        # routing tests join on it.
        extra_session_columns += ",\n            session_key TEXT"
    model_usage_table = SESSION_MODEL_USAGE_SQL if include_v021_columns else ""
    conn.executescript(
        f"""
        {schema_version_sql}
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            {source_column},
            user_id TEXT,
            model TEXT,
            model_config TEXT,
            system_prompt TEXT,
            parent_session_id TEXT,
            started_at REAL NOT NULL,
            ended_at REAL,
            end_reason TEXT,
            message_count INTEGER DEFAULT 0,
            tool_call_count INTEGER DEFAULT 0,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            cache_read_tokens INTEGER DEFAULT 0,
            cache_write_tokens INTEGER DEFAULT 0,
            reasoning_tokens INTEGER DEFAULT 0,
            billing_provider TEXT,
            billing_base_url TEXT,
            billing_mode TEXT,
            estimated_cost_usd REAL,
            actual_cost_usd REAL,
            cost_status TEXT,
            cost_source TEXT,
            pricing_version TEXT,
            title TEXT{extra_session_columns}
        );
        {model_usage_table}
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES sessions(id),
            role TEXT NOT NULL,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL NOT NULL,
            token_count INTEGER,
            finish_reason TEXT,
            reasoning TEXT,
            reasoning_details TEXT,
            codex_reasoning_items TEXT
        );
        """
    )


def create_session_coordination_tables(conn: sqlite3.Connection) -> None:
    """Create the state.db coordination tables hermesd's session-side sources read.

    Column shapes mirror upstream ``hermes_state_common.py:447-518,482-487``
    (gateway_routing, gateway_hygiene_state, conversation_generations,
    compression_locks, session_turn_leases).
    """
    conn.executescript(
        """
        CREATE TABLE gateway_routing (
            scope TEXT NOT NULL DEFAULT '',
            session_key TEXT NOT NULL,
            entry_json TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (scope, session_key)
        );
        CREATE TABLE gateway_hygiene_state (
            session_key TEXT PRIMARY KEY,
            failure_streak INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE conversation_generations (
            source TEXT NOT NULL,
            session_key TEXT NOT NULL,
            generation INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (source, session_key)
        );
        CREATE TABLE compression_locks (
            session_id TEXT PRIMARY KEY,
            holder TEXT NOT NULL,
            acquired_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );
        CREATE TABLE session_turn_leases (
            conversation_id TEXT PRIMARY KEY,
            holder TEXT NOT NULL,
            acquired_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );
        """
    )


def insert_turn_lease(
    conn: sqlite3.Connection,
    conversation_id: str,
    holder: str,
    acquired_at: float,
    expires_at: float,
) -> None:
    conn.execute(
        "INSERT INTO session_turn_leases (conversation_id, holder, acquired_at, expires_at) "
        "VALUES (?,?,?,?)",
        (conversation_id, holder, acquired_at, expires_at),
    )


def insert_compression_lock(
    conn: sqlite3.Connection,
    session_id: str,
    holder: str,
    acquired_at: float,
    expires_at: float,
) -> None:
    conn.execute(
        "INSERT INTO compression_locks (session_id, holder, acquired_at, expires_at) "
        "VALUES (?,?,?,?)",
        (session_id, holder, acquired_at, expires_at),
    )


def insert_gateway_route(
    conn: sqlite3.Connection, session_key: str, entry: dict, updated_at: float
) -> None:
    conn.execute(
        "INSERT INTO gateway_routing (scope, session_key, entry_json, updated_at) VALUES (?,?,?,?)",
        ("/sessions/dir", session_key, json.dumps(entry), updated_at),
    )


def create_gateway_ledger_tables(conn: sqlite3.Connection) -> None:
    """Create the gateway restart-history and delivery-obligation tables."""
    conn.executescript(
        """
        CREATE TABLE gateway_heartbeats (
            backend_id TEXT PRIMARY KEY,
            pid INTEGER,
            started_at REAL,
            last_heartbeat REAL,
            profile TEXT,
            host TEXT
        );
        CREATE TABLE delivery_obligations (
            obligation_id TEXT PRIMARY KEY,
            session_key TEXT,
            platform TEXT,
            chat_id TEXT,
            thread_id TEXT,
            content TEXT,
            state TEXT,
            attempts INTEGER,
            created_at REAL,
            updated_at REAL,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            last_error TEXT,
            adapter_profile TEXT
        );
        """
    )


def _insert_gateway_ledger_rows(conn: sqlite3.Connection, now: float) -> None:
    conn.executemany(
        "INSERT INTO gateway_heartbeats VALUES (?,?,?,?,?,?)",
        [
            ("backend-current", 12345, now - 7200, now - 15, "root", "localhost"),
            ("backend-previous", 12000, now - 100_000, now - 99_000, "root", "localhost"),
        ],
    )
    conn.executemany(
        "INSERT INTO delivery_obligations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "obl_pending",
                "telegram:123",
                "telegram",
                "123",
                None,
                "outbound message body",
                "pending",
                2,
                now - 400,
                now - 300,
                12345,
                None,
                "network unreachable",
                "root",
            ),
            (
                "obl_failed",
                "discord:456",
                "discord",
                "456",
                None,
                "outbound message body",
                "failed",
                5,
                now - 900,
                now - 800,
                12345,
                None,
                "adapter rejected message",
                "root",
            ),
        ],
    )


def create_async_delegations_table(conn: sqlite3.Connection) -> None:
    """Create the async_delegations table shipped by newer hermes-agent builds."""
    conn.executescript(
        """
        CREATE TABLE async_delegations (
            delegation_id TEXT PRIMARY KEY,
            origin_session TEXT,
            origin_ui_session_id TEXT,
            parent_session_id TEXT,
            state TEXT NOT NULL,
            dispatched_at REAL NOT NULL,
            completed_at REAL,
            updated_at REAL NOT NULL,
            event_json TEXT,
            result_json TEXT,
            delivery_state TEXT NOT NULL DEFAULT 'pending',
            delivery_attempts INTEGER,
            delivered_at REAL,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            task_json TEXT,
            delivery_claim TEXT,
            delivery_claimed_at REAL,
            origin_session_id TEXT
        );
        """
    )


def insert_delegation(conn: sqlite3.Connection, delegation_id: str, **overrides: object) -> None:
    """Insert one async_delegations row, defaulting every optional column."""
    row: dict[str, object] = {
        "delegation_id": delegation_id,
        "origin_session": "sess_001",
        "origin_ui_session_id": None,
        "parent_session_id": None,
        "state": "completed",
        "dispatched_at": 1775791400.0,
        "completed_at": 1775791460.0,
        "updated_at": 1775791460.0,
        "event_json": None,
        "result_json": json.dumps(
            {"results": [{"status": "ok", "summary": "did the thing", "error": ""}]}
        ),
        "delivery_state": "delivered",
        "delivery_attempts": 1,
        "delivered_at": 1775791461.0,
        "owner_pid": 4242,
        "owner_started_at": 1775791399,
        "task_json": json.dumps({"goal": "ship the feature"}),
        "delivery_claim": None,
        "delivery_claimed_at": None,
        "origin_session_id": None,
    }
    row.update(overrides)
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO async_delegations ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def create_state_meta_table(conn: sqlite3.Connection, entries: dict[str, str]) -> None:
    """Create state_meta if absent and seed it with the given key/value pairs."""
    conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT, value TEXT)")
    for key, value in entries.items():
        conn.execute("INSERT INTO state_meta VALUES (?, ?)", (key, value))


@pytest.fixture
def sample_db(hermes_home: Path) -> Path:
    """Create a state.db with sample sessions and messages."""
    db_path = hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    create_state_db_tables(conn, include_v021_columns=True)
    create_gateway_ledger_tables(conn)
    now = time.time()
    _insert_gateway_ledger_rows(conn, now)
    session_insert = (
        "INSERT INTO sessions ("
        "id, source, user_id, model, parent_session_id, started_at, ended_at, end_reason, "
        "message_count, tool_call_count, input_tokens, output_tokens, cache_read_tokens, "
        "cache_write_tokens, reasoning_tokens, billing_provider, billing_base_url, "
        "billing_mode, estimated_cost_usd, cost_status, git_branch, profile_name, "
        "last_activity_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    conn.execute(
        session_insert,
        (
            "sess_001",
            "cli",
            None,
            "gpt-5.4",
            None,
            now - 3600,
            None,
            "cron_complete",
            77,
            51,
            12400,
            8200,
            28300,
            5000,
            0,
            "openai-codex",
            "https://api.kimi.test/v1",
            "subscription_included",
            0.42,
            "unknown",
            "feat/dashboard",
            "coding",
            now - 3600,
        ),
    )
    conn.execute(
        session_insert,
        (
            "sess_002",
            "telegram",
            "user1",
            "gpt-5.4",
            None,
            now - 1800,
            None,
            None,
            47,
            14,
            9100,
            6300,
            15200,
            3000,
            0,
            "openai-codex",
            None,
            None,
            0.31,
            "unknown",
            None,
            None,
            None,
        ),
    )
    insert_model_usage(
        conn,
        "sess_001",
        "gpt-5.4",
        provider="openai-codex",
        api_call_count=40,
        input_tokens=12400,
        output_tokens=8200,
        cache_read_tokens=28300,
        cache_write_tokens=5000,
        estimated_cost_usd=0.42,
        actual_cost_usd=0.37,
        last_seen=now - 120,
    )
    insert_model_usage(
        conn,
        "sess_002",
        "gpt-5.4-mini",
        provider="openai-codex",
        task="title",
        api_call_count=4,
        input_tokens=900,
        output_tokens=120,
        estimated_cost_usd=0.01,
        actual_cost_usd=0.0,
        last_seen=now - 1800,
    )
    for i in range(5):
        conn.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                None,
                "sess_001",
                "assistant",
                f"response {i}",
                None,
                json.dumps([{"function": {"name": "shell_exec"}}]) if i % 2 == 0 else None,
                "shell_exec" if i % 2 == 0 else None,
                now - 3600 + i * 60,
                100,
                "stop",
                None,
                None,
                None,
            ),
        )
    create_async_delegations_table(conn)
    insert_delegation(
        conn,
        "deleg_done",
        dispatched_at=now - 300,
        completed_at=now - 240,
        updated_at=now - 240,
    )
    insert_delegation(
        conn,
        "deleg_failed",
        state="error",
        delivery_state="pending",
        delivery_attempts=3,
        dispatched_at=now - 200,
        completed_at=now - 190,
        updated_at=now - 190,
        result_json=json.dumps(
            {"results": [{"status": "error", "summary": "", "error": "boom in the worker"}]}
        ),
        task_json=json.dumps({"goal": "rebuild the index"}),
    )
    insert_delegation(
        conn,
        "deleg_running",
        state="running",
        delivery_state="pending",
        completed_at=None,
        delivered_at=None,
        result_json=None,
        dispatched_at=now - 60,
        updated_at=now - 30,
        task_json=json.dumps({"goal": "crawl the docs"}),
    )
    create_state_meta_table(
        conn,
        {
            "last_auto_prune": str(now - 7200),
            "last_auto_archive": str(now - 86400),
            "db_file_generation": "3",
            "fts_storage_version": "2",
        },
    )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def sample_state_snapshots(hermes_home: Path) -> Path:
    """Create state-snapshots/ with one pre-update dir and one loose db file."""
    root = hermes_home / "state-snapshots"
    root.mkdir()
    pre_update = root / "20260907-143350-pre-update"
    pre_update.mkdir()
    (pre_update / "state.db").write_bytes(b"x" * 2048)
    (pre_update / "state.db-wal").write_bytes(b"y" * 512)
    (root / "state-20260728-021943-pre-fts-opt.db").write_bytes(b"z" * 4096)
    return root


@pytest.fixture
def sample_web_ui_stamp(hermes_home: Path) -> Path:
    """Create web-ui-build-stamp.json next to the desktop build stamp."""
    path = hermes_home / "web-ui-build-stamp.json"
    path.write_text(
        json.dumps(
            {
                "contentHash": "314422207985101a8473ac82fb0113c0565b2f04",
                "builtAt": "2026-09-07T14:08:09.843444+00:00",
            }
        )
    )
    return path


@pytest.fixture
def sample_delegation_live_logs(hermes_home: Path) -> Path:
    """Create cache/delegation/live/<id>/task-*.log subagent transcripts."""
    live = hermes_home / "cache" / "delegation" / "live"
    live.mkdir(parents=True)
    for delegation_id in ("deleg_done", "deleg_running"):
        run_dir = live / delegation_id
        run_dir.mkdir()
        (run_dir / "task-0.log").write_text("subagent transcript\n")
    return live


@pytest.fixture
def sample_active_sessions(hermes_home: Path) -> Path:
    """Create runtime/active_sessions.json with one live surface."""
    runtime = hermes_home / "runtime"
    runtime.mkdir(exist_ok=True)
    path = runtime / "active_sessions.json"
    path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "session_id": "sess_001",
                        "surface": "cli",
                        "pid": os.getpid(),
                        "process_start_time": time.time() - 60,
                        "started_at": "2026-09-07T10:00:00+00:00",
                    }
                ]
            }
        )
    )
    return path


@pytest.fixture
def sample_gateway_state(hermes_home: Path) -> Path:
    """Create a gateway_state.json."""
    path = hermes_home / "gateway_state.json"
    path.write_text(
        json.dumps(
            {
                "pid": 12345,
                "kind": "hermes-gateway",
                "argv": [],
                "start_time": None,
                "gateway_state": "running",
                "exit_reason": None,
                "code_sha": "abcdef0123456789abcdef0123456789abcdef01",
                "code_version": "2026.9.1",
                "session_store": {"status": "ready"},
                "platforms": {
                    "telegram": {"state": "connected", "updated_at": "2026-04-08T17:42:57+00:00"},
                    "discord": {"state": "disconnected", "updated_at": "2026-04-08T10:00:00+00:00"},
                },
                "updated_at": "2026-04-08T17:42:57+00:00",
            }
        )
    )
    return path


@pytest.fixture
def sample_gateway_heartbeat(hermes_home: Path) -> Path:
    """Create state/gateway.heartbeat (watchdog event-loop liveness) and its lifecycle file."""
    state_dir = hermes_home / "state"
    state_dir.mkdir(exist_ok=True)
    now = time.time()
    path = state_dir / "gateway.heartbeat"
    path.write_text(
        json.dumps(
            {
                "pid": 12345,
                "updated_at": datetime.fromtimestamp(now - 15, tz=UTC).isoformat(),
                "monotonic": 8123.5,
                "start_time": now - 7200,
                "loop_tick_socket": "/tmp/hermes-gateway.sock",
                "loop_tick_tcp_port": None,
            }
        )
    )
    (state_dir / "gateway.lifecycle.json").write_text(
        json.dumps(
            {
                "phase": "running",
                "pid": 12345,
                "start_time": now - 7200,
                "started_at": datetime.fromtimestamp(now - 7200, tz=UTC).isoformat(),
                "exit_code": None,
                "exit_reason": None,
            }
        )
    )
    return path


@pytest.fixture
def sample_update_receipt(hermes_home: Path) -> Path:
    """Create logs/update_receipts/latest.json for the Updates detail section."""
    receipts = hermes_home / "logs" / "update_receipts"
    receipts.mkdir(parents=True, exist_ok=True)
    now = time.time()
    path = receipts / "latest.json"
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "started_at": datetime.fromtimestamp(now - 900, tz=UTC).isoformat(),
                "finished_at": datetime.fromtimestamp(now - 600, tz=UTC).isoformat(),
                "argv": ["hermes", "update"],
                "pid": 4242,
                "outcome": "success",
                "exit_code": 0,
                "pre_update": {
                    "sha": "0" * 40,
                    "short_sha": "000000000000",
                    "version": "2026.8.1",
                    "source": "git",
                },
                "post_update": {
                    "sha": "abcdef0123456789abcdef0123456789abcdef01",
                    "short_sha": "abcdef012345",
                    "version": "2026.9.1",
                    "source": "git",
                },
                "steps": [
                    {
                        "name": "pull",
                        "ok": True,
                        "detail": "",
                        "at": datetime.fromtimestamp(now - 800, tz=UTC).isoformat(),
                    }
                ],
                "skips": [],
                "gateway_restart": {"requested": True, "incomplete": False},
                # The post-restart matrix is the authoritative skew evidence; the
                # plan below is captured *before* the pull and always looks stale.
                "fleet": [
                    {
                        "profile": "root",
                        "pid": 23456,
                        "code_sha": "abcdef0123456789abcdef0123456789abcdef01",
                        "code_version": "2026.9.1",
                        "state": "current",
                        "source": "socket",
                    }
                ],
                "plan": {
                    "install_method": "uv",
                    "expected_sha": "0" * 40,
                    "expected_version": "2026.8.1",
                    "profiles": ["root"],
                    "runtimes": [
                        {
                            "kind": "gateway",
                            "profile": "root",
                            "pid": 12345,
                            "supervisor": "launchd",
                            "code_sha": "0" * 40,
                            "code_version": "2026.8.1",
                            "restart_via": "launchctl",
                            "detail": "",
                        }
                    ],
                },
            }
        )
    )
    return path


@pytest.fixture
def sample_config(hermes_home: Path) -> Path:
    """Create a config.yaml."""
    import yaml

    path = hermes_home / "config.yaml"
    path.write_text(
        yaml.dump(
            {
                "model": {"default": "gpt-5.4", "provider": "openai-codex"},
                "agent": {
                    "max_turns": 192,
                    "reasoning_effort": "medium",
                    "personalities": {"kawaii": "uwu"},
                },
                "compression": {"threshold": 0.86},
                "security": {"redact_secrets": True},
                "approvals": {"mode": "manual"},
                "provider_routing": {"sort": "throughput", "only": ["anthropic", "google"]},
                "smart_model_routing": {
                    "enabled": True,
                    "cheap_model": {"provider": "openrouter", "model": "google/gemini-2.5-flash"},
                },
                "fallback_model": {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-20250514",
                },
                "memory": {"provider": "supermemory"},
                "session_reset": {"mode": "both"},
                "dashboard": {"theme": "midnight", "auth_provider": "basic"},
                "tools": {
                    "tool_search": {
                        "enabled": "auto",
                        "threshold_pct": 10,
                        "search_default_limit": 5,
                        "max_search_limit": 20,
                    }
                },
                "toolsets": ["hermes-cli"],
                "code_execution": {"mode": "confirm", "timeout": 120, "max_tool_calls": 16},
                "kanban": {
                    "dispatch_in_gateway": False,
                    "dispatch_interval_seconds": 60,
                    "auto_decompose": True,
                    "failure_limit": 2,
                },
                "gateway": {
                    "strict": True,
                    "trust_recent_files": True,
                    "trust_recent_files_seconds": 30,
                },
                "cron": {"max_parallel_jobs": 3, "wrap_response": True},
                "auxiliary": {"session_search": "gpt-5.4", "skills_hub": "gpt-5.4"},
                "plugins": {
                    "enabled": ["weather", "notes"],
                    "disabled": ["disabled-plugin"],
                },
                "mcp_servers": {
                    "playwright": {
                        "command": "npx",
                        "args": ["@playwright/mcp@latest"],
                        "enabled": True,
                        "tools": {"include": ["browser_navigate", "browser_screenshot"]},
                    },
                    "sheets": {
                        "url": "https://mcp.example.com/sheets",
                        "enabled": False,
                    },
                },
                "delegation": {
                    "max_concurrent_children": 10,
                    "max_spawn_depth": 2,
                    "orchestrator_enabled": True,
                    "max_iterations": 250,
                    "child_timeout_seconds": 0,
                },
                "goals": {"max_turns": 20},
                "updates": {"check": True, "pre_update_backup": "quick", "backup_keep": 5},
                "tool_loop_guardrails": {
                    "warnings_enabled": True,
                    "hard_stop_enabled": True,
                    "non_interactive_hard_stop_enabled": True,
                    "warn_after": {"exact_failure": 2, "same_tool_failure": 3},
                    "hard_stop_after": {"exact_failure": 5, "same_tool_failure": 8},
                },
                "max_live_sessions": 8,
                "streaming": {"enabled": True},
                "logging": {"level": "INFO"},
                "network": {"proxy": "http://user:pass@proxy.example.com:8080"},
                "web": {"use_gateway": True},
                "image_gen": {"use_gateway": False},
                "tts": {"use_gateway": True},
                "browser": {"use_gateway": False},
                "display": {"skin": "default", "personality": "kawaii"},
                "_config_version": 12,
            }
        )
    )
    return path


@pytest.fixture
def sample_mcp_schema_cache(hermes_home: Path) -> Path:
    """Create a cache/mcp_schema_cache.json with opaque per-server payloads."""
    path = hermes_home / "cache" / "mcp_schema_cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "playwright": {
                    "tools": [{"name": "browser_navigate"}],
                    "cached_at": "2026-09-06T12:00:00Z",
                },
                "sheets": {"tools": [], "api_key": "sk-should-never-render"},
            }
        )
    )
    return path


@pytest.fixture
def sample_skills_prompt_snapshot(hermes_home: Path) -> Path:
    """Create a .skills_prompt_snapshot.json describing prompted skills."""
    path = hermes_home / ".skills_prompt_snapshot.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "manifest": {"generated_at": "2026-09-06T12:00:00Z"},
                "skills": [
                    {"name": "dev-lint", "category": "dev"},
                    {"name": "research-arxiv", "category": "research"},
                    {"name": "ops-deploy", "category": "ops"},
                ],
                "category_descriptions": {"dev": "development", "ops": "operations"},
            }
        )
    )
    return path


@pytest.fixture
def sample_auth(hermes_home: Path) -> Path:
    """Create an auth.json with provider names only."""
    path = hermes_home / "auth.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "active_provider": "openai-codex",
                "providers": {
                    "openai-codex": {"id_token": "REDACTED"},
                    "anthropic": {"api_key": "sk-ant-secret"},
                },
                "credential_pool": {
                    "openai-codex": {
                        "label": "Primary Codex",
                        "auth_type": "oauth",
                        "source": "codex",
                        "last_status": "ok",
                        "request_count": 42,
                        "priority": 1,
                    },
                    "anthropic": {
                        "label": "Fallback Anthropic",
                        "auth_type": "api_key",
                        "source": "env:ANTHROPIC_API_KEY",
                        "last_status": "rate_limited",
                        "request_count": 3,
                        "priority": 2,
                        "api_key": "sk-live-secret",
                    },
                    "deepseek": {},
                    "gemini": {},
                    "kimi-coding": {},
                },
                "updated_at": "2026-04-08T00:00:00+00:00",
            }
        )
    )
    return path


@pytest.fixture
def sample_skills_manifest(hermes_home: Path) -> Path:
    """Create skill directories with SKILL.md files."""
    skills_dir = hermes_home / "skills"
    for cat in ("dev", "research", "creative"):
        cat_dir = skills_dir / cat
        cat_dir.mkdir()
        for i in range(5):
            skill_dir = cat_dir / f"skill-{i}"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                f"---\nname: skill-{i}\ndescription: A {cat} skill number {i}\n---\n"
            )
    return skills_dir


@pytest.fixture
def sample_memory_files(hermes_home: Path) -> Path:
    memories_dir = hermes_home / "memories"
    (memories_dir / "MEMORY.md").write_text("Long term memory for operator preferences.\n")
    (memories_dir / "USER.md").write_text("User profile and habits.\n")
    (hermes_home / "SOUL.md").write_text("Remember the operator's habits.\n")
    return memories_dir


@pytest.fixture
def sample_logs(hermes_home: Path) -> Path:
    """Create sample log files."""
    agent_log = hermes_home / "logs" / "agent.log"
    agent_log.write_text(
        "2026-04-09 15:41:58,123 - hermes - INFO - Tool call: web_search\n"
        "2026-04-09 15:42:01,456 - hermes - INFO - Response generated (1.2s)\n"
        "2026-04-09 15:42:03,789 - hermes - INFO - Session saved\n"
    )
    gw_log = hermes_home / "logs" / "gateway.log"
    gw_log.write_text("2026-04-09 15:40:00,000 - gateway - INFO - Telegram connected\n")
    err_log = hermes_home / "logs" / "errors.log"
    err_log.write_text("2026-04-09 14:00:00,000 - hermes - WARNING - High context usage\n")
    return agent_log


@pytest.fixture
def sample_processes(hermes_home: Path) -> Path:
    """Create a processes.json checkpoint file for running background processes."""
    path = hermes_home / "processes.json"
    path.write_text(
        json.dumps(
            [
                {
                    "session_id": "proc_alpha",
                    "command": "pytest -q",
                    "pid": 4242,
                    "pid_scope": "host",
                    "cwd": "/tmp/project",
                    "started_at": 1775791440.0,
                    "task_id": "task-1",
                    "session_key": "telegram:123",
                    "watcher_interval": 30,
                    "watcher_platform": "telegram",
                    "watcher_chat_id": "123",
                    "watcher_user_id": "u1",
                    "watcher_user_name": "Operator",
                    "watcher_thread_id": "thread-1",
                    "watcher_message_id": "msg-1",
                    "notify_on_complete": True,
                    "watch_patterns": ["ERROR", "listening on port"],
                },
                {
                    "session_id": "proc_beta",
                    "command": "npm run dev",
                    "pid": 4343,
                    "pid_scope": "host",
                    "cwd": "/tmp/web",
                    "started_at": 1775791450.0,
                    "task_id": "task-2",
                    "session_key": "discord:456",
                    "watcher_interval": 0,
                    "notify_on_complete": False,
                    "watch_patterns": [],
                },
            ]
        )
    )
    return path


@pytest.fixture
def sample_spawn_ledger(hermes_home: Path) -> Path:
    """Create a spawn-ledger.json with purpose/port/profile entries."""
    path = hermes_home / "spawn-ledger.json"
    path.write_text(
        json.dumps(
            [
                {
                    "pid": 4242,
                    "create_time": 1775791440.0,
                    "purpose": "dashboard",
                    "install": "cc907ccae096",
                    "argv": "hermes dashboard --port 9119 --no-open",
                    "host": "127.0.0.1",
                    "port": 9119,
                    "profile": "coding",
                },
                {
                    "pid": 4343,
                    "create_time": 1775791450.0,
                    "purpose": "mcp-helper",
                    "install": "cc907ccae096",
                    "argv": "node codegraph.js serve --mcp",
                    "host": "",
                    "port": None,
                    "profile": None,
                },
            ]
        )
    )
    return path


@pytest.fixture
def sample_hooks(hermes_home: Path) -> Path:
    hooks_dir = hermes_home / "hooks"
    startup = hooks_dir / "startup-check"
    startup.mkdir(parents=True)
    (startup / "HOOK.yaml").write_text(
        "name: startup-check\n"
        "description: Run startup validation\n"
        "events:\n"
        "  - gateway:startup\n"
        "  - agent:start\n"
    )
    (startup / "handler.py").write_text("async def handle(event_type, context):\n    return None\n")

    session = hooks_dir / "session-audit"
    session.mkdir()
    (session / "HOOK.yaml").write_text(
        "name: session-audit\ndescription: Track session boundaries\nevents:\n  - session:end\n"
    )
    (session / "handler.py").write_text("def handle(event_type, context):\n    return None\n")
    return hooks_dir


@pytest.fixture
def sample_plugins(hermes_home: Path) -> Path:
    plugins_dir = hermes_home / "plugins"

    weather = plugins_dir / "weather"
    weather.mkdir(parents=True)
    (weather / "plugin.yaml").write_text(
        "name: weather\n"
        "version: 1.2.3\n"
        "description: Weather tools and alerts\n"
        "provides_tools:\n"
        "  - forecast\n"
        "  - alerts\n"
        "provides_hooks:\n"
        "  - post_tool_call\n"
    )
    (weather / "dashboard").mkdir()
    (weather / "dashboard" / "manifest.json").write_text(
        json.dumps(
            {
                "name": "weather",
                "label": "Weather",
                "description": "Weather dashboard widgets",
                "version": "1.2.3",
                "tab": {"path": "/weather", "position": "end"},
                "entry": "dist/index.js",
            }
        )
    )

    disabled = plugins_dir / "disabled-plugin"
    disabled.mkdir()
    (disabled / "plugin.yaml").write_text(
        "name: disabled-plugin\n"
        "version: 0.4.0\n"
        "description: Disabled plugin fixture\n"
        "provides_hooks:\n"
        "  - pre_llm_call\n"
    )
    return plugins_dir


@pytest.fixture
def sample_boot_md(hermes_home: Path) -> Path:
    path = hermes_home / "BOOT.md"
    path.write_text("Check gateway health before traffic.\n")
    return path


def _init_shadow_checkpoint_repo(repo_dir: Path, workdir: Path, commits: list[str]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "HERMES_WORKDIR").write_text(str(workdir))
    git_env = {**os.environ, **_ISOLATED_GIT_ENV}

    subprocess.run(
        ["git", "init", "--bare", str(repo_dir)],
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    subprocess.run(
        [
            "git",
            "--git-dir",
            str(repo_dir),
            "--work-tree",
            str(workdir),
            "config",
            "user.email",
            "tests@example.com",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    subprocess.run(
        [
            "git",
            "--git-dir",
            str(repo_dir),
            "--work-tree",
            str(workdir),
            "config",
            "user.name",
            "Hermesd Tests",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )

    target_file = workdir / "tracked.txt"
    for idx, message in enumerate(commits, start=1):
        target_file.write_text(f"revision {idx}\n")
        subprocess.run(
            ["git", "--git-dir", str(repo_dir), "--work-tree", str(workdir), "add", "tracked.txt"],
            check=True,
            capture_output=True,
            text=True,
            env=git_env,
        )
        subprocess.run(
            [
                "git",
                "--git-dir",
                str(repo_dir),
                "--work-tree",
                str(workdir),
                "commit",
                "-m",
                message,
            ],
            check=True,
            capture_output=True,
            text=True,
            env=git_env,
        )


@pytest.fixture(scope="session")
def _sample_checkpoint_template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Build the sample shadow repo once per session; tests get private copies.

    Creating a real git repository costs several subprocesses, and nearly every
    populated-home test needs one, so copying a prebuilt template keeps setup
    cheap without sharing mutable state between tests.
    """
    root = tmp_path_factory.mktemp("checkpoint-template")
    repo_dir = root / "repo"
    workdir = root / "workdir"
    _init_shadow_checkpoint_repo(repo_dir, workdir, ["Before patch", "Refine config panel"])
    return repo_dir, workdir


@pytest.fixture
def sample_checkpoints(
    hermes_home: Path, tmp_path: Path, _sample_checkpoint_template: tuple[Path, Path]
) -> Path:
    checkpoints_dir = hermes_home / "checkpoints"
    repo_dir = checkpoints_dir / "abc123def4567890"
    workdir = tmp_path / "workspaces" / "project-alpha"
    template_repo, template_workdir = _sample_checkpoint_template
    shutil.copytree(template_repo, repo_dir, symlinks=True)
    shutil.copytree(template_workdir, workdir, symlinks=True)
    (repo_dir / "HERMES_WORKDIR").write_text(str(workdir))
    return checkpoints_dir


@pytest.fixture
def sample_cron_tick(hermes_home: Path) -> Path:
    """Create a cron tick lock file."""
    path = hermes_home / "cron" / ".tick.lock"
    path.write_text("")
    return path


@pytest.fixture
def sample_channel_directory(hermes_home: Path) -> Path:
    path = hermes_home / "channel_directory.json"
    path.write_text(
        json.dumps(
            {
                "updated_at": "2026-06-04T17:14:31Z",
                "platforms": {
                    "telegram": [{"id": "123", "name": "Ops", "state": "connected"}],
                    "feishu": [],
                    "discord": [],
                },
            }
        )
    )
    return path


@pytest.fixture
def sample_model_caches(hermes_home: Path) -> list[Path]:
    models_dev = hermes_home / "models_dev_cache.json"
    models_dev.write_text(
        json.dumps(
            {
                "openai": {"models": {"gpt-5.4": {}, "gpt-5.5": {}}},
                "minimax": {"models": {"MiniMax-M3": {}}},
            }
        )
    )
    provider_models = hermes_home / "provider_models_cache.json"
    provider_models.write_text(json.dumps({"openai-codex": {"models": ["gpt-5.4", "gpt-5.5"]}}))
    return [models_dev, provider_models]


@pytest.fixture
def sample_pr_monitor(hermes_home: Path) -> Path:
    path = hermes_home / "pr-monitor-nousresearch-hermes-agent.json"
    path.write_text(
        json.dumps(
            {
                "repo": "NousResearch/hermes-agent",
                "checked_at": "2026-06-04T17:14:31Z",
                "tracked_numbers": [1, 2],
                "prs": {"1": {}, "2": {}},
                "author_prs": {"3": {}},
            }
        )
    )
    return path


def create_kanban_db_tables(conn: sqlite3.Connection) -> None:
    """Create the kanban tables used by collector and panel tests."""
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            assignee TEXT,
            status TEXT NOT NULL,
            priority INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            claim_expires INTEGER,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            worker_pid INTEGER,
            last_failure_error TEXT,
            last_heartbeat_at INTEGER,
            current_run_id INTEGER,
            skills TEXT,
            model_override TEXT,
            branch_name TEXT,
            session_id TEXT,
            max_retries INTEGER,
            completion_contract TEXT
        );
        CREATE TABLE kanban_notify_subs (
            task_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            thread_id TEXT NOT NULL DEFAULT '',
            user_id TEXT,
            user_id_alt TEXT,
            chat_type TEXT,
            notifier_profile TEXT,
            delivery_mode TEXT NOT NULL DEFAULT 'notify',
            delivery_metadata TEXT,
            created_at INTEGER NOT NULL,
            last_event_id INTEGER NOT NULL DEFAULT 0,
            last_ping_event_id INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (task_id, platform, chat_id, thread_id)
        );
        CREATE TABLE task_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            profile TEXT,
            status TEXT NOT NULL,
            worker_pid INTEGER,
            started_at INTEGER NOT NULL,
            ended_at INTEGER,
            outcome TEXT,
            summary TEXT,
            error TEXT
        );
        CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            run_id INTEGER,
            kind TEXT NOT NULL,
            payload TEXT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        """
    )


@pytest.fixture
def sample_kanban_db(hermes_home: Path) -> Path:
    db_path = hermes_home / "kanban.db"
    conn = sqlite3.connect(str(db_path))
    create_kanban_db_tables(conn)
    now = int(time.time())
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, status, priority, created_at, started_at, "
        "completed_at, claim_expires, consecutive_failures, worker_pid, last_failure_error, "
        "last_heartbeat_at, current_run_id, skills, model_override, branch_name, session_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "t_active",
            "Implement dashboard auth visibility",
            "coding",
            "in_progress",
            1,
            now - 600,
            now - 300,
            None,
            now + 600,
            0,
            4242,
            None,
            now - 30,
            1,
            '["kanban-worker"]',
            "gpt-5.4",
            "feature/ops",
            "sess_kanban",
        ),
    )
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, status, priority, created_at, started_at, "
        "completed_at, claim_expires, consecutive_failures, worker_pid, last_failure_error, "
        "last_heartbeat_at, current_run_id, skills, model_override, branch_name, session_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "t_blocked",
            "Fix failed worker profile",
            "ops",
            "blocked",
            0,
            now - 1200,
            now - 900,
            None,
            None,
            2,
            None,
            "missing credentials",
            now - 800,
            None,
            "",
            "",
            "",
            "",
        ),
    )
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, status, priority, created_at, started_at, "
        "completed_at, claim_expires, consecutive_failures, worker_pid, last_failure_error, "
        "last_heartbeat_at, current_run_id, skills, model_override, branch_name, session_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "t_null",
            "Task with NULL nullable columns",
            None,
            "in_progress",
            None,
            now - 5000,
            None,
            None,
            None,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        ),
    )
    conn.execute(
        "INSERT INTO task_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            1,
            "t_active",
            "coding",
            "running",
            4242,
            now - 300,
            None,
            None,
            "",
            "",
        ),
    )
    conn.execute(
        "INSERT INTO task_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            2,
            "t_null",
            None,
            "done",
            None,
            now - 400,
            None,
            None,
            None,
            None,
        ),
    )
    conn.execute(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
        ("t_blocked", None, "blocked", "{}", now - 700),
    )
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        ("t_blocked", "operator", "retry with another profile", now - 650),
    )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def sample_gateway_launch_forensics(hermes_home: Path) -> Path:
    """The root gateway's launch ledger, exit-diag tail and web-client marker."""
    now = time.time()
    (hermes_home / "gateway-starts.log").write_text(f"{now - 60.0!r}\n{now - 300.0!r}\n")
    state_dir = hermes_home / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "dashboard_clients.heartbeat").touch()
    logs = hermes_home / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "gateway-exit-diag.log").write_text(
        json.dumps(
            {
                "ts": datetime.fromtimestamp(now - 120, tz=UTC).isoformat(),
                "tag": "gateway.asyncio_main_return",
                "pid": 4242,
            }
        )
        + "\n"
    )
    (logs / "gateway-shutdown-diag.log").write_text("shutdown block\n")
    return hermes_home / "gateway-starts.log"


@pytest.fixture
def sample_config_backups(hermes_home: Path, sample_config: Path) -> Path:
    """One good and one corrupt point-in-time config snapshot."""
    backups = hermes_home / "backups" / "config"
    backups.mkdir(parents=True)
    (backups / "config.yaml.good.20260101-120000").write_text("model:\n  default: gpt-5.4\n")
    (backups / "config.yaml.corrupt.20260102-120000").write_text("{")
    return backups


@pytest.fixture
def sample_plugin_catalog_cache(hermes_home: Path) -> Path:
    """The published catalog cache the plugin sidecars are compared against."""
    path = hermes_home / "cache" / "plugin-catalog.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "entries": [{"name": "weather", "sha": "a" * 40}],
                "removed": [{"name": "evil", "reason": "malicious"}],
            }
        )
    )
    return path


@pytest.fixture
def sample_process_receipts(hermes_home: Path) -> Path:
    """One finished background-process receipt."""
    directory = hermes_home / "logs" / "process-results"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "proc_1.json").write_text(
        json.dumps(
            {
                "id": "proc_1",
                "command": "pytest -q",
                "cwd": "/tmp",
                "task_id": None,
                "started_at": time.time() - 300,
                "exit_code": 0,
                "completion_reason": "completed",
                "termination_source": "",
                "notify_on_complete": False,
                "output": "ok\n",
            }
        )
    )
    return directory


@pytest.fixture
def sample_terminal_breadcrumbs(hermes_home: Path) -> Path:
    """One recent terminal breadcrumb (``{"session_id", "cwd", "ts"}``)."""
    directory = hermes_home / "terminal-sessions"
    directory.mkdir(exist_ok=True)
    (directory / "tty-ttys001").write_text(
        json.dumps({"session_id": "sess_001", "cwd": "/tmp/work", "ts": time.time() - 60})
    )
    return directory


@pytest.fixture
def sample_live_manifests(hermes_home: Path, sample_delegation_live_logs: Path) -> Path:
    """A live delegation manifest beside the transcripts it describes."""
    run_dir = sample_delegation_live_logs / "deleg_running"
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "model": "gpt-5.4",
                "provider": "openai-codex",
                "tasks": [{"index": 0, "status": "running"}],
            }
        )
    )
    return sample_delegation_live_logs


@pytest.fixture
def sample_session_coordination(sample_db: Path) -> Path:
    """Turn leases, locks, hygiene streaks, routing entries and generations."""
    conn = sqlite3.connect(str(sample_db))
    create_session_coordination_tables(conn)
    now = time.time()
    insert_turn_lease(
        conn, "conv-root", "pid=4242:tid=7:agent=ab:nonce=cd123456", now - 60, now + 240
    )
    insert_compression_lock(
        conn, "sess_001", "pid=4242:tid=8:agent=ab:nonce=ef123456", now - 90, now + 210
    )
    conn.execute("INSERT INTO gateway_hygiene_state VALUES (?, ?)", ("telegram:123", 3))
    insert_gateway_route(
        conn,
        "telegram:123",
        {
            "session_id": "sess_001",
            "platform": "telegram",
            "chat_type": "private",
            "display_name": "Ops",
            "suspended": True,
        },
        now - 30,
    )
    conn.execute(
        "INSERT INTO conversation_generations VALUES (?, ?, ?)", ("telegram", "telegram:123", 5)
    )
    conn.commit()
    conn.close()
    return sample_db


@pytest.fixture
def populated_hermes_home(
    hermes_home,
    sample_db,
    sample_gateway_state,
    sample_gateway_heartbeat,
    sample_update_receipt,
    sample_config,
    sample_auth,
    sample_skills_manifest,
    sample_memory_files,
    sample_logs,
    sample_processes,
    sample_hooks,
    sample_plugins,
    sample_boot_md,
    sample_checkpoints,
    sample_cron_tick,
    sample_channel_directory,
    sample_model_caches,
    sample_pr_monitor,
    sample_kanban_db,
    sample_mcp_schema_cache,
    sample_skills_prompt_snapshot,
    sample_cron_executions_db,
    # sample_spawn_ledger is deliberately NOT included: the ledger *replaces*
    # processes.json in _collect_background_processes, so the two registries
    # cannot both be exercised by one populated home.
    sample_state_snapshots,
    sample_web_ui_stamp,
    sample_delegation_live_logs,
    sample_active_sessions,
) -> Path:
    """A fully populated mock ~/.hermes."""
    return hermes_home


@pytest.fixture
def forensic_hermes_home(
    populated_hermes_home: Path,
    sample_gateway_launch_forensics,
    sample_config_backups,
    sample_plugin_catalog_cache,
    sample_process_receipts,
    sample_terminal_breadcrumbs,
    sample_live_manifests,
    sample_session_coordination,
) -> Path:
    """``populated_hermes_home`` plus every artifact the forensics readers open.

    Kept separate so the read-only manifest test exercises the new sources
    (launch ledger, exit-diag, config backups, catalog cache, receipts,
    breadcrumbs, live manifests, coordination tables) without changing the
    panel-layout and whole-model-equality tests that share the plain populated
    home.
    """
    return populated_hermes_home


def _write_minimal_state_db(db_path: Path, session_id: str, source: str) -> None:
    conn = sqlite3.connect(str(db_path))
    create_state_db_tables(conn, include_schema_version=False)
    conn.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            session_id,
            source,
            None,
            "gpt-5.4",
            None,
            None,
            None,
            time.time(),
            None,
            None,
            1,
            1,
            100,
            50,
            10,
            0,
            0,
            "openai-codex",
            None,
            None,
            0.01,
            None,
            "reported",
            None,
            "v1",
            f"{source} title",
        ),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def profiled_hermes_home(hermes_home: Path) -> Path:
    import yaml

    # Shared root files
    (hermes_home / "active_profile").write_text("coding\n")
    (hermes_home / "config.yaml").write_text(
        yaml.dump(
            {
                "model": {"default": "root-model", "provider": "root-provider"},
                "display": {"skin": "default"},
            }
        )
    )
    (hermes_home / "auth.json").write_text(
        json.dumps(
            {
                "active_provider": "root-provider",
                "providers": {"root-provider": {"api_key": "REDACTED"}},
                "credential_pool": {"root-provider": {}, "backup-provider": {}},
            }
        )
    )
    (hermes_home / "gateway_state.json").write_text(
        json.dumps(
            {
                "pid": 12345,
                "gateway_state": "running",
                "platforms": {"telegram": {"state": "connected", "updated_at": ""}},
            }
        )
    )
    (hermes_home / ".update_check").write_text(json.dumps({"behind": 2, "ts": time.time()}))

    # Root-scoped runtime data
    _write_minimal_state_db(hermes_home / "state.db", "root_session", "root")
    root_sessions = hermes_home / "sessions"
    root_sessions.mkdir(exist_ok=True)
    (root_sessions / "sessions.json").write_text(
        json.dumps({"root": {"session_id": "root_session"}})
    )
    (root_sessions / "session_root_session.json").write_text(
        json.dumps({"session_id": "root_session", "tools": [{"name": "root_tool"}]})
    )
    root_logs = hermes_home / "logs"
    root_logs.mkdir(exist_ok=True)
    (root_logs / "agent.log").write_text(
        "2026-04-09 15:41:58,123 - hermes - INFO - root agent log\n"
    )
    root_skill = hermes_home / "skills" / "dev" / "root-skill"
    root_skill.mkdir(parents=True, exist_ok=True)
    (root_skill / "SKILL.md").write_text("---\ndescription: Root skill\n---\n")
    (hermes_home / "memories" / "ROOT.md").write_text("root memory\n")

    # Profile-scoped runtime data
    profile_home = hermes_home / "profiles" / "coding"
    (profile_home / "logs").mkdir(parents=True)
    (profile_home / "sessions").mkdir()
    (profile_home / "skills").mkdir()
    (profile_home / "memories").mkdir()
    _write_minimal_state_db(profile_home / "state.db", "profile_session", "profile")
    (profile_home / "sessions" / "sessions.json").write_text(
        json.dumps({"profile": {"session_id": "profile_session"}})
    )
    (profile_home / "sessions" / "session_profile_session.json").write_text(
        json.dumps({"session_id": "profile_session", "tools": [{"name": "profile_tool"}]})
    )
    (profile_home / "logs" / "agent.log").write_text(
        "2026-04-09 15:41:58,123 - hermes - INFO - profile agent log\n"
    )
    profile_skill = profile_home / "skills" / "dev" / "profile-skill"
    profile_skill.mkdir(parents=True)
    (profile_skill / "SKILL.md").write_text("---\ndescription: Profile skill\n---\n")
    (profile_home / "memories" / "PROFILE.md").write_text("profile memory\n")

    return hermes_home


class FakeStdin:
    """Minimal tty-like stdin stand-in for input-thread tests."""

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 123


@pytest.fixture
def fake_terminal(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Stub termios/tty/select so `_input_loop` can run without a real terminal.

    Returns the dict that records the `termios.tcsetattr` restore call.
    """
    import select
    import termios
    import tty

    restored: dict[str, object] = {}
    monkeypatch.setattr("sys.stdin", FakeStdin())
    monkeypatch.setattr(termios, "tcgetattr", lambda fd: ["old-settings"])
    monkeypatch.setattr(tty, "setcbreak", lambda fd: None)
    monkeypatch.setattr(select, "select", lambda read, write, err, timeout: ([123], [], []))
    monkeypatch.setattr(
        termios,
        "tcsetattr",
        lambda fd, when, settings: restored.update(fd=fd, settings=settings),
    )
    return restored


def build_skills_state(
    count: int,
    *,
    category: str = "dev",
    name_template: str = "skill-{i:02d}",
    description_template: str = "",
) -> DashboardState:
    """A DashboardState holding `count` skills in a single category."""
    from hermesd.models import DashboardState, SkillInfo, SkillsMemory

    return DashboardState(
        skills_memory=SkillsMemory(
            skill_count=count,
            skill_categories=1,
            providers=[],
            skills=[
                SkillInfo(
                    name=name_template.format(i=i),
                    category=category,
                    description=description_template.format(i=i),
                )
                for i in range(count)
            ],
        )
    )


_RUNNING_AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
_skip_if_root = pytest.mark.skipif(
    _RUNNING_AS_ROOT, reason="chmod 000 does not block reads when running as root"
)


def _unreadable(path: Path) -> bool:
    """True only when the OS actually denies reads (guards root/odd FS)."""
    try:
        path.read_bytes()
    except Exception:
        return True
    return False


def _count_opens(monkeypatch: pytest.MonkeyPatch, target: Path) -> list[Path]:
    """Record every real open of `target` and return the growing log.

    Two lanes: most readers open through `Path.open`, but the regular-file
    guard opens the descriptor directly with `os.open` (nonblocking). A single
    logical open crosses exactly one lane, so counting both never double-counts.
    """
    opens: list[Path] = []
    real_open = Path.open
    real_os_open = os.open

    def counting_open(self: Path, *args: object, **kwargs: object) -> object:
        if self == target:
            opens.append(self)
        return real_open(self, *args, **kwargs)

    def counting_os_open(name: object, flags: int, *args: object, **kwargs: object) -> int:
        if Path(name) == target:  # type: ignore[arg-type]
            opens.append(Path(name))  # type: ignore[arg-type]
        return real_os_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    monkeypatch.setattr(os, "open", counting_os_open)
    return opens


@pytest.fixture
def collector(hermes_home: Path) -> Iterator[Collector]:
    """A Collector over a bare hermes home, closed on teardown."""
    c = Collector(hermes_home)
    try:
        yield c
    finally:
        c.close()


def _assert_cached_until_changed(
    collector: Collector,
    opens: list[Path],
    source: Path,
    rewrite: Callable[[], None],
) -> None:
    """Assert `source` is read cold, skipped while unchanged, and re-read after `rewrite`."""
    collector.collect()
    assert opens, f"cold collect never opened {source.name}"

    opens.clear()
    collector.collect()
    assert opens == [], f"unchanged {source.name} was re-read on the second collect"

    rewrite()
    opens.clear()
    collector.collect()
    assert opens, f"changed {source.name} was not re-read"


def create_state_db_with_session(path: Path) -> None:
    """A state.db holding one session and one tool-call message."""
    conn = sqlite3.connect(str(path))
    create_state_db_tables(conn, include_schema_version=False)
    now = time.time()
    conn.execute(
        "INSERT INTO sessions (id, source, started_at, message_count, tool_call_count, "
        "input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("s1", "cli", now, 10, 5, 5000, 3000),
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, tool_name, timestamp) "
        "VALUES (?, ?, ?, ?, ?)",
        ("s1", "assistant", "used a tool", "shell_exec", now),
    )
    conn.commit()
    conn.close()


CRON_EXECUTIONS_SCHEMA = """
CREATE TABLE executions (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    source TEXT NOT NULL,
    process_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    process_started_at INTEGER,
    status TEXT NOT NULL CHECK(status IN
        ('claimed','running','completed','failed','unknown')),
    claimed_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    handoff_pending INTEGER NOT NULL DEFAULT 0,
    handoff_started_at REAL,
    scheduled_instant TEXT,
    delivery_outcome TEXT
);
CREATE INDEX idx_executions_job_claimed ON executions(job_id, claimed_at DESC, id DESC);
CREATE INDEX idx_executions_status_claimed ON executions(status, claimed_at DESC, id DESC);
CREATE TABLE cron_incidents (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    error_sig TEXT NOT NULL,
    state TEXT NOT NULL,
    failure_type TEXT NOT NULL DEFAULT 'unknown',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    acked_at TEXT,
    closed_at TEXT,
    error TEXT NOT NULL,
    output_file TEXT
);
"""


def iso_ago(seconds: float, *, now: float | None = None) -> str:
    """ISO-8601 UTC timestamp `seconds` before `now`, as hermes-agent writes them."""
    import datetime

    moment = datetime.datetime.fromtimestamp(
        (time.time() if now is None else now) - seconds,
        tz=datetime.UTC,
    )
    return moment.isoformat()


def create_cron_executions_tables(conn: sqlite3.Connection) -> None:
    """Create the cron executions.db schema (journal_mode=delete, no WAL sidecar)."""
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.executescript(CRON_EXECUTIONS_SCHEMA)


def insert_cron_execution(
    conn: sqlite3.Connection,
    execution_id: str,
    job_id: str,
    status: str,
    *,
    claimed_at: str,
    started_at: str | None = None,
    finished_at: str | None = None,
    error: str | None = None,
    delivery_outcome: str | None = None,
    scheduled_instant: str | None = None,
    handoff_pending: int = 0,
) -> None:
    """Insert one executions row, defaulting the columns panels never read."""
    conn.execute(
        "INSERT INTO executions (id, job_id, source, process_id, pid, process_started_at, "
        "status, claimed_at, started_at, finished_at, error, "
        "handoff_pending, scheduled_instant, delivery_outcome) "
        "VALUES (?, ?, 'builtin', 'proc', 1234, 99, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            execution_id,
            job_id,
            status,
            claimed_at,
            started_at,
            finished_at,
            error,
            handoff_pending,
            scheduled_instant,
            delivery_outcome,
        ),
    )


@pytest.fixture
def sample_cron_executions_db(hermes_home: Path) -> Path:
    """A cron/executions.db with a 24h execution window and open/closed incidents."""
    db_path = hermes_home / "cron" / "executions.db"
    conn = sqlite3.connect(str(db_path))
    try:
        create_cron_executions_tables(conn)
        insert_cron_execution(
            conn,
            "exec_alpha_ok_1",
            "job-alpha",
            "completed",
            claimed_at=iso_ago(300),
            started_at=iso_ago(299),
            finished_at=iso_ago(287),
        )
        insert_cron_execution(
            conn,
            "exec_alpha_ok_2",
            "job-alpha",
            "completed",
            claimed_at=iso_ago(3600),
            started_at=iso_ago(3599),
            finished_at=iso_ago(3590),
        )
        insert_cron_execution(
            conn,
            "exec_alpha_fail",
            "job-alpha",
            "failed",
            claimed_at=iso_ago(7200),
            started_at=iso_ago(7199),
            finished_at=iso_ago(7100),
            error="Script exited with code 1\nstderr: connection refused",
        )
        insert_cron_execution(
            conn,
            "exec_alpha_running",
            "job-alpha",
            "running",
            claimed_at=iso_ago(30),
            started_at=iso_ago(29),
        )
        # Older than the 24h window: must not reach any counter.
        insert_cron_execution(
            conn,
            "exec_alpha_ancient",
            "job-alpha",
            "completed",
            claimed_at=iso_ago(3 * 86400),
            started_at=iso_ago(3 * 86400),
            finished_at=iso_ago(3 * 86400 - 5),
        )
        insert_cron_execution(
            conn,
            "exec_beta_fail",
            "job-beta",
            "failed",
            claimed_at=iso_ago(600),
            started_at=iso_ago(599),
            finished_at=iso_ago(560),
            error="timeout waiting for the agent\nsecond line ignored",
        )
        conn.execute(
            "INSERT INTO cron_incidents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "inc_open_unacked",
                "job-alpha",
                "sig-a",
                "detected",
                "timeout",
                iso_ago(7200),
                iso_ago(600),
                None,
                None,
                "Script exited with code 1\nstderr: connection refused",
                None,
            ),
        )
        conn.execute(
            "INSERT INTO cron_incidents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "inc_open_acked",
                "job-beta",
                "sig-b",
                "alerted",
                "delivery",
                iso_ago(10800),
                iso_ago(1200),
                iso_ago(900),
                None,
                "delivery failed",
                None,
            ),
        )
        conn.execute(
            "INSERT INTO cron_incidents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "inc_closed",
                "job-alpha",
                "sig-c",
                "closed",
                "unknown",
                iso_ago(200000),
                iso_ago(190000),
                iso_ago(189000),
                iso_ago(189000),
                "long resolved",
                None,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path
