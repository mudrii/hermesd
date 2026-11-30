from __future__ import annotations

import hashlib
import json
import subprocess
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermesd import collector as collector_module
from hermesd.collect import system as system_collect
from hermesd.collect.system import _read_confined_git
from hermesd.collector import Collector
from hermesd.panels.gateway import render_gateway
from hermesd.theme import Theme
from tests.conftest import render_to_str

_NOW = 1_800_000_000.0
_PID = 23456
_START = _NOW - 300
_COMMIT = "a" * 40


def _write_json(path: Path, **data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_aliased_home_matches_canonical_gateway_and_source_check(tmp_path: Path) -> None:
    home = tmp_path / "canonical"
    install = home / "hermes-agent"
    alias = tmp_path / "monitor-home"
    install.mkdir(parents=True)
    alias.symlink_to(home, target_is_directory=True)
    canonical_home, canonical_install = home.resolve(), install.resolve()
    _write_json(
        home / "gateway_state.json",
        gateway_state="running",
        pid=_PID,
        hermes_home=str(canonical_home),
        served_profiles=["default"],
    )
    _write_json(install / "install-stamp.json", displayVersion="0.23.4", commit=_COMMIT)
    install_id = hashlib.sha256(str(canonical_install).encode()).hexdigest()[:16]
    _write_json(
        home / "source-checks" / f"{install_id}.json",
        identity={"root": str(canonical_install), "home": str(canonical_home), "head": _COMMIT},
        ts=_NOW,
        status={"supported": True, "behind": 2, "updateAvailable": True},
    )

    with closing(
        Collector(alias, pid_exists=lambda pid: pid == _PID, clock=lambda: _NOW)
    ) as collector:
        snapshot = collector.collect()

    assert snapshot.gateway.running
    assert snapshot.gateway.served_profiles_recorded
    assert snapshot.update_available
    assert snapshot.version_behind == 2


def test_legacy_gateway_pid_does_not_reclaim_invalidated_state(hermes_home: Path) -> None:
    alive = False
    runtime = hermes_home / "gateway_state.json"
    _write_json(runtime, pid=_PID, gateway_state="running", active_agents=3)
    with closing(Collector(hermes_home, pid_exists=lambda _pid: alive)) as collector:
        assert not collector.collect().gateway.running
        alive = True
        state = collector.collect().gateway
        assert not state.running
        assert not state.busy

        _write_json(runtime, pid=_PID, gateway_state="running", active_agents=42)
        assert collector.collect().gateway.running


def test_installed_version_keeps_valid_stamp_when_git_is_unavailable(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = hermes_home / "hermes-agent"
    (install / ".git").mkdir(parents=True)
    _write_json(
        install / "install-stamp.json", displayVersion="0.23.5", commit=_COMMIT, source="git"
    )
    (install / "pyproject.toml").write_text('[project]\nversion = "0.23.4"\n', encoding="utf-8")

    with closing(Collector(hermes_home)) as collector:
        monkeypatch.setattr(collector, "_read_installed_git_version", lambda _install: ("", ""))
        assert collector.collect().gateway.hermes_version == "0.23.5"


def test_installed_git_version_survives_a_timed_out_tag_scan_for_the_same_commit(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow ``git for-each-ref`` (busy repo, thousands of packs) yields only the
    commit. For the commit already resolved to a release, the header must keep
    that release name instead of flipping to ``git.<sha>`` until the retry."""
    install = hermes_home / "hermes-agent"
    git_dir = install / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text(f"{_COMMIT}\n", encoding="utf-8")
    other = "b" * 40
    probes = iter(
        [
            ("0.23.5+2", _COMMIT),
            ("", _COMMIT),
            ("", other),
            ("0.23.6", _COMMIT),
            ("0.24.0", other),
            ("", other),
        ]
    )
    monkeypatch.setattr(
        collector_module,
        "_read_installed_git_identity",
        lambda *_args, **_kwargs: next(probes),
    )
    now = [_NOW]
    with closing(Collector(hermes_home, clock=lambda: now[0])) as collector:
        assert collector.collect().gateway.hermes_version == "0.23.5+2"
        # A fetch rewrites packed-refs: the signature changes and git re-runs,
        # but the tag scan times out and only the unchanged commit comes back.
        (git_dir / "packed-refs").write_text("# pack-refs\n", encoding="utf-8")
        assert collector.collect().gateway.hermes_version == "0.23.5+2"
        # A different commit has no resolved release to fall back to.
        now[0] += 60
        assert collector.collect().gateway.hermes_version == f"git.{other[:8]}"
        # Once the scan succeeds again the fresh release name wins.
        now[0] += 60
        assert collector.collect().gateway.hermes_version == "0.23.6"
        # The retained name follows the newest resolved commit, not the first.
        (git_dir / "packed-refs").write_text("# pack-refs with: peeled\n", encoding="utf-8")
        assert collector.collect().gateway.hermes_version == "0.24.0"
        (git_dir / "packed-refs").write_text("# pack-refs with: peeled sorted\n", encoding="utf-8")
        assert collector.collect().gateway.hermes_version == "0.24.0"


def test_installed_git_checks_metadata_before_starting_git(
    hermes_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = hermes_home / "hermes-agent"
    git_dir = install / ".git"
    git_dir.mkdir(parents=True)
    harmless_text = tmp_path / "unrelated-metadata.txt"
    harmless_text.write_text("fixture\n", encoding="utf-8")
    (git_dir / "HEAD").symlink_to(harmless_text)
    (install / "pyproject.toml").write_text('[project]\nversion = "0.23.4"\n', encoding="utf-8")
    original_run = subprocess.run
    calls = []

    def observe(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "--git-dir" in args:
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, _COMMIT, "")
        return original_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", observe)
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().gateway.hermes_version == "0.23.4"
    assert calls == []


@pytest.mark.parametrize(
    "entry",
    ["include", "conditional include", "loose object directory", "packed object"],
)
def test_cold_git_read_rejects_redirected_config_and_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    git_dir = tmp_path / "checkout.git"
    git_dir.mkdir()
    if entry == "include":
        (git_dir / "config").write_text("[include]\n  path = extra.cfg\n", encoding="utf-8")
    elif entry == "conditional include":
        (git_dir / "config.worktree").write_text(
            '[includeIf "onbranch:main"]\n  path = extra.cfg\n', encoding="utf-8"
        )
    elif entry == "loose object directory":
        sample = tmp_path / "sample-directory"
        sample.mkdir()
        (git_dir / "objects").mkdir()
        (git_dir / "objects" / "ab").symlink_to(sample, target_is_directory=True)
    else:
        sample = tmp_path / "sample.txt"
        sample.write_text("fixture data\n", encoding="utf-8")
        (git_dir / "objects" / "pack").mkdir(parents=True)
        (git_dir / "objects" / "pack" / "fixture.pack").symlink_to(sample)
    calls = []

    def observe(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "fixture metadata", "")

    monkeypatch.setattr(subprocess, "run", observe)
    with pytest.raises(OSError, match="Refusing to inspect"):
        _read_confined_git(git_dir, "describe", "HEAD")
    assert calls == []


@pytest.mark.parametrize("filename", ["config", "config.worktree"])
def test_cold_git_read_rejects_unsupported_section_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    git_dir = tmp_path / "checkout.git"
    git_dir.mkdir()
    (git_dir / filename).write_bytes(b"[core] [user]\n  name = Fixture\n")

    def unexpected_git(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Git must not run with unsupported repository config syntax")

    monkeypatch.setattr(subprocess, "run", unexpected_git)
    with pytest.raises(OSError, match="Refusing to inspect"):
        _read_confined_git(git_dir, "describe", "HEAD")


def test_cold_git_read_accepts_standard_config_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = tmp_path / "checkout.git"
    git_dir.mkdir()
    (git_dir / "config").write_bytes(
        b"\xef\xbb\xbf[core] # Local settings\r\n"
        b"  repositoryformatversion = 0\r\n"
        rb'[remote "mirror]\"name"]'
        b"\r\n"
        b'  url = "fixtures/[include]"\r\n'
        b"[branch.main]\r\n"
        b"  remote = origin\r\n"
    )

    def git_metadata(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, "fixture metadata", "")

    monkeypatch.setattr(subprocess, "run", git_metadata)
    assert _read_confined_git(git_dir, "describe", "HEAD") == "fixture metadata"


def test_linked_checkout_applies_confinement_to_common_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path.resolve()
    common_dir = home / "checkout.git"
    private_dir = common_dir / "worktrees" / "fixture"
    private_dir.mkdir(parents=True)
    marker = home / "agent" / ".git"
    marker.parent.mkdir()
    marker.write_text(f"gitdir: {private_dir}\n", encoding="utf-8")
    (private_dir / "gitdir").write_text(f"{marker}\n", encoding="utf-8")
    (private_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (private_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    assert system_collect._linked_git_checkout(marker, home) == (common_dir, "refs/heads/main")

    safe_child_path = system_collect._safe_child_path
    monkeypatch.setattr(
        system_collect,
        "_safe_child_path",
        lambda path, root: path != common_dir and safe_child_path(path, root),
    )
    assert system_collect._linked_git_checkout(marker, home) is None


@pytest.mark.parametrize(
    "pid_namespace", ["17", None, "18"], ids=["stopped", "missing", "previous"]
)
def test_stopped_gateway_marks_a_previous_boot_drain_stale(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    pid_namespace: str | None,
) -> None:
    monkeypatch.setattr(collector_module, "_local_pid_namespace", lambda: "17")
    monkeypatch.setattr(collector_module, "_current_instantiation_epoch", lambda: "boot:new")
    if pid_namespace is not None:
        _write_json(
            hermes_home / "gateway_state.json", gateway_state="stopped", pidns=pid_namespace
        )
    _write_json(
        hermes_home / ".drain_request.json",
        requested_at=datetime.fromtimestamp(_NOW - 5, tz=UTC).isoformat(),
        epoch="boot:old",
    )
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        gateway = collector.collect().gateway
    assert not gateway.running
    assert not gateway.drain_active
    assert gateway.drain_stale


def test_legacy_rendezvous_predating_boot_is_not_the_launch_home(
    hermes_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coding = hermes_home / "profiles" / "coding"
    rendezvous = tmp_path / "host-gateway.json"
    _write_json(coding / "gateway_state.json", gateway_state="running", pid=_PID)
    _write_json(
        rendezvous,
        role="gateway",
        protocolVersion=1,
        pid=_PID,
        home=str(coding.resolve()),
        startTime=int(_START * 100),
        createTime=_START,
    )
    monkeypatch.setattr(collector_module, "_proc_boot_epoch", lambda: _NOW - 60, raising=False)
    with closing(
        Collector(
            hermes_home,
            host_rendezvous_path=rendezvous,
            pid_exists=lambda pid: pid == _PID,
            process_start_times=lambda _pids: {_PID: _START},
        )
    ) as collector:
        assert collector.collect().gateway.gateway_launch_profile == ""


@pytest.mark.parametrize(
    ("previous_behind", "current_behind", "expected_banner"),
    [
        (0, -1, "update available → v0.23.5"),
        (2, 0, "up to date"),
    ],
)
def test_fresh_version_evidence_reaches_gateway_after_runtime_read_failure(
    hermes_home: Path, previous_behind: int, current_behind: int, expected_banner: str
) -> None:
    runtime = hermes_home / "gateway_state.json"
    cache = hermes_home / ".update_check"
    install = hermes_home / "hermes-agent"
    install.mkdir()
    (install / "pyproject.toml").write_text('[project]\nversion = "0.23.4"\n', encoding="utf-8")
    _write_json(runtime, gateway_state="stopped")
    _write_json(
        cache,
        ts=time.time(),
        behind=previous_behind,
        channel="previous",
        sourceVersion="0.23.4",
    )

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().version_behind == previous_behind
        runtime.write_text("{", encoding="utf-8")
        _write_json(
            cache,
            ts=time.time(),
            behind=current_behind,
            updateAvailable=current_behind == -1,
            channel="stable",
            sourceVersion="0.23.5",
        )
        snapshot = collector.collect()

    assert "gateway" in snapshot.health.failed_sources
    assert "version_check" not in snapshot.health.failed_sources
    assert snapshot.gateway.state == "stopped"
    assert snapshot.version_behind == 0
    assert snapshot.update_available is (current_behind == -1)
    assert snapshot.gateway.updates_behind == snapshot.version_behind
    assert snapshot.gateway.update_available is snapshot.update_available
    assert snapshot.gateway.update_channel == "stable"
    assert snapshot.gateway.update_source_version == "0.23.5"
    detail = render_to_str(render_gateway(snapshot, Theme(), detail=True), width=145, no_color=True)
    assert expected_banner in detail


def test_relay_discloses_truncated_mirrored_profiles_without_urls(hermes_home: Path) -> None:
    profiles = [f"profile-{index}" for index in range(18)]
    _write_json(
        hermes_home / "gateway_state.json",
        gateway_state="running",
        pid=_PID,
        served_profiles=["default", *profiles],
        platforms={"relay": {"state": "disconnected"}},
    )
    with closing(Collector(hermes_home, pid_exists=lambda pid: pid == _PID)) as collector:
        gateway = collector.collect().gateway
    relay = gateway.platforms[0]
    assert relay.mirrored_profiles == profiles[:16]
    assert relay.mirror_urls == {}
    assert relay.mirror_urls_truncated
