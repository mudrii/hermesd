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
import errno
import json
import os
import shlex
import stat
from collections.abc import Iterable
from itertools import islice
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, SequenceNode

from hermesd.collect.common import (
    _MAX_TEXT_READ_BYTES,
    _coerce_finite_float_or_none,
    _exists_strict,
    _iso_to_epoch,
    _open_regular_file,
    _path_is_within,
    _path_resolves_under,
    _printable_capped,
    _read_text_capped,
    _safe_capped_file,
    _safe_child_path,
)

_MAX_SCAN_ENTRIES = 200
_MAX_LSP_SERVERS = 32
_MAX_LEAF_DEPTH = 16
_MANAGED_CONFIG_MAX_ITEMS = 10_000
_YAML_MERGE_TAG = "tag:yaml.org,2002:merge"
_HOOK_SCRIPT_SUFFIXES = (
    ".sh",
    ".bash",
    ".zsh",
    ".fish",
    ".py",
    ".pyw",
    ".rb",
    ".pl",
    ".lua",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
)
# Upstream cap (plugins/platforms/telegram/telegram_flood_cooldown.py:30).
_TELEGRAM_MAX_WINDOW_SECONDS = 300.0


class _ManagedConfigLoader(yaml.SafeLoader):
    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._remaining = _MANAGED_CONFIG_MAX_ITEMS
        self._merging: set[MappingNode] = set()
        self._merged: set[MappingNode] = set()

    def _charge(self, count: int) -> None:
        self._remaining -= count
        if self._remaining < 0:
            raise RuntimeError("managed config exceeds the YAML item limit")

    def compose_node(self, parent: Node | None, index: object) -> Node | None:
        self._charge(1)
        return super().compose_node(parent, index)  # type: ignore[arg-type]  # PyYAML accepts key nodes and None.

    def flatten_mapping(self, node: MappingNode) -> None:
        if node in self._merged:
            return
        if node in self._merging:
            raise RuntimeError("managed config contains a recursive YAML merge")
        self._merging.add(node)
        # Cap the expanded entries before SafeLoader copies the merge inputs.
        for key, value in node.value:
            if key.tag != _YAML_MERGE_TAG:
                continue
            for source in value.value if isinstance(value, SequenceNode) else (value,):
                if isinstance(source, MappingNode):
                    self.flatten_mapping(source)
                    self._charge(len(source.value))
        super().flatten_mapping(node)
        self._merging.remove(node)
        self._merged.add(node)


def _count_leaf_keys(value: dict[object, object]) -> int:
    """Count leaf paths, including each occurrence of a shared alias."""
    remaining = _MANAGED_CONFIG_MAX_ITEMS
    ancestors: set[int] = set()

    def visit(mapping: dict[object, object], depth: int) -> int:
        nonlocal remaining
        identity = id(mapping)
        if identity in ancestors:
            raise RuntimeError("managed config contains a recursive YAML mapping")
        remaining -= len(mapping)
        if remaining < 0 or depth >= _MAX_LEAF_DEPTH:
            raise RuntimeError("managed config exceeds the YAML traversal limit")
        ancestors.add(identity)
        total = 0
        for child in mapping.values():
            if isinstance(child, dict) and child:
                total += visit(child, depth + 1)
            elif child is not None:
                total += 1
        ancestors.remove(identity)
        return total

    return visit(value, 0)


def _read_managed_config(path: Path | None) -> tuple[bool, int]:
    """Read IT-managed ``config.yaml`` (locked leaf count only, never ``.env``)."""
    if path is None:
        return False, 0
    try:
        with _open_regular_file(path) as handle:
            contents = handle.read(_MAX_TEXT_READ_BYTES + 1)
    except FileNotFoundError:
        return False, 0
    except OSError:
        raise RuntimeError("managed config is unreadable") from None
    if len(contents) > _MAX_TEXT_READ_BYTES:
        raise RuntimeError("managed config exceeds the byte limit")
    try:
        loader = _ManagedConfigLoader(contents.decode("utf-8-sig"))
        try:
            parsed = loader.get_single_data()
        finally:
            loader.dispose()
    except (yaml.YAMLError, RecursionError, ValueError):
        raise RuntimeError("managed config is not valid YAML") from None
    if parsed is None:
        return True, 0
    if not isinstance(parsed, dict):
        raise RuntimeError("managed config must be a YAML mapping")
    return True, _count_leaf_keys(parsed)


def _security_metadata(path: Path, root: Path, description: str) -> os.stat_result | None:
    """Inspect a confined entry without following its last component."""
    try:
        if path.parent == root or _path_is_within(path.parent, root):
            return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        raise RuntimeError(f"{description} metadata is unreadable") from None
    return None


