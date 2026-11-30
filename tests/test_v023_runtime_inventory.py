from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from hermesd.collect import local_runtime
from hermesd.collect.operations import InventoryBudget
from hermesd.collector import Collector
from hermesd.models import WorkerIdentity
from hermesd.panels.operations import render_operations
from hermesd.theme import Theme


def test_machine_models_without_router_share_one_cached_inventory(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_800_000_000.0
    models = hermes_home / "models"
    assets = models / "assets"
    assets.mkdir(parents=True)
    payloads = {
        "base.gguf": b"a",
        "split-00001-of-00002.gguf": b"b",
        "split-00002-of-00002.gguf": b"c",
        "incomplete-00001-of-00002.gguf": b"d",
        "assets/projector.bin": b"proj",
    }
    for name, data in payloads.items():
        (models / name).write_bytes(data)
    calls = 0
    scan = local_runtime._scan_gguf_inventory

    def observe_scan(
        directory: Path, root: Path, budget: InventoryBudget
    ) -> local_runtime.GGUFInventory:
        nonlocal calls
        calls += 1
        return scan(directory, root, budget)

    monkeypatch.setattr(local_runtime, "_scan_gguf_inventory", observe_scan)

    collector = Collector(hermes_home, clock=lambda: now)
    try:
        state = collector.collect()
        runtime = state.operations.local_runtime
        assert runtime.present
        assert runtime.gguf_file_count == 4
        assert runtime.gguf_model_count == 2
        assert runtime.gguf_total_bytes == state.disk.gguf_models_bytes == 8
        assert not runtime.gguf_truncated
        assert calls == 1

        console = Console(record=True, width=160)
        console.print(render_operations(state, Theme(), detail=True))
        assert "2 complete model(s) · 4 file(s)" in console.export_text()

        (assets / "projector.bin").write_bytes(b"projector")
        now += 1
        assert collector.collect().disk.gguf_models_bytes == 8
        assert calls == 1
        now += 299
        refreshed = collector.collect()
        assert refreshed.disk.gguf_models_bytes == 13
        assert refreshed.operations.local_runtime.gguf_total_bytes == 13
        assert calls == 2
    finally:
        collector.close()


def test_model_aliases_count_only_targets_inside_the_home(hermes_home: Path) -> None:
    models = hermes_home / "models"
    models.mkdir()
    model = models / "base.gguf"
    model.write_bytes(b"sample")
    outside = hermes_home.parent / "other.gguf"
    outside.write_bytes(b"outside")
    (models / "alias.gguf").symlink_to(model)
    (models / "outside.gguf").symlink_to(outside)
    (models / "unavailable.gguf").symlink_to(models / "missing.gguf")

    collector = Collector(hermes_home)
    try:
        runtime = collector.collect().operations.local_runtime
        assert runtime.gguf_model_count == runtime.gguf_file_count == 2
        assert runtime.gguf_total_bytes == 6
    finally:
        collector.close()


def test_gguf_cache_retries_when_the_budget_recovers(hermes_home: Path) -> None:
    models = hermes_home / "models"
    models.mkdir()
    (models / "fixture.gguf").write_bytes(b"model")
    cache = local_runtime.GGUFInventoryCache()

    assert cache.read(hermes_home, 1000, InventoryBudget(0)).truncated
    recovered = cache.read(hermes_home, 1001, InventoryBudget(2))

    assert recovered.file_count == recovered.model_count == 1
    assert recovered.size_bytes == 5
    assert not recovered.truncated
    assert cache.read(hermes_home, 1002, InventoryBudget(0)) == recovered


def test_uppercase_gguf_suffixes_count_complete_models(hermes_home: Path) -> None:
    models = hermes_home / "models"
    models.mkdir()
    for name in ("base.GGUF", "split-00001-of-00002.GGUF", "split-00002-of-00002.gguf"):
        (models / name).write_bytes(b"sample")

    collector = Collector(hermes_home)
    try:
        state = collector.collect()
    finally:
        collector.close()

    inventory = state.operations.local_runtime
    assert inventory.gguf_file_count == 3
    assert inventory.gguf_model_count == 2
    console = Console(record=True, width=160)
    console.print(render_operations(state, Theme(), detail=True))
    text = console.export_text()
    assert "GGUF Inventory" in text
    assert "2 complete model(s) · 3 file(s)" in text


def test_split_gguf_models_require_distinct_shard_indices(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["fixture-00001-of-00002.gguf", "fixture-00001-of-00002.GGUF"]

    def directory_entries(_: Path):
        return nullcontext(
            SimpleNamespace(
                name=name,
                is_symlink=lambda: False,
                stat=lambda *, follow_symlinks: SimpleNamespace(
                    st_mode=0o100644, st_dev=1, st_ino=1, st_size=1
                ),
            )
            for name in names
        )

    monkeypatch.setattr(local_runtime.os, "scandir", directory_entries)
    inventory = local_runtime._scan_gguf_inventory(
        hermes_home / "models", hermes_home, InventoryBudget(10)
    )
    assert inventory.file_count == 2
    assert inventory.model_count == 0

    names.append("fixture-00002-of-00002.gguf")
    inventory = local_runtime._scan_gguf_inventory(
        hermes_home / "models", hermes_home, InventoryBudget(10)
    )
    assert inventory.file_count == 3
    assert inventory.model_count == 1


def test_package_environment_partial_tree_is_retried_when_budget_recovers(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment = hermes_home / "installs" / "test" / "environments" / "test"
    environment.mkdir(parents=True)
    for index in range(3):
        (environment / f"file-{index}").write_bytes(b"xyz")
    monkeypatch.setattr("hermesd.collector._INVENTORY_ENTRIES_PER_REFRESH", 4)

    collector = Collector(hermes_home)
    try:
        limited = collector.collect().operations.package_manager
        assert limited.env_total_bytes == 6
        assert limited.env_bytes_truncated

        monkeypatch.setattr("hermesd.collector._INVENTORY_ENTRIES_PER_REFRESH", 5)
        complete = collector.collect().operations.package_manager
        assert complete.env_total_bytes == 9
        assert not complete.env_bytes_truncated
    finally:
        collector.close()


@pytest.mark.parametrize(
    ("birth", "identity"),
    [
        ({"start_time": 180000000000, "create_time": 1700000000.0}, WorkerIdentity.LIVE),
        ({"start_time": 170000000000, "create_time": 1800000000.0}, WorkerIdentity.REUSED),
        ({"create_time": 1800000000.0}, WorkerIdentity.LIVE),
        ({}, WorkerIdentity.UNVERIFIED),
    ],
)
def test_router_uses_producer_port_and_process_birth(
    hermes_home: Path, birth: dict[str, float], identity: WorkerIdentity
) -> None:
    runtime = hermes_home / "runtimes" / "llamacpp"
    runtime.mkdir(parents=True)
    (runtime / "server.json").write_text(
        json.dumps(
            {"pid": 7100, "base_url": "http://[::1]:18434/v1", "api_key": "router-key", **birth}
        )
    )
    collector = Collector(
        hermes_home,
        pid_exists=lambda pid: pid == 7100,
        process_start_times=lambda pids: dict.fromkeys(pids, 1_800_000_000.0),
    )
    try:
        state = collector.collect()
    finally:
        collector.close()
    assert state.operations.local_runtime.server_port == 18434
    assert state.operations.local_runtime.server_identity is identity
    assert state.operations.local_runtime.server_running is (identity is WorkerIdentity.LIVE)
    assert "router-key" not in state.model_dump_json()


def test_profile_shows_machine_backup_and_oldest_profile_scratch_record(
    hermes_home: Path,
) -> None:
    now = 1_800_000_000.0
    profile = hermes_home / "profiles" / "coding"
    scratch = profile / "cache" / "scratch"
    scratch.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}")
    marker = scratch / ".prune_stuck.json"
    marker.write_text(json.dumps({"a": {"since": now - 15}, "b": {"since": now - 70}}))
    backup_dir = hermes_home / "backups"
    backup_dir.mkdir()
    (backup_dir / "update.incomplete.zip").write_bytes(b"fake archive")

    collector = Collector(hermes_home, profile_name="coding", clock=lambda: now)
    try:
        manager = collector.collect().operations.package_manager
        assert manager.incomplete_backup_count == 1
        assert manager.incomplete_backup_bytes == 12
        assert manager.scratch_prune_stuck is True
        assert manager.scratch_prune_stuck_age_seconds == 70

        marker.write_text("{}")
        assert not collector.collect().operations.package_manager.scratch_prune_stuck
    finally:
        collector.close()


def test_inventory_budget_is_shared_and_reports_partial_models_and_packages(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermesd.collector._INVENTORY_ENTRIES_PER_REFRESH", 3)
    models = hermes_home / "models"
    models.mkdir()
    for index in range(4):
        (models / f"{index}.gguf").write_bytes(b"x")
    environment = hermes_home / "installs" / "test" / "environments" / "test"
    environment.mkdir(parents=True)
    (environment / "payload").write_bytes(b"xyz")
    collector = Collector(hermes_home)
    try:
        state = collector.collect()
        assert state.operations.local_runtime.gguf_file_count == 3
        assert state.operations.local_runtime.gguf_truncated
        assert state.disk.gguf_models_bytes == 3
        assert state.disk.gguf_models_truncated
        manager = state.operations.package_manager
        assert manager.inventory_truncated
        assert manager.env_total_bytes == 0

        # Cached models leave room for package and disk walks on the next pass.
        assert collector.collect().operations.package_manager.env_total_bytes == 3
    finally:
        collector.close()
