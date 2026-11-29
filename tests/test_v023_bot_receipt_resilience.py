from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermesd.collector import Collector


@pytest.mark.parametrize(
    "broken",
    (
        '{"status":"private-receipt-body',
        '["private-receipt-body"]',
        '{"message":"private-receipt"}',
    ),
)
def test_torn_bot_receipt_keeps_last_good_and_siblings_keep_refreshing(
    hermes_home: Path, broken: str
) -> None:
    now = 1_800_000_000.0
    receipts = hermes_home / "runtime" / "bot_live_delivery"
    receipts.mkdir(parents=True)
    receipt = receipts / "receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "status": "claimed",
                "created_at": int(now - 60) * 10**9,
                "message": "private-receipt-body",
                "reply": "private-receipt-reply",
            }
        )
    )
    outbox = hermes_home / "bot_relay" / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "old.json").write_text("{}")

    collector = Collector(hermes_home, clock=lambda: now)
    try:
        first = collector.collect()
        fleet = first.operations.fleet_relay
        assert fleet.live_delivery_status_counts == {"claimed": 1}
        assert fleet.live_delivery_oldest_pending_age_seconds == 60
        assert fleet.outbox_count == 1
        assert "private-receipt" not in first.model_dump_json()

        receipt.write_text(broken)
        (outbox / "new.json").write_text("{}")
        failed = collector.collect()
        assert failed.health.failed_sources == ["bot_live_delivery"]
        stale_fleet = failed.operations.fleet_relay
        assert stale_fleet.live_delivery_pending_count == 1
        assert stale_fleet.live_delivery_status_counts == {"claimed": 1}
        assert stale_fleet.live_delivery_oldest_pending_age_seconds == 60
        assert stale_fleet.outbox_count == 2
        assert "private-receipt" not in failed.model_dump_json()

        receipt.unlink()
        empty = collector.collect()
        assert "bot_live_delivery" not in empty.health.failed_sources
        assert empty.operations.fleet_relay.live_delivery_present is True
        assert empty.operations.fleet_relay.live_delivery_pending_count == 0
        assert empty.operations.fleet_relay.live_delivery_status_counts == {}

        receipts.rmdir()
        absent = collector.collect()
        assert "bot_live_delivery" not in absent.health.failed_sources
        assert absent.operations.fleet_relay.live_delivery_present is False
        assert absent.operations.fleet_relay.outbox_count == 2
    finally:
        collector.close()


def test_invalid_initial_profile_receipt_recovers_to_content_free_summary(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermesd.collect.fleet._MAX_TEXT_READ_BYTES", 64)
    profile = hermes_home / "profiles" / "coding"
    receipts = profile / "runtime" / "bot_live_delivery"
    receipts.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}")
    receipt = receipts / "receipt.json"
    receipt.write_text(json.dumps({"status": "claimed", "message": "x" * 64}))
    collector = Collector(hermes_home, profile_name="coding")
    try:
        absent = collector.collect()
        assert "bot_live_delivery" in absent.health.failed_sources
        assert absent.operations.fleet_relay.live_delivery_present is False

        receipt.write_text(json.dumps({"status": "private-unmapped-status"}))
        healthy = collector.collect()
        assert "bot_live_delivery" not in healthy.health.failed_sources
        assert healthy.operations.fleet_relay.live_delivery_status_counts == {"unknown": 1}
        assert "private-unmapped-status" not in healthy.model_dump_json()
    finally:
        collector.close()


def test_torn_gateway_connection_registry_keeps_last_good_without_freezing_relay(
    hermes_home: Path,
) -> None:
    store = hermes_home / "gateway-connections.json"
    store.write_text(
        json.dumps(
            {
                "version": 2,
                "connections": [
                    {
                        "id": "remote",
                        "kind": "remote",
                        "url": "https://example.test",
                        "token": {"encoding": "plain", "value": "private-registry-token"},
                        "headers": {"Authorization": "Bearer private-registry-header"},
                    }
                ],
            }
        )
    )
    receipts = hermes_home / "runtime" / "bot_live_delivery"
    receipts.mkdir(parents=True)
    receipt = receipts / "receipt.json"
    receipt.write_text(json.dumps({"status": "claimed"}))
    outbox = hermes_home / "bot_relay" / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "old.json").write_text("{}")

    collector = Collector(hermes_home)
    try:
        first = collector.collect()
        fleet = first.operations.fleet_relay
        assert fleet.connections_present is True
        assert fleet.connection_count == fleet.remote_connection_count == 1
        assert fleet.connections[0].token_set
        assert "private-registry" not in first.model_dump_json()

        store.write_text('{"connections":["private-registry-incomplete')
        receipt.write_text(json.dumps({"status": "settled"}))
        (outbox / "new.json").write_text("{}")
        failed = collector.collect()
        assert failed.health.failed_sources == ["fleet_connections"]
        refreshed = failed.operations.fleet_relay
        assert refreshed.connections == fleet.connections
        assert refreshed.connection_count == 1
        assert refreshed.outbox_count == 2
        assert refreshed.live_delivery_status_counts == {"settled": 1}
        assert "private-registry" not in failed.model_dump_json()

        store.write_text(json.dumps({"connections": []}))
        empty = collector.collect()
        assert "fleet_connections" not in empty.health.failed_sources
        assert empty.operations.fleet_relay.connections_present is True
        assert empty.operations.fleet_relay.connections == []

        store.unlink()
        absent = collector.collect()
        assert "fleet_connections" not in absent.health.failed_sources
        assert absent.operations.fleet_relay.connections_present is False
    finally:
        collector.close()


def test_desktop_safe_storage_envelope_is_unset_for_agent(hermes_home: Path) -> None:
    store = hermes_home / "gateway-connections.json"
    store.write_text(
        json.dumps(
            {
                "connections": [
                    {"id": "desktop", "token": {"encoding": "safeStorage", "value": "sealed"}},
                    {"id": "plain", "token": {"encoding": "plain", "value": "sample-secret"}},
                    {"id": "legacy", "token": "sample-legacy"},
                ]
            }
        )
    )
    collector = Collector(hermes_home)
    try:
        state = collector.collect()
        connections = state.operations.fleet_relay.connections
        assert {entry.id: entry.token_set for entry in connections} == {
            "desktop": False,
            "plain": True,
            "legacy": True,
        }
        assert "sample-secret" not in state.model_dump_json()
    finally:
        collector.close()
