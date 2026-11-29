"""Behavior checks for v0.23 plugin cadence and process exit receipts."""

import json
from collections.abc import Sequence
from pathlib import Path

from hermesd.collector import Collector


def test_plugin_update_checks_match_current_profile_install(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "coding"
    plugins = profile / "plugins"
    checks = profile / "plugin-update-checks"
    plugins.mkdir(parents=True)
    checks.mkdir()
    installs = {
        "git-current": {"source": "https://example.test/plugins.git#current", "revision": "a" * 40},
        "git-retained": {
            "source": "https://example.test/plugins.git#retained",
            "revision": "a" * 40,
        },
        "source-changed": {"source": "https://example.test/plugins.git#new", "revision": "a" * 40},
        "revision-changed": {"source": "https://example.test/plugins.git", "revision": "b" * 40},
        "git-pinned": {
            "source": "https://example.test/plugins.git",
            "revision": "a" * 40,
            "pinned": True,
        },
        "catalog-current": {
            "source": "https://example.test/catalog.git",
            "revision": "a" * 40,
            "pinned": True,
            "catalog": {"name": "catalog-current", "pin": "a" * 40},
        },
        "catalog-held": {
            "source": "https://example.test/catalog.git",
            "revision": "a" * 40,
            "pinned": True,
            "catalog": {"name": "catalog-held", "pin": ""},
        },
        "catalog-legacy": {
            "source": "https://example.test/catalog-legacy.git",
            "revision": "a" * 40,
            "pinned": True,
            "catalog_name": "catalog-legacy",
        },
        "catalog-at-tag": {
            "source": "https://example.test/catalog-tag.git",
            "revision": "a" * 40,
            "pinned": True,
            "catalog": {"name": "catalog-at-tag", "sha": "a" * 40, "pin": "b" * 40},
        },
    }
    metadata = plugins / ".install-metadata.json"
    metadata.write_text(json.dumps(installs), encoding="utf-8")
    rows = {
        name: {
            "name": name,
            "class": "catalog" if name.startswith("catalog-") else "git",
            "update_available": True,
            "latest": "b" * 40 if name.startswith("catalog-") else "2.0.0",
            "checked_install": {
                "source": install["source"],
                "revision": install["revision"],
                "pinned": install.get("pinned") is True,
            },
        }
        for name, install in installs.items()
    }
    rows["source-changed"]["checked_install"]["source"] = "https://example.test/plugins.git#old"
    rows["revision-changed"]["checked_install"]["revision"] = "a" * 40
    unverified = {"name": "unverified", "class": "git", "update_available": True, "latest": "2.0.0"}
    results = checks / "results.json"
    results.write_text(json.dumps([*rows.values(), unverified]), encoding="utf-8")

    collector = Collector(tmp_path, profile_name="coding")
    try:
        first = collector.collect()
        assert first.skills_memory.plugin_update_available_names == [
            "catalog-current",
            "catalog-legacy",
            "git-current",
            "git-retained",
        ]

        installs["git-current"]["revision"] = "b" * 40
        metadata.write_text(json.dumps(installs), encoding="utf-8")
        results.write_text("[", encoding="utf-8")
        second = collector.collect()
        assert "plugin_updates" in second.health.failed_sources
        assert second.skills_memory.plugin_update_available_names == [
            "catalog-current",
            "catalog-legacy",
            "git-retained",
        ]

        installs["git-retained"]["pinned"] = True
        metadata.write_text(json.dumps(installs), encoding="utf-8")
        assert collector.collect().skills_memory.plugin_update_available_names == [
            "catalog-current",
            "catalog-legacy",
        ]
    finally:
        collector.close()


def test_profile_cadence_cannot_use_root_install_through_symlink(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    install = {"source": "https://example.test/plugin", "revision": "a" * 40, "pinned": False}
    (plugins / ".install-metadata.json").write_text(json.dumps({"demo": install}), encoding="utf-8")
    profile = tmp_path / "profiles" / "coding"
    checks = profile / "plugin-update-checks"
    checks.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}", encoding="utf-8")
    (profile / "plugins").symlink_to(plugins, target_is_directory=True)
    result = {"name": "demo", "class": "git", "update_available": True, "checked_install": install}
    (checks / "results.json").write_text(json.dumps([result]), encoding="utf-8")

    collector = Collector(tmp_path, profile_name="coding")
    try:
        assert collector.collect().skills_memory.plugin_update_available_names == []
    finally:
        collector.close()


def test_process_markers_compare_owner_birth_and_include_claimed_exits(tmp_path: Path) -> None:
    markers = tmp_path / "telemetry" / "shared_metrics" / "process_markers"
    markers.mkdir(parents=True)
    start_seconds = 1_790_000_000
    fixtures = {
        "cli-1001.json": (1001, "running"),
        "cli-1002.json": (1002, "running"),
        "cli-1003.json": (1003, "running"),
        "cli-1004.json.9999.reporting": (1004, "running"),
        "cli-1005.json.9999.reporting": (1005, "crash"),
        "cli-1006.json": (1006, "watchdog"),
        "cli-1007.json.other.reporting": (1007, "crash"),
        "cli-1008.json.9999.reporting": (1008, "clean"),
    }
    for name, (pid, state) in fixtures.items():
        (markers / name).write_text(
            json.dumps({"state": state, "pid": pid, "start_time": start_seconds * 100}),
            encoding="utf-8",
        )
    (markers / "cli-1009.json").write_text('{"state": "running", "pid": 1009}', encoding="utf-8")
    original = {path.name: path.read_bytes() for path in markers.iterdir()}
    batches = []

    def observe(pids: Sequence[int]) -> dict[int, float]:
        batches.append(set(pids))
        return {1001: start_seconds, 1002: start_seconds + 30}

    collector = Collector(
        tmp_path,
        pid_exists=lambda pid: pid in {1001, 1002, 1004, 1009, 9999},
        process_start_times=observe,
    )
    try:
        first = collector.collect()
        assert first.operations.process_marker_running == 2
        assert first.operations.process_marker_killed == 3
        assert first.operations.process_marker_crash == 1
        assert first.operations.process_marker_watchdog == 1
        assert "process_markers" not in first.health.failed_sources
        assert batches == [{1001, 1002}]
        assert {path.name: path.read_bytes() for path in markers.iterdir()} == original

        (markers / "cli-1001.json").write_text("{", encoding="utf-8")
        stale = collector.collect()
        assert stale.operations.process_marker_running == 2
        assert stale.operations.process_marker_killed == 3
        assert "process_markers" in stale.health.failed_sources

        (markers / "cli-1001.json").write_text(original["cli-1001.json"].decode(), encoding="utf-8")
        (markers / "cli-1004.json.9999.reporting").unlink()
        recovered = collector.collect()
        assert recovered.operations.process_marker_running == 2
        assert recovered.operations.process_marker_killed == 2
        assert "process_markers" not in recovered.health.failed_sources
    finally:
        collector.close()
