from __future__ import annotations

import json
import os
from pathlib import Path
from typing import BinaryIO

import pytest

from hermesd.collect import local_runtime
from hermesd.collector import Collector
from hermesd.models import WorkerIdentity

_NOW = 1_800_000_000.0


@pytest.fixture
def runtime_file_opens(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    opened: list[Path] = []
    open_file = local_runtime._open_regular_file

    def observe_open(path: Path) -> BinaryIO:
        opened.append(path)
        return open_file(path)

    monkeypatch.setattr(local_runtime, "_open_regular_file", observe_open)
    return opened


def test_unchanged_router_reuses_safe_fields_but_rechecks_process_birth(
    hermes_home: Path, runtime_file_opens: list[Path]
) -> None:
    router = hermes_home / "runtimes" / "llamacpp" / "server.json"
    router.parent.mkdir(parents=True)
    router.write_text(
        json.dumps(
            {
                "pid": 1456,
                "create_time": _NOW - 20,
                "base_url": "http://127.0.0.1:18434/v1?token=private-router-token",
                "api_key": "private-router-key",
            }
        )
    )
    observed_birth = _NOW - 20
    collector = Collector(
        hermes_home,
        clock=lambda: _NOW,
        pid_exists=lambda pid: pid == 1456,
        process_start_times=lambda pids: dict.fromkeys(pids, observed_birth),
    )
    try:
        first = collector.collect()
        assert first.operations.local_runtime.server_identity is WorkerIdentity.LIVE
        assert first.operations.local_runtime.server_port == 18434

        observed_birth = _NOW - 8
        refreshed = collector.collect()
        assert not refreshed.operations.local_runtime.server_running
        assert refreshed.operations.local_runtime.server_pid == 1456
        assert refreshed.operations.local_runtime.server_identity is WorkerIdentity.REUSED
        assert "private-router" not in refreshed.model_dump_json()
        assert "private-router" not in repr(collector._derived_file_cache)
        assert runtime_file_opens.count(router) == 1
    finally:
        collector.close()


def test_paste_expiration_ticks_and_atomic_rotation_refreshes_the_projection(
    hermes_home: Path, runtime_file_opens: list[Path]
) -> None:
    journal = hermes_home / "profiles" / "coding" / "pastes" / "pending.json"
    journal.parent.mkdir(parents=True)
    journal.write_text(
        json.dumps([{"url": "https://example.test/private-paste", "expire_at": _NOW + 20}])
    )
    now = _NOW
    collector = Collector(hermes_home, profile_name="coding", clock=lambda: now)
    try:
        first = collector.collect().operations.package_manager
        assert first.pastes_pending_count == 1
        assert first.pastes_expired_pending_count == 0

        now = _NOW + 20
        warm = collector.collect()
        assert warm.operations.package_manager.pastes_expired_pending_count == 1
        assert "private-paste" not in warm.model_dump_json()
        assert "private-paste" not in repr(collector._derived_file_cache)
        assert runtime_file_opens.count(journal) == 1

        replacement = journal.with_suffix(".new")
        replacement.write_text(journal.read_text().replace(str(_NOW + 20), str(_NOW + 30)))
        original = journal.stat()
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert replacement.stat().st_size == original.st_size
        replacement.replace(journal)

        updated = collector.collect().operations.package_manager
        assert updated.pastes_pending_count == 1
        assert updated.pastes_expired_pending_count == 0
        assert runtime_file_opens.count(journal) == 2

        journal.unlink()
        removed = collector.collect()
        assert removed.operations.package_manager.pastes_pending_count == 0
        assert "pending_pastes" not in removed.health.failed_sources
    finally:
        collector.close()
