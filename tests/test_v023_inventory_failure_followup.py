from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path

import pytest

from hermesd.collector import Collector

_NOW = 1_800_000_000.0


def _put_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    ("directory", "suffix", "field"),
    [
        ("cache/partials", ".part", "partials_files"),
        ("pastes", ".txt", "pastes_count"),
        ("backups", ".incomplete.zip", "incomplete_backup_count"),
    ],
)
def test_package_inventory_discloses_capped_file_counts(
    hermes_home: Path, directory: str, suffix: str, field: str
) -> None:
    path = hermes_home / directory
    path.mkdir(parents=True)
    for number in range(200):
        (path / f"item-{number}{suffix}").touch()
    with closing(Collector(hermes_home)) as collector:
        full = collector.collect().operations.package_manager
        assert not full.inventory_truncated
        assert getattr(full, field) == 200

        (path / f"extra{suffix}").touch()
        partial = collector.collect().operations.package_manager
        assert partial.inventory_truncated
        assert getattr(partial, field) == 200


def test_unreadable_install_inventory_keeps_last_good_while_facts_refresh(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs = hermes_home / "installs"
    envs = installs / "default" / "environments"
    environment = envs / "test"
    environment.mkdir(parents=True)
    (environment / "package").write_bytes(b"fixture")
    facts = hermes_home / "tools" / "facts.json"
    _put_json(facts, {"packages": {"first": {}}})
    scandir = os.scandir

    def unreadable(directory: str | bytes | Path | int):
        if directory == installs:
            raise PermissionError("install inventory unavailable")
        return scandir(directory)

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect().operations.package_manager
        assert first.install_count == 1 and first.env_count == 1
        _put_json(facts, {"packages": {"first": {}, "second": {}}})
        with monkeypatch.context() as unable:
            unable.setattr(os, "scandir", unreadable)
            snapshot = collector.collect()
        assert "package_manager" in snapshot.health.failed_sources
        assert snapshot.operations.package_manager.env_total_bytes == len(b"fixture")
        assert snapshot.operations.package_manager.tools_facts_count == 2

        second_environment = envs / "next"
        second_environment.mkdir()
        recovered = collector.collect()
        assert "package_manager" not in recovered.health.failed_sources
        assert recovered.operations.package_manager.env_count == 2


@pytest.mark.parametrize(
    ("relative_path", "byte_field"),
    [
        ("installs/default/environments/test", "env_total_bytes"),
        ("sandboxes/test", "sandboxes_bytes"),
    ],
)
def test_unreadable_nested_inventory_keeps_last_good_and_retries(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, relative_path: str, byte_field: str
) -> None:
    nested = hermes_home / relative_path / "nested"
    nested.mkdir(parents=True)
    package = nested / "package"
    package.write_bytes(b"old")
    scandir = os.scandir

    def unreadable(directory: str | bytes | Path | int):
        if directory in (nested, str(nested)):
            raise PermissionError("nested inventory unavailable")
        return scandir(directory)

    now = _NOW
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        first = collector.collect()
        assert getattr(first.operations.package_manager, byte_field) == 3

        # Expire the cached tree size without touching the top directory.
        now += 900
        package.write_bytes(b"updated")
        with monkeypatch.context() as unable:
            unable.setattr(os, "scandir", unreadable)
            failed = collector.collect()
        assert failed.health.failed_sources == ["package_manager"]
        assert getattr(failed.operations.package_manager, byte_field) == 3

        recovered = collector.collect()
        assert "package_manager" not in recovered.health.failed_sources
        assert getattr(recovered.operations.package_manager, byte_field) == 7


def test_scratch_marker_read_failure_preserves_last_good(hermes_home: Path) -> None:
    marker = hermes_home / "cache" / "scratch" / ".prune_stuck.json"
    _put_json(marker, {"example": {"since": _NOW - 37}})
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        assert collector.collect().operations.package_manager.scratch_prune_stuck_age_seconds == 37
        marker.write_text("{", encoding="utf-8")
        snapshot = collector.collect()
        assert "package_manager" in snapshot.health.failed_sources
        assert snapshot.operations.package_manager.scratch_prune_stuck_age_seconds == 37

        marker.unlink()
        recovered = collector.collect()
        assert "package_manager" not in recovered.health.failed_sources
        assert not recovered.operations.package_manager.scratch_prune_stuck


@pytest.mark.parametrize("filename", ["presets.ini", "window_overrides.json"])
def test_runtime_scan_failure_preserves_local_inventory_while_router_refreshes(
    hermes_home: Path, filename: str
) -> None:
    runtime = hermes_home / "runtimes" / "llamacpp"
    runtime.mkdir(parents=True)
    preset = '# hermes-decision: {"model_id":"fixture","window":120,"spilled":true}\n'
    (runtime / "presets.ini").write_text(preset, encoding="utf-8")
    _put_json(runtime / "window_overrides.json", {"fixture": 120})
    router = runtime / "server.json"
    _put_json(router, {"base_url": "http://127.0.0.1:18431/v1"})
    with closing(Collector(hermes_home)) as collector:
        first = collector.collect().operations.local_runtime
        assert first.spilled_model_count == first.window_override_count == 1
        artifact = runtime / filename
        artifact.write_text(
            "# hermes-decision: {" if filename == "presets.ini" else "{", encoding="utf-8"
        )
        _put_json(router, {"base_url": "http://127.0.0.1:18432/v1"})
        failed = collector.collect()
        assert "local_runtime" in failed.health.failed_sources
        observed = failed.operations.local_runtime
        assert observed.spilled_model_count == observed.window_override_count == 1
        assert observed.server_port == 18432

        artifact.unlink()
        recovered = collector.collect()
        assert "local_runtime" not in recovered.health.failed_sources
        assert recovered.operations.local_runtime.server_port == 18432


def test_unreadable_worker_outbox_directory_keeps_last_good(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outboxes = hermes_home / "worker-outboxes"
    (outboxes / "admission-worker-a").mkdir(parents=True)
    scandir = os.scandir

    def unreadable(directory: str | bytes | Path | int):
        if directory == outboxes:
            raise PermissionError("worker outboxes unavailable")
        return scandir(directory)

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().session_coordination.authority.worker_outbox_count == 1
        with monkeypatch.context() as unable:
            unable.setattr(os, "scandir", unreadable)
            snapshot = collector.collect()
        assert "authority" in snapshot.health.failed_sources
        assert snapshot.session_coordination.authority.worker_outbox_count == 1

        (outboxes / "admission-worker-b").mkdir()
        recovered = collector.collect()
        assert "authority" not in recovered.health.failed_sources
        assert recovered.session_coordination.authority.worker_outbox_count == 2
