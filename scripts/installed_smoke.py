#!/usr/bin/env python3
"""Installed-artifact smoke test for a built hermesd distribution (audit CI-19).

Run with the interpreter of a virtualenv that installed the wheel or sdist:

    python scripts/installed_smoke.py

The script imports hermesd only from the installing environment (never a
source checkout), runs every command from a temporary working directory, and
verifies behavior that ``--version`` cannot:

* text and JSON snapshots render for populated and empty Hermes homes
* panel selection is honored in both output modes
* snapshots never write under the Hermes home (read-only invariant)
* the distribution ships its runtime modules, ``py.typed`` marker, exact
  runtime dependency pins, and metadata matching ``--version``
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from importlib import metadata
from pathlib import Path

_QUOTED_LITERAL_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
_EXTRA_TOKEN_RE = re.compile(r"\bextra\b")
_EXACT_PIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\s*==\s*[A-Za-z0-9._+-]+$")

REQUIRED_DIST_FILES = (
    "hermesd/__main__.py",
    "hermesd/collector.py",
    "hermesd/collect/system.py",
    "hermesd/panels/overview.py",
    "hermesd/py.typed",
)


def _check(condition: object, message: str) -> None:
    """Fail the smoke run; unlike ``assert`` this survives ``python -O``."""
    if not condition:
        raise SystemExit(message)


def hermesd(
    *args: str, home: Path | None = None, console_script: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run the installed CLI from an isolated cwd, never the source tree."""
    command = (
        [str(Path(sys.executable).with_name("hermesd"))]
        if console_script
        else [sys.executable, "-I", "-m", "hermesd"]
    )
    if home is not None:
        command += ["--hermes-home", str(home)]
    with tempfile.TemporaryDirectory(prefix="hermesd-smoke-cwd-") as working_directory:
        return subprocess.run(
            [*command, *args],
            capture_output=True,
            text=True,
            cwd=working_directory,
            check=False,
        )


def build_home(root: Path, *, populated: bool) -> Path:
    home = root / ".hermes"
    home.mkdir(parents=True)
    if not populated:
        return home
    for name in ("logs", "sessions", "skills", "memories", "cron", "cron/output"):
        (home / name).mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "model:\n  default: smoke-model\n  provider: smoke-provider\ndisplay:\n  skin: default\n",
        encoding="utf-8",
    )
    (home / "logs" / "agent.log").write_text(
        "2026-09-13 12:00:00,000 - hermes - INFO - smoke log line one\n"
        "2026-09-13 12:00:01,000 - hermes - INFO - smoke log line two\n",
        encoding="utf-8",
    )
    skill_dir = home / "skills" / "notes" / "readme"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: readme\ndescription: Smoke fixture skill\n---\nBody\n",
        encoding="utf-8",
    )
    return home


