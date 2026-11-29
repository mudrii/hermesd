#!/usr/bin/env python3
"""Assert that built wheel metadata pins runtime dependencies exactly.

Published requirements must resolve to the same versions exercised by the
locked CI/dev/Docker environments (audit CI-06): every runtime requirement in
the wheel metadata must be an exact ``==`` pin whose version matches uv.lock,
and the wheel must not carry any undeclared runtime dependency.

Expects exactly one ``dist/hermesd-*.whl`` next to the repository root, i.e.
run this right after ``uv build``.
"""

from __future__ import annotations

import email.parser
import re
import sys
import tomllib
import zipfile
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement

# Runtime dependency names from [project.dependencies] (PEP 503-normalized).
RUNTIME_DEPS = ("pydantic", "pyyaml", "rich")
_QUOTED_LITERAL_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
_EXTRA_TOKEN_RE = re.compile(r"\bextra\b")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_versions(lock_path: Path) -> dict[str, str]:
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    versions: dict[str, str] = {}
    for package in data.get("package", []):
        raw_name = package.get("name")
        if not isinstance(raw_name, str):
            continue
        name = normalize(raw_name)
        if name not in RUNTIME_DEPS:
            continue
        version = package["version"]
        if name in versions and versions[name] != version:
            raise SystemExit(
                f"uv.lock contains conflicting versions for {name}: {versions[name]!r} vs {version!r}"
            )
        versions[name] = version
    missing = sorted(set(RUNTIME_DEPS) - set(versions))
    if missing:
        raise SystemExit(f"uv.lock is missing locked versions for: {', '.join(missing)}")
    return versions


def wheel_requires_dist(wheel_path: Path) -> list[str]:
    with zipfile.ZipFile(wheel_path) as wheel:
        metadata_names = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata_names) != 1:
            raise SystemExit(
                f"expected one dist-info/METADATA in {wheel_path.name}, found {metadata_names}"
            )
        metadata = wheel.read(metadata_names[0]).decode("utf-8")
    # Parse only the RFC 822 header block so lines in the embedded README body
    # (after the first blank line) can never be mistaken for Requires-Dist.
    headers = email.parser.Parser().parsestr(metadata, headersonly=True)
    return [value.strip() for value in headers.get_all("Requires-Dist", [])]


def _has_extra_marker(marker: str) -> bool:
    unquoted = _QUOTED_LITERAL_RE.sub('""', marker)
    return _EXTRA_TOKEN_RE.search(unquoted) is not None


def _parse_requirement(requirement: str) -> Requirement:
    try:
        return Requirement(requirement)
    except InvalidRequirement as exc:
        raise SystemExit(f"unparseable Requires-Dist entry: {requirement!r}") from exc


def split_requirement(requirement: str) -> tuple[str, str] | None:
    """Return (normalized name, version specifier) for one requirement line.

    Entries scoped to an optional extra (``; extra == 'dev'``, including
    compound markers combining an extra with an environment condition) describe
    that extra, not the runtime dependency set, so they return ``None``.
    """
    parsed = _parse_requirement(requirement)
    marker = str(parsed.marker) if parsed.marker is not None else ""
    if marker and _has_extra_marker(marker):
        return None
    return normalize(parsed.name), str(parsed.specifier)


def main() -> int:
    dist = Path("dist")
    wheels = sorted(dist.glob("hermesd-*.whl"))
    if len(wheels) != 1:
        print(
            f"::error::expected exactly one hermesd wheel in {dist}/, found "
            f"{[wheel.name for wheel in wheels]}",
            file=sys.stderr,
        )
        return 1

    locked = locked_versions(Path("uv.lock"))
    requirements = wheel_requires_dist(wheels[0])
    actual: dict[str, list[str]] = {}
    problems: list[str] = []
    for requirement in requirements:
        entry = split_requirement(requirement)
        if entry is None:
            continue
        parsed = _parse_requirement(requirement)
        name, spec = entry
        if parsed.marker is not None:
            problems.append(
                f"runtime dependency {name} must not have an environment marker: {requirement!r}"
            )
        if parsed.extras:
            problems.append(f"runtime dependency {name} must not carry extras: {requirement!r}")
        actual.setdefault(name, []).append(spec)
    unexpected = sorted(set(actual) - set(RUNTIME_DEPS))
    if unexpected:
        problems.append(f"undeclared runtime dependencies in wheel: {', '.join(unexpected)}")
    for name in RUNTIME_DEPS:
        specs = actual.get(name, [])
        expected = f"=={locked[name]}"
        if not specs:
            problems.append(f"{name} missing from wheel metadata")
        elif len(specs) > 1:
            problems.append(f"duplicate runtime dependency in wheel: {name}")
        elif specs[0] != expected:
            problems.append(f"{name} pin {specs[0]!r} does not match locked {expected!r}")

    if problems:
        for problem in problems:
            print(f"::error::{problem}", file=sys.stderr)
        return 1

    pins = ", ".join(f"{name}=={locked[name]}" for name in RUNTIME_DEPS)
    print(f"wheel pins match uv.lock: {pins}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
