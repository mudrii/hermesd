"""Snapshots and derived file caches publish confined, sanitized metadata."""

import json
import os
from contextlib import closing
from pathlib import Path

import pytest

from hermesd.collect.common import _path_resolves_under
from hermesd.collect.cron import _cron_error_excerpt
from hermesd.collect.plugins import install_provenance
from hermesd.collect.sessions import _summarize_breakdown, _top_sessions
from hermesd.collector import Collector
from tests.conftest import _write_minimal_state_db


def test_status_values_are_printable_before_snapshot_rendering(hermes_home: Path) -> None:
    raw = "\x1b[36msample\x1b[0m"
    (hermes_home / "config.yaml").write_text(json.dumps({"approvals": {"smart_policy": raw}}))
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().config.approvals_smart_policy == "sample"
    assert _cron_error_excerpt(raw) == "sample"
    rows = [{"id": "one", "created_source": raw, "model": raw}]
    assert _summarize_breakdown(rows, key_name="model")[0].label == "sample"
    assert _top_sessions(rows)[0].source == "sample"


def test_gateway_snapshot_normalizes_and_bounds_display_metadata(hermes_home: Path) -> None:
    raw_sha = "a" * 64 + "\tignored suffix"
    (hermes_home / "gateway_state.json").write_text(
        json.dumps(
            {
                "gateway_state": "stopped",
                "code_sha": raw_sha,
                "code_version": "0.23.5\n\tmaintenance",
                "session_store": {"status": "ready\r\n\tfor work"},
            }
        )
    )
    (hermes_home / ".drain_request.json").write_text(
        json.dumps(
            {
                "principal": "local\n\toperator",
                "requested_at": "\t2027-01-15T08:00:00Z\n",
            }
        )
    )

    with closing(Collector(hermes_home, clock=lambda: 1_800_000_000)) as collector:
        snapshot = json.loads(collector.collect().model_dump_json())["gateway"]

    assert snapshot["code_sha"] == "a" * 64
    assert snapshot["code_version"] == "0.23.5 maintenance"
    assert snapshot["session_store_status"] == "ready for work"
    assert snapshot["drain_principal"] == "local operator"
    assert snapshot["drain_requested_at"] == "2027-01-15T08:00:00Z"


@pytest.mark.parametrize("password", ["sample-password", "sample@phrase"])
def test_plugin_origin_redacts_credentials_before_export(password: str) -> None:
    origin = f"\x1b[36muser:{password}@example.test:project.git\x1b[0m"
    assert install_provenance({"source": origin}).source == "[REDACTED]@example.test:project.git"


def test_path_checker_rejects_a_loop_inside_the_root(hermes_home: Path) -> None:
    alias = hermes_home / "alias"
    alias.symlink_to(alias)
    assert not _path_resolves_under(alias / "record.json", hermes_home)


@pytest.mark.parametrize("profile_name", [None, "coding"])
def test_retargeted_home_alias_switches_both_sources_on_restart(
    tmp_path: Path, profile_name: str | None
) -> None:
    targets = tmp_path / "homes"
    original = targets / "original"
    moved = targets / "moved"
    for home, count in ((original, 1), (moved, 2)):
        home.mkdir(parents=True)
        db_home = home
        if profile_name is not None:
            db_home = home / "profiles" / profile_name
            db_home.mkdir(parents=True)
        _write_minimal_state_db(db_home / "state.db", home.name, "cli")
        (home / "gateway-connections.json").write_text(
            json.dumps({"connections": [{"kind": "remote"}] * count})
        )
    current = targets / "current"
    current.symlink_to(original, target_is_directory=True)
    aliases = tmp_path / "aliases"
    aliases.mkdir()
    home_alias = aliases / "hermes"
    home_alias.symlink_to(current, target_is_directory=True)

    with closing(Collector(home_alias, profile_name=profile_name)) as collector:
        before = collector.collect()
        assert not before.health.failed_sources
        assert [session.session_id for session in before.sessions] == ["original"]
        assert before.operations.fleet_relay.connection_count == 1
        replacement = targets / "next"
        replacement.symlink_to(moved, target_is_directory=True)
        registry = home_alias / "gateway-connections.json"
        assert _path_resolves_under(registry, home_alias)
        replacement.replace(current)
        assert _path_resolves_under(registry, home_alias)

        state = collector.collect()
        assert state.operations.fleet_relay.connection_count == 1
        assert [session.session_id for session in state.sessions] == ["original"]
        assert not state.health.failed_sources

    with closing(Collector(home_alias, profile_name=profile_name)) as collector:
        restarted = collector.collect()
    assert restarted.operations.fleet_relay.connection_count == 2
    assert [session.session_id for session in restarted.sessions] == ["moved"]
    assert not restarted.health.failed_sources


@pytest.mark.parametrize("redirect", [False, True], ids=["replacement-directory", "redirect"])
def test_pinned_home_replacement_never_returns_a_mixed_dashboard(
    tmp_path: Path, redirect: bool
) -> None:
    original = tmp_path / "original"
    replacement = tmp_path / "replacement"
    for home, count in ((original, 1), (replacement, 2)):
        home.mkdir()
        _write_minimal_state_db(home / "state.db", home.name, "cli")
        (home / "gateway-connections.json").write_text(
            json.dumps({"connections": [{"kind": "remote"}] * count})
        )

    with closing(Collector(original)) as collector:
        initial = collector.collect()
        assert [row.session_id for row in initial.sessions] == ["original"]
        assert initial.operations.fleet_relay.connection_count == 1
        assert not initial.health.failed_sources

        original.rename(tmp_path / "retired")
        if redirect:
            original.symlink_to(replacement, target_is_directory=True)
            with pytest.raises(OSError, match="Hermes home changed"):
                collector.collect()
        else:
            replacement.rename(original)
            refreshed = collector.collect()
            assert [row.session_id for row in refreshed.sessions] == ["replacement"]
            assert refreshed.operations.fleet_relay.connection_count == 2
            assert not refreshed.health.failed_sources

    with closing(Collector(original)) as collector:
        restarted = collector.collect()
    assert [row.session_id for row in restarted.sessions] == ["replacement"]
    assert restarted.operations.fleet_relay.connection_count == 2
    assert not restarted.health.failed_sources


