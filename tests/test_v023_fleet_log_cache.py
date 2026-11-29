from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path

from rich.console import Console

from hermesd.collector import Collector
from hermesd.panels.gateway import render_gateway
from hermesd.panels.operations import render_operations
from hermesd.theme import Theme


def test_update_marker_v2_validates_delegate_and_bounds_empty_grace(hermes_home: Path) -> None:
    now = 1_800_000_000.0
    marker = hermes_home / ".hermes-update-in-progress"
    marker.write_text(
        f"41\n{int(now - 10)}\nct:{now - 20:.3f}\ndelegate:42 ct:{now - 5:.3f}\n",
        encoding="utf-8",
    )

    with closing(
        Collector(
            hermes_home,
            clock=lambda: now,
            pid_exists=lambda pid: pid in (41, 42),
            process_start_times=lambda pids: {41: now - 2, 42: now - 5},
        )
    ) as collector:
        delegated = collector.collect().gateway
        assert delegated.update_in_progress_live
        assert delegated.update_in_progress_pid == 42

        marker.write_text("", encoding="utf-8")
        os.utime(marker, (now - 4, now - 4))
        pending = collector.collect().gateway
        assert pending.update_in_progress_live
        assert pending.update_in_progress_pid == 0

        os.utime(marker, (now - 6, now - 6))
        assert not collector.collect().gateway.update_in_progress_live


def test_bootstrap_aggregates_owed_failed_and_fresh_lock_records(hermes_home: Path) -> None:
    now = 1_800_000_000.0
    bootstrap = hermes_home / "installs" / "a1b2c3d4e5f60001" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "default.json").write_text(
        json.dumps(
            {
                "identity": "agent-revision",
                "results": {
                    "migrate_config": {"failed_step": "update-model", "ok": False},
                    "repair": {"ok": False, "error": "private-bootstrap-note"},
                    "install_default_plugins": {"owed": ["plugin"]},
                },
            }
        )
    )
    for name, age in (("default", 10), ("new", 600), ("expired", 601)):
        (bootstrap / f"{name}.json.lock").write_text(
            json.dumps({"pid": 5000, "startedAt": now - age})
        )
    (bootstrap / "completed.json").write_text(json.dumps({"results": {"repair": {"ok": True}}}))

    collector = Collector(hermes_home, clock=lambda: now)
    try:
        state = collector.collect()
    finally:
        collector.close()
    assert state.gateway.bootstrap_pending_count == 2
    assert state.gateway.bootstrap_failed_count == 1
    assert "private-bootstrap-note" not in state.model_dump_json()
    console = Console(record=True, width=160)
    console.print(render_gateway(state, Theme(), detail=True))
    assert "Install bootstrap: 2 pending · 1 failed" in console.export_text()


def test_supervisor_log_parser_counts_captured_shell_diagnostics(hermes_home: Path) -> None:
    path = hermes_home / "logs" / "mcp-stderr.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "hermes process supervisor: bad parent pgid 'sample'; refusing to run\n"
        "hermes process supervisor: not a process-group leader; refusing to run\n"
        "process_identity.py: error: unrecognized argument\n"
        "Narration mentions hermes process supervisor: no diagnostic here\n"
    )
    collector = Collector(hermes_home)
    try:
        state = collector.collect()
    finally:
        collector.close()
    health = next(stream for stream in state.logs.health if stream.stream == "mcp.stderr")
    errors = next(
        counter for counter in health.counters if counter.key == "mcp_supervisor_arg_errors"
    )
    assert errors.undated == 3


def test_paused_gateway_journal_compares_owner_creation_time(hermes_home: Path) -> None:
    owners = (
        {"pid": 5100, "ct": "ct:1799999980.000"},
        {"pid": 5200, "ct": "ct:1800000000.000"},
        {"pid": 5300, "ct": None},
        {"pid": 0, "ct": None},
    )
    for index, owner in enumerate(owners):
        path = hermes_home / f".hermes-update-paused-gateways.{index:012x}.json"
        path.write_text(json.dumps({"schema": 1, "owner": owner, "token": {}}))

    collector = Collector(
        hermes_home,
        pid_exists=lambda pid: pid > 0,
        process_start_times=lambda pids: dict.fromkeys(pids, 1_800_000_000.0),
    )
    try:
        state = collector.collect()
    finally:
        collector.close()
    assert state.gateway.paused_gateways_record_count == 4
    assert state.gateway.paused_gateways_orphaned_count == 2


