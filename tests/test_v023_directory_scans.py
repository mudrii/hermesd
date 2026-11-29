from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from hermesd.collector import Collector


def test_idle_tasks_count_only_regular_state_and_skip_warm_rescans(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idle = hermes_home / "plugin-data" / "digest" / "idle-tasks"
    idle.mkdir(parents=True)
    (idle / "digest.json").write_text('{"private":"idle-state-canary"}')
    (idle / ".digest.lock").touch()
    (idle / ".temporary.json").touch()
    (idle / "unrelated.txt").touch()
    (idle / "directory.json").mkdir()
    (idle / "linked.json").symlink_to(idle / "digest.json")
    original = os.scandir
    scans = 0

    def observe(path: Any = "."):
        nonlocal scans
        if path == idle or path == str(idle):
            scans += 1
        return original(path)

    monkeypatch.setattr(os, "scandir", observe)
    collector = Collector(hermes_home)
    try:
        state = collector.collect()
        assert state.skills_memory.plugin_idle_task_count == 1
        assert "idle-state-canary" not in state.model_dump_json()
        before = scans
        assert collector.collect().skills_memory.plugin_idle_task_count == 1
        assert scans == before

        (idle / "second.json").write_text("{}")
        assert collector.collect().skills_memory.plugin_idle_task_count == 2
        assert scans == before + 1
        (idle / "second.json").unlink()
        assert collector.collect().skills_memory.plugin_idle_task_count == 1

        original_time = idle.stat().st_mtime_ns
        idle.rename(idle.with_name("parked-idle"))
        idle.mkdir()
        (idle / "new-first.json").touch()
        (idle / "new-second.json").touch()
        os.utime(idle, ns=(original_time, original_time))
        assert collector.collect().skills_memory.plugin_idle_task_count == 2
    finally:
        collector.close()


def test_default_plugin_results_ignore_unrelated_prefix_and_nonregular_matches(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = hermes_home / "cache"
    cache.mkdir()
    for index in range(205):
        (cache / f"000-unrelated-{index:04d}").touch()
    result = cache / "default-plugins.result-valid.json"
    result.write_text(json.dumps({"run_id": "valid", "owed": ["reviewed-plugin"]}))
    os.utime(result, (1_800_000_000, 1_800_000_000))
    corrupt = cache / "default-plugins.result-torn.json"
    corrupt.write_text("{")
    os.utime(corrupt, (1_800_000_500, 1_800_000_500))
    directory = cache / "default-plugins.result-directory.json"
    directory.mkdir()
    os.utime(directory, (1_800_001_000, 1_800_001_000))
    external = hermes_home.parent / "outside.json"
    external.write_text(json.dumps({"owed": ["outside-plugin"]}))
    (cache / "default-plugins.result-link.json").symlink_to(external)
    original = os.scandir

    @contextmanager
    def sorted_cache(path: Any = ".") -> Iterator[Iterator[os.DirEntry[str]]]:
        with original(path) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name)) if path == cache else entries

    monkeypatch.setattr(os, "scandir", sorted_cache)
    collector = Collector(hermes_home)
    try:
        assert collector.collect().skills_memory.default_plugins_owed == ["reviewed-plugin"]
        latest = cache / "default-plugins.result-latest.json"
        latest.write_text(json.dumps({"run_id": "latest", "owed": []}))
        os.utime(latest, (1_800_002_000, 1_800_002_000))
        assert collector.collect().skills_memory.default_plugins_owed == []
    finally:
        collector.close()


def test_skills_and_memory_share_one_listing_per_refresh(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memories = hermes_home / "memories"
    memories.mkdir(exist_ok=True)
    (memories / "MEMORY.md").write_text("One known fact")
    (memories / "MEMORY.md.bak.1").write_text("Old version")
    (memories / ".note").touch()
    (memories / "worker.lock").touch()
    original = os.scandir
    scans = 0

    def observe(path: Any = "."):
        nonlocal scans
        if path == memories or path == str(memories):
            scans += 1
        return original(path)

    monkeypatch.setattr(os, "scandir", observe)
    collector = Collector(hermes_home)
    try:
        state = collector.collect()
        assert state.skills_memory.memory_file_count == state.memory.memory_file_count == 1
        assert state.memory.drift_backup_files == ["MEMORY.md.bak.1"]
        assert scans == 1

        (memories / "USER.md").write_text("A preference")
        state = collector.collect()
        assert state.skills_memory.memory_file_count == state.memory.memory_file_count == 2
        assert state.memory.memory_files == ["MEMORY.md", "USER.md"]
        assert scans == 2
    finally:
        collector.close()
