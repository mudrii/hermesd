from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path

import pytest

from hermesd.collect import cron as cron_module
from hermesd.collector import Collector

_NOW = 1_800_000_000.0


@pytest.mark.parametrize(("skew", "held"), [(0.5, True), (2.0, False)])
def test_active_cron_dispatch_allows_only_small_clock_skew(
    hermes_home: Path, skew: float, held: bool
) -> None:
    path = hermes_home / "cron" / "dispatch_held.json"
    path.parent.mkdir(exist_ok=True)
    _record(path, {"since": _NOW + skew, "last": _NOW + skew})
    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        state = collector.collect()
    assert state.cron.dispatch_held is held
    assert state.cron.dispatch_held_age_seconds == (0.0 if held else None)


def _jobs(directory: Path, name: str) -> None:
    (directory / "jobs.json").write_text(
        json.dumps({"jobs": [{"id": "job", "name": name}]}), encoding="utf-8"
    )


def _record(path: Path, data: dict[str, object]) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (_NOW - 5, _NOW - 5))


@pytest.mark.parametrize(
    ("failure", "source"),
    [
        ("admission_malformed", "cron_admissions"),
        ("admission_unreadable", "cron_admissions"),
        ("cancel_unsafe", "cron_cancels"),
        ("cancel_unreadable", "cron_cancels"),
        ("hold_malformed", "cron_dispatch_hold"),
    ],
)
def test_cron_journal_failure_keeps_last_good_without_freezing_siblings(
    hermes_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, source: str
) -> None:
    directory = hermes_home / "cron"
    admissions = directory / "admissions"
    cancels = directory / "cancels"
    admissions.mkdir()
    cancels.mkdir()
    admission = admissions / "fire.json"
    cancel = cancels / "fire.cancel"
    hold = directory / "dispatch_held.json"
    canary = "PRIVATE_CRON_DATA"
    admitted = {"params": {"extra_prompt": canary}, "refusal": [False, canary]}
    _jobs(directory, "Previous")
    _record(admission, admitted)
    _record(cancel, {"reason": canary})
    _record(hold, {"since": _NOW - 10, "last": _NOW - 2})

    with closing(Collector(hermes_home, clock=lambda: _NOW)) as collector:
        first = collector.collect()
        assert "cron" not in first.health.failed_sources
        assert first.cron.admission_refused_count == first.cron.cancel_pending_count == 1
        assert first.cron.dispatch_held_age_seconds == 10

        _jobs(directory, "Current")
        _record(admissions / "second.json", admitted)
        _record(cancels / "second.cancel", {"reason": canary})
        _record(hold, {"since": _NOW - 20, "last": _NOW - 1})
        with monkeypatch.context() as patch:
            if failure == "admission_malformed":
                admission.write_text("[]", encoding="utf-8")
            elif failure == "admission_unreadable":
                original_open = cron_module._open_regular_file

                def fail_open(path: Path, **kwargs: object):
                    if path == admission:
                        raise PermissionError("fixture read failed")
                    return original_open(path)

                patch.setattr(cron_module, "_open_regular_file", fail_open)
            elif failure == "cancel_unsafe":
                cancel.unlink()
                outside = tmp_path / "outside-cancel"
                outside.write_text(canary, encoding="utf-8")
                cancel.symlink_to(outside)
            elif failure == "cancel_unreadable":
                original_iterdir = Path.iterdir

                def fail_iterdir(path: Path):
                    if path == cancels:
                        raise PermissionError("fixture directory read failed")
                    return original_iterdir(path)

                patch.setattr(Path, "iterdir", fail_iterdir)
            else:
                _record(hold, {"since": "malformed", "last": _NOW - 1})
            stale = collector.collect()
        assert source in stale.health.failed_sources
        assert "cron" not in stale.health.failed_sources
        assert stale.cron.jobs[0].name == "Current"
        assert stale.cron.admission_refused_count == (1 if source == "cron_admissions" else 2)
        assert stale.cron.cancel_pending_count == (1 if source == "cron_cancels" else 2)
        assert stale.cron.dispatch_held_age_seconds == (
            10 if source == "cron_dispatch_hold" else 20
        )
        assert canary not in stale.model_dump_json()

        if cancel.is_symlink():
            cancel.unlink()
        _record(admission, admitted)
        _record(cancel, {"reason": canary})
        _record(hold, {"since": _NOW - 20, "last": _NOW - 1})
        restored = collector.collect()
        assert source not in restored.health.failed_sources
        assert restored.cron.admission_count == restored.cron.cancel_pending_count == 2
        assert restored.cron.dispatch_held_age_seconds == 20

        admission.unlink()
        (admissions / "second.json").unlink()
        cancel.unlink()
        (cancels / "second.cancel").unlink()
        hold.unlink()
        absent = collector.collect()
        assert source not in absent.health.failed_sources
        assert absent.cron.admission_count == absent.cron.cancel_pending_count == 0
        assert not absent.cron.dispatch_held


def test_cron_journals_keep_default_scope_under_named_profile(profiled_hermes_home: Path) -> None:
    root = profiled_hermes_home
    root_cron = root / "cron"
    _record(root_cron / "dispatch_held.json", {"since": _NOW - 10, "last": _NOW - 5})
    selected_cron = root / "profiles" / "coding" / "cron"
    (selected_cron / "admissions").mkdir(parents=True, exist_ok=True)
    (selected_cron / "admissions" / "malformed.json").write_text("[]", encoding="utf-8")
    (selected_cron / "dispatch_held.json").write_text("{}", encoding="utf-8")

    with closing(Collector(root, profile_name="coding", clock=lambda: _NOW)) as collector:
        state = collector.collect()
    assert state.cron.dispatch_held_age_seconds == 10
    assert state.cron.admission_count == 0
    assert not {"cron_admissions", "cron_dispatch_hold"} & set(state.health.failed_sources)
