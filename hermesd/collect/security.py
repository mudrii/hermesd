"""Read-only security posture, managed scope, shell hooks, vault, MCP events,
Telegram flood cooldowns, and LSP binary inventory readers.

Strict safety invariants:
* Never opens or reads ``/etc/hermes/.env``, ``vault/vault.key``,
  ``vault/vault.json.enc``, ``webapp/session-token``, or any bearer token file.
* Never retains raw shell hook commands, webhook secrets, MCP event secrets,
  or raw Telegram ``chat_id`` identifiers.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from itertools import islice
from pathlib import Path
from typing import Any

import yaml

from hermesd.collect.common import (
    _MAX_TEXT_READ_BYTES,
    _as_dict,
    _coerce_finite_float_or_none,
    _exists_strict,
    _iso_to_epoch,
    _open_regular_file,
    _path_resolves_under,
    _read_text_capped,
    _safe_capped_file,
    _safe_child_path,
)

_MAX_SCAN_ENTRIES = 200
_MAX_LSP_SERVERS = 32
_MAX_LEAF_DEPTH = 16
# Upstream cap (plugins/platforms/telegram/telegram_flood_cooldown.py:30).
_TELEGRAM_MAX_WINDOW_SECONDS = 300.0


def _count_leaf_keys(value: object, *, _depth: int = 0) -> int:
    """Count non-empty leaf config keys in a managed-scope YAML mapping."""
    if not isinstance(value, dict) or _depth >= _MAX_LEAF_DEPTH:
        return 0
    total = 0
    for child in value.values():
        if isinstance(child, dict) and child:
            total += _count_leaf_keys(child, _depth=_depth + 1)
        elif child is not None:
            total += 1
    return total


def _read_managed_config(path: Path | None) -> tuple[bool, int]:
    """Read IT-managed ``config.yaml`` (locked leaf count only, never ``.env``)."""
    if path is None:
        return False, 0
    try:
        if path.is_symlink() or not _exists_strict(path) or not path.is_file():
            return False, 0
        with _open_regular_file(path) as handle:
            raw = handle.read(_MAX_TEXT_READ_BYTES).decode("utf-8-sig", errors="replace")
    except OSError:
        return False, 0
    if not raw.strip():
        return True, 0
    try:
        parsed = yaml.safe_load(raw)
    except (yaml.YAMLError, RecursionError):
        return True, 0
    if not isinstance(parsed, dict):
        return True, 0
    return True, _count_leaf_keys(parsed)


def _read_shell_hooks_allowlist(path: Path, profile_home: Path) -> tuple[bool, int, int]:
    """Parse PROFILE ``shell-hooks-allowlist.json`` for entry count and script mtime drift.

    Command strings are never retained; script files are ``lstat``'d only (never read).
    """
    if not _safe_child_path(path, profile_home) or not _exists_strict(path) or not path.is_file():
        return False, 0, 0
    if not _safe_capped_file(path, profile_home):
        return True, 0, 0
    raw = _read_text_capped(path, profile_home)
    if not raw:
        return True, 0, 0
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        return True, 0, 0
    entries: list[Any] = []
    if isinstance(data, dict):
        raw_entries = data.get("entries") or data.get("hooks") or data.get("allowlist")
        if isinstance(raw_entries, list):
            entries = raw_entries
        elif isinstance(raw_entries, dict):
            entries = list(raw_entries.values())
    elif isinstance(data, list):
        entries = data
    count = 0
    drift = 0
    for item in entries[:_MAX_SCAN_ENTRIES]:
        if not isinstance(item, dict):
            continue
        count += 1
        script_path_raw = item.get("script_path") or item.get("path")
        recorded_mtime = _coerce_finite_float_or_none(
            item.get("script_mtime") if "script_mtime" in item else item.get("mtime")
        )
        if not isinstance(script_path_raw, str) or not script_path_raw.strip():
            continue
        if recorded_mtime is None:
            continue
        try:
            st = os.lstat(script_path_raw)
        except OSError:
            drift += 1
            continue
        if abs(st.st_mtime - recorded_mtime) > 1e-3:
            drift += 1
    return True, count, drift


def _read_vault_status(vault_dir: Path, profile_home: Path) -> tuple[bool, str, bool | None]:
    """Stat-only posture of PROFILE ``vault/`` — NEVER reads ``vault.key`` or ``vault.json.enc``."""
    if not _safe_child_path(vault_dir, profile_home) or not vault_dir.is_dir():
        return False, "", None
    key_path = vault_dir / "vault.key"
    keyref_path = vault_dir / "vault.keyref"
    enc_path = vault_dir / "vault.json.enc"

    def _safe_lstat(candidate: Path) -> os.stat_result | None:
        if candidate.is_symlink() or not _path_resolves_under(candidate, vault_dir):
            return None
        try:
            st = os.lstat(candidate)
        except OSError:
            return None
        return st if stat.S_ISREG(st.st_mode) else None

    key_st = _safe_lstat(key_path)
    keyref_st = _safe_lstat(keyref_path)
    enc_st = _safe_lstat(enc_path)
    if key_st is None and keyref_st is None and enc_st is None:
        return False, "", None
    if key_st is not None:
        mode_safe = (stat.S_IMODE(key_st.st_mode) & 0o077) == 0
        return True, "file", mode_safe
    if keyref_st is not None:
        return True, "keychain", True
    return True, "", None


def _read_mcp_event_subscriptions(path: Path, profile_home: Path, *, now: float) -> tuple[int, int]:
    """Count total and expired entries in PROFILE ``mcp_event_subscriptions.json``.

    Secrets and raw callback URLs are never retained.
    """
    if not _safe_child_path(path, profile_home) or not _exists_strict(path) or not path.is_file():
        return 0, 0
    if not _safe_capped_file(path, profile_home):
        return 0, 0
    raw = _read_text_capped(path, profile_home)
    if not raw:
        return 0, 0
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        return 0, 0
    if not isinstance(data, dict):
        return 0, 0
    items = data.get("subscriptions") if isinstance(data.get("subscriptions"), dict) else data
    if not isinstance(items, dict):
        return 0, 0
    total = 0
    expired = 0
    for entry in islice(items.values(), _MAX_SCAN_ENTRIES):
        if not isinstance(entry, dict):
            continue
        total += 1
        raw_exp = entry.get("expires_at")
        exp_epoch = _coerce_finite_float_or_none(raw_exp)
        if exp_epoch is None and isinstance(raw_exp, str):
            exp_epoch = _iso_to_epoch(raw_exp)
        if exp_epoch is not None and exp_epoch <= now:
            expired += 1
    return total, expired


def _read_telegram_flood_cooldowns(profile_home: Path, *, now: float) -> tuple[int, float | None]:
    """Aggregate active 429 flood cooldowns across PROFILE ``telegram_flood_cooldown_*.json``.

    Returns ``(active_chat_count, max_remaining_seconds)``. Raw chat IDs are never retained.
    """
    if not _exists_strict(profile_home) or not profile_home.is_dir():
        return 0, None
    active_count = 0
    max_remaining: float | None = None
    with contextlib.suppress(OSError):
        for entry in islice(profile_home.iterdir(), _MAX_SCAN_ENTRIES):
            name = entry.name
            if not (name.startswith("telegram_flood_cooldown_") and name.endswith(".json")):
                continue
            if entry.is_symlink() or not _path_resolves_under(entry, profile_home):
                continue
            if not _safe_capped_file(entry, profile_home):
                continue
            raw = _read_text_capped(entry, profile_home)
            if not raw:
                continue
            with contextlib.suppress(json.JSONDecodeError, RecursionError):
                data = json.loads(raw)
                until_map = _as_dict(data.get("until")) if isinstance(data, dict) else {}
                for deadline in islice(until_map.values(), _MAX_SCAN_ENTRIES):
                    epoch = _coerce_finite_float_or_none(deadline)
                    if epoch is None or epoch <= now:
                        continue
                    remaining = min(epoch - now, _TELEGRAM_MAX_WINDOW_SECONDS)
                    active_count += 1
                    if max_remaining is None or remaining > max_remaining:
                        max_remaining = remaining
    return active_count, max_remaining


def _read_lsp_installed_servers(lsp_bin_dir: Path, profile_home: Path) -> list[str]:
    """Stat-only sorted list of server binary names under PROFILE ``lsp/bin/``."""
    if not _safe_child_path(lsp_bin_dir, profile_home) or not lsp_bin_dir.is_dir():
        return []
    names: list[str] = []
    with contextlib.suppress(OSError):
        for entry in islice(lsp_bin_dir.iterdir(), _MAX_SCAN_ENTRIES):
            if entry.name.startswith("."):
                continue
            try:
                # Allow symlinks inside lsp/ (e.g. node_modules/.bin shims), skip escapes.
                if entry.is_symlink() and not _path_resolves_under(entry, profile_home):
                    continue
                if entry.is_file():
                    names.append(entry.name[:64])
            except OSError:
                continue
    return sorted(set(names))[:_MAX_LSP_SERVERS]


def _read_webapp_sign_in_registered(path: Path, profile_home: Path) -> bool:
    """True when PROFILE ``webapp/sign-in-registration.json`` is a readable registration object.

    Never touches ``webapp/session-token`` or any native sign-in token file.
    """
    if not _safe_child_path(path, profile_home) or not _exists_strict(path) or not path.is_file():
        return False
    if not _safe_capped_file(path, profile_home):
        return False
    raw = _read_text_capped(path, profile_home)
    if not raw:
        return False
    with contextlib.suppress(json.JSONDecodeError, RecursionError):
        data = json.loads(raw)
        if isinstance(data, dict) and bool(data.get("client_id") or data.get("portal")):
            return True
    return False


def _read_advisory_banner_seen(path: Path, profile_home: Path) -> bool:
    """Stat-only presence check for PROFILE ``cache/advisory_banner_seen``."""
    return (
        _safe_child_path(path, profile_home)
        and _exists_strict(path)
        and not path.is_symlink()
        and path.is_file()
    )


def _session_yolo_mode(raw: object) -> bool:
    """Extract ``yolo_mode`` boolean from ``sessions.model_config`` JSON column."""
    if not isinstance(raw, str) or not raw.strip():
        return False
    if len(raw.encode("utf-8", errors="replace")) > 65_536:
        return False
    with contextlib.suppress(json.JSONDecodeError, RecursionError):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed.get("yolo_mode") is True
    return False
