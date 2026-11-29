"""Last-good and bounded-list behavior for fleet and plugin journals."""

from __future__ import annotations

import os
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from hermesd.collect import fleet
from hermesd.collector import Collector


@pytest.mark.parametrize(
    "replacement",
    [
        '{"connections":{},"quarantined":[]}',
        '{"connections":[],"quarantined":{}}',
        '{"connections":[null]}',
        '{"connections":[{"kind":"remote"},{}]}',
        '{"connections":[false]}',
        '{"connections":[],"quarantined":[null]}',
    ],
)
def test_fleet_registry_keeps_last_good_when_collection_shape_changes(
    hermes_home: Path, replacement: str
) -> None:
    registry = hermes_home / "gateway-connections.json"
    registry.write_text('{"connections":[{"kind":"remote"}],"quarantined":[]}')

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().operations.fleet_relay.connection_count == 1
        registry.write_text(replacement)

        failed = collector.collect()
        assert "fleet_connections" in failed.health.failed_sources
        assert failed.operations.fleet_relay.connection_count == 1
        assert len(failed.operations.fleet_relay.connections) == 1

        registry.write_text('{"connections":[],"quarantined":[]}')
        recovered = collector.collect()
        assert "fleet_connections" not in recovered.health.failed_sources
        assert recovered.operations.fleet_relay.connection_count == 0
        assert not recovered.operations.fleet_relay.connections


@pytest.mark.parametrize("failure", ["roster", "outbox"])
def test_relay_failure_keeps_prior_status_while_connection_store_refreshes(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    relay = hermes_home / "bot_relay"
    outbox = relay / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "fixture.json").touch()
    roster = relay / "roster.json"
    roster.write_text('{"agents": [{"online": true}]}')
    registry = hermes_home / "gateway-connections.json"
    registry.write_text('{"connections": [{"kind": "remote"}]}')

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect().operations.fleet_relay
        assert first.outbox_count == 1
        assert first.roster_online == 1

        if failure == "roster":
            roster.write_text("{")
        else:
            scandir = os.scandir

            def fail_outbox_scan(path: Path):
                if path == outbox:
                    raise PermissionError("fixture outbox denied")
                return scandir(path)

            monkeypatch.setattr(fleet.os, "scandir", fail_outbox_scan)
        registry.write_text('{"connections": [{"kind": "remote"}, {"kind": "local"}]}')
        state = collector.collect()

        assert "fleet_relay" in state.health.failed_sources
        assert "fleet_connections" not in state.health.failed_sources
        assert state.operations.fleet_relay.outbox_count == 1
        assert state.operations.fleet_relay.roster_online == 1
        assert state.operations.fleet_relay.connection_count == 2


def test_plugin_update_lock_directory_failure_keeps_prior_count(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = hermes_home / "cache" / "plugin-update-locks" / "fixture.lock"
    marker.parent.mkdir(parents=True)
    marker.write_text("123\n")
    with closing(Collector(hermes_home, pid_exists=lambda pid: pid == 123)) as collector:
        assert collector.collect().skills_memory.plugin_update_lock_count == 1
        scandir = os.scandir

        def fail_lock_scan(path: Path):
            if path == marker.parent:
                raise PermissionError("fixture lock directory denied")
            return scandir(path)

        monkeypatch.setattr(fleet.os, "scandir", fail_lock_scan)
        state = collector.collect()
        assert "plugin_updates" in state.health.failed_sources
        assert state.skills_memory.plugin_update_lock_count == 1


def test_default_plugin_result_failure_keeps_prior_owed_list(hermes_home: Path) -> None:
    result = hermes_home / "cache" / "default-plugins.result-1.json"
    result.parent.mkdir(exist_ok=True)
    result.write_text('{"run_id": "1", "owed": ["fixture-plugin"]}')
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().skills_memory.default_plugins_owed == ["fixture-plugin"]
        result.write_text("{")
        state = collector.collect()
        assert "default_plugins" in state.health.failed_sources
        assert state.skills_memory.default_plugins_owed == ["fixture-plugin"]
        result.unlink()
        state = collector.collect()
        assert "default_plugins" not in state.health.failed_sources
        assert state.skills_memory.default_plugins_owed == []


def test_matching_fleet_records_are_not_hidden_by_unrelated_home_entries(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (hermes_home / ".zzz-free-to-list").touch()
    (hermes_home / ".aaa-unrelated").touch()
    (hermes_home / ".hermes-update-paused-gateways.123.json").write_text('{"owner":{"pid":123}}')
    (hermes_home / "gateway-connections.json.corrupt-123").touch()
    scandir = os.scandir

    @contextmanager
    def in_name_order(path: Path):
        with scandir(path) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name))

    monkeypatch.setattr(fleet, "_SCAN_LIMIT", 1)
    monkeypatch.setattr(fleet.os, "scandir", in_name_order)
    assert fleet._read_fleet_connections(hermes_home)["corrupt_connections_backup_count"] == 1
    update = fleet._read_update_runtime_markers(
        hermes_home, now=100, pid_exists=lambda _pid: False, process_start_times=lambda _pids: {}
    )
    assert update["paused_gateways_record_count"] == 1


