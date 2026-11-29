from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path
from types import TracebackType

import pytest

from hermesd import collector as collector_module
from hermesd.collect import desktop_plugins, operations, system
from hermesd.collector import Collector
from hermesd.models import ConfigSummary, OperationsState


@pytest.mark.parametrize(
    "directory, limit_name, allowance",
    [
        ("terminal-sessions", "_TERMINAL_SESSION_SCAN_LIMIT", 4),
        ("backups/config", "_CONFIG_BACKUP_ENTRY_LIMIT", 4),
        ("moa-traces", "_BOUNDED_SCAN_LIMIT", 3),
        (".", "_BOUNDED_SCAN_LIMIT", 3),
        ("desktop-plugins", "DESKTOP_PLUGIN_LIMIT", 4),
        ("delegation-live", "_BOUNDED_SCAN_LIMIT", 3),
        ("git-store/refs", "_GIT_REF_SCAN_LIMIT", 3),
    ],
)
def test_directory_budget_counts_visits_before_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str, limit_name: str, allowance: int
) -> None:
    home = tmp_path / "home"
    target = home / directory
    target.mkdir(parents=True)
    if directory == "delegation-live":
        for run_index in range(4):
            run = target / f"run-{run_index}"
            run.mkdir()
            for task_index in range(4):
                (run / f"task-{task_index}.log").touch()
    else:
        for index in range(12):
            (target / f"ordinary-{index}.txt").touch()
    module = {
        "desktop-plugins": desktop_plugins,
        "delegation-live": operations,
        "git-store/refs": system,
    }.get(directory, collector_module)
    monkeypatch.setattr(module, limit_name, 3)
    original_scandir = os.scandir
    original_listdir = os.listdir
    visited = 0

    class CountedScan:
        def __init__(self, path: Path) -> None:
            self.entries = original_scandir(path)

        def __enter__(self) -> CountedScan:
            self.entries.__enter__()
            return self

        def __exit__(
            self,
            kind: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> None:
            self.entries.__exit__(kind, exc, tb)

        def __iter__(self) -> CountedScan:
            return self

        def __next__(self) -> os.DirEntry[str]:
            nonlocal visited
            entry = next(self.entries)
            visited += 1
            return entry

    def counted_path(path: str | Path | int | None) -> Path | None:
        if path is None or isinstance(path, int):
            return None
        resolved = Path(path).resolve()
        if resolved == target or (
            directory == "delegation-live" and resolved.is_relative_to(target)
        ):
            return resolved
        return None

    def count_scandir(path: str | Path | int | None = None):
        resolved = counted_path(path)
        return CountedScan(resolved) if resolved is not None else original_scandir(path)

    def count_listdir(path: str | Path | int | None = None):
        nonlocal visited
        entries = original_listdir(path)
        if counted_path(path) is not None:
            visited += len(entries)
        return entries

    monkeypatch.setattr(os, "scandir", count_scandir)
    monkeypatch.setattr(os, "listdir", count_listdir)
    with closing(Collector(home)) as collector:
        if directory == "terminal-sessions":
            assert collector._collect_terminal_sessions().truncated is True
        elif directory == "backups/config":
            assert collector._with_config_backups(ConfigSummary()).config_backup_groups_truncated
        elif directory == "moa-traces":
            assert collector._with_moa_traces(OperationsState()).moa_trace_count == 0
        elif directory == ".":
            assert collector._collect_pr_monitors() == ([], True)
        elif directory == "delegation-live":
            assert operations._count_delegation_live_logs(target, home) == 2
        elif directory == "git-store/refs":
            assert system._git_ref_signature(target.parent)[-1] > 0
        else:
            assert desktop_plugins.read_desktop_plugins(target, home) == ([], True)

    assert visited == allowance
