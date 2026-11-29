"""Managed llama.cpp local runtime & unified package manager (hermes pm) readers.

Strictly read-only and secret-safe:
- ``runtimes/llamacpp/.api_key`` is NEVER opened or read.
- ``runtimes/llamacpp/server.json["api_key"]`` is immediately dropped.
- ``pastes/paste_*.txt`` and ``backups/*.incomplete.zip`` are stat-only.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from itertools import islice
from pathlib import Path
from stat import S_ISREG
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from hermesd.collect.common import (
    _age_seconds,
    _as_dict,
    _coerce_float,
    _coerce_int,
    _coerce_pid,
    _excerpt,
    _exists_strict,
    _optional_epoch,
    _path_resolves_under,
    _printable_capped,
    _read_text_capped,
    _read_text_capped_strict,
    _safe_capped_file,
    _safe_child_path,
)
from hermesd.collect.operations import (
    InventoryBudget,
    TreeSizeCache,
    _bounded_tree_bytes,
    _cached_tree_bytes,
)
from hermesd.collect.redaction import _redact_url_capped
from hermesd.collect.system import _fingerprint_start_epoch, _worker_identity
from hermesd.file_cache import JsonMapping
from hermesd.models import (
    LocalRuntimePresetDecision,
    LocalRuntimeState,
    PackageManagerState,
    WorkerIdentity,
)

_SCAN_LIMIT = 200
_PRESET_LIMIT = 32
_INSTALL_SCAN_LIMIT = 32
_GGUF_CACHE_TTL_SECONDS = 300.0
_SPLIT_PART_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")


class GGUFInventory(NamedTuple):
    file_count: int = 0
    model_count: int = 0
    size_bytes: int = 0
    truncated: bool = False


class GGUFInventoryCache:
    def __init__(self) -> None:
        self._cached: tuple[Path, int, int, float, GGUFInventory] | None = None

    def read(self, root_home: Path, now: float, budget: InventoryBudget) -> GGUFInventory:
        models = root_home / "models"
        if not models.is_symlink() and not _exists_strict(models):
            models = root_home / "runtimes" / "llamacpp" / "models"
        if not _safe_child_path(models, root_home) or not models.is_dir():
            self._cached = None
            return GGUFInventory()
        info = models.stat()
        signature = (models, info.st_ino, info.st_mtime_ns)
        cached = self._cached
        if (
            cached is not None
            and cached[:3] == signature
            and 0 <= now - cached[3] < _GGUF_CACHE_TTL_SECONDS
        ):
            return cached[4]
        try:
            inventory = _scan_gguf_inventory(models, root_home, budget)
        except OSError:
            if cached is not None and cached[0] == models:
                return cached[4]._replace(truncated=True)
            return GGUFInventory(truncated=True)
        self._cached = (*signature, now, inventory)
        return inventory


def _scan_gguf_inventory(
    models_dir: Path, root_home: Path, budget: InventoryBudget
) -> GGUFInventory:
    filenames: set[str] = set()
    physical_files: set[tuple[int, int]] = set()
    total_bytes = 0
    truncated = False
    assets: Path | None = None
    with os.scandir(models_dir) as entries:
        for entry in entries:
            if not budget.visit():
                truncated = True
                break
            with contextlib.suppress(OSError):
                if entry.name == "assets" and entry.is_dir(follow_symlinks=False):
                    assets = Path(entry.path)
                    continue
                if entry.is_symlink():
                    path = Path(entry.path)
                    if not _path_resolves_under(path, root_home):
                        continue
                info = entry.stat(follow_symlinks=True)
                if not S_ISREG(info.st_mode):
                    continue
                physical_id = (info.st_dev, info.st_ino)
                if physical_id not in physical_files:
                    physical_files.add(physical_id)
                    total_bytes += info.st_size
                if entry.name.lower().endswith(".gguf"):
                    filenames.add(entry.name)
    if assets is not None:
        asset_bytes, assets_truncated = _bounded_tree_bytes(assets, budget=budget)
        total_bytes += asset_bytes
        truncated = truncated or assets_truncated
    split_counts: dict[tuple[str, int], int] = {}
    single_count = 0
    for name in filenames:
        if not name.endswith(".gguf"):
            continue
        part = _SPLIT_PART_RE.search(name)
        if part is None:
            single_count += 1
            continue
        index, total = int(part[1]), int(part[2])
        if 1 <= index <= total:
            key = (name[: part.start()], total)
            split_counts[key] = split_counts.get(key, 0) + 1
    complete_splits = sum(count == total for (_, total), count in split_counts.items())
    return GGUFInventory(len(filenames), single_count + complete_splits, total_bytes, truncated)


def _server_port(base_url: object, legacy_port: object) -> int:
    if isinstance(base_url, str):
        with contextlib.suppress(ValueError):
            url = urlsplit(base_url)
            if url.scheme in {"http", "https"} and url.hostname and url.port:
                return url.port
    port = _coerce_int(legacy_port)
    return port if 0 < port <= 65535 else 0


def _read_local_runtime(
    root_home: Path,
    *,
    cfg: Mapping[str, Any],
    pid_exists: Callable[[int], bool],
    process_start_times: Callable[[Sequence[int]], dict[int, float]],
    read_json: Callable[[Path], JsonMapping],
    inventory: GGUFInventory,
) -> LocalRuntimeState:
    """Read ROOT ``runtimes/llamacpp/`` + ``local_runtime.*`` config."""
    lr_cfg = _as_dict(cfg.get("local_runtime"))
    cfg_enabled = lr_cfg.get("enabled") is True
    cfg_models_max = max(0, _coerce_int(lr_cfg.get("models_max")))

    rt_dir = root_home / "runtimes" / "llamacpp"
    dir_ok = _safe_child_path(rt_dir, root_home) and rt_dir.is_dir()
    if not dir_ok and not cfg_enabled and not cfg_models_max and not any(inventory):
        return LocalRuntimeState()

    server_identity = WorkerIdentity.NONE
    server_pid = 0
    server_port = 0
    server_base_url = ""
    presets: list[LocalRuntimePresetDecision] = []
    window_override_count = 0
    if dir_ok:
        server_path = rt_dir / "server.json"
        if _safe_capped_file(server_path, root_home) and _exists_strict(server_path):
            # Parse directly (never via LastGoodFileCache) so api_key is dropped immediately.
            raw_srv: dict[str, Any] = {}
            with contextlib.suppress(json.JSONDecodeError, ValueError, RecursionError):
                loaded = json.loads(_read_text_capped(server_path, root_home).lstrip("\ufeff"))
                if isinstance(loaded, dict):
                    raw_srv = loaded
            server_pid = _coerce_pid(raw_srv.get("pid"))
            native_birth = raw_srv.get("start_time")
            recorded_birth = _fingerprint_start_epoch(str(native_birth or ""))
            if recorded_birth is None:
                recorded_birth = _optional_epoch(raw_srv.get("create_time"))
            if server_pid > 0 and pid_exists(server_pid):
                observed = process_start_times((server_pid,)) if recorded_birth else {}
                server_identity = _worker_identity(server_pid, recorded_birth, observed, pid_exists)
            elif server_pid > 0:
                server_identity = WorkerIdentity.DEAD
            base_url = raw_srv.get("base_url")
            server_port = _server_port(base_url, raw_srv.get("port"))
            server_base_url = _redact_url_capped(base_url, 200)

        presets_path = rt_dir / "presets.ini"
        if _safe_capped_file(presets_path, root_home) and _exists_strict(presets_path):
            text = _read_text_capped(presets_path, root_home)
            for line in text.splitlines():
                if not line.startswith("# hermes-decision: "):
                    continue
                if len(presets) >= _PRESET_LIMIT:
                    break
                with contextlib.suppress(json.JSONDecodeError, ValueError, RecursionError):
                    fact = json.loads(line.removeprefix("# hermes-decision: "))
                    if isinstance(fact, dict):
                        presets.append(
                            LocalRuntimePresetDecision(
                                model_id=_printable_capped(fact.get("model_id"), 120),
                                window=max(0, _coerce_int(fact.get("window"))),
                                spilled=fact.get("spilled") is True,
                                refusal=_excerpt(fact.get("refusal") or "", 160),
                            )
                        )

        overrides_path = rt_dir / "window_overrides.json"
        if _safe_capped_file(overrides_path, root_home) and _exists_strict(overrides_path):
            window_override_count = len(read_json(overrides_path))

    present = bool(
        cfg_enabled
        or cfg_models_max
        or server_pid
        or server_port
        or presets
        or window_override_count
        or any(inventory)
    )
    return LocalRuntimeState(
        present=present,
        server_running=server_identity is WorkerIdentity.LIVE,
        server_identity=server_identity,
        server_pid=server_pid,
        server_port=server_port,
        server_base_url=server_base_url,
        presets=presets,
        spilled_model_count=sum(1 for p in presets if p.spilled),
        refused_model_count=sum(1 for p in presets if p.refusal),
        window_override_count=window_override_count,
        gguf_file_count=inventory.file_count,
        gguf_model_count=inventory.model_count,
        gguf_total_bytes=inventory.size_bytes,
        gguf_truncated=inventory.truncated,
        config_enabled=cfg_enabled,
        config_models_max=cfg_models_max,
    )


def _read_package_manager(
    *,
    root_home: Path,
    profile_home: Path,
    now: float,
    read_json: Callable[[Path], JsonMapping],
    tree_cache: TreeSizeCache,
    budget: InventoryBudget,
) -> PackageManagerState:
    """Read root package and backup inventory, and profile sandbox, paste and scratch state."""

    def walk(directory: Path) -> tuple[int, bool]:
        snapshot = _cached_tree_bytes(directory, now=now, cache=tree_cache, budget=budget)
        return (0, True) if snapshot is None else snapshot[:2]

    facts_path = root_home / "tools" / "facts.json"
    facts_present = _safe_capped_file(facts_path, root_home) and _exists_strict(facts_path)
    facts = read_json(facts_path) if facts_present else {}
    packages = (
        _as_dict(facts.get("packages")) if "schema" in facts or "packages" in facts else facts
    )
    facts_count = len(packages)
    corrupt_path = root_home / "tools" / "facts.corrupt"
    facts_corrupt = _safe_child_path(corrupt_path, root_home) and _exists_strict(corrupt_path)

    install_count = 0
    env_count = 0
    env_bytes = 0
    env_truncated = False
    inventory_truncated = False
    installs_dir = root_home / "installs"
    if _safe_child_path(installs_dir, root_home) and installs_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(installs_dir) as installs:
            for index, inst in enumerate(islice(installs, _INSTALL_SCAN_LIMIT + 1)):
                if index >= _INSTALL_SCAN_LIMIT or not budget.visit():
                    inventory_truncated = True
                    env_truncated = True
                    break
                if inst.is_symlink() or not inst.is_dir(follow_symlinks=False):
                    continue
                install_count += 1
                envs_dir = Path(inst.path) / "environments"
                if _safe_child_path(envs_dir, root_home) and envs_dir.is_dir():
                    with contextlib.suppress(OSError), os.scandir(envs_dir) as envs:
                        for env_index, env_entry in enumerate(islice(envs, _SCAN_LIMIT + 1)):
                            if env_index >= _SCAN_LIMIT or not budget.visit():
                                inventory_truncated = True
                                env_truncated = True
                                break
                            if env_entry.is_symlink() or not env_entry.is_dir(
                                follow_symlinks=False
                            ):
                                continue
                            env_count += 1
                            sz, trunc = walk(Path(env_entry.path))
                            env_bytes += sz
                            env_truncated = env_truncated or trunc

    partials_files = 0
    partials_bytes = 0
    partials_dir = root_home / "cache" / "partials"
    if _safe_child_path(partials_dir, root_home) and partials_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(partials_dir) as entries:
            for entry in islice(entries, _SCAN_LIMIT):
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                with contextlib.suppress(OSError):
                    partials_bytes += entry.stat(follow_symlinks=False).st_size
                    partials_files += 1

    sandboxes_backends = 0
    sandboxes_bytes = 0
    sandboxes_dir = profile_home / "sandboxes"
    if _safe_child_path(sandboxes_dir, profile_home) and sandboxes_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(sandboxes_dir) as entries:
            for index, entry in enumerate(islice(entries, _SCAN_LIMIT + 1)):
                if index >= _SCAN_LIMIT or not budget.visit():
                    inventory_truncated = True
                    break
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                sandboxes_backends += 1
                sz, truncated = walk(Path(entry.path))
                sandboxes_bytes += sz
                inventory_truncated = inventory_truncated or truncated

    pastes_count = 0
    pastes_bytes = 0
    pastes_pending = 0
    pastes_expired = 0
    pastes_dir = profile_home / "pastes"
    if _safe_child_path(pastes_dir, profile_home) and pastes_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(pastes_dir) as entries:
            for entry in islice(entries, _SCAN_LIMIT):
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if (
                    entry.name == "pending.json"
                    or entry.name.startswith(".")
                    or entry.name.endswith(".lock")
                ):
                    continue
                with contextlib.suppress(OSError):
                    pastes_bytes += entry.stat(follow_symlinks=False).st_size
                    pastes_count += 1
        pending_path = pastes_dir / "pending.json"
        if _safe_capped_file(pending_path, profile_home) and _exists_strict(pending_path):
            # Pending records contain deletion URLs. Keep only the aggregate.
            pdata = json.loads(
                _read_text_capped_strict(pending_path, profile_home).lstrip("\ufeff")
            )
            if isinstance(pdata, list):
                pending_entries = [
                    entry
                    for entry in pdata
                    if isinstance(entry, dict) and {"url", "expire_at"} <= entry.keys()
                ]
            elif isinstance(pdata, dict):
                pending_entries = [entry for entry in pdata.values() if isinstance(entry, dict)]
            else:
                raise ValueError("invalid pending paste journal")
            pastes_pending = len(pending_entries)
            for item in pending_entries:
                raw_expiry = item["expire_at"] if "expire_at" in item else item.get("expires_at")
                exp = _coerce_float(raw_expiry)
                if exp > 0 and exp <= now:
                    pastes_expired += 1

    prune_stuck_path = profile_home / "cache" / "scratch" / ".prune_stuck.json"
    prune_stuck = False
    prune_stuck_age: float | None = None
    if _safe_capped_file(prune_stuck_path, profile_home):
        sdata = read_json(prune_stuck_path)
        records = [record for record in sdata.values() if isinstance(record, dict)]
        legacy_since = _optional_epoch(sdata.get("ts"))
        since = min(
            (ts for record in records if (ts := _optional_epoch(record.get("since"))) is not None),
            default=legacy_since,
        )
        prune_stuck = bool(records) or legacy_since is not None
        prune_stuck_age = _age_seconds(since, now)

    inc_backups = 0
    inc_bytes = 0
    for home in dict.fromkeys((root_home, profile_home)):
        backups_dir = home / "backups"
        if not _safe_child_path(backups_dir, home) or not backups_dir.is_dir():
            continue
        with contextlib.suppress(OSError), os.scandir(backups_dir) as entries:
            for entry in islice(entries, _SCAN_LIMIT):
                if (
                    entry.is_symlink()
                    or not entry.is_file(follow_symlinks=False)
                    or not entry.name.endswith(".incomplete.zip")
                ):
                    continue
                with contextlib.suppress(OSError):
                    inc_bytes += entry.stat(follow_symlinks=False).st_size
                    inc_backups += 1

    present = bool(
        facts_present
        or facts_corrupt
        or install_count
        or partials_files
        or sandboxes_backends
        or pastes_count
        or pastes_pending
        or prune_stuck
        or inc_backups
        or inventory_truncated
    )
    return PackageManagerState(
        present=present,
        tools_facts_present=facts_present,
        tools_facts_count=facts_count,
        tools_facts_corrupt=facts_corrupt,
        install_count=install_count,
        env_count=env_count,
        env_total_bytes=env_bytes,
        env_bytes_truncated=env_truncated,
        inventory_truncated=inventory_truncated or env_truncated,
        partials_bytes=partials_bytes,
        partials_files=partials_files,
        sandboxes_bytes=sandboxes_bytes,
        sandboxes_backend_count=sandboxes_backends,
        pastes_count=pastes_count,
        pastes_bytes=pastes_bytes,
        pastes_pending_count=pastes_pending,
        pastes_expired_pending_count=pastes_expired,
        scratch_prune_stuck=prune_stuck,
        scratch_prune_stuck_age_seconds=prune_stuck_age,
        incomplete_backup_count=inc_backups,
        incomplete_backup_bytes=inc_bytes,
    )
