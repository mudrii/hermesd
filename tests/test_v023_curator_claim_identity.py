"""Curator claims distinguish the original owner from a reused local PID."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest

from hermesd.collect import curator, system
from hermesd.collector import Collector
from hermesd.panels.curator_panel import render_curator
from hermesd.theme import Theme
from tests.conftest import render_to_str

_NOW = 1_800_000_000.0
_START = _NOW - 120
_PID = 51515
_MACHINE = "host:fixture:boot:100"


@pytest.mark.parametrize(
    ("machine", "age", "observed", "exists", "held"),
    [
        (_MACHINE, 3601, _START, True, True),
        (_MACHINE, 3601, _START - 1, True, False),
        (_MACHINE, 10, _START - 3, True, False),
        (_MACHINE, 10, _START + 0.02, True, False),
        (_MACHINE, 10, None, False, False),
        (_MACHINE, 10, None, True, True),
        (_MACHINE, 3601, None, True, False),
        ("foreign", 10, None, False, True),
        ("foreign", 3601, _START, True, False),
    ],
)
def test_curator_claim_uses_process_identity_before_the_freshness_window(
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    machine: str,
    age: float,
    observed: float | None,
    exists: bool,
    held: bool,
) -> None:
    monkeypatch.setattr(curator, "_curator_machine", lambda: _MACHINE, raising=False)
    claim = hermes_home / "skills" / ".locks" / "curator-run"
    claim.parent.mkdir(parents=True)
    claim.write_text(
        json.dumps({"pid": _PID, "start": round(_START * 100), "machine": machine}),
        encoding="utf-8",
    )
    os.utime(claim, (_NOW - age, _NOW - age))
    queried_pids: list[int] = []
    queried_starts: list[int] = []

    def pid_exists(pid: int) -> bool:
        queried_pids.append(pid)
        return pid == _PID and exists

    def start_times(pids: Sequence[int]) -> dict[int, float]:
        queried_starts.extend(pids)
        return {_PID: observed} if observed is not None and _PID in pids else {}

    with closing(
        Collector(
            hermes_home,
            clock=lambda: _NOW,
            pid_exists=pid_exists,
            process_start_times=start_times,
        )
    ) as collector:
        state = collector.collect().curator
    assert state.run_claim_present
    assert state.run_claim_pid == _PID
    assert state.run_claim_age_seconds == age
    assert state.run_claim_live is held
    if machine != _MACHINE:
        assert _PID not in queried_pids
        assert _PID not in queried_starts


def test_macos_curator_machine_rereads_the_boot_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    boot_times = iter((100.0, 102.0))
    monkeypatch.setattr(curator, "_current_instantiation_epoch", lambda: "")
    monkeypatch.setattr(curator, "_darwin_boot_epoch", lambda: next(boot_times))
    monkeypatch.setattr(curator.socket, "gethostname", lambda: "fixture")
    assert curator._curator_machine() == "host:fixture:boot:100"
    assert curator._curator_machine() == "host:fixture:boot:102"


@pytest.mark.parametrize("contents", ["", '{"pid":', "{}"], ids=["empty", "partial", "no-pid"])
def test_unreadable_curator_claim_owner_holds_through_the_age_grace(
    hermes_home: Path, contents: str
) -> None:
    claim = hermes_home / "skills" / ".locks" / "curator-run"
    claim.parent.mkdir(parents=True)
    claim.write_text(contents, encoding="utf-8")
    os.utime(claim, (_NOW - 10, _NOW - 10))
    now = _NOW

    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        fresh = collector.collect()
        assert fresh.curator.run_claim_present
        assert fresh.curator.run_claim_pid is None
        assert fresh.curator.run_claim_live
        assert "curator_activity" not in fresh.health.failed_sources
        assert "Claim held: pid ? (10s)" in render_to_str(
            render_curator(fresh, Theme()), no_color=True
        )

        now += 3590
        assert collector.collect().curator.run_claim_live
        now += 1
        stale = collector.collect().curator
        assert stale.run_claim_present
        assert not stale.run_claim_live

        claim.unlink()
        absent = collector.collect().curator
        assert not absent.run_claim_present
        assert not absent.run_claim_live


@pytest.mark.parametrize("native", [True, False], ids=["native", "ps-fallback"])
def test_integral_process_birth_keeps_its_observed_precision(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    monkeypatch.setattr(curator, "_curator_machine", lambda: _MACHINE)
    observed = {_PID: _START - 1}
    monkeypatch.setattr(
        system, "_proc_start_times", lambda _pids: observed.copy() if native else {}
    )
    monkeypatch.setattr(system, "_darwin_start_times", lambda _pids: {})
    monkeypatch.setattr(system, "_ps_start_times", lambda _pids: observed.copy())
    claim = hermes_home / "skills" / ".locks" / "curator-run"
    claim.parent.mkdir(parents=True)
    claim.write_text(
        json.dumps({"pid": _PID, "start": round(_START * 100), "machine": _MACHINE}),
        encoding="utf-8",
    )
    os.utime(claim, (_NOW - 7200, _NOW - 7200))

    with closing(
        Collector(
            hermes_home,
            clock=lambda: _NOW,
            pid_exists=lambda pid: pid == _PID,
            process_start_times=system._observed_process_start_times,
        )
    ) as collector:
        state = collector.collect().curator

    assert state.run_claim_present
    assert state.run_claim_live is (not native)