def _seed_wal_state_db(home: Path) -> sqlite3.Connection:
    """Create a WAL-mode state.db and keep a connection open so -wal stays present."""
    conn = sqlite3.connect(str(home / "state.db"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE sessions ("
        "id TEXT PRIMARY KEY, source TEXT, model TEXT, started_at REAL, "
        "message_count INTEGER, tool_call_count INTEGER, input_tokens INTEGER, "
        "output_tokens INTEGER)"
    )
    conn.execute(
        "INSERT INTO sessions VALUES ('smoke-s1', 'cli', 'smoke-model', 1700000000.0, 2, 1, 100, 50)"
    )
    conn.commit()
    return conn


@contextlib.contextmanager
def _populated_wal_db(home: Path, *, populated: bool) -> Iterator[None]:
    if not populated:
        yield
        return
    conn = _seed_wal_state_db(home)
    try:
        yield
    finally:
        conn.close()


def _is_extra_requirement(requirement: str) -> bool:
    if ";" not in requirement:
        return False
    marker = requirement.split(";", 1)[1]
    unquoted = _QUOTED_LITERAL_RE.sub('""', marker)
    return _EXTRA_TOKEN_RE.search(unquoted) is not None


def _is_exact_pin(requirement: str) -> bool:
    if ";" in requirement:
        return False
    return _EXACT_PIN_RE.fullmatch(requirement.strip()) is not None


def snapshot_state(home: Path) -> dict[Path, str]:
    state: dict[Path, str] = {}
    for path in sorted(home.rglob("*")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        state[path.relative_to(home)] = digest
    return state


def check_missing_home(home: Path) -> None:
    """Verify the installed CLI rejects an absent Hermes home without creating it."""
    result = hermesd("--snapshot", "--no-color", home=home)
    _check(result.returncode == 1, f"missing home: unexpected exit {result.returncode}")
    _check(not result.stdout, f"missing home: unexpected output: {result.stdout!r}")
    _check("does not exist" in result.stderr, f"missing home: wrong error: {result.stderr!r}")
    _check(not home.exists(), "missing home: hermesd created the absent home")


def check_export_error(home: Path) -> None:
    """An installed console script reports a failed export in one line."""
    parent = home.parent / "regular-file"
    parent.write_text("keep me", encoding="utf-8")
    output = parent / "snapshot.txt"
    for console_script in (False, True):
        result = hermesd("--snapshot-file", str(output), home=home, console_script=console_script)
        _check(result.returncode == 1, f"failed export: unexpected exit {result.returncode}")
        errors = result.stderr.splitlines()
        _check(
            len(errors) == 1 and errors[0].startswith("Error: "),
            f"failed export: expected one error line, got {result.stderr!r}",
        )
        _check(not result.stdout, "failed export: unexpected output")
    _check(parent.read_text(encoding="utf-8") == "keep me", "failed export changed its parent")


def check_snapshots(home: Path, label: str, *, populated: bool) -> None:
    before = snapshot_state(home)

    overview = hermesd("--snapshot", "--no-color", home=home)
    _check(overview.returncode == 0, f"{label}: overview failed: {overview.stderr}")
    _check(overview.stdout.strip(), f"{label}: empty overview output")

    full_json = hermesd("--snapshot-format", "json", home=home)
    _check(full_json.returncode == 0, f"{label}: full JSON failed: {full_json.stderr}")
    payload = json.loads(full_json.stdout)
    _check(payload["panel_num"] is None, f"{label}: unexpected panel annotation")
    state = payload.get("state")
    _check(isinstance(state, dict), f"{label}: JSON payload missing state")
    if populated:
        _check(state["config"]["model"] == "smoke-model", f"{label}: fixture model not collected")
        _check(
            state["config"]["provider"] == "smoke-provider",
            f"{label}: fixture provider not collected",
        )
        _check(
            state["skills_memory"]["skills"]
            == [
                {
                    "category": "notes",
                    "description": "Smoke fixture skill",
                    "name": "readme",
                }
            ],
            f"{label}: fixture skill not collected",
        )
        _check(
            [line["message"] for line in state["logs"]["agent_lines"]]
            == [
                "smoke log line one",
                "smoke log line two",
            ],
            f"{label}: fixture logs not collected",
        )

    panel_json = hermesd("--snapshot-format", "json", "--snapshot-panel", "12", home=home)
    _check(panel_json.returncode == 0, f"{label}: panel JSON failed: {panel_json.stderr}")
    payload = json.loads(panel_json.stdout)
    _check(payload["panel_num"] == 12, f"{label}: panel number not annotated")
    _check(payload["panel_name"] == "Operations", f"{label}: wrong panel name")

    panel_text = hermesd("--snapshot-panel", "8", "--no-color", home=home)
    _check(panel_text.returncode == 0, f"{label}: panel text failed: {panel_text.stderr}")
    _check("[8] Logs" in panel_text.stdout, f"{label}: wrong text panel output")
    if populated:
        _check("smoke log line two" in panel_text.stdout, f"{label}: fixture log not rendered")

    after = snapshot_state(home)
    changed = {key for key in before if before[key] != after.get(key)} | (set(before) ^ set(after))
    _check(
        not changed,
        f"{label}: hermesd wrote under the Hermes home (read-only invariant): {sorted(changed)}",
    )


def check_distribution() -> str:
    version_output = hermesd("--version")
    _check(version_output.returncode == 0, f"--version failed: {version_output.stderr}")
    _check(str(version_output.stdout).strip(), "--version printed nothing")

    dist_version = metadata.version("hermesd")
    _check(
        dist_version in version_output.stdout,
        f"--version output {version_output.stdout!r} does not report metadata version "
        f"{dist_version}",
    )

    dist_files = {str(path) for path in (metadata.files("hermesd") or [])}
    missing = [name for name in REQUIRED_DIST_FILES if name not in dist_files]
    _check(not missing, f"distribution is missing required files: {missing}")

    runtime_requirements = [
        requirement
        for requirement in (metadata.requires("hermesd") or [])
        if not _is_extra_requirement(requirement)
    ]
    _check(runtime_requirements, "distribution metadata lists no runtime requirements")
    unpinned = [
        requirement for requirement in runtime_requirements if not _is_exact_pin(requirement)
    ]
    _check(not unpinned, f"runtime requirements are not exact pins: {unpinned}")
    return dist_version


def main() -> int:
    import sysconfig

    import hermesd

    # The import must come from this environment's site-packages, never from
    # a source checkout that happens to be on sys.path.
    purelib = Path(sysconfig.get_paths()["purelib"]).resolve()
    origin = Path(hermesd.__file__).resolve()
    _check(
        origin.is_relative_to(purelib),
        f"hermesd imported from {origin}, not the installing environment's {purelib}",
    )

    version = check_distribution()

    with tempfile.TemporaryDirectory(prefix="hermesd-smoke-home-") as directory:
        root = Path(directory)
        check_missing_home(root / "missing")
        populated_home = build_home(root / "populated", populated=True)
        with _populated_wal_db(populated_home, populated=True):
            check_snapshots(populated_home, "populated home", populated=True)
        empty_home = build_home(root / "empty", populated=False)
        check_snapshots(empty_home, "empty home", populated=False)
        check_export_error(empty_home)

    print(f"installed smoke OK: hermesd {version} (text/JSON snapshots, panels, read-only)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
