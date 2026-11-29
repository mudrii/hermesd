from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest

from hermesd.collector import Collector

_NOW = 1_800_000_000.0


def test_unreadable_runtime_artifacts_keep_advancing_identity_and_expiry(hermes_home: Path) -> None:
    router = hermes_home / "runtimes" / "llamacpp" / "server.json"
    router.parent.mkdir(parents=True)
    router.write_text(json.dumps({"pid": 1456, "create_time": _NOW - 20, "port": 18434}))
    pending = hermes_home / "pastes" / "pending.json"
    pending.parent.mkdir()
    pending.write_text(json.dumps([{"url": "https://example.test/paste", "expire_at": _NOW + 5}]))
    now = _NOW
    owner_live = True

    with closing(
        Collector(
            hermes_home,
            clock=lambda: now,
            pid_exists=lambda pid: owner_live and pid == 1456,
            process_start_times=lambda pids: dict.fromkeys(pids, _NOW - 20),
        )
    ) as collector:
        initial = collector.collect().operations
        assert initial.local_runtime.server_running
        assert initial.package_manager.pastes_expired_pending_count == 0

        router.write_text("{")
        pending.write_text("{")
        now += 10
        owner_live = False
        failed = collector.collect()
        assert set(failed.health.failed_sources) == {"local_runtime_server", "pending_pastes"}
        assert failed.operations.local_runtime.server_port == 18434
        assert not failed.operations.local_runtime.server_running
        assert failed.operations.package_manager.pastes_expired_pending_count == 1

        router.unlink()
        pending.unlink()
        assert not collector.collect().health.failed_sources
        router.write_text("{")
        pending.write_text("{")
        failed_after_removal = collector.collect().operations
        assert failed_after_removal.local_runtime.server_port == 0
        assert failed_after_removal.package_manager.pastes_pending_count == 0


def test_bad_router_record_keeps_liveness_without_freezing_model_inventory(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = hermes_home / "runtimes" / "llamacpp" / "server.json"
    router.parent.mkdir(parents=True)
    server = {
        "pid": 1456,
        "create_time": _NOW - 20,
        "base_url": "http://127.0.0.1:18434/v1",
        "api_key": "private-router-key",
    }
    router.write_text(json.dumps(server))
    models = hermes_home / "models"
    models.mkdir()
    (models / "first.gguf").write_bytes(b"x")
    collector = Collector(
        hermes_home,
        clock=lambda: _NOW,
        pid_exists=lambda pid: pid == 1456,
        process_start_times=lambda pids: dict.fromkeys(pids, _NOW - 20),
    )
    try:
        first = collector.collect()
        assert first.operations.local_runtime.server_running
        assert first.operations.local_runtime.gguf_file_count == 1
        assert "private-router-key" not in first.model_dump_json()

        router.write_text('{"api_key":"private-router-torn')
        (models / "second.gguf").write_bytes(b"y")
        failed = collector.collect()
        runtime = failed.operations.local_runtime
        assert failed.health.failed_sources == ["local_runtime_server"]
        assert runtime.server_running
        assert runtime.server_port == 18434
        assert runtime.gguf_file_count == 2
        assert "private-router" not in failed.model_dump_json()

        router.unlink()
        recovered = collector.collect()
        assert "local_runtime_server" not in recovered.health.failed_sources
        assert recovered.operations.local_runtime.gguf_file_count == 2
        assert not recovered.operations.local_runtime.server_running

        def unavailable_inventory(*args: object, **kwargs: object) -> None:
            raise OSError("model inventory unavailable")

        monkeypatch.setattr("hermesd.collector._read_local_runtime", unavailable_inventory)
        server["base_url"] = "http://127.0.0.1:18435/v1"
        router.write_text(json.dumps(server))
        inventory_failure = collector.collect()
        assert inventory_failure.health.failed_sources == ["local_runtime"]
        assert inventory_failure.operations.local_runtime.gguf_file_count == 2
        assert inventory_failure.operations.local_runtime.server_port == 18435
        assert inventory_failure.operations.local_runtime.server_running
    finally:
        collector.close()


def test_pending_paste_and_tool_facts_fail_independently(hermes_home: Path) -> None:
    facts = hermes_home / "tools" / "facts.json"
    facts.parent.mkdir()
    facts.write_text(json.dumps({"schema": 1, "packages": {"first": {}}}))
    pending = hermes_home / "pastes" / "pending.json"
    pending.parent.mkdir()
    pending.write_text(
        json.dumps([{"url": "https://example.test/private-paste", "expire_at": _NOW - 10}])
    )
    collector = Collector(hermes_home, clock=lambda: _NOW)
    try:
        first = collector.collect()
        assert first.operations.package_manager.pastes_expired_pending_count == 1
        assert first.operations.package_manager.tools_facts_count == 1
        assert "private-paste" not in first.model_dump_json()

        pending.write_text('[{"url":"https://example.test/private-paste')
        facts.write_text(json.dumps({"schema": 1, "packages": {"first": {}, "second": {}}}))
        paste_failure = collector.collect()
        assert paste_failure.health.failed_sources == ["pending_pastes"]
        assert paste_failure.operations.package_manager.tools_facts_count == 2
        assert paste_failure.operations.package_manager.pastes_expired_pending_count == 1
        assert "private-paste" not in paste_failure.model_dump_json()

        facts.write_text('{"schema":1,"packages":')
        pending.write_text("[]")
        facts_failure = collector.collect()
        assert facts_failure.health.failed_sources == ["package_manager_facts"]
        assert facts_failure.operations.package_manager.tools_facts_count == 2
        assert facts_failure.operations.package_manager.pastes_pending_count == 0

        facts.unlink()
        absent = collector.collect()
        assert absent.health.failed_sources == []
        assert absent.operations.package_manager.present is False
    finally:
        collector.close()
