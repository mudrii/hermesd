from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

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


def test_switching_gateway_home_does_not_report_old_record_missing(hermes_home: Path) -> None:
    (hermes_home / "gateway_state.json").write_text(
        json.dumps({"gateway_state": "stopped", "exit_reason": "root exit"}), encoding="utf-8"
    )
    launch_home = hermes_home / "profiles" / "coding"
    launch_home.mkdir(parents=True)
    rendezvous = hermes_home.parent / "host-gateway.json"

    with closing(
        Collector(hermes_home, host_rendezvous_path=rendezvous, pid_exists=lambda pid: pid == 123)
    ) as collector:
        first = collector.collect()
        assert first.gateway.exit_reason == "root exit"

        rendezvous.write_text(
            json.dumps({"role": "gateway", "pid": 123, "home": str(launch_home)}),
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
