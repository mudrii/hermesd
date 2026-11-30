from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermesd.collector import Collector
from hermesd.panels.gateway import render_gateway
from hermesd.theme import Theme
from tests.conftest import render_to_str

_NOW = 1_800_000_000.0
_PID = 23456
_START = _NOW - 180


def _json(path: Path, **data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_gateway_reads_api_server_daily_metrics(hermes_home: Path) -> None:
    _json(
        hermes_home / "gateway_state.json",
        gateway_state="running",
        platforms={
            "api_server": {
                "state": "connected",
                "metrics": {
                    "active_runs": 2,
                    "stored_runs": 7,
                    "metrics_today": {
                        "day": "2027-01-15",
                        "requests": 12,
                        "messages": 34,
                        "tokens": 560,
                        "latency_p95_ms": 18.25,
                    },
                },
            }
        },
    )

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        state = collector.collect()

    gw = state.gateway
    assert gw.api_requests_total == 12
    assert gw.api_p95_ms == 18.25
    assert gw.api_metrics_day == "2027-01-15"
    assert gw.api_messages_today == 34 and gw.api_tokens_today == 560
    assert gw.api_active_runs == 2 and gw.api_stored_runs == 7
    rendered = render_to_str(render_gateway(state, Theme(), detail=True), width=160)
    assert "12 req" in rendered and "0 err" not in rendered


def test_stopped_gateway_keeps_installed_version_and_matching_update(hermes_home: Path) -> None:
    installed = hermes_home / "hermes-agent"
    installed.mkdir()
    (installed / "pyproject.toml").write_text('[project]\nversion = "0.0.0"\n', encoding="utf-8")
    _json(
        installed / "install-stamp.json",
        commit="a" * 40,
        displayVersion="0.23.4+2",
        baseVersion="0.23.4",
        updateMechanism="self",
    )
    _json(
        hermes_home / "source-checks" / "matching.json",
        identity={
            "root": str(installed.resolve()),
            "home": str(hermes_home.resolve()),
            "head": "a" * 40,
        },
        ts=_NOW,
        status={
            "supported": True,
            "behind": -1,
            "updateAvailable": True,
            "sourceVersion": "0.23.5",
        },
    )
    _json(
        hermes_home / "source-checks" / "other.json",
        identity={"root": str(hermes_home / "other"), "home": str(hermes_home.resolve())},
        status={"behind": 80, "updateAvailable": True, "sourceVersion": "9.0.0"},
    )
    _json(
        hermes_home / "source-checks" / "previous-head.json",
        identity={"root": str(installed.resolve()), "head": "b" * 40},
        status={"behind": 100, "updateAvailable": True, "sourceVersion": "8.0.0"},
    )
    (hermes_home / "source-checks" / "corrupt.json").write_text("{", encoding="utf-8")
    (hermes_home / ".hermes-update-in-progress").write_text(str(_PID), encoding="utf-8")

    with closing(
        Collector(hermes_home, pid_exists=lambda pid: pid == _PID, clock=lambda: _NOW)
    ) as collector:
        state = collector.collect()
    assert not state.gateway.running
    assert state.gateway.hermes_version == "0.23.4+2"
    assert state.gateway.update_source_version == "0.23.5"
    assert state.version_behind == 0
    assert state.update_available
    assert state.gateway.update_in_progress


@pytest.mark.parametrize(("error", "ttl"), [("", 24 * 3600), ("offline", 3600)])
def test_source_check_expires_with_clock_even_when_file_does_not_change(
    hermes_home: Path, error: str, ttl: int
) -> None:
    installed = hermes_home / "hermes-agent"
    commit = "a" * 40
    _json(installed / "install-stamp.json", commit=commit, displayVersion="0.23.4")
    _json(
        hermes_home / "source-checks" / "matching.json",
        identity={
            "root": str(installed.resolve()),
            "home": str(hermes_home.resolve()),
            "head": commit,
        },
        ts=_NOW,
        status={"supported": True, "behind": 2, "updateAvailable": True, "error": error},
    )
    # Expired modern evidence must not revive a leftover from the legacy reader.
    _json(hermes_home / ".update_check", behind=5)

    now = _NOW + ttl - 1
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        fresh = collector.collect()
        assert fresh.update_available is (not error)
        assert fresh.gateway.update_check_status == ("unavailable" if error else "current")
        now = _NOW + ttl
        expired = collector.collect()

    assert not expired.update_available
    assert expired.version_behind == 0
    assert expired.gateway.update_check_status == "stale"
    for detail in (False, True):
        rendered = render_to_str(render_gateway(expired, Theme(), detail=detail), width=160)
        assert "update check stale" in rendered
        assert "up to date" not in rendered


@pytest.mark.parametrize("timestamp", [None, True, _NOW + 1, float("inf")])
def test_invalid_source_check_timestamp_does_not_show_an_update(
    hermes_home: Path, timestamp: object
) -> None:
    installed = hermes_home / "hermes-agent"
    commit = "a" * 40
    _json(installed / "install-stamp.json", commit=commit, displayVersion="0.23.4")
    _json(
        hermes_home / "source-checks" / "matching.json",
        identity={
            "root": str(installed.resolve()),
            "home": str(hermes_home.resolve()),
            "head": commit,
        },
        ts=timestamp,
        status={"supported": True, "behind": 2, "updateAvailable": True},
    )

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        state = collector.collect()

    assert not state.update_available
    assert state.gateway.update_check_status == "unavailable"
    rendered = render_to_str(render_gateway(state, Theme(), detail=True), width=160)
    assert "update check unavailable" in rendered
    assert "up to date" not in rendered


_LEGACY_HEAD = "a" * 40


@pytest.mark.parametrize(
    ("record", "status", "behind", "banner"),
    [
        ({"ts": _NOW - 60, "behind": 3}, "current", 3, "3 commits behind"),
        (
            {"ts": _NOW - 60, "behind": 3, "error": "network unreachable"},
            "unavailable",
            0,
            "update check unavailable",
        ),
        ({"ts": _NOW - 60, "behind": 0, "head": _LEGACY_HEAD}, "current", 0, "up to date"),
        ({"ts": _NOW - 60, "behind": 3, "head": "b" * 40}, "stale", 0, "update check stale"),
        ({"ts": _NOW - 24 * 3600, "behind": 3}, "stale", 0, "update check stale"),
        ({"ts": _NOW - 400 * 86400, "behind": 0}, "stale", 0, "update check stale"),
        ({"ts": _NOW - 60, "behind": None}, "unavailable", 0, "update check unavailable"),
        ({"ts": _NOW - 3600, "behind": None}, "stale", 0, "update check stale"),
        ({"behind": 3}, "unavailable", 0, "update check unavailable"),
        ({"ts": _NOW + 60, "behind": 3}, "unavailable", 0, "update check unavailable"),
        ({"ts": float("nan"), "behind": 3}, "unavailable", 0, "update check unavailable"),
        ({"ts": "1800000000", "behind": 3}, "unavailable", 0, "update check unavailable"),
        ({"ts": 10**400, "behind": 3}, "unavailable", 0, "update check unavailable"),
        ({"ts": True, "behind": 3}, "unavailable", 0, "update check unavailable"),
        ({"ts": -1, "behind": 3}, "unavailable", 0, "update check unavailable"),
    ],
)
def test_legacy_update_check_requires_current_matching_evidence(
    hermes_home: Path, record: dict[str, object], status: str, behind: int, banner: str
) -> None:
    """The legacy reader's own validity rules gate the pre-v0.23 cache file."""
    installed = hermes_home / "hermes-agent"
    _json(installed / "install-stamp.json", commit=_LEGACY_HEAD, displayVersion="0.23.4")
    _json(hermes_home / ".update_check", **record)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        state = collector.collect()

    assert not {"gateway", "version_check"} & set(state.health.failed_sources)
    assert state.gateway.update_check_status == status
    assert state.version_behind == behind
    assert state.update_available is (behind > 0)
    rendered = render_to_str(render_gateway(state, Theme(), detail=True), width=160)
    assert banner in rendered
    if status != "current":
        assert "up to date" not in rendered
        assert "behind" not in rendered


def test_superseded_source_check_does_not_revive_legacy_update_check(
    hermes_home: Path,
) -> None:
    """A modern record for an older head is stale evidence, not missing evidence."""
    installed = hermes_home / "hermes-agent"
    _json(installed / "install-stamp.json", commit=_LEGACY_HEAD, displayVersion="0.23.5")
    _json(
        hermes_home / "source-checks" / "previous.json",
        identity={
            "root": str(installed.resolve()),
            "home": str(hermes_home.resolve()),
            "head": "b" * 40,
        },
        ts=_NOW - 60,
        status={"supported": True, "behind": 4, "updateAvailable": True},
    )
    _json(hermes_home / ".update_check", ts=_NOW - 60, behind=0)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        state = collector.collect()

    assert state.gateway.update_check_status == "stale"
    assert not state.update_available
    rendered = render_to_str(render_gateway(state, Theme(), detail=True), width=160)
    assert "update check stale" in rendered
    assert "up to date" not in rendered


@pytest.mark.parametrize(
    ("profile_head", "profile_age", "root_age", "expected"),
    [
        ("b" * 40, 60, 60, "current"),
        (_LEGACY_HEAD, 24 * 3600, 60, "current"),
        ("b" * 40, 60, 24 * 3600, "stale"),
        (None, 0, 60, "current"),
    ],
    ids=["superseded-profile", "expired-profile", "both-unusable", "profile-absent"],
)
def test_launch_home_source_check_yields_to_current_root_evidence(
    hermes_home: Path,
    profile_head: str | None,
    profile_age: int,
    root_age: int,
    expected: str,
) -> None:
    """Current root evidence for the same install outranks unusable profile evidence."""
    installed = hermes_home / "hermes-agent"
    installed.mkdir()
    root_id = str(installed.resolve())
    install_id = hashlib.sha256(root_id.encode()).hexdigest()[:16]
    profile = hermes_home / "profiles" / "coding"
    profile.mkdir(parents=True)
    if profile_head is not None:
        _json(
            profile / "source-checks" / f"{install_id}.json",
            identity={"root": root_id, "home": str(profile.resolve()), "head": profile_head},
            ts=_NOW - profile_age,
            status={"supported": True, "behind": 4, "updateAvailable": True},
        )
    _json(
        hermes_home / "source-checks" / f"{install_id}.json",
        identity={"root": root_id, "home": str(hermes_home.resolve()), "head": _LEGACY_HEAD},
        ts=_NOW - root_age,
        status={"supported": True, "behind": 2, "updateAvailable": True},
    )

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        info = collector._read_source_check_info(
            launch_home=profile.resolve(), installed_commit=_LEGACY_HEAD
        )

    assert info["update_check_status"] == expected
    assert info["updates_behind"] == (2 if expected == "current" else 0)


def test_expired_root_evidence_does_not_let_a_legacy_file_win_for_a_profile_launch(
    hermes_home: Path,
) -> None:
    """No profile record plus an expired root record is stale evidence; the
    leftover legacy file must not turn that into a current badge."""
    installed = hermes_home / "hermes-agent"
    installed.mkdir()
    root_id = str(installed.resolve())
    install_id = hashlib.sha256(root_id.encode()).hexdigest()[:16]
    profile = hermes_home / "profiles" / "coding"
    profile.mkdir(parents=True)
    _json(
        hermes_home / "source-checks" / f"{install_id}.json",
        identity={"root": root_id, "home": str(hermes_home.resolve()), "head": _LEGACY_HEAD},
        ts=_NOW - 24 * 3600,
        status={"supported": True, "behind": 2, "updateAvailable": True},
    )
    _json(hermes_home / ".update_check", ts=_NOW - 60, behind=0, head=_LEGACY_HEAD)

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        info = collector._read_source_check_info(
            launch_home=profile.resolve(), installed_commit=_LEGACY_HEAD
        )

    assert (info["update_check_status"], info["updates_behind"]) == ("stale", 0)


def test_failed_launch_home_check_yields_to_current_root_evidence(hermes_home: Path) -> None:
    """A recent failed profile check proves nothing about the install; an
    in-window successful root check for the same install and HEAD still does."""
    installed = hermes_home / "hermes-agent"
    installed.mkdir()
    root_id = str(installed.resolve())
    install_id = hashlib.sha256(root_id.encode()).hexdigest()[:16]
    profile = hermes_home / "profiles" / "coding"
    profile.mkdir(parents=True)
    _json(
        profile / "source-checks" / f"{install_id}.json",
        identity={"root": root_id, "home": str(profile.resolve()), "head": _LEGACY_HEAD},
        ts=_NOW - 300,
        status={"supported": True, "error": "network unreachable"},
    )
    root_check = hermes_home / "source-checks" / f"{install_id}.json"
    _json(
        root_check,
        identity={"root": root_id, "home": str(hermes_home.resolve()), "head": _LEGACY_HEAD},
        ts=_NOW - 20 * 3600,
        status={"supported": True, "behind": 2, "updateAvailable": True},
    )

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        assert (
            collector._matching_source_check(profile.resolve(), installed, _LEGACY_HEAD)[0]
            == "unavailable"
        )
        info = collector._read_source_check_info(
            launch_home=profile.resolve(), installed_commit=_LEGACY_HEAD
        )
        assert (info["update_check_status"], info["updates_behind"]) == ("current", 2)

        root_check.unlink()
        info = collector._read_source_check_info(
            launch_home=profile.resolve(), installed_commit=_LEGACY_HEAD
        )
        assert info["update_check_status"] == "unavailable"


def test_source_check_prefers_fresh_alternative_to_expired_canonical_record(
    hermes_home: Path,
) -> None:
    installed = hermes_home / "hermes-agent"
    commit = "a" * 40
    _json(installed / "install-stamp.json", commit=commit, displayVersion="0.23.4")
    identity = {
        "root": str(installed.resolve()),
        "home": str(hermes_home.resolve()),
        "head": commit,
    }
    install_id = hashlib.sha256(identity["root"].encode()).hexdigest()[:16]
    _json(
        hermes_home / "source-checks" / f"{install_id}.json",
        identity=identity,
        ts=_NOW - 24 * 3600,
        status={"supported": True, "behind": 2, "updateAvailable": True},
    )
    _json(
        hermes_home / "source-checks" / "alternative.json",
        identity=identity,
        ts=_NOW - 30,
        status={"supported": True, "behind": 0, "updateAvailable": False},
    )

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        state = collector.collect()

    assert not state.update_available
    assert state.gateway.update_check_status == "current"
    assert "up to date" in render_to_str(render_gateway(state, Theme(), detail=True), width=160)


@pytest.mark.parametrize("nearer_tag", ["v2026.11.29", "v0.23.4", "v0.023.6"])
def test_unstamped_checkout_uses_highest_reachable_stable_tag(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, nearer_tag: str
) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("requires Git")
    installed = hermes_home / "hermes-agent"
    installed.mkdir()
    for args in (
        ("init", "--quiet"),
        (
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "Fixture",
        ),
        ("tag", "v0.23.5"),
        (
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            "Next",
        ),
    ):
        subprocess.run([git, *args], cwd=installed, check=True, capture_output=True)
    subprocess.run([git, "tag", nearer_tag], cwd=installed, check=True, capture_output=True)
    (installed / "pyproject.toml").write_text('[project]\nversion = "0.0.0"\n', encoding="utf-8")
    run = subprocess.run
    probes = 0
    now = _NOW

    def counted_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal probes
        if "--git-dir" in args and str(installed / ".git") in args:
            probes += 1
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counted_run)
    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        assert collector.collect().gateway.hermes_version == "0.23.5+1"
        first_probes = probes
        assert first_probes > 0
        now += 1
        assert collector.collect().gateway.hermes_version == "0.23.5+1"
        assert probes == first_probes
        subprocess.run(
            [
                git,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "Branch advanced",
            ],
            cwd=installed,
            check=True,
            capture_output=True,
        )
        assert collector.collect().gateway.hermes_version == "0.23.5+2"
        advanced_probes = probes
        assert advanced_probes > first_probes
        subprocess.run(
            [git, "checkout", "--quiet", "--detach", "HEAD~2"],
            cwd=installed,
            check=True,
            capture_output=True,
        )
        assert collector.collect().gateway.hermes_version == "0.23.5"
        detached_probes = probes
        assert detached_probes > advanced_probes
        now += 30
        assert collector.collect().gateway.hermes_version == "0.23.5"
        assert probes == detached_probes


