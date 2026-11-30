"""Gateway launch-home resolution from the host rendezvous record.

`host-gateway.json` is host-global and written by another process, so every
field is untrusted: a record that fails any ownership or confinement check
must leave hermesd reading the default root, never the named directory.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

import hermesd.collector as collector_module
from hermesd.collector import Collector

_NOW = 1_800_000_000.0
_PID = 23456
_START = _NOW - 300
_EPOCH = "boot:now"
# Sentinel override: remove the field from the record entirely.
_DROP = object()


def _record(coding: Path, **overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "role": "gateway",
        "protocolVersion": 1,
        "bootEpoch": _EPOCH,
        "pid": _PID,
        "startTime": int(_START * 100),
        "home": str(coding),
    }
    record.update(overrides)
    return {key: value for key, value in record.items() if value is not _DROP}


@pytest.fixture
def coding(hermes_home: Path) -> Path:
    path = hermes_home / "profiles" / "coding"
    path.mkdir(parents=True)
    return path.resolve()


@pytest.fixture(autouse=True)
def _pinned_host_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector_module, "_current_instantiation_epoch", lambda: _EPOCH)
    monkeypatch.setattr(collector_module, "_local_pid_namespace", lambda: "17")


def _resolve(hermes_home: Path, rendezvous: Path, *, pid_alive: bool = True) -> tuple[Path, str]:
    with closing(
        Collector(
            hermes_home,
            host_rendezvous_path=rendezvous,
            pid_exists=lambda pid: pid_alive and pid == _PID,
            process_start_times=lambda _pids: {_PID: _START},
        )
    ) as collector:
        return collector._resolve_gateway_launch_home()


def _write(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({}, id="epoch-and-start-time"),
        pytest.param({"bootEpoch": _DROP}, id="legacy-without-create-time"),
    ],
)
def test_valid_record_names_the_profile_launch_home(
    hermes_home: Path, coding: Path, tmp_path: Path, overrides: dict[str, object]
) -> None:
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding, **overrides))

    assert _resolve(hermes_home, rendezvous) == (coding, "coding")


def test_matching_runtime_pid_namespace_keeps_the_launch_home(
    hermes_home: Path, coding: Path, tmp_path: Path
) -> None:
    _write(coding / "gateway_state.json", {"pidns": "17"})
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding))

    assert _resolve(hermes_home, rendezvous) == (coding, "coding")


def _not_a_mapping(tmp_path: Path, coding: Path) -> Path:
    return _write(tmp_path / "host-gateway.json", [_record(coding)])


def _torn_json(tmp_path: Path, coding: Path) -> Path:
    path = tmp_path / "host-gateway.json"
    path.write_text('{"role": "gateway"', encoding="utf-8")
    return path


def _missing(tmp_path: Path, coding: Path) -> Path:
    return tmp_path / "host-gateway.json"


def _symlinked(tmp_path: Path, coding: Path) -> Path:
    real = _write(tmp_path / "real-host-gateway.json", _record(coding))
    link = tmp_path / "host-gateway.json"
    link.symlink_to(real)
    return link


def _nul_in_path(tmp_path: Path, coding: Path) -> Path:
    return tmp_path / "host\x00gateway.json"


@pytest.mark.parametrize(
    "make_rendezvous",
    [_missing, _symlinked, _nul_in_path, _torn_json, _not_a_mapping],
    ids=["missing", "symlink", "nul-byte-path", "torn-json", "not-a-mapping"],
)
def test_unusable_rendezvous_file_falls_back_to_the_default_root(
    hermes_home: Path,
    coding: Path,
    tmp_path: Path,
    make_rendezvous: Callable[[Path, Path], Path],
) -> None:
    rendezvous = make_rendezvous(tmp_path, coding)

    assert _resolve(hermes_home, rendezvous) == (hermes_home, "")


def test_unstatable_rendezvous_file_falls_back_to_the_default_root(
    hermes_home: Path, coding: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding))

    def denied(path: Path) -> bool:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(collector_module, "_exists_strict", denied)

    assert _resolve(hermes_home, rendezvous) == (hermes_home, "")


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"role": "dashboard"}, id="not-a-gateway"),
        pytest.param({"role": _DROP}, id="no-role"),
        pytest.param({"protocolVersion": 2}, id="future-protocol"),
        pytest.param({"bootEpoch": "boot:previous"}, id="previous-boot"),
        pytest.param({"pid": 99999}, id="pid-not-running"),
        pytest.param({"startTime": int((_START - 600) * 100)}, id="pid-reused"),
        pytest.param({"startTime": _DROP}, id="no-start-evidence"),
        pytest.param({"home": _DROP}, id="no-home"),
        pytest.param({"home": 42}, id="home-not-a-string"),
        pytest.param({"home": "   "}, id="home-blank"),
        pytest.param({"home": "/tmp/a\x00b"}, id="home-nul-byte"),
        pytest.param({"home": "profiles/coding"}, id="home-relative"),
    ],
)
def test_untrusted_record_fields_fall_back_to_the_default_root(
    hermes_home: Path, coding: Path, tmp_path: Path, overrides: dict[str, object]
) -> None:
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding, **overrides))

    assert _resolve(hermes_home, rendezvous) == (hermes_home, "")


def _home_symlink(hermes_home: Path, tmp_path: Path) -> Path:
    alias = hermes_home / "profiles" / "alias"
    alias.symlink_to(hermes_home / "profiles" / "coding", target_is_directory=True)
    return alias


def _home_outside_root(hermes_home: Path, tmp_path: Path) -> Path:
    outside = tmp_path / "elsewhere" / "profiles" / "coding"
    outside.mkdir(parents=True)
    return outside.resolve()


def _home_is_a_file(hermes_home: Path, tmp_path: Path) -> Path:
    path = hermes_home / "profiles" / "notes"
    path.write_text("not a profile", encoding="utf-8")
    return path.resolve()


def _home_missing(hermes_home: Path, tmp_path: Path) -> Path:
    return (hermes_home / "profiles" / "gone").resolve()


def _home_is_the_root(hermes_home: Path, tmp_path: Path) -> Path:
    return hermes_home.resolve()


def _home_not_directly_under_profiles(hermes_home: Path, tmp_path: Path) -> Path:
    nested = hermes_home / "profiles" / "coding" / "nested"
    nested.mkdir()
    return nested.resolve()


def _home_outside_profiles_dir(hermes_home: Path, tmp_path: Path) -> Path:
    return (hermes_home / "skills").resolve()


@pytest.mark.parametrize(
    "make_home",
    [
        _home_symlink,
        _home_outside_root,
        _home_is_a_file,
        _home_missing,
        _home_is_the_root,
        _home_not_directly_under_profiles,
        _home_outside_profiles_dir,
    ],
    ids=[
        "symlink",
        "outside-root",
        "file",
        "missing",
        "root-itself",
        "nested-profile",
        "not-under-profiles",
    ],
)
def test_unconfined_launch_home_falls_back_to_the_default_root(
    hermes_home: Path,
    coding: Path,
    tmp_path: Path,
    make_home: Callable[[Path, Path], Path],
) -> None:
    home = make_home(hermes_home, tmp_path)
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding, home=str(home)))

    assert _resolve(hermes_home, rendezvous) == (hermes_home, "")


def test_launch_home_that_cannot_be_resolved_falls_back_to_the_default_root(
    hermes_home: Path, coding: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding))
    real_is_dir = Path.is_dir

    def denied_is_dir(self: Path) -> bool:
        if self == coding:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", denied_is_dir)

    assert _resolve(hermes_home, rendezvous) == (hermes_home, "")


def test_runtime_from_another_pid_namespace_is_not_the_launch_home(
    hermes_home: Path, coding: Path, tmp_path: Path
) -> None:
    _write(coding / "gateway_state.json", {"pidns": "99"})
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding))

    assert _resolve(hermes_home, rendezvous) == (hermes_home, "")


def test_dead_gateway_process_is_not_the_launch_home(
    hermes_home: Path, coding: Path, tmp_path: Path
) -> None:
    rendezvous = _write(tmp_path / "host-gateway.json", _record(coding))

    assert _resolve(hermes_home, rendezvous, pid_alive=False) == (hermes_home, "")


# --------------------------------------------------------------------------
# _host_rendezvous_file: where host-gateway.json is looked up
# --------------------------------------------------------------------------


def _rendezvous_file(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> Path | None:
    monkeypatch.setattr(collector_module, "default_hermes_home", lambda: hermes_home)
    with closing(Collector(hermes_home, env=env)) as collector:
        return collector._host_rendezvous_file()


_STATE_DEFAULT = Path("hermes") / "gateway-locks" / "host-gateway.json"


def test_lock_dir_override_names_the_rendezvous_file(
    hermes_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_dir = tmp_path / "locks"
    env = {"HERMES_GATEWAY_LOCK_DIR": f"  {lock_dir}  ", "XDG_STATE_HOME": str(tmp_path / "x")}

    assert _rendezvous_file(hermes_home, monkeypatch, env) == lock_dir / "host-gateway.json"


@pytest.mark.parametrize(
    "lock_dir",
    ["", "   ", "relative/locks", "/tmp/lo\x00cks"],
    ids=["empty", "blank", "relative", "nul-byte"],
)
def test_unusable_lock_dir_override_falls_through_to_xdg_state(
    hermes_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_dir: str
) -> None:
    state_home = tmp_path / "state"
    env = {"HERMES_GATEWAY_LOCK_DIR": lock_dir, "XDG_STATE_HOME": str(state_home)}

    assert _rendezvous_file(hermes_home, monkeypatch, env) == state_home / _STATE_DEFAULT


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="unset"),
        pytest.param({"XDG_STATE_HOME": "   "}, id="blank"),
        pytest.param({"XDG_STATE_HOME": "relative/state"}, id="relative"),
        pytest.param({"XDG_STATE_HOME": "/tmp/st\x00ate"}, id="nul-byte"),
    ],
)
def test_unusable_xdg_state_home_falls_back_to_the_home_state_dir(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    expected = Path.home() / ".local" / "state" / _STATE_DEFAULT

    assert _rendezvous_file(hermes_home, monkeypatch, env) == expected


def test_custom_home_never_reads_the_host_rendezvous_file(
    hermes_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(collector_module, "default_hermes_home", lambda: tmp_path / "other")
    env = {"HERMES_GATEWAY_LOCK_DIR": str(tmp_path / "locks")}

    with closing(Collector(hermes_home, env=env)) as collector:
        assert collector._host_rendezvous_file() is None


def test_unresolvable_default_home_never_reads_the_host_rendezvous_file(
    hermes_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(collector_module, "default_hermes_home", no_home)
    env = {"HERMES_GATEWAY_LOCK_DIR": str(tmp_path / "locks")}

    with closing(Collector(hermes_home, env=env)) as collector:
        assert collector._host_rendezvous_file() is None