def test_bot_receipt_age_counts_legacy_canonical_and_epoch_units(hermes_home: Path) -> None:
    now = 1_800_000_000.0
    receipts = hermes_home / "runtime" / "bot_live_delivery"
    receipts.mkdir(parents=True)
    pending = {
        "legacy": {"status": "canonical", "created_at": int(now - 120) * 10**9},
        "millis": {"status": "queued", "created_at": int(now - 90) * 1_000},
        "canonical": {"status": "claimed", "created_at": 3},
    }
    for name, record in pending.items():
        path = receipts / f"{name}.json"
        path.write_text(json.dumps({**record, "message": "private-bot-message"}))
        os.utime(path, (now - 150, now - 150))
    (receipts / "terminal.json").write_text(json.dumps({"status": "failed"}))

    collector = Collector(hermes_home, clock=lambda: now)
    try:
        state = collector.collect()
        receipts_state = state.operations.fleet_relay
        assert receipts_state.live_delivery_pending_count == 3
        assert receipts_state.live_delivery_status_counts["canonical"] == 1
        assert receipts_state.live_delivery_failed_count == 1
        assert receipts_state.live_delivery_oldest_pending_age_seconds == 150
        assert "private-bot-message" not in state.model_dump_json()
        (receipts / "canonical.json").unlink()
        refreshed = collector.collect().operations.fleet_relay
        assert refreshed.live_delivery_oldest_pending_age_seconds == 120
    finally:
        collector.close()


def test_profile_model_cache_counts_match_each_producer_shape(hermes_home: Path) -> None:
    cache = hermes_home / "cache"
    cache.mkdir()
    fixtures = {
        "model_catalog.json": {
            "version": 1,
            "generatedAt": "2026-11-29",
            "providers": {
                "first": {"models": [{"id": "a"}, {"id": "b"}]},
                "second": {"models": [{"id": "c"}]},
            },
        },
        "endpoint_model_metadata.json": {
            "https://sensitive-endpoint.example": {"at": 1800000000, "models": {"a": {}, "b": {}}},
            "invalid": {"at": 1800000000},
        },
        "image_token_costs.json": {
            "a@sensitive-endpoint.example": 64,
            "b@another.example": 32768,
            "invalid-below-min": 10,
        },
        "nous_recommended_cache.json": {
            "https://sensitive-endpoint.example": {
                "ts": 1800000000,
                "data": {
                    "freeRecommendedModels": [{"modelName": "a"}],
                    "paidRecommendedModels": [
                        {"modelName": "a"},
                        {"modelName": "b"},
                        {"modelName": "c"},
                        {},
                    ],
                },
            }
        },
    }
    for name, data in fixtures.items():
        (cache / name).write_text(json.dumps(data))
    (hermes_home / "ollama_cloud_models_cache.json").write_text(
        json.dumps({"models": ["model-a", "model-b", "model-c"], "cached_at": 1800000000})
    )

    collector = Collector(hermes_home)
    try:
        state = collector.collect()
    finally:
        collector.close()
    counts = {
        cache.name: (cache.provider_count, cache.model_count)
        for cache in state.operations.model_caches
    }
    assert counts == {
        "model_catalog.json": (2, 3),
        "endpoint_model_metadata.json": (1, 2),
        "image_token_costs.json": (0, 2),
        "nous_recommended_cache.json": (1, 3),
        "ollama_cloud_models_cache.json": (1, 3),
    }
    assert "sensitive-endpoint" not in state.model_dump_json()
    console = Console(record=True, width=160)
    console.print(render_operations(state, Theme(), detail=True))
    assert "nous_recommended_cache.json" in console.export_text()
