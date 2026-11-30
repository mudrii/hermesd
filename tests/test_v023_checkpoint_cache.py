from __future__ import annotations

import json
import os
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

import hermesd.collector as collector_module
from hermesd.collector import Collector

_ALPHA = "aaaa1111bbbb2222"
_BETA = "cccc3333dddd4444"


@pytest.fixture
def checkpoint_store(hermes_home: Path) -> tuple[Path, str, str, str]:
    store = hermes_home / "checkpoints" / "store"
    store.mkdir(parents=True)
    _git(store, "init", "--bare", str(store))
    tree = _git(store, "mktree", stdin="")
    alpha = _git(store, "commit-tree", tree, "-m", "Alpha checkpoint")
    next_alpha = _git(store, "commit-tree", tree, "-p", alpha, "-m", "Next alpha checkpoint")
    beta = _git(store, "commit-tree", tree, "-m", "Beta checkpoint")
    _git(store, "update-ref", f"refs/hermes/{_ALPHA}", alpha)
    _git(store, "update-ref", f"refs/hermes/{_BETA}", beta)
    return store, alpha, next_alpha, beta


def _git(store: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(store), *args],
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Hermes Test",
            "GIT_AUTHOR_EMAIL": "hermes@example.test",
            "GIT_COMMITTER_NAME": "Hermes Test",
            "GIT_COMMITTER_EMAIL": "hermes@example.test",
        },
    ).stdout.strip()