def test_collector_accepts_a_home_directory_created_after_startup(tmp_path: Path) -> None:
    home = tmp_path / "new-home"
    with closing(Collector(home)) as collector:
        assert not collector.collect().sessions
        assert not home.exists()

        home.mkdir()
        _write_minimal_state_db(home / "state.db", "new-session", "cli")
        assert [row.session_id for row in collector.collect().sessions] == ["new-session"]


def test_desktop_registry_detects_an_atomic_same_timestamp_replacement(hermes_home: Path) -> None:
    record = hermes_home / "desktop-installed-apps.json"
    record.write_text('["demo"] ')
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().skills_memory.desktop_installed_app_count == 1
        prior = record.stat()
        replacement = record.with_suffix(".tmp")
        replacement.write_text('["a","b"]')
        assert replacement.stat().st_size == prior.st_size
        os.utime(replacement, ns=(prior.st_atime_ns, prior.st_mtime_ns))
        replacement.replace(record)
        assert collector.collect().skills_memory.desktop_installed_app_count == 2


def test_desktop_inventories_refresh_when_optional_metadata_is_unreadable(
    hermes_home: Path,
) -> None:
    plugins = hermes_home / "desktop-plugins"
    for name in ("affected", "healthy"):
        directory = plugins / name
        directory.mkdir(parents=True)
        (directory / "plugin.js").touch()
    affected = plugins / "affected" / ".hermes-package.json"
    healthy = plugins / "healthy" / ".hermes-package.json"
    affected.write_text("{")
    healthy.write_text('{"version":"1.0"}')
    registry = hermes_home / "desktop-installed-apps.json"
    registry.write_text('["one","two"]')

    with closing(Collector(hermes_home)) as collector:
        cold = collector.collect()
        assert "desktop_plugins" in cold.health.failed_sources
        assert cold.skills_memory.desktop_installed_app_count == 2
        assert {p.name: p.package_version for p in cold.skills_memory.desktop_plugins} == {
            "affected": "",
            "healthy": "1.0",
        }

        affected.write_text('{"version":"1.1"}')
        assert "desktop_plugins" not in collector.collect().health.failed_sources
        affected.write_text("{")
        healthy.write_text('{"version":"2.0"}')
        registry.write_text('["one","two","three"]')
        warm = collector.collect()
        assert "desktop_plugins" in warm.health.failed_sources
        assert warm.skills_memory.desktop_installed_app_count == 3
        assert {p.name: p.package_version for p in warm.skills_memory.desktop_plugins} == {
            "affected": "1.1",
            "healthy": "2.0",
        }

        registry.write_text("{")
        affected.write_text('{"version":"2.1"}')
        registry_failed = collector.collect()
        assert "desktop_plugins" in registry_failed.health.failed_sources
        assert registry_failed.skills_memory.desktop_installed_app_count == 3
        assert registry_failed.skills_memory.desktop_plugins[0].package_version == "2.1"


@pytest.mark.parametrize("sidecar_name", [".hermes-package.json", ".hermes-origin.json"])
def test_desktop_sidecar_failure_preserves_last_good_plugin_metadata(
    hermes_home: Path, sidecar_name: str
) -> None:
    extension = hermes_home / "desktop-plugins" / "fixture"
    extension.mkdir(parents=True)
    (extension / "plugin.js").touch()
    sidecar = extension / sidecar_name
    sidecar.write_text('{"sha":"sample-sha"}')

    with closing(Collector(hermes_home)) as collector:
        initial = collector.collect()
        assert initial.skills_memory.desktop_plugins[0].package_version == "sample-sha"
        for payload in ("{", "null"):
            sidecar.write_text(payload)
            degraded = collector.collect()
            assert "desktop_plugins" in degraded.health.failed_sources
            assert degraded.skills_memory.desktop_plugins[0].package_version == "sample-sha"

        sidecar.unlink()
        recovered = collector.collect()
        assert "desktop_plugins" not in recovered.health.failed_sources
        assert not recovered.skills_memory.desktop_plugins[0].package_version


@pytest.mark.parametrize("replacement", ["symlink", "oversized"])
def test_unsafe_desktop_registry_keeps_last_good_count(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    record = hermes_home / "desktop-installed-apps.json"
    record.write_text('["demo"]')
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().skills_memory.desktop_installed_app_count == 1
        if replacement == "symlink":
            outside = hermes_home.parent / "other-record.json"
            outside.write_text("[]")
            record.unlink()
            record.symlink_to(outside)
        else:
            monkeypatch.setattr(
                "hermesd.collect.desktop_plugins._MAX_TEXT_READ_BYTES", 16, raising=False
            )
            record.write_text('["an overlong fixture"]')
        stale = collector.collect()
        assert "desktop_plugins" in stale.health.failed_sources
        assert stale.skills_memory.desktop_installed_app_count == 1
