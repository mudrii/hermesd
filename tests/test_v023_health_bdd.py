from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from hermesd import collector as collector_module
from hermesd.collector import Collector
from tests.conftest import create_state_db_tables


@pytest.mark.parametrize("backend", ["remote", "managed"])
def test_config_without_local_yaml_stays_healthy(hermes_home: Path, backend: str) -> None:
    managed = None
    env = {}
    if backend == "remote":
        env["HERMES_CONFIG_BACKEND"] = "remote"
    else:
        managed = hermes_home.parent / "managed-config.yaml"
        managed.write_text("model:\n  default: managed\n", encoding="utf-8")

    with closing(Collector(hermes_home, env=env, managed_config_path=managed)) as collector:
        first = collector.collect()
        assert first.config.config_backend_remote is (backend == "remote")
        assert first.config.managed_config_present is (backend == "managed")
        assert "config" not in first.health.failed_sources

        for _ in range(2):
            refreshed = collector.collect()
            assert "config" not in refreshed.health.failed_sources
            assert refreshed.config == first.config


def test_ambient_remote_backend_is_scoped_to_default_home(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "remote")
    monkeypatch.setattr("hermesd.collector.default_hermes_home", lambda: hermes_home)
    alternate = hermes_home.parent / "alternate"
    alternate.mkdir()

    with closing(Collector(hermes_home)) as live, closing(Collector(alternate)) as other:
        assert live.collect().config.config_backend_remote
        assert not other.collect().config.config_backend_remote


def test_config_preserves_last_good_until_missing_yaml_is_confirmed(hermes_home: Path) -> None:
    path = hermes_home / "config.yaml"
    path.write_text(
        "model: {default: starting-model}\nlocal_runtime: {enabled: true}\n", encoding="utf-8"
    )
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().config.model == "starting-model"
        path.unlink()
        stale = collector.collect()
        assert stale.config.model == "starting-model"
        assert stale.operations.local_runtime.config_enabled
        assert "config" in stale.health.failed_sources
        absent = collector.collect()
        assert absent.config.model == ""
        assert not absent.operations.local_runtime.config_enabled
        assert "config" not in absent.health.failed_sources

        path.write_text(
            "model: {default: restored-model}\nlocal_runtime: {enabled: true}\n", encoding="utf-8"
        )
        restored = collector.collect()
        assert restored.config.model == "restored-model"
        assert restored.operations.local_runtime.config_enabled


def test_prompt_cache_preserves_last_good_until_removal_is_confirmed(hermes_home: Path) -> None:
    path = hermes_home / "cache" / "prompt_cache_routes.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"openai|||implicit": {"updated": 99}}), encoding="utf-8")

    with closing(Collector(hermes_home, clock=lambda: 100)) as collector:
        before = collector.collect().token_analytics.prompt_cache_routes
        assert before.active_route_count == 1
        path.unlink()
        stale = collector.collect()
        assert stale.token_analytics.prompt_cache_routes == before
        assert "prompt_cache_routes" in stale.health.failed_sources
        absent = collector.collect()
        assert not absent.token_analytics.prompt_cache_routes.present
        assert "prompt_cache_routes" not in absent.health.failed_sources


def test_authority_with_only_worker_outboxes_stays_healthy(hermes_home: Path) -> None:
    (hermes_home / "worker-outboxes" / "admission-worker-0123").mkdir(parents=True)

    with closing(Collector(hermes_home)) as collector:
        for _ in range(3):
            state = collector.collect()
            assert "authority" not in state.health.failed_sources
            assert state.session_coordination.authority.worker_outbox_count == 1


def test_removing_authority_db_preserves_last_good_until_absence_confirmed(
    hermes_home: Path,
) -> None:
    (hermes_home / "worker-outboxes" / "admission-worker-0123").mkdir(parents=True)
    db_path = hermes_home / "state.db"
    with closing(sqlite3.connect(db_path)) as conn:
        create_state_db_tables(conn)
        conn.executescript(
            "CREATE TABLE runtime_epoch (singleton INTEGER PRIMARY KEY, "
            "epoch INTEGER NOT NULL, instance_id TEXT NOT NULL);"
            "INSERT INTO runtime_epoch VALUES (1, 42, 'fixture');"
        )

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert "authority" not in first.health.failed_sources
        assert first.session_coordination.authority.runtime_epoch == 42

        db_path.unlink()
        stale = collector.collect()
        assert "authority" in stale.health.failed_sources
        assert stale.session_coordination.authority == first.session_coordination.authority

        for _ in range(2):
            current = collector.collect()
            assert "authority" not in current.health.failed_sources
            assert current.session_coordination.authority.runtime_epoch == 0
            assert current.session_coordination.authority.worker_outbox_count == 1


def test_never_started_gateway_stays_healthy_across_refreshes(hermes_home: Path) -> None:
    with closing(Collector(hermes_home)) as collector:
        for _ in range(3):
            state = collector.collect()
            assert not {"gateway", "migration"}.intersection(state.health.failed_sources)
            assert not state.gateway.running


def test_removing_gateway_record_preserves_last_good_until_absence_confirmed(
    hermes_home: Path,
) -> None:
    gateway_path = hermes_home / "gateway_state.json"
    gateway_path.write_text(
        json.dumps({"gateway_state": "unknown", "exit_reason": "fixture exit"}),
        encoding="utf-8",
    )

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert first.gateway.exit_reason == "fixture exit"
        assert "gateway" not in first.health.failed_sources

        gateway_path.unlink()
        stale = collector.collect()
        assert "gateway" in stale.health.failed_sources
        assert stale.gateway.exit_reason == "fixture exit"

        for _ in range(2):
            current = collector.collect()
            assert "gateway" not in current.health.failed_sources
            assert current.gateway.exit_reason == ""


def test_switching_gateway_home_does_not_report_old_record_missing(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(collector_module, "_proc_boot_epoch", lambda: 60.0)
    (hermes_home / "gateway_state.json").write_text(
        json.dumps({"gateway_state": "stopped", "exit_reason": "root exit"}), encoding="utf-8"
    )
    launch_home = hermes_home / "profiles" / "coding"
    launch_home.mkdir(parents=True)
    rendezvous = hermes_home.parent / "host-gateway.json"

    with closing(
        Collector(
            hermes_home,
            host_rendezvous_path=rendezvous,
            pid_exists=lambda pid: pid == 123,
            process_start_times=lambda pids: {123: 120},
        )
    ) as collector:
        first = collector.collect()
        assert first.gateway.exit_reason == "root exit"

        rendezvous.write_text(
            json.dumps(
                {"role": "gateway", "pid": 123, "home": str(launch_home), "createTime": 120}
            ),
            encoding="utf-8",
        )
        current = collector.collect()
        assert "gateway" not in current.health.failed_sources
        assert current.gateway.exit_reason == ""


def test_managed_config_default_home_uses_system_path_under_pytest(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[Path | None] = []

    def read_managed(path: Path | None) -> tuple[bool, int]:
        reads.append(path)
        return path is not None, 0

    monkeypatch.setattr("hermesd.collector.default_hermes_home", lambda: hermes_home)
    monkeypatch.setattr("hermesd.collector._read_managed_config", read_managed)
    with closing(Collector(hermes_home, env={"PYTEST_CURRENT_TEST": "fixture"})) as collector:
        state = collector.collect()

    assert reads == [Path("/etc/hermes/config.yaml")]
    assert state.config.managed_config_present
