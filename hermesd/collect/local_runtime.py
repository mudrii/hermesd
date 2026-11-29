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
from collections.abc import Callable, Mapping
from itertools import islice
from pathlib import Path
from typing import Any

from hermesd.collect.common import (
    _age_seconds,
    _as_dict,
    _coerce_float,
    _coerce_int,
    _coerce_pid,
    _excerpt,
    _exists_strict,
    _mtime,
    _path_resolves_under,
    _printable_capped,
    _read_text_capped,
    _read_text_capped_strict,
    _safe_capped_file,
    _safe_child_path,
)
from hermesd.collect.redaction import _redact_url_capped
from hermesd.file_cache import JsonMapping
from hermesd.models import LocalRuntimePresetDecision, LocalRuntimeState, PackageManagerState

_SCAN_LIMIT = 200
_PRESET_LIMIT = 32
_INSTALL_SCAN_LIMIT = 32
_TREE_ENTRY_CAP = 2000


def _bounded_tree_bytes(directory: Path, root: Path) -> tuple[int, bool]:
    """Stat-only bounded recursive size under ``directory`` (never opens files)."""
    if (
        directory.is_symlink()
        or not _path_resolves_under(directory, root)
        or not directory.is_dir()
    ):
        return 0, False
    total = 0
    seen = 0
    truncated = False
    stack = [directory]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    if seen >= _TREE_ENTRY_CAP:
                        truncated = True
                        return total, truncated
                    seen += 1
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, truncated


def _read_gguf_totals(models_dir: Path, root_home: Path) -> tuple[int, int]:
    """Stat-only ``(gguf_file_count, total_bytes)`` under ``runtimes/llamacpp/models/``."""
    if (
        models_dir.is_symlink()
        or not _path_resolves_under(models_dir, root_home)
        or not models_dir.is_dir()
    ):
        return 0, 0
    gguf_count = 0
    total_bytes = 0
    with contextlib.suppress(OSError), os.scandir(models_dir) as entries:
        for entry in islice(entries, _SCAN_LIMIT):
            if entry.is_symlink():
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    size = entry.stat(follow_symlinks=False).st_size
                    total_bytes += size
                    if entry.name.lower().endswith(".gguf"):
                        gguf_count += 1
                elif entry.is_dir(follow_symlinks=False) and entry.name == "assets":
                    assets_bytes, _ = _bounded_tree_bytes(Path(entry.path), root_home)
                    total_bytes += assets_bytes
            except OSError:
                continue
    return gguf_count, total_bytes


def _read_local_runtime(
    root_home: Path,
    *,
    cfg: Mapping[str, Any],
    pid_exists: Callable[[int], bool],
    read_json: Callable[[Path], JsonMapping],
) -> LocalRuntimeState:
    """Read ROOT ``runtimes/llamacpp/`` + ``local_runtime.*`` config."""
    lr_cfg = _as_dict(cfg.get("local_runtime"))
    cfg_enabled = lr_cfg.get("enabled") is True
    cfg_models_max = max(0, _coerce_int(lr_cfg.get("models_max")))

    rt_dir = root_home / "runtimes" / "llamacpp"
    dir_ok = _safe_child_path(rt_dir, root_home) and rt_dir.is_dir()
    if not dir_ok and not cfg_enabled and not cfg_models_max:
        return LocalRuntimeState()

    server_running = False
    server_pid = 0
    server_port = 0
    server_base_url = ""
    presets: list[LocalRuntimePresetDecision] = []
    window_override_count = 0
    gguf_count = 0
    gguf_bytes = 0

    if dir_ok:
        server_path = rt_dir / "server.json"
        if _safe_capped_file(server_path, root_home) and _exists_strict(server_path):
            # Parse directly (never via LastGoodFileCache) so api_key is dropped immediately.
            raw_srv: dict[str, Any] = {}
            with contextlib.suppress(json.JSONDecodeError, ValueError, RecursionError):
                loaded = json.loads(_read_text_capped(server_path, root_home))
                if isinstance(loaded, dict):
                    raw_srv = loaded
            server_pid = _coerce_pid(raw_srv.get("pid"))
            server_running = server_pid > 0 and pid_exists(server_pid)
            server_port = max(0, _coerce_int(raw_srv.get("port")))
            server_base_url = _redact_url_capped(raw_srv.get("base_url"), 200)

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

        gguf_count, gguf_bytes = _read_gguf_totals(rt_dir / "models", root_home)

    present = bool(
        cfg_enabled
        or cfg_models_max
        or server_pid
        or server_port
        or presets
        or window_override_count
        or gguf_count
        or gguf_bytes
    )
    return LocalRuntimeState(
        present=present,
        server_running=server_running,
        server_pid=server_pid,
        server_port=server_port,
        server_base_url=server_base_url,
        presets=presets,
        spilled_model_count=sum(1 for p in presets if p.spilled),
        refused_model_count=sum(1 for p in presets if p.refusal),
        window_override_count=window_override_count,
        gguf_file_count=gguf_count,
        gguf_total_bytes=gguf_bytes,
        config_enabled=cfg_enabled,
        config_models_max=cfg_models_max,
    )


def _read_package_manager(
    *,
    root_home: Path,
    profile_home: Path,
    now: float,
    read_json: Callable[[Path], JsonMapping],
) -> PackageManagerState:
    """Read ROOT ``tools/facts*``, ``installs/``, ``cache/partials/`` and PROFILE
    ``sandboxes/``, ``pastes/``, ``cache/scratch/.prune_stuck.json``, ``backups/*.incomplete.zip``."""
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
    installs_dir = root_home / "installs"
    if _safe_child_path(installs_dir, root_home) and installs_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(installs_dir) as installs:
            for inst in islice(installs, _INSTALL_SCAN_LIMIT):
                if inst.is_symlink() or not inst.is_dir(follow_symlinks=False):
                    continue
                install_count += 1
                envs_dir = Path(inst.path) / "environments"
                if _safe_child_path(envs_dir, root_home) and envs_dir.is_dir():
                    with contextlib.suppress(OSError), os.scandir(envs_dir) as envs:
                        for env_entry in islice(envs, _SCAN_LIMIT):
                            if env_entry.is_symlink() or not env_entry.is_dir(
                                follow_symlinks=False
                            ):
                                continue
                            env_count += 1
                            sz, trunc = _bounded_tree_bytes(Path(env_entry.path), root_home)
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
            for entry in islice(entries, _SCAN_LIMIT):
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                sandboxes_backends += 1
                sz, _ = _bounded_tree_bytes(Path(entry.path), profile_home)
                sandboxes_bytes += sz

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
                exp = _coerce_float(item.get("expire_at", item.get("expires_at")))
                if exp > 0 and exp <= now:
                    pastes_expired += 1

    prune_stuck_path = profile_home / "cache" / "scratch" / ".prune_stuck.json"
    prune_stuck = _safe_capped_file(prune_stuck_path, profile_home) and _exists_strict(
        prune_stuck_path
    )
    prune_stuck_age: float | None = None
    if prune_stuck:
        sdata = read_json(prune_stuck_path)
        ts = _coerce_float(sdata.get("ts"))
        prune_stuck_age = _age_seconds(ts if ts > 0 else _mtime(prune_stuck_path), now)

    inc_backups = 0
    inc_bytes = 0
    backups_dir = profile_home / "backups"
    if _safe_child_path(backups_dir, profile_home) and backups_dir.is_dir():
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