def _read_security_json(
    path: Path, root: Path, description: str
) -> dict[str, object] | list[object] | None:
    """Parse a bounded document for immediate projection, with sanitized failures."""
    metadata = _security_metadata(path, root, description)
    if metadata is None or not stat.S_ISREG(metadata.st_mode):
        return None
    if metadata.st_size > _MAX_TEXT_READ_BYTES:
        raise RuntimeError(f"{description} exceeds the byte limit")
    try:
        with _open_regular_file(path) as handle:
            raw = handle.read(_MAX_TEXT_READ_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise RuntimeError(f"{description} is unreadable") from None
    if len(raw) > _MAX_TEXT_READ_BYTES:
        raise RuntimeError(f"{description} exceeds the byte limit")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise RuntimeError(f"{description} is malformed") from None
    if not isinstance(data, dict | list):
        raise RuntimeError(f"{description} has an invalid JSON shape")
    return data


def _read_shell_hooks_allowlist(path: Path, profile_home: Path) -> tuple[bool, int, int]:
    """Parse PROFILE ``shell-hooks-allowlist.json`` for entry count and script mtime drift.

    Command strings are never retained; only confined script metadata is examined.
    """
    data = _read_security_json(path, profile_home, "Shell hook allowlist")
    if data is None:
        return False, 0, 0
    entries: Iterable[object] = ()
    if isinstance(data, dict):
        raw_entries = data.get("approvals")
        if raw_entries is None:
            raw_entries = data.get("entries") or data.get("hooks") or data.get("allowlist")
        if isinstance(raw_entries, list):
            entries = raw_entries
        elif isinstance(raw_entries, dict):
            entries = raw_entries.values()
        elif raw_entries is not None:
            raise RuntimeError("Shell hook allowlist has invalid approvals")
    else:
        entries = data
    count = 0
    drift = 0
    for item in islice(entries, _MAX_SCAN_ENTRIES):
        if not isinstance(item, dict):
            continue
        count += 1
        script_path_raw = item.get("script_path") or item.get("path")
        if "script_mtime_at_approval" in item:
            raw_mtime = item["script_mtime_at_approval"]
        else:
            raw_mtime = item["script_mtime"] if "script_mtime" in item else item.get("mtime")
        recorded_mtime = _iso_to_epoch(raw_mtime)
        if recorded_mtime is None:
            recorded_mtime = _coerce_finite_float_or_none(raw_mtime)
        if recorded_mtime is None:
            continue
        if not isinstance(script_path_raw, str):
            script_path_raw = _shell_hook_script_token(item.get("command"))
        live_mtime = _confined_hook_mtime(script_path_raw, profile_home)
        if live_mtime is not None and abs(live_mtime - recorded_mtime) > 1e-3:
            drift += 1
    return True, count, drift


def _shell_hook_script_token(command: object) -> str:
    if not isinstance(command, str):
        return ""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ""
    if not tokens:
        return ""
    return (
        next((part for part in tokens if part.lower().endswith(_HOOK_SCRIPT_SUFFIXES)), "")
        or next((part for part in tokens if "/" in part or part.startswith("~")), "")
        or tokens[0]
    )


def _confined_hook_mtime(raw_path: str, profile_home: Path) -> float | None:
    if not raw_path or "\x00" in raw_path or os.name != "posix":
        return None
    profile_home = profile_home.absolute()
    path = Path(raw_path)
    if raw_path.startswith("~/"):
        try:
            path = path.expanduser()
        except RuntimeError:
            return None
    if not path.is_absolute() or not path.is_relative_to(profile_home):
        return None
    parts = path.relative_to(profile_home).parts
    if not parts or ".." in parts:
        return None
    # Walk each directory with a no-follow descriptor so swapping an ancestor
    # after the scope check cannot redirect the mtime probe outside the profile.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        parent_fd = os.open(profile_home, flags)
        try:
            for part in parts[:-1]:
                child_fd = os.open(part, flags, dir_fd=parent_fd)
                os.close(parent_fd)
                parent_fd = child_fd
            metadata = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            return metadata.st_mtime if stat.S_ISREG(metadata.st_mode) else None
        finally:
            os.close(parent_fd)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise RuntimeError("Approved shell hook metadata is unreadable") from None


def _read_vault_status(vault_dir: Path, profile_home: Path) -> tuple[bool, str, bool | None]:
    """Reports key-file or keychain pointer posture without reading key or ciphertext."""
    directory = _security_metadata(vault_dir, profile_home, "Vault directory")
    if directory is None or not stat.S_ISDIR(directory.st_mode):
        return False, "", None
    # A legacy key file takes precedence over a keychain reference upstream.
    key = _security_metadata(vault_dir / "vault.key", profile_home, "Vault key")
    if key is not None and stat.S_ISREG(key.st_mode):
        return True, "file", key.st_mode & 0o077 == 0

    path = vault_dir / "vault.keyref"
    pointer = _security_metadata(path, profile_home, "Vault keychain reference")
    if pointer is not None and stat.S_ISREG(pointer.st_mode):
        data = _read_security_json(path, profile_home, "Vault keychain reference")
        if data is not None:
            if not isinstance(data, dict) or data.get("storage") != "keychain":
                raise RuntimeError("Vault keychain reference has invalid storage")
            account, owner = data.get("account"), data.get("vault_dir")
            if (
                not isinstance(account, str)
                or not account.strip()
                or (owner is not None and (not isinstance(owner, str) or not owner.strip()))
            ):
                raise RuntimeError("Vault keychain reference has invalid coordinates")
            return True, "keychain", pointer.st_mode & 0o077 == 0

    encrypted = _security_metadata(vault_dir / "vault.json.enc", profile_home, "Vault ciphertext")
    return encrypted is not None and stat.S_ISREG(encrypted.st_mode), "", None


def _read_mcp_event_subscriptions(
    path: Path, profile_home: Path, *, now: float
) -> tuple[int, int, int]:
    """Count persisted subscriptions, explicit expirations, and renewal deadlines.

    Secrets and raw callback URLs are never retained.
    """
    data = _read_security_json(path, profile_home, "MCP event subscriptions")
    if data is None:
        return 0, 0, 0
    if not isinstance(data, dict):
        raise RuntimeError("MCP event subscriptions have an invalid JSON shape")
    items = data.get("subscriptions")
    if items is None and "subscriptions" not in data:
        items = data
    if not isinstance(items, dict):
        raise RuntimeError("MCP event subscriptions have an invalid JSON shape")
    total = 0
    expired = 0
    renewal_due = 0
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
            continue
        refresh_before = _iso_to_epoch(entry.get("refresh_before"))
        if refresh_before is None:
            continue
        granted_at = _coerce_finite_float_or_none(entry.get("granted_at"))
        # tools/mcp_tool_events.py renews at 80% of the grant's lifetime,
        # or one minute before refresh_before, whichever is sooner.
        due_at = refresh_before
        if granted_at is not None:
            due_at = min(granted_at + 0.8 * (refresh_before - granted_at), refresh_before - 60)
        if due_at <= now:
            renewal_due += 1
    return total, expired, renewal_due


def _read_telegram_flood_cooldowns(profile_home: Path, *, now: float) -> tuple[int, float | None]:
    """Aggregate active 429 flood cooldowns across PROFILE ``telegram_flood_cooldown_*.json``.

    Returns ``(active_chat_count, max_remaining_seconds)``. Raw chat IDs are never retained.
    """
    active_count = 0
    max_remaining: float | None = None
    try:
        with os.scandir(profile_home) as entries:
            files = [
                Path(entry.path)
                for entry in islice(entries, _MAX_SCAN_ENTRIES)
                if entry.name.startswith("telegram_flood_cooldown_")
                and entry.name.endswith(".json")
            ]
    except FileNotFoundError:
        return 0, None
    except OSError:
        raise RuntimeError("Telegram flood cooldown directory is unreadable") from None
    for path in files:
        data = _read_security_json(path, profile_home, "Telegram flood cooldown")
        if data is None:
            continue
        if not isinstance(data, dict):
            raise RuntimeError("Telegram flood cooldown has an invalid JSON shape")
        if "until" not in data:
            continue
        until = data["until"]
        if not isinstance(until, dict):
            raise RuntimeError("Telegram flood cooldown has invalid deadlines")
        for deadline in islice(until.values(), _MAX_SCAN_ENTRIES):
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
                    clean_name = _printable_capped(entry.name, 64)
                    if clean_name:
                        names.append(clean_name)
            except OSError:
                continue
    return sorted(set(names))[:_MAX_LSP_SERVERS]


def _read_webapp_sign_in_registered(path: Path, profile_home: Path) -> bool:
    """True when the profile has its own registered Web Access portal client.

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
        if isinstance(data, dict):
            client_id, portal = data.get("client_id"), data.get("portal")
            return (
                data.get("own_client") is True
                and isinstance(client_id, str)
                and client_id.startswith("agent:")
                and isinstance(portal, str)
                and bool(portal)
            )
    return False


def _read_advisory_banner_seen(path: Path, profile_home: Path) -> bool:
    """Stat-only presence check for PROFILE ``cache/advisory_banner_seen``."""
    return (
        _safe_child_path(path, profile_home)
        and _exists_strict(path)
        and not path.is_symlink()
        and path.is_file()
    )