def test_calver_only_checkout_uses_project_version_from_release(
    hermes_home: Path,
) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("requires Git")
    installed = hermes_home / "hermes-agent"
    installed.mkdir()
    project = installed / "pyproject.toml"

    def git_run(*args: str) -> None:
        subprocess.run(
            [
                git,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=installed,
            check=True,
            capture_output=True,
        )

    git_run("init", "--quiet")
    project.write_text('[project]\nversion = "0.21.6"\n')
    git_run("add", "pyproject.toml")
    git_run("commit", "--quiet", "-m", "Legacy release")
    git_run("tag", "v2026.7.20")
    project.write_text('[project]\nversion = "0.0.0"\n')
    git_run("commit", "--quiet", "-am", "Switch version writer")

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().gateway.hermes_version == "0.21.6+1"


@pytest.mark.parametrize("confined", [True, False], ids=["confined", "outside-home"])
def test_linked_checkout_requires_local_head_before_accepting_source_check(
    hermes_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confined: bool
) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("requires Git")
    main = (hermes_home if confined else tmp_path) / "main-checkout"
    main.mkdir()
    install = hermes_home / "hermes-agent"

    def git_run(cwd: Path, *args: str) -> str:
        return subprocess.run(
            [
                git,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git_run(main, "init", "--quiet")
    git_run(main, "commit", "--quiet", "--allow-empty", "-m", "Release")
    git_run(main, "tag", "v0.23.5")
    git_run(main, "worktree", "add", "--quiet", "-b", "fixture-linked", str(install))
    release = git_run(install, "rev-parse", "HEAD")
    wrong_head = "c" * 40
    source_check = hermes_home / "source-checks" / "checkout.json"

    def record(head: str) -> None:
        _json(
            source_check,
            identity={
                "root": str(install.resolve()),
                "home": str(hermes_home.resolve()),
                "head": head,
            },
            ts=_NOW,
            status={
                "supported": True,
                "behind": 2,
                "updateAvailable": True,
                "sourceVersion": "0.23.6",
            },
        )

    if not confined:
        # The stamp can identify the displayed package, but cannot prove the
        # current HEAD of a checkout whose Git store is outside the home.
        _json(
            install / "install-stamp.json", displayVersion="0.23.4", source="git", commit=wrong_head
        )
    record(wrong_head)
    original_run = subprocess.run
    probes: list[list[str]] = []

    def count_probes(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "--git-dir" in args:
            probes.append(args)
        return original_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", count_probes)
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        stale = collector.collect()
        assert (stale.gateway.hermes_version, stale.update_available) == (
            "0.23.5" if confined else "0.23.4",
            False,
        )
        probe_count = len(probes)
        assert bool(probes) is confined
        record(release)
        current = collector.collect()
        assert current.update_available is confined
        assert len(probes) == probe_count
        if confined:
            git_run(install, "commit", "--quiet", "--allow-empty", "-m", "Advance linked checkout")
            advanced = collector.collect()
            assert advanced.gateway.hermes_version == "0.23.5+1"
            assert not advanced.update_available
            record(git_run(install, "rev-parse", "HEAD"))
            assert collector.collect().update_available
            git_run(install, "checkout", "--quiet", "--detach", release)
            detached = collector.collect()
            assert detached.gateway.hermes_version == "0.23.5"
            assert not detached.update_available


@pytest.mark.parametrize("recorded_start,launches", [(_START, True), (_START - 100, False)])
def test_gateway_routes_to_validated_launch_home(
    profiled_hermes_home: Path, tmp_path: Path, recorded_start: float, launches: bool
) -> None:
    root = profiled_hermes_home
    coding = root / "profiles" / "coding"
    rendezvous = tmp_path / "host-gateway.json"
    _json(
        rendezvous,
        role="gateway",
        pid=_PID,
        home=str(coding),
        protocolVersion=1,
        startTime=int(recorded_start * 100),
        createTime=_START,
    )
    _json(
        coding / "gateway_state.json",
        pid=_PID,
        start_time=int(_START * 100),
        gateway_state="running",
        code_version="0.23.3",
        served_profiles=["default", "coding"],
        platforms={"relay": {"state": "disconnected"}},
    )
    _json(
        coding / "logs" / "gateway-exit-diag.log",
        ts=datetime.fromtimestamp(_NOW - 2, tz=UTC).isoformat(),
        tag="profile-exit",
    )
    mark = coding / "state" / "dashboard_clients.heartbeat"
    mark.parent.mkdir(exist_ok=True)
    mark.touch()
    os.utime(mark, (_NOW - 1, _NOW - 1))
    (coding / "gateway-starts.log").write_text(f"{_NOW - 1}\n", encoding="utf-8")
    for home, marker in [(root, "root-tool-call"), (coding, "coding-tool-call")]:
        (home / "logs").mkdir(exist_ok=True)
        (home / "logs" / "tool_calls.log").write_text(f"{marker}\n", encoding="utf-8")
    with closing(
        Collector(
            root,
            host_rendezvous_path=rendezvous,
            pid_exists=lambda pid: pid == _PID,
            process_start_times=lambda pids: {_PID: _START},
            clock=lambda: _NOW,
        )
    ) as collector:
        state = collector.collect()
    assert state.gateway.running is launches
    assert state.gateway.gateway_launch_profile == ("coding" if launches else "")
    assert state.gateway.dashboard_client_attached is launches
    assert state.gateway.exit_diag_recorded is launches
    assert state.gateway.gateway_starts_window == int(launches)
    tool_calls = next(stream for stream in state.logs.streams if stream.name == "tool.calls")
    assert len(tool_calls.lines) == 1
    assert tool_calls.lines[0].message == ("coding-tool-call" if launches else "root-tool-call")
    if launches:
        assert state.gateway.running_code_version == "0.23.3"
        assert state.gateway.platforms[0].mirrored_profiles == ["coding"]
        assert state.gateway.platforms[0].mirror_urls == {}
        rendered = render_to_str(render_gateway(state, Theme(), detail=True), width=160)
        assert "coding" in rendered


def test_gateway_drain_boot_epoch_depends_on_pid_namespace(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermesd import collector as collector_module

    monkeypatch.setattr(collector_module, "_local_pid_namespace", lambda: "17", raising=False)
    monkeypatch.setattr(
        collector_module, "_current_instantiation_epoch", lambda: "boot:new", raising=False
    )
    marker = hermes_home / ".drain_request.json"
    _json(
        marker, requested_at=datetime.fromtimestamp(_NOW - 5, tz=UTC).isoformat(), epoch="boot:old"
    )
    runtime = hermes_home / "gateway_state.json"

    with closing(
        Collector(
            hermes_home,
            pid_exists=lambda pid: pid == _PID,
            process_start_times=lambda pids: {_PID: _START},
            clock=lambda: _NOW,
        )
    ) as collector:
        _json(runtime, pid=_PID, start_time=int(_START * 100), gateway_state="running", pidns="17")
        local = collector.collect().gateway
        assert local.drain_stale and not local.drain_active
        _json(runtime, pid=_PID, gateway_state="running", pidns="18", served_profiles=[])
        foreign = collector.collect().gateway
        assert not foreign.drain_stale
        assert not foreign.running
        assert not foreign.served_profiles_recorded


def test_previous_exit_prefers_critical_watchdog_over_host_oom(hermes_home: Path) -> None:
    _json(
        hermes_home / "state" / "gateway.lifecycle.json",
        phase="running",
        prior_oom_kill_seen=True,
        prior_oom_kill_scope="host",
        prior_suspected_oom=True,
        prior_exit_reason="loop_liveness_watchdog",
        prior_host_memory_pressure="critical",
    )
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().gateway.previous_exit_class == "watchdog_memory_starved"


@pytest.mark.parametrize(
    ("marker", "running"),
    [
        ("stale", False),
        ("foreign-home", False),
        ("foreign-namespace", False),
        ("wrong-kind", False),
        ("legacy-same-pid", False),
        ("legacy-new-pid", True),
        ("verified-replacement", True),
    ],
)
def test_gateway_pid_fallback_does_not_adopt_disproved_or_foreign_writer(
    hermes_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str, running: bool
) -> None:
    from hermesd import collector as collector_module

    monkeypatch.setattr(collector_module, "_local_pid_namespace", lambda: "17")
    previous_start = int((_START - 100) * 100)
    observed_start = int(_START * 100)
    other_pid = _PID + 1
    _json(
        hermes_home / "gateway_state.json",
        pid=_PID,
        start_time=previous_start,
        hermes_home=str(hermes_home.resolve()),
        pidns="17",
        gateway_state="running",
        served_profiles=["default", "coding"],
    )
    markers: dict[str, object] = {
        "stale": {"pid": _PID, "start_time": previous_start},
        "foreign-home": {
            "pid": other_pid,
            "start_time": observed_start,
            "hermes_home": str(tmp_path / "other-home"),
        },
        "foreign-namespace": {"pid": other_pid, "start_time": observed_start, "pidns": "18"},
        "wrong-kind": {"pid": other_pid, "start_time": observed_start, "kind": "serve"},
        "legacy-same-pid": _PID,
        "legacy-new-pid": other_pid,
        "verified-replacement": {
            "pid": _PID,
            "start_time": observed_start,
            "hermes_home": str(hermes_home.resolve()),
            "pidns": "17",
        },
    }
    (hermes_home / "gateway.pid").write_text(json.dumps(markers[marker]), encoding="utf-8")
    with closing(
        Collector(
            hermes_home,
            pid_exists=lambda pid: pid in {_PID, other_pid},
            process_start_times=lambda pids: {_PID: _START, other_pid: _START},
            clock=lambda: _NOW,
        )
    ) as collector:
        gateway = collector.collect().gateway
    assert gateway.running is running
    assert not gateway.writer_identity_verified
    assert not gateway.served_profiles_recorded
