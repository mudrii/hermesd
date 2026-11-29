"""Prompt-cache eligibility through the read-only collector."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from hermesd.collector import Collector
from tests.conftest import create_state_db_tables

_NOW = 1_800_000_000.0


@pytest.fixture
def cache_db(hermes_home: Path) -> Path:
    db = hermes_home / "state.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        create_state_db_tables(conn)
        conn.execute("ALTER TABLE sessions ADD COLUMN prompt_cache_clock TEXT")
        conn.execute("ALTER TABLE messages ADD COLUMN active INTEGER DEFAULT 1")
        conn.execute("ALTER TABLE messages ADD COLUMN compacted INTEGER DEFAULT 0")
    return db


@pytest.mark.parametrize(
    ("clock_override", "config", "billing_provider", "status"),
    [
        ({"confidence": "unknown"}, {}, "", ""),
        ({"session_id": "previous-session"}, {}, "", ""),
        ({"generation": 0}, {}, "", ""),
        ({"route": ["openai", "https://cache.example/v1", "old-model"]}, {}, "", ""),
        ({}, {"provider": "anthropic"}, "openai", ""),
        ({}, {"base_url": "https://new-cache.example/v1"}, "", ""),
        ({}, {}, "anthropic", ""),
        (
            {},
            {
                "provider": "openai",
                "base_url": "https://CACHE.EXAMPLE:443/v1/",
                "api_key": "fixture-private",
            },
            "anthropic",
            "warm",
        ),
        (
            {"route": ["custom", "https://cache.example/v1", "chat-model"]},
            {"provider": "named"},
            "",
            "warm",
        ),
        ({"session_id": "", "generation": None, "route": "legacy-route"}, {}, "", "warm"),
    ],
)
def test_saved_prompt_cache_deadlines_require_eligible_evidence(
    hermes_home: Path,
    cache_db: Path,
    clock_override: dict[str, object],
    config: dict[str, str],
    billing_provider: str,
    status: str,
) -> None:
    clock = {
        "route": ["openai", "https://cache.example/v1", "chat-model"],
        "session_id": "current-session",
        "generation": 1,
        "confidence": "proven",
        "guaranteed_until": _NOW + 60,
        "estimated_until": _NOW + 120,
        **clock_override,
    }
    with closing(sqlite3.connect(cache_db)) as conn, conn:
        conn.execute(
            "INSERT INTO sessions (id, source, model, model_config, billing_provider, started_at, "
            "prompt_cache_clock) VALUES ('current-session', 'cli', 'chat-model', ?, ?, ?, ?)",
            (json.dumps(config), billing_provider, _NOW - 60, json.dumps(clock)),
        )
        conn.executemany(
            "INSERT INTO messages (session_id, role, timestamp, active, compacted) "
            "VALUES ('current-session', 'assistant', ?, ?, ?)",
            [(_NOW - 50, 0, 1), (_NOW - 40, 0, 0), (_NOW - 30, 1, 1)],
        )

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        dashboard = collector.collect()
    (session,) = dashboard.sessions
    assert session.prompt_cache_status(_NOW) == status
    assert session.prompt_cache_warm_remaining(_NOW) == (60 if status else None)
    assert "fixture-private" not in dashboard.model_dump_json()
    if not status:
        assert session.prompt_cache_confidence == "unknown"
        assert session.prompt_cache_estimated_until is None


def test_compacting_messages_invalidates_the_clock_during_the_next_refresh(
    hermes_home: Path, cache_db: Path
) -> None:
    clock = json.dumps({"generation": 0, "confidence": "proven", "guaranteed_until": _NOW + 60})
    with (
        closing(sqlite3.connect(cache_db)) as writer,
        closing(Collector(hermes_home, clock=lambda: _NOW)) as collector,
    ):
        with writer:
            writer.execute(
                "INSERT INTO sessions (id, source, started_at, prompt_cache_clock) "
                "VALUES ('session', 'cli', ?, ?)",
                (_NOW - 60, clock),
            )
            writer.execute(
                "INSERT INTO messages (session_id, role, timestamp) VALUES ('session', 'assistant', ?)",
                (_NOW - 30,),
            )
        (before,) = collector.collect().sessions
        assert before.prompt_cache_status(_NOW) == "warm"
        with writer:
            writer.execute("UPDATE messages SET active = 0, compacted = 1")
        (after,) = collector.collect().sessions
        assert after.prompt_cache_confidence == "unknown"
        assert after.prompt_cache_status(_NOW) == ""