def test_bootstrap_scan_failure_preserves_update_fields_without_freezing_gateway(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap = hermes_home / "installs" / "fixture-install" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "default.json").write_text('{"results":{"fixture":{"ok":false}}}')
    runtime = hermes_home / "gateway_state.json"
    runtime.write_text('{"gateway_state":"running","pid":123}')
    with closing(Collector(hermes_home, pid_exists=lambda pid: pid == 123)) as collector:
        initial = collector.collect()
        assert initial.gateway.running
        assert initial.gateway.bootstrap_failed_count == 1

        scandir = os.scandir

        def fail_bootstrap_scan(path: Path):
            if path == bootstrap:
                raise PermissionError("fixture bootstrap directory denied")
            return scandir(path)

        monkeypatch.setattr(fleet.os, "scandir", fail_bootstrap_scan)
        runtime.write_text('{"gateway_state":"stopped"}')
        current = collector.collect()
        assert "gateway_update_markers" in current.health.failed_sources
        assert "gateway" not in current.health.failed_sources
        assert not current.gateway.running
        assert current.gateway.bootstrap_failed_count == 1


@pytest.mark.parametrize("skew", [0.5, 1.0, 5.0])
def test_fleet_ages_allow_only_short_future_clock_skew(hermes_home: Path, skew: float) -> None:
    now = 1_800_000_000.0
    bootstrap = hermes_home / "installs" / "fixture-install" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "default.json.lock").write_text(f'{{"startedAt": {now + skew}}}')
    delivery = hermes_home / "runtime" / "bot_live_delivery" / "receipt.json"
    delivery.parent.mkdir(parents=True)
    delivery.write_text(f'{{"status":"pending","created_at":{int((now + skew) * 1e9)}}}')
    os.utime(delivery, (now - 60, now - 60))

    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        state = collector.collect()
    assert state.gateway.bootstrap_pending_count == (1 if skew <= 1 else 0)
    assert state.operations.fleet_relay.live_delivery_oldest_pending_age_seconds == (
        0 if skew <= 1 else 60
    )


def test_bad_plugin_check_stamp_keeps_prior_age(hermes_home: Path) -> None:
    marker = hermes_home / "plugin-update-checks" / "last-run"
    marker.parent.mkdir()
    marker.write_text("100")
    with closing(Collector(hermes_home, clock=lambda: 160)) as collector:
        assert collector.collect().skills_memory.plugin_update_check_age_seconds == 60
        marker.write_text("incomplete timestamp")
        state = collector.collect()
        assert "plugin_updates" in state.health.failed_sources
        assert state.skills_memory.plugin_update_check_age_seconds == 60


@pytest.mark.parametrize("unreadable", ["root", "installs"])
def test_fleet_directory_listings_are_shared_for_one_refresh_only(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    profile = hermes_home / "profiles" / "fixture"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}")
    installs = hermes_home / "installs"
    bootstrap = installs / "release" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "default.json").write_text('{"results":{"fixture":{"ok":false}}}')
    (hermes_home / ".hermes-update-paused-gateways.fixture.json").write_text("{}")
    (hermes_home / "gateway-connections.json.corrupt-fixture").touch()

    scandir = os.scandir
    counts: Counter[Path] = Counter()
    denied: Path | None = None

    def counted(path: Path):
        if path in (hermes_home, installs):
            counts[path] += 1
        if path == denied:
            raise PermissionError("fixture listing unavailable")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", counted)
    # PR monitors have their own root scan, outside the Fleet listings.
    monkeypatch.setattr(Collector, "_collect_pr_monitors", lambda _self: ([], False))
    with closing(Collector(hermes_home, profile_name="fixture")) as collector:
        initial = collector.collect()
        assert initial.gateway.paused_gateways_record_count == 1
        assert initial.gateway.bootstrap_failed_count == 1
        assert initial.operations.fleet_relay.corrupt_connections_backup_count == 1
        assert initial.operations.package_manager.install_count == 1
        assert counts == {hermes_home: 1, installs: 1}

        denied = hermes_home if unreadable == "root" else installs
        failed = collector.collect()
        affected = (
            {"gateway_update_markers", "fleet_connections"}
            if unreadable == "root"
            else {"gateway_update_markers", "package_manager"}
        )
        assert set(failed.health.failed_sources) == affected
        assert failed.gateway.bootstrap_failed_count == 1
        assert failed.operations.fleet_relay.corrupt_connections_backup_count == 1
        assert failed.operations.package_manager.install_count == 1
        assert counts[denied] == 2

        denied = None
        (hermes_home / "gateway-connections.json.corrupt-new").touch()
        (installs / "other").mkdir()
        refreshed = collector.collect()
        assert not refreshed.health.failed_sources
        assert refreshed.operations.fleet_relay.corrupt_connections_backup_count == 2
        assert refreshed.operations.package_manager.install_count == 2
