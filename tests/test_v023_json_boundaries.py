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
