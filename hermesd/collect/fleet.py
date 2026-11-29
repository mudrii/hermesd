"""v0.23 fleet, bot relay, process markers, update markers, and plugin-lifecycle readers.

Every reader here is strictly read-only, symlink-confined, bounded, and redacts
or drops secret-bearing fields before anything enters a Pydantic model:
- ``gateway-connections.json``: drops ``token``, ``headers`` values, and
  ``quarantined[].entry``; never opens ``gateway-connection-tokens.json``.
- ``bot_relay/``: stat-only counts & mtimes for ``outbox/``, ``claimed/``,
  ``replies/`` (zero message bodies read).
- ``runtime/bot_live_delivery/``: status & timestamp only (zero message bodies).
- ``backend_migration.json``: redacts addresses & message; never reads
  ``backend_migration/{env.bak,launcher-env.json,launcher-argv.json}``.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from itertools import islice
from pathlib import Path
from typing import Any

from hermesd.collect.common import (
    _age_seconds,
    _as_dict,
    _as_list,
    _coerce_float,
    _coerce_pid,
    _excerpt,
    _exists_strict,
    _mtime,
    _open_regular_file,
    _path_resolves_under,
    _printable_capped,
    _read_text_capped,
    _safe_capped_file,
    _safe_child_path,
)
from hermesd.collect.redaction import _redact_secret_text, _redact_url_capped
from hermesd.file_cache import JsonMapping, JsonObjectList
from hermesd.models import FleetRelayState, GatewayConnectionSummary

_SCAN_LIMIT = 200
_CONNECTION_LIMIT = 32
_HEADER_NAME_LIMIT = 16
_BOOTSTRAP_INSTALL_LIMIT = 32
_BOOTSTRAP_FILE_LIMIT = 32
_UPDATE_AVAILABLE_LIMIT = 64
_OWED_LIMIT = 32
_PLUGIN_LOCK_STAMP_MAX_BYTES = 64
_LIVE_PENDING_STATUSES = frozenset({"pending", "queued", "claimed"})
_LIVE_FAILED_STATUSES = frozenset({"failed", "ambiguous"})


def _token_is_set(raw: object) -> bool:
    if isinstance(raw, str):
        return bool(raw.strip())
    if isinstance(raw, dict):
        val = raw.get("value")
        return isinstance(val, str) and bool(val.strip())
    return False


def _read_ephemeral_json(path: Path, confinement_root: Path) -> JsonMapping:
    """Parse a confined JSON object directly without caching raw secrets/bodies."""
    if not _safe_capped_file(path, confinement_root):
        return {}
    raw = _read_text_capped(path, confinement_root)
    if not raw:
        return {}
    with contextlib.suppress(json.JSONDecodeError, RecursionError, ValueError):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    return {}


def _read_fleet_connections(
    root_home: Path,
    read_json: Callable[[Path], JsonMapping],
) -> dict[str, Any]:
    """Public metadata from ROOT ``gateway-connections.json`` + ``.corrupt-*`` count."""
    corrupt_count = 0
    if root_home.is_dir():
        with contextlib.suppress(OSError), os.scandir(root_home) as entries:
            for entry in islice(entries, _SCAN_LIMIT):
                if (
                    entry.name.startswith("gateway-connections.json.corrupt-")
                    and not entry.is_symlink()
                    and _path_resolves_under(Path(entry.path), root_home)
                ):
                    corrupt_count += 1
    path = root_home / "gateway-connections.json"
    if not _safe_child_path(path, root_home) or not _exists_strict(path):
        return {"corrupt_connections_backup_count": corrupt_count}
    # Parse directly (never via LastGoodFileCache) so raw tokens/headers are never retained in memory.
    data = _read_ephemeral_json(path, root_home)
    if not data:
        return {"connections_present": True, "corrupt_connections_backup_count": corrupt_count}
    raw_conns = _as_list(data.get("connections"))
    summaries: list[GatewayConnectionSummary] = []
    remote_count = 0
    for item in raw_conns:
        conn_entry = _as_dict(item)
        if not conn_entry:
            continue
        kind = _printable_capped(conn_entry.get("kind"), 32)
        if kind == "remote":
            remote_count += 1
        if len(summaries) < _CONNECTION_LIMIT:
            headers = _as_dict(conn_entry.get("headers"))
            header_names = sorted(
                _printable_capped(k, 64) for k in headers if isinstance(k, str) and k.strip()
            )[:_HEADER_NAME_LIMIT]
            summaries.append(
                GatewayConnectionSummary(
                    id=_printable_capped(conn_entry.get("id"), 64),
                    label=_excerpt(conn_entry.get("label") or "", 80),
                    kind=kind,
                    auth_mode=_printable_capped(conn_entry.get("authMode"), 32),
                    url=_redact_url_capped(conn_entry.get("url"), 200),
                    token_set=_token_is_set(conn_entry.get("token")),
                    header_names=header_names,
                )
            )
    quarantined = _as_list(data.get("quarantined"))
    return {
        "connections_present": True,
        "launch_mode": _printable_capped(data.get("launchMode"), 32),
        "connection_count": len(raw_conns),
        "remote_connection_count": remote_count,
        "quarantined_connection_count": len(quarantined),
        "corrupt_connections_backup_count": corrupt_count,
        "connections": summaries,
    }


def _stat_dir_count_and_oldest(
    directory: Path, root: Path, *, now: float
) -> tuple[int, float | None]:
    """Stat-only file count and oldest mtime age (never reads file bodies)."""
    if (
        directory.is_symlink()
        or not _path_resolves_under(directory, root)
        or not directory.is_dir()
    ):
        return 0, None
    count = 0
    oldest_mtime: float | None = None
    with contextlib.suppress(OSError), os.scandir(directory) as entries:
        for entry in islice(entries, _SCAN_LIMIT):
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            count += 1
            if oldest_mtime is None or mtime < oldest_mtime:
                oldest_mtime = mtime
    return count, _age_seconds(oldest_mtime, now)


def _read_bot_relay(
    relay_dir: Path,
    root_home: Path,
    *,
    now: float,
    read_json: Callable[[Path], JsonMapping],
) -> dict[str, Any]:
    """ROOT ``bot_relay/`` roster summary + stat-only outbox/claimed/replies counts."""
    if (
        relay_dir.is_symlink()
        or not _path_resolves_under(relay_dir, root_home)
        or not relay_dir.is_dir()
    ):
        return {}
    roster_total = 0
    roster_online = 0
    roster_age: float | None = None
    roster_path = relay_dir / "roster.json"
    if _safe_child_path(roster_path, root_home) and _exists_strict(roster_path):
        data = read_json(roster_path)
        agents = _as_list(data.get("agents"))
        roster_total = len(agents)
        roster_online = sum(1 for a in agents if _as_dict(a).get("online") is True)
        updated = _coerce_float(data.get("updated_at"))
        roster_age = _age_seconds(updated if updated > 0 else _mtime(roster_path), now)
    outbox_count, outbox_age = _stat_dir_count_and_oldest(relay_dir / "outbox", root_home, now=now)
    claimed_count, claimed_age = _stat_dir_count_and_oldest(
        relay_dir / "claimed", root_home, now=now
    )
    replies_count, _ = _stat_dir_count_and_oldest(relay_dir / "replies", root_home, now=now)
    return {
        "relay_present": True,
        "roster_total": roster_total,
        "roster_online": roster_online,
        "roster_age_seconds": roster_age,
        "outbox_count": outbox_count,
        "oldest_outbox_age_seconds": outbox_age,
        "claimed_count": claimed_count,
        "oldest_claimed_age_seconds": claimed_age,
        "replies_count": replies_count,
    }


def _read_bot_live_delivery(
    live_dir: Path,
    profile_home: Path,
    *,
    now: float,
    read_json: Callable[[Path], JsonMapping],
) -> dict[str, Any]:
    """PROFILE ``runtime/bot_live_delivery/`` receipt status counts (zero bodies retained)."""
    if (
        live_dir.is_symlink()
        or not _path_resolves_under(live_dir, profile_home)
        or not live_dir.is_dir()
    ):
        return {}
    status_counts: dict[str, int] = {}
    pending_count = 0
    failed_count = 0
    oldest_pending: float | None = None
    with contextlib.suppress(OSError), os.scandir(live_dir) as entries:
        for entry in islice(entries, _SCAN_LIMIT):
            if not entry.name.endswith(".json") or entry.name.startswith(".") or entry.is_symlink():
                continue
            path = Path(entry.path)
            if not _safe_capped_file(path, profile_home):
                continue
            # Parse directly so ephemeral message bodies never enter LastGoodFileCache.
            data = _read_ephemeral_json(path, profile_home)
            status = _printable_capped(data.get("status") or "unknown", 32).lower() or "unknown"
            status_counts[status] = status_counts.get(status, 0) + 1
            if status in _LIVE_PENDING_STATUSES:
                pending_count += 1
                created = _coerce_float(data.get("created_at"))
                stamp = created if created > 0 else _mtime(path)
                if stamp is not None and (oldest_pending is None or stamp < oldest_pending):
                    oldest_pending = stamp
            elif status in _LIVE_FAILED_STATUSES:
                failed_count += 1
    return {
        "live_delivery_present": True,
        "live_delivery_status_counts": status_counts,
        "live_delivery_pending_count": pending_count,
        "live_delivery_oldest_pending_age_seconds": _age_seconds(oldest_pending, now),
        "live_delivery_failed_count": failed_count,
    }


def _read_fleet_relay(
    *,
    root_home: Path,
    profile_home: Path,
    now: float,
    read_json: Callable[[Path], JsonMapping],
) -> FleetRelayState:
    return FleetRelayState(
        **_read_fleet_connections(root_home, read_json),
        **_read_bot_relay(root_home / "bot_relay", root_home, now=now, read_json=read_json),
        **_read_bot_live_delivery(
            profile_home / "runtime" / "bot_live_delivery",
            profile_home,
            now=now,
            read_json=read_json,
        ),
    )


def _read_process_markers(
    markers_dir: Path,
    profile_home: Path,
    *,
    pid_exists: Callable[[int], bool],
    read_json: Callable[[Path], JsonMapping],
) -> dict[str, int]:
    """Count running/killed/crash/watchdog markers under PROFILE ``telemetry/shared_metrics/process_markers/``."""
    running = killed = crash = watchdog = 0
    if (
        not markers_dir.is_symlink()
        and _path_resolves_under(markers_dir, profile_home)
        and markers_dir.is_dir()
    ):
        with contextlib.suppress(OSError), os.scandir(markers_dir) as entries:
            for entry in islice(entries, _SCAN_LIMIT):
                if (
                    not entry.name.endswith(".json")
                    or entry.name.startswith(".")
                    or entry.is_symlink()
                ):
                    continue
                path = Path(entry.path)
                if not _safe_capped_file(path, profile_home):
                    continue
                data = read_json(path)
                state = str(data.get("state") or "").strip().lower()
                if state == "running":
                    pid = _coerce_pid(data.get("pid"))
                    if pid > 0 and pid_exists(pid):
                        running += 1
                    else:
                        killed += 1
                elif state == "crash":
                    crash += 1
                elif state == "watchdog":
                    watchdog += 1
    return {
        "process_marker_running": running,
        "process_marker_killed": killed,
        "process_marker_crash": crash,
        "process_marker_watchdog": watchdog,
    }


def _read_backend_migration(
    path: Path,
    profile_home: Path,
    read_json: Callable[[Path], JsonMapping],
) -> dict[str, str]:
    """Read PROFILE ``backend_migration.json`` (never touches ``backend_migration/`` secrets)."""
    if not _safe_child_path(path, profile_home) or not _exists_strict(path):
        return {
            "backend_migration_state": "",
            "backend_migration_old_address": "",
            "backend_migration_new_address": "",
            "backend_migration_message": "",
        }
    data = read_json(path)
    if not data:
        return {
            "backend_migration_state": "corrupt",
            "backend_migration_old_address": "",
            "backend_migration_new_address": "",
            "backend_migration_message": "",
        }
    return {
        "backend_migration_state": _printable_capped(data.get("state") or "unknown", 32),
        "backend_migration_old_address": _redact_url_capped(data.get("old_address"), 200),
        "backend_migration_new_address": _redact_url_capped(data.get("new_address"), 200),
        "backend_migration_message": _printable_capped(
            _redact_secret_text(str(data.get("message") or "")[:2048]), 300
        ),
    }


def _read_update_runtime_markers(
    root_home: Path,
    *,
    now: float,
    pid_exists: Callable[[int], bool],
    read_json: Callable[[Path], JsonMapping],
) -> dict[str, Any]:
    """ROOT ``.hermes-update-in-progress``, ``.hermes-update-paused-gateways.*.json``,
    and ``installs/*/bootstrap/*.json``."""
    in_progress = False
    in_progress_pid = 0
    in_progress_live = False
    in_progress_age: float | None = None
    marker = root_home / ".hermes-update-in-progress"
    if _safe_capped_file(marker, root_home) and _exists_strict(marker):
        in_progress = True
        lines = _read_text_capped(marker, root_home).splitlines()
        if lines:
            in_progress_pid = _coerce_pid(lines[0].strip())
            in_progress_live = in_progress_pid > 0 and pid_exists(in_progress_pid)
        started = _coerce_float(lines[1].strip()) if len(lines) > 1 else 0.0
        in_progress_age = _age_seconds(started if started > 0 else _mtime(marker), now)

    paused_total = 0
    paused_orphaned = 0
    if root_home.is_dir():
        with contextlib.suppress(OSError), os.scandir(root_home) as entries:
            for entry in islice(entries, _SCAN_LIMIT):
                if (
                    entry.name.startswith(".hermes-update-paused-gateways.")
                    and entry.name.endswith(".json")
                    and not entry.is_symlink()
                ):
                    path = Path(entry.path)
                    if not _safe_capped_file(path, root_home):
                        continue
                    paused_total += 1
                    data = read_json(path)
                    owner = _as_dict(data.get("owner"))
                    owner_pid = _coerce_pid(owner.get("pid"))
                    if owner_pid <= 0 or not pid_exists(owner_pid):
                        paused_orphaned += 1

    boot_pending = 0
    boot_failed = 0
    installs_dir = root_home / "installs"
    if _safe_child_path(installs_dir, root_home) and installs_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(installs_dir) as installs:
            for inst in islice(installs, _BOOTSTRAP_INSTALL_LIMIT):
                if inst.is_symlink() or not inst.is_dir(follow_symlinks=False):
                    continue
                bdir = Path(inst.path) / "bootstrap"
                if not _safe_child_path(bdir, root_home) or not bdir.is_dir():
                    continue
                with contextlib.suppress(OSError), os.scandir(bdir) as bfiles:
                    for bf in islice(bfiles, _BOOTSTRAP_FILE_LIMIT):
                        if not bf.name.endswith(".json") or bf.is_symlink():
                            continue
                        bpath = Path(bf.path)
                        if not _safe_capped_file(bpath, root_home):
                            continue
                        bstatus = str(read_json(bpath).get("status") or "").strip().lower()
                        if bstatus == "pending":
                            boot_pending += 1
                        elif bstatus in {"failed", "error"}:
                            boot_failed += 1

    return {
        "update_in_progress": in_progress,
        "update_in_progress_pid": in_progress_pid,
        "update_in_progress_live": in_progress_live,
        "update_in_progress_age_seconds": in_progress_age,
        "paused_gateways_record_count": paused_total,
        "paused_gateways_orphaned_count": paused_orphaned,
        "bootstrap_pending_count": boot_pending,
        "bootstrap_failed_count": boot_failed,
    }


def _plugin_lock_has_live_stamp(path: Path, root: Path, pid_exists: Callable[[int], bool]) -> bool:
    """Check Agent's holder hint without acquiring the lock."""
    if not _safe_child_path(path, root):
        return False
    with contextlib.suppress(OSError, UnicodeError), _open_regular_file(path) as handle:
        raw = handle.read(_PLUGIN_LOCK_STAMP_MAX_BYTES + 1)
        if len(raw) > _PLUGIN_LOCK_STAMP_MAX_BYTES:
            return False
        fields = raw.decode("utf-8-sig").split(maxsplit=1)
        if fields:
            pid = _coerce_pid(fields[0])
            return pid > 0 and pid_exists(pid)
    return False


def _read_plugin_update_checks(
    profile_home: Path,
    *,
    now: float,
    read_json_list: Callable[[Path], JsonObjectList],
    pid_exists: Callable[[int], bool],
) -> dict[str, Any]:
    """PROFILE ``plugin-update-checks/{last-run,results.json}`` and ``cache/plugin-update-locks/``."""
    checks_dir = profile_home / "plugin-update-checks"
    last_run = checks_dir / "last-run"
    check_age: float | None = None
    if _safe_capped_file(last_run, profile_home) and _exists_strict(last_run):
        epoch = _coerce_float(_read_text_capped(last_run, profile_home).strip())
        check_age = _age_seconds(epoch if epoch > 0 else _mtime(last_run), now)

    available: list[str] = []
    results_path = checks_dir / "results.json"
    if _safe_capped_file(results_path, profile_home) and _exists_strict(results_path):
        for row in read_json_list(results_path):
            if row.get("update_available") is True:
                name = _printable_capped(row.get("name"), 80)
                if name and name not in available:
                    available.append(name)
                    if len(available) >= _UPDATE_AVAILABLE_LIMIT:
                        break

    locks_dir = profile_home / "cache" / "plugin-update-locks"
    lock_count = 0
    if _safe_child_path(locks_dir, profile_home) and locks_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(locks_dir) as entries:
            lock_count = sum(
                entry.name.endswith(".lock")
                and _plugin_lock_has_live_stamp(Path(entry.path), profile_home, pid_exists)
                for entry in islice(entries, _SCAN_LIMIT)
            )
    return {
        "plugin_update_check_age_seconds": check_age,
        "plugin_update_available_names": sorted(available),
        "plugin_update_lock_count": lock_count,
    }


def _read_default_plugins_preflight(
    root_home: Path,
    read_json: Callable[[Path], JsonMapping],
    *,
    pid_exists: Callable[[int], bool],
) -> dict[str, Any]:
    """ROOT ``cache/default-plugins.{settled,lock,rerun,result-*.json}``."""
    cache_dir = root_home / "cache"
    if not _safe_child_path(cache_dir, root_home) or not cache_dir.is_dir():
        return {
            "default_plugins_settled": False,
            "default_plugins_lock_present": False,
            "default_plugins_rerun_requested": False,
            "default_plugins_owed": [],
        }
    settled = _safe_child_path(cache_dir / "default-plugins.settled", root_home) and _exists_strict(
        cache_dir / "default-plugins.settled"
    )
    lock_present = _plugin_lock_has_live_stamp(
        cache_dir / "default-plugins.lock", root_home, pid_exists
    )
    rerun = _safe_child_path(cache_dir / "default-plugins.rerun", root_home) and _exists_strict(
        cache_dir / "default-plugins.rerun"
    )
    newest_result: tuple[float, Path] | None = None
    with contextlib.suppress(OSError), os.scandir(cache_dir) as entries:
        for entry in islice(entries, _SCAN_LIMIT):
            if (
                entry.name.startswith("default-plugins.result-")
                and entry.name.endswith(".json")
                and not entry.is_symlink()
            ):
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if newest_result is None or mtime > newest_result[0]:
                    newest_result = (mtime, Path(entry.path))
    owed: list[str] = []
    if newest_result is not None and _safe_capped_file(newest_result[1], root_home):
        data = read_json(newest_result[1])
        owed = [_excerpt(item, 80) for item in _as_list(data.get("owed"))[:_OWED_LIMIT] if item]
    return {
        "default_plugins_settled": settled,
        "default_plugins_lock_present": lock_present,
        "default_plugins_rerun_requested": rerun,
        "default_plugins_owed": owed,
    }


def _read_desktop_installed_app_count(
    root_home: Path, read_json: Callable[[Path], JsonMapping]
) -> int:
    """Count entries in ROOT ``desktop-installed-apps.json`` (never reads secrets)."""
    path = root_home / "desktop-installed-apps.json"
    if not _safe_capped_file(path, root_home) or not _exists_strict(path):
        return 0
    data = read_json(path)
    if not data:
        with contextlib.suppress(OSError, json.JSONDecodeError, RecursionError):
            parsed = json.loads(_read_text_capped(path, root_home))
            if isinstance(parsed, list):
                return len(parsed)
        return 0
    apps = data.get("apps")
    if isinstance(apps, list | dict):
        return len(apps)
    return 0
