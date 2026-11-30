"""Content-free inventory of the app-level Desktop plugin root."""

from __future__ import annotations

import json
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from hermesd.collect.common import (
    _MAX_TEXT_READ_BYTES,
    _bounded_directory_paths,
    _excerpt,
    _exists_strict,
    _open_regular_file,
    _path_resolves_under,
    _printable_capped,
    _safe_or_absent_child_path,
)
from hermesd.collect.redaction import _redact_url_capped
from hermesd.models import DesktopPluginInfo

# One lstat for each retained directory and its entry file on every refresh.
# Keep the root bounded because ~/.hermes is untrusted input.
DESKTOP_PLUGIN_LIMIT = 200


@dataclass(frozen=True, slots=True)
class DesktopPluginScan:
    """Bounded inventory and any optional metadata failure."""

    plugins: dict[Path, DesktopPluginInfo] = field(default_factory=dict)
    truncated: bool = False
    metadata_error: str = ""


def _confined_directory(path: Path, root: Path) -> bool:
    try:
        st = path.stat(follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    return _path_resolves_under(path, root)


def _confined_regular_file(path: Path, root: Path) -> bool:
    try:
        st = path.stat(follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    return _path_resolves_under(path, root)


def _read_sidecar_json(path: Path, root: Path) -> dict[str, object]:
    try:
        data = _read_desktop_json(path, root, "desktop plugin metadata")
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise RuntimeError("desktop plugin metadata is not an object")
    return data


def _read_desktop_json(path: Path, root: Path, description: str) -> object:
    if not _safe_or_absent_child_path(path, root):
        raise RuntimeError(f"{description} is unsafe")
    try:
        with _open_regular_file(path) as handle:
            raw = handle.read(_MAX_TEXT_READ_BYTES + 1)
    except FileNotFoundError:
        raise
    except OSError:
        raise RuntimeError(f"{description} is unreadable") from None
    if len(raw) > _MAX_TEXT_READ_BYTES:
        raise RuntimeError(f"{description} exceeds the byte limit")
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise RuntimeError(f"{description} is malformed") from None


def read_desktop_installed_app_count(path: Path, root: Path) -> int:
    """Count entries without retaining or exporting desktop application paths."""
    try:
        data = _read_desktop_json(path, root, "desktop installed-app registry")
    except FileNotFoundError:
        return 0
    apps = data.get("apps") if isinstance(data, dict) else data
    if not isinstance(apps, list | dict):
        raise RuntimeError("desktop installed-app registry is not a list or map")
    return len(apps)


def read_desktop_plugins(root: Path, hermes_home: Path) -> tuple[list[DesktopPluginInfo], bool]:
    """Read the desktop plugin inventory, requiring readable metadata."""
    scan = scan_desktop_plugins(root, hermes_home)
    if scan.metadata_error:
        raise RuntimeError(scan.metadata_error)
    return list(scan.plugins.values()), scan.truncated


def scan_desktop_plugins(
    root: Path,
    hermes_home: Path,
    *,
    previous: Mapping[Path, DesktopPluginInfo] | None = None,
) -> DesktopPluginScan:
    """Return root ``<name>/plugin.js`` entries without reading JavaScript.

    The app-level root and marker are defined by
    ``apps/desktop/electron/desktop-plugins-root.ts:1-38``. Desktop extensions
    belong to the local app, not the selected agent profile. ``plugin.js`` is
    never opened; only optional ``.hermes-package.json`` and
    ``.hermes-origin.json`` metadata sidecars are parsed for version/origin/pairing.
    An unreadable sidecar falls back to the affected entry's prior metadata.
    """
    if root.is_symlink() or not _path_resolves_under(root, hermes_home):
        raise RuntimeError("desktop plugin root is unsafe")
    if not _exists_strict(root):
        return DesktopPluginScan()
    if not _confined_directory(root, hermes_home):
        raise RuntimeError("desktop plugin root is not a confined directory")

    entries = _bounded_directory_paths(root, DESKTOP_PLUGIN_LIMIT + 1)
    truncated = len(entries) > DESKTOP_PLUGIN_LIMIT
    plugins: dict[Path, DesktopPluginInfo] = {}
    metadata_error = ""
    for child in sorted(entries[:DESKTOP_PLUGIN_LIMIT], key=lambda path: path.name):
        if not _confined_directory(child, root):
            continue
        if not _confined_regular_file(child / "plugin.js", root):
            continue
        try:
            plugins[child] = _read_plugin_metadata(child, root)
        except RuntimeError as exc:
            metadata_error = str(exc)
            cached = previous.get(child) if previous is not None else None
            plugins[child] = cached or DesktopPluginInfo(name=_printable_capped(child.name, 120))
    return DesktopPluginScan(plugins, truncated, metadata_error)


def _read_plugin_metadata(child: Path, root: Path) -> DesktopPluginInfo:
    pkg = _read_sidecar_json(child / ".hermes-package.json", root)
    origin = _read_sidecar_json(child / ".hermes-origin.json", root)
    return DesktopPluginInfo(
        name=_printable_capped(child.name, 120),
        package_version=_excerpt(
            origin.get("sha") or origin.get("pin") or pkg.get("sha") or pkg.get("version") or "", 64
        ),
        origin_source=_redact_url_capped(
            origin.get("catalogName") or pkg.get("catalogName") or origin.get("source"), 64
        ),
        paired_agent_plugin=_printable_capped(
            pkg.get("package") or pkg.get("agent_plugin") or pkg.get("plugin_name"), 120
        ),
    )
