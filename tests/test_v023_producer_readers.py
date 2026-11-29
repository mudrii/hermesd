from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from rich.console import Console

from hermesd.collector import Collector
from hermesd.panels.cron import render_cron
from hermesd.panels.operations import render_operations
from hermesd.panels.overview import render_overview
from hermesd.theme import Theme


def test_agent_response_store_counts_public_responses_and_unsettled_keys(
    hermes_home: Path,
) -> None:
    with closing(sqlite3.connect(hermes_home / "response_store.db")) as conn:
        conn.executescript(
            """
            CREATE TABLE responses (
                response_id TEXT PRIMARY KEY, data TEXT NOT NULL, accessed_at REAL NOT NULL
            );
            INSERT INTO responses VALUES ('public-response', '{}', 1), ('idem:retry', '{}', 2);
            CREATE TABLE response_keys (
                request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                created_at INTEGER NOT NULL, settled_at REAL
            );
            INSERT INTO response_keys VALUES ('settled', 'a', 1, 2), ('pending', 'b', 2, NULL);
            """
        )

    collector = Collector(hermes_home)
    try:
        state = collector.collect()
    finally:
        collector.close()

    assert state.operations.response_count == 1
    assert state.operations.response_idem_count == 1
    assert state.operations.response_unsettled_key_count == 1
    console = Console(record=True, width=160)
    console.print(render_operations(state, Theme(), detail=True))
    assert "1 responses" in console.export_text()


def test_agent_package_facts_and_pending_pastes_use_producer_shapes(hermes_home: Path) -> None:
    now = 1_800_000_000.0
    tools = hermes_home / "tools"
    tools.mkdir()
    (tools / "facts.json").write_text(
        json.dumps({"schema": 1, "packages": {"node": {}, "uv": {}, "llama.cpp": {}}})
    )
    pastes = hermes_home / "pastes"
    pastes.mkdir()
    (pastes / "paste_1.txt").write_text("paste body")
    (pastes / "pending.json.lock").write_text("")
    (pastes / ".staging").write_text("staging file")
    pending = pastes / "pending.json"
    pending.write_text(
        json.dumps(
            [
                {"url": "https://example.test/private-paste-one", "expire_at": now},
                {"url": "https://example.test/private-paste-two", "expire_at": now + 30},
                {"unrecognized": "entry"},
            ]
        ),
        encoding="utf-8-sig",
    )

    collector = Collector(hermes_home, clock=lambda: now)
    try:
        state = collector.collect()
        manager = state.operations.package_manager
        assert manager.tools_facts_count == 3
        assert manager.pastes_count == 1
        assert manager.pastes_bytes == len("paste body")
        assert manager.pastes_pending_count == 2
        assert manager.pastes_expired_pending_count == 1
        assert "private-paste" not in state.model_dump_json()

        console = Console(record=True, width=160)
        console.print(render_operations(state, Theme(), detail=True))
        assert "2 pending (1 expired)" in console.export_text()

        pending.write_text("[")
        assert collector.collect().operations.package_manager == manager
    finally:
        collector.close()


def test_agent_cron_refusals_and_hold_follow_the_producer_journals(hermes_home: Path) -> None:
    now = 1_800_000_000.0
    cron_dir = hermes_home / "cron"
    admissions = cron_dir / "admissions"
    admissions.mkdir(parents=True)
    (admissions / "refused.json").write_text(json.dumps({"refusal": {}}))
    (admissions / "active.json").write_text(json.dumps({"params": {}, "receipt": None}))
    (cron_dir / "dispatch_held.json").write_text(
        json.dumps({"since": now - 180, "last": now - 120})
    )
    (cron_dir / "jobs.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {"id": "digest", "last_delivery_unverified": ["delivery-target-from-agent"]},
                    {"id": "reminder", "last_delivery_unverified": []},
                ]
            }
        )
    )

    collector = Collector(hermes_home, clock=lambda: now)
    try:
        state = collector.collect()
        assert state.cron.admission_refused_count == 1
        assert state.cron.dispatch_held is True
        assert state.cron.dispatch_held_age_seconds == 180
        assert {job.job_id: job.last_delivery_unverified for job in state.cron.jobs} == {
            "digest": True,
            "reminder": False,
        }
        assert "delivery-target-from-agent" not in state.model_dump_json()

        console = Console(record=True, width=160)
        console.print(render_cron(state, Theme(), detail=True))
        assert "Dispatch held" in console.export_text()

        now += 1
        state = collector.collect()
        assert state.cron.dispatch_held is False
        assert state.cron.dispatch_held_age_seconds is None
    finally:
        collector.close()


def test_plugin_lock_counts_require_a_live_holder_stamp(hermes_home: Path) -> None:
    plugin = hermes_home / "plugins" / "sample"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: sample\n")
    locks = hermes_home / "cache" / "plugin-update-locks"
    locks.mkdir(parents=True)
    (locks / "released.lock").write_text("")
    (locks / "windows-released.lock").write_text(" ")
    (locks / "dead-holder.lock").write_text("456")
    (locks / "live-holder.lock").write_text("123", encoding="utf-8-sig")
    (locks / "unsafe-holder.lock").symlink_to(locks / "live-holder.lock")
    (locks / "unrelated.json").write_text("123")
    default_lock = locks.parent / "default-plugins.lock"
    default_lock.write_text(" ")

    collector = Collector(hermes_home, pid_exists=lambda pid: pid == 123)
    try:
        state = collector.collect()
        assert state.skills_memory.plugin_update_lock_count == 1
        assert "plugin_updates" not in state.health.failed_sources
        assert state.skills_memory.default_plugins_lock_present is False
        console = Console(record=True, width=160)
        console.print(render_overview(state, Theme(), detail=True))
        assert "1 update lock(s)" in console.export_text()

        default_lock.write_text("123\n")
        assert collector.collect().skills_memory.default_plugins_lock_present is True
        assert default_lock.read_text() == "123\n"
    finally:
        collector.close()