def test_checkpoint_counts_reuse_tips_across_project_edits_and_ref_packing(
    hermes_home: Path,
    checkpoint_store: tuple[Path, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _alpha, next_alpha, beta = checkpoint_store
    projects = store / "projects"
    projects.mkdir()
    project = projects / f"{_ALPHA}.json"
    original = subprocess.run
    calls: list[str] = []

    def observe(command, **kwargs):
        if isinstance(command, list) and str(store) in command:
            for name in ("for-each-ref", "rev-list", "log"):
                if name in command:
                    calls.append(name)
        return original(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", observe)
    collector = Collector(hermes_home)
    try:
        initial = collector.collect()
        assert calls == ["for-each-ref", "rev-list", "rev-list"]
        assert {row.repo_id: row.commit_count for row in initial.checkpoints} == {
            _ALPHA: 1,
            _BETA: 1,
        }

        calls.clear()
        assert collector.collect().checkpoints == initial.checkpoints
        assert calls == []

        project.write_text(json.dumps({"workdir": "/projects/renamed", "last_touch": 1800000000}))
        edited = collector.collect()
        assert calls == []
        assert edited.checkpoints[0].workdir_name == "renamed"

        _git(store, "pack-refs", "--all", "--prune")
        refreshed = collector.collect()
        assert calls == ["for-each-ref"]
        assert refreshed.checkpoints[0].workdir_name == "renamed"

        calls.clear()
        _git(store, "update-ref", f"refs/hermes/{_ALPHA}", next_alpha)
        _git(store, "update-ref", "-d", f"refs/hermes/{_BETA}")
        changed = collector.collect()
        assert calls == ["for-each-ref", "rev-list"]
        assert len(changed.checkpoints) == 1
        assert changed.checkpoints[0].commit_count == 2
        assert changed.checkpoints[0].last_reason == "Next alpha checkpoint"

        calls.clear()
        (store / "shallow").write_text(f"{next_alpha}\n")
        assert collector.collect().checkpoints[0].commit_count == 1
        assert calls == ["for-each-ref", "rev-list"]

        calls.clear()
        _git(store, "update-ref", f"refs/hermes/{_BETA}", beta)
        assert len(collector.collect().checkpoints) == 2
        assert calls == ["for-each-ref", "rev-list"]
    finally:
        collector.close()


def test_legacy_checkpoint_count_tracks_shallow_history_with_the_same_tip(
    hermes_home: Path, tmp_path: Path
) -> None:
    source = tmp_path / "source.git"
    repo = hermes_home / "checkpoints" / _ALPHA
    ref = "refs/heads/checkpoints"
    _git(source, "init", "--bare", str(source))
    tree = _git(source, "mktree", stdin="")
    first = _git(source, "commit-tree", tree, "-m", "First checkpoint")
    tip = _git(source, "commit-tree", tree, "-p", first, "-m", "Last checkpoint")
    _git(source, "update-ref", ref, tip)
    _git(repo, "init", "--bare", str(repo))
    _git(repo, "symbolic-ref", "HEAD", ref)
    _git(repo, "fetch", source.as_uri(), f"{ref}:{ref}")

    with closing(Collector(hermes_home)) as collector:
        initial = collector.collect()
        assert initial.checkpoints[0].commit_count == 2
        assert collector.collect().checkpoints == initial.checkpoints

        _git(repo, "fetch", "--depth=1", source.as_uri(), f"{ref}:{ref}")
        assert _git(repo, "rev-parse", "HEAD") == tip
        assert _git(repo, "rev-list", "--count", "HEAD") == "1"
        shallow = collector.collect()
        assert "checkpoints" not in shallow.health.failed_sources
        assert shallow.checkpoints[0].commit_count == 1

        _git(repo, "fetch", "--unshallow", source.as_uri(), f"{ref}:{ref}")
        assert _git(repo, "rev-parse", "HEAD") == tip
        assert collector.collect().checkpoints == initial.checkpoints


def test_incomplete_checkpoint_store_retains_last_good_until_head_returns(
    hermes_home: Path, checkpoint_store: tuple[Path, str, str, str]
) -> None:
    store, *_ = checkpoint_store
    projects = store / "projects"
    projects.mkdir()
    (projects / f"{_ALPHA}.json").write_text(json.dumps({"workdir": "/projects/alpha"}))
    head = store / "HEAD"
    parked_head = store / ".parked-head"

    with closing(Collector(hermes_home)) as collector:
        good = collector.collect()
        assert len(good.checkpoints) == 2
        assert all(row.commit_count == 1 for row in good.checkpoints)

        head.rename(parked_head)
        incomplete = collector.collect()
        assert "checkpoints" in incomplete.health.failed_sources
        assert incomplete.checkpoints == good.checkpoints

        parked_head.rename(head)
        restored = collector.collect()
        assert "checkpoints" not in restored.health.failed_sources
        assert restored.checkpoints == good.checkpoints

        store.rename(store.with_name(".retired-store"))
        removed = collector.collect()
        assert "checkpoints" not in removed.health.failed_sources
        assert removed.checkpoints == []


def test_uninitialized_checkpoint_store_can_read_project_metadata(hermes_home: Path) -> None:
    projects = hermes_home / "checkpoints" / "store" / "projects"
    projects.mkdir(parents=True)
    (projects / f"{_ALPHA}.json").write_text(json.dumps({"workdir": "/projects/alpha"}))

    with closing(Collector(hermes_home)) as collector:
        for _ in range(2):
            state = collector.collect()
            assert "checkpoints" not in state.health.failed_sources
            assert [row.repo_id for row in state.checkpoints] == [_ALPHA]
            assert state.checkpoints[0].commit_count == 0


@pytest.mark.parametrize(
    "artifact", ("config", "packed-refs", "objects", "refs/hermes/nested/fixture")
)
def test_checkpoint_store_requires_local_git_artifacts(
    hermes_home: Path,
    checkpoint_store: tuple[Path, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
    artifact: str,
) -> None:
    store, *_ = checkpoint_store
    _git(store, "pack-refs", "--all")
    original = subprocess.run
    collector = Collector(hermes_home)
    attempts: list[list[str]] = []
    try:
        good = collector.collect()
        parked = hermes_home.parent / "parked-test-artifact"
        if artifact.startswith("refs/"):
            (store / artifact).parent.mkdir(parents=True)
            (store / artifact).write_text(checkpoint_store[1] + "\n")
        (store / artifact).rename(parked)
        (store / artifact).symlink_to(parked, target_is_directory=parked.is_dir())

        def checked(command, **kwargs):
            if str(store) in command:
                attempts.append(command)
                raise AssertionError("the unsafe store was passed to Git")
            return original(command, **kwargs)

        monkeypatch.setattr(subprocess, "run", checked)
        state = collector.collect()
        assert attempts == []
        assert "checkpoints" in state.health.failed_sources
        assert state.checkpoints == good.checkpoints
    finally:
        collector.close()


@pytest.mark.parametrize("mode", [0, 0o444], ids=["unlistable", "unsearchable"])
def test_unreadable_project_metadata_discloses_failure_and_keeps_workdirs(
    hermes_home: Path, checkpoint_store: tuple[Path, str, str, str], mode: int
) -> None:
    """A permission-denied ``projects/`` scan must not blank every workdir label."""
    store, *_ = checkpoint_store
    projects = store / "projects"
    projects.mkdir()
    (projects / f"{_ALPHA}.json").write_text(json.dumps({"workdir": "/projects/alpha"}))

    with closing(Collector(hermes_home)) as collector:
        good = collector.collect()
        assert {row.repo_id: row.workdir_name for row in good.checkpoints}[_ALPHA] == "alpha"
        projects.chmod(mode)
        try:
            if os.access(projects, os.X_OK):
                pytest.skip("permission bits are not enforced for this user")
            degraded = collector.collect()
        finally:
            projects.chmod(0o755)
        assert "checkpoints" in degraded.health.failed_sources
        assert degraded.checkpoints == good.checkpoints

        recovered = collector.collect()
        assert "checkpoints" not in recovered.health.failed_sources
        assert recovered.checkpoints == good.checkpoints


def test_removed_project_metadata_is_not_revived_by_a_later_read_failure(
    hermes_home: Path, checkpoint_store: tuple[Path, str, str, str]
) -> None:
    store, *_ = checkpoint_store
    projects = store / "projects"
    projects.mkdir()
    gamma = "eeee5555ffff6666"
    (projects / f"{gamma}.json").write_text(json.dumps({"workdir": "/projects/gamma"}))

    with closing(Collector(hermes_home)) as collector:
        assert gamma in {row.repo_id for row in collector.collect().checkpoints}
        (projects / f"{gamma}.json").unlink()
        projects.rmdir()
        removed = collector.collect()
        assert "checkpoints" not in removed.health.failed_sources
        assert gamma not in {row.repo_id for row in removed.checkpoints}
        projects.mkdir()
        projects.chmod(0)
        try:
            if os.access(projects, os.X_OK):
                pytest.skip("permission bits are not enforced for this user")
            degraded = collector.collect()
        finally:
            projects.chmod(0o755)
        assert "checkpoints" in degraded.health.failed_sources
        assert gamma not in {row.repo_id for row in degraded.checkpoints}


def test_project_metadata_removed_mid_scan_is_absence_not_failure(
    hermes_home: Path,
    checkpoint_store: tuple[Path, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, *_ = checkpoint_store
    projects = store / "projects"
    projects.mkdir()
    (projects / f"{_ALPHA}.json").write_text(json.dumps({"workdir": "/projects/alpha"}))
    with closing(Collector(hermes_home)) as collector:
        good = collector.collect()
        assert {row.repo_id: row.workdir_name for row in good.checkpoints}[_ALPHA] == "alpha"
        original = collector_module._bounded_directory_paths

        def vanishing(path: Path, limit: int):
            if path == projects:
                raise FileNotFoundError(path)
            return original(path, limit)

        monkeypatch.setattr(collector_module, "_bounded_directory_paths", vanishing)
        raced = collector.collect()
    assert "checkpoints" not in raced.health.failed_sources
    assert {row.repo_id: row.workdir_name for row in raced.checkpoints}[_ALPHA] == ""
