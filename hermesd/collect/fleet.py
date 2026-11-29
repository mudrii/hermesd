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
import heapq
import json
import os
import re
from collections.abc import Callable, Sequence
from itertools import islice
from pathlib import Path
from typing import Any

from hermesd.collect.common import (
    _MAX_TEXT_READ_BYTES,
    _age_seconds,
    _as_dict,
    _as_list,
    _coerce_float,
    _coerce_pid,
    _excerpt,
    _exists_strict,
    _mtime,
    _open_regular_file,
    _optional_epoch,
    _path_resolves_under,
    _printable_capped,
    _read_text_capped,
    _read_text_capped_strict,
    _safe_capped_file,
    _safe_child_path,
    _safe_or_absent_child_path,
)
from hermesd.collect.plugins import catalog_provenance_from_install
from hermesd.collect.redaction import _redact_url_capped
from hermesd.collect.system import _fingerprint_start_epoch, _worker_identity
from hermesd.file_cache import JsonMapping, JsonObjectList
from hermesd.models import FleetRelayState, GatewayConnectionSummary, WorkerIdentity

_SCAN_LIMIT = 200
_PROCESS_MARKER_CLAIM = re.compile(r".+\.json\.[1-9][0-9]*\.reporting")
_CONNECTION_LIMIT = 32
_HEADER_NAME_LIMIT = 16
_BOOTSTRAP_INSTALL_LIMIT = 32
_BOOTSTRAP_FILE_LIMIT = 32
_BOOTSTRAP_LOCK_STALE_SECONDS = 600.0
_UPDATE_LOCK_EMPTY_GRACE_SECONDS = 5.0
_UPDATE_LOCK_MAX_UNVERIFIED_AGE_SECONDS = 20 * 60
_UPDATE_LOCK_CREATION = re.compile(r"ct:([0-9]+(?:\.[0-9]+)?)")
_UPDATE_LOCK_DELEGATE = re.compile(r"delegate:([0-9]+) ct:([0-9]+(?:\.[0-9]+)?)")
_UPDATE_AVAILABLE_LIMIT = 64
_OWED_LIMIT = 32
_DEFAULT_PLUGIN_RESULT_ENTRY_LIMIT = 4096
_DEFAULT_PLUGIN_RESULTS_TO_TRY = 8
_PLUGIN_LOCK_STAMP_MAX_BYTES = 64
_LIVE_PENDING_STATUSES = frozenset({"pending", "queued", "claimed", "canonical"})
_LIVE_FAILED_STATUSES = frozenset({"failed", "ambiguous"})
_LIVE_KNOWN_STATUSES = _LIVE_PENDING_STATUSES | _LIVE_FAILED_STATUSES | {"settled", "cancelled"}


def _token_is_set(raw: object) -> bool:
    if isinstance(raw, str):
        return bool(raw.strip())
    if isinstance(raw, dict) and raw.get("encoding") != "safeStorage":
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
        parsed = json.loads(raw.lstrip("\ufeff"))
        if isinstance(parsed, dict):
            return parsed
    return {}


def _read_ephemeral_json_strict(path: Path, root: Path, *, description: str) -> JsonMapping:
    """Read a bounded JSON object without storing the raw payload or exposing parse details."""
    if not _safe_child_path(path, root):
        raise OSError(f"{description} is unsafe")
    try:
        with _open_regular_file(path) as handle:
            raw = handle.read(_MAX_TEXT_READ_BYTES + 1)
    except FileNotFoundError:
        raise
    except OSError:
        raise OSError(f"{description} is unreadable") from None
    if len(raw) > _MAX_TEXT_READ_BYTES:
        raise ValueError(f"{description} exceeds the read limit")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise ValueError(f"{description} is malformed") from None
    if not isinstance(data, dict):
        raise ValueError(f"{description} is not a JSON object")
    return data


def _read_fleet_connections(root_home: Path) -> dict[str, Any]:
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
    try:
        data = _read_ephemeral_json_strict(path, root_home, description="Gateway connections store")
    except FileNotFoundError:
        return {"corrupt_connections_backup_count": corrupt_count}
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


def _receipt_created_epoch(value: object, now: float) -> float | None:
    stamp = _coerce_float(value)
    if stamp >= 1e17:
        stamp /= 1e9
    elif stamp >= 1e14:
        stamp /= 1e6
    elif stamp >= 1e11:
        stamp /= 1e3
    return stamp if 1e9 <= stamp <= now else None


def _read_bot_live_delivery(
    live_dir: Path,
    profile_home: Path,
    *,
    now: float,
) -> dict[str, Any]:
    """PROFILE ``runtime/bot_live_delivery/`` receipt status counts (zero bodies retained)."""
    if not _safe_child_path(live_dir, profile_home):
        raise OSError("Bot live delivery directory is unsafe")
    try:
        scan = os.scandir(live_dir)
    except FileNotFoundError:
        return {}
    status_counts: dict[str, int] = {}
    pending_count = 0
    failed_count = 0
    oldest_pending: float | None = None
    with scan as entries:
        for entry in islice(entries, _SCAN_LIMIT):
            if (
                not entry.name.endswith(".json")
                or entry.name.startswith(".")
                or not entry.is_file(follow_symlinks=False)
            ):
                continue
            path = Path(entry.path)
            try:
                status, created = _read_live_delivery_receipt(path, profile_home, now)
            except FileNotFoundError:
                # The producer can consume a receipt between listing and opening it.
                continue
            status_counts[status] = status_counts.get(status, 0) + 1
            if status in _LIVE_PENDING_STATUSES:
                pending_count += 1
                stamp = created or _mtime(path)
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


def _read_live_delivery_receipt(
    path: Path, profile_home: Path, now: float
) -> tuple[str, float | None]:
    data = _read_ephemeral_json_strict(path, profile_home, description="Bot live delivery receipt")
    status = data.get("status")
    if not isinstance(status, str) or not status.strip():
        raise ValueError("Bot live delivery receipt has no valid status")
    status = status.strip().lower()
    return (
        status if status in _LIVE_KNOWN_STATUSES else "unknown",
        _receipt_created_epoch(data.get("created_at"), now),
    )


def _read_fleet_relay(
    *,
    root_home: Path,
    now: float,
    read_json: Callable[[Path], JsonMapping],
) -> FleetRelayState:
    return FleetRelayState(
        **_read_bot_relay(root_home / "bot_relay", root_home, now=now, read_json=read_json)
    )


def _read_process_markers(
    markers_dir: Path,
    profile_home: Path,
    *,
    pid_exists: Callable[[int], bool],
    process_start_times: Callable[[Sequence[int]], dict[int, float]],
    read_json: Callable[[Path], JsonMapping],
) -> dict[str, int]:
    """Count profile exits, including markers already claimed by a reporter."""
    owners: list[tuple[int, float | None]] = []
    killed = crash = watchdog = 0
    if _safe_or_absent_child_path(markers_dir, profile_home):
        with contextlib.suppress(FileNotFoundError), os.scandir(markers_dir) as entries:
            for entry in islice(entries, _SCAN_LIMIT):
                claimed = _PROCESS_MARKER_CLAIM.fullmatch(entry.name) is not None
                if (
                    not (entry.name.endswith(".json") or claimed)
                    or entry.name.startswith(".")
                    or not entry.is_file(follow_symlinks=False)
                ):
                    continue
                path = Path(entry.path)
                if not _safe_child_path(path, profile_home):
                    continue
                data = read_json(path)
                state = str(data.get("state") or "").strip().lower()
                if state == "running":
                    if claimed:
                        killed += 1
                    else:
                        owners.append(
                            (
                                _coerce_pid(data.get("pid")),
                                _fingerprint_start_epoch(str(data.get("start_time") or "")),
                            )
                        )
                elif state == "crash":
                    crash += 1
                elif state == "watchdog":
                    watchdog += 1
    live = {pid for pid, _ in owners if pid > 0 and pid_exists(pid)}
    with_birth = sorted({pid for pid, birth in owners if pid in live and birth is not None})
    observed = process_start_times(with_birth) if with_birth else {}
    # Hermes' exit reporter falls back to PID existence when a start time is unavailable.
    running = sum(
        _worker_identity(pid, birth, observed, live.__contains__)
        in {WorkerIdentity.LIVE, WorkerIdentity.UNVERIFIED}
        for pid, birth in owners
    )
    return {
        "process_marker_running": running,
        "process_marker_killed": killed + len(owners) - running,
        "process_marker_crash": crash,
        "process_marker_watchdog": watchdog,
    }


def _project_backend_migration(data: JsonMapping) -> dict[str, str]:
    """Extract display-safe fields from a profile's backend-migration status."""
    return {
        "backend_migration_state": _printable_capped(data.get("state") or "unknown", 32),
        "backend_migration_old_address": _redact_url_capped(data.get("old_address"), 200),
        "backend_migration_new_address": _redact_url_capped(data.get("new_address"), 200),
        "backend_migration_message": _redact_url_capped(data.get("message"), 300),
    }


def _read_bootstrap_counts(bootstrap: Path, home: Path, now: float) -> tuple[int, int]:
    pending: set[str] = set()
    failed = 0
    with contextlib.suppress(OSError), os.scandir(bootstrap) as files:
        for entry in islice(files, _BOOTSTRAP_FILE_LIMIT):
            if not entry.name.endswith((".json", ".json.lock")):
                continue
            path = Path(entry.path)
            if not _safe_capped_file(path, home):
                continue
            record = _read_ephemeral_json(path, home)
            if entry.name.endswith(".lock"):
                started = _coerce_float(record.get("startedAt")) or _mtime(path)
                if started is not None and 0 <= now - started <= _BOOTSTRAP_LOCK_STALE_SECONDS:
                    pending.add(entry.name.removesuffix(".lock"))
                continue
            status = str(record.get("status") or "").strip().lower()
            results = _as_dict(record.get("results"))
            steps = [_as_dict(result) for result in results.values()]
            migration_failed = bool(_as_dict(results.get("migrate_config")).get("failed_step"))
            if status == "pending" or migration_failed or any(step.get("owed") for step in steps):
                pending.add(entry.name)
            if status in {"failed", "error"} or any(
                step.get("ok") is False or step.get("failed_step") for step in steps
            ):
                failed += 1
    return len(pending), failed


def _update_marker_holder(
    marker: Path,
    root: Path,
    *,
    now: float,
    pid_exists: Callable[[int], bool],
    process_start_times: Callable[[Sequence[int]], dict[int, float]],
) -> tuple[int, bool, float | None]:
    raw = _read_text_capped_strict(marker, root)
    mtime_age = _age_seconds(_mtime(marker), now)
    if not raw:
        return 0, mtime_age is not None and mtime_age < _UPDATE_LOCK_EMPTY_GRACE_SECONDS, mtime_age
    lines = [line.strip() for line in raw.removeprefix("\ufeff").splitlines()]
    owner = _coerce_pid(lines[0]) if lines and lines[0].isascii() and lines[0].isdigit() else 0
    started = (
        _optional_epoch(lines[1])
        if len(lines) > 1 and lines[1].isascii() and lines[1].isdigit()
        else None
    )
    age = _age_seconds(started, now)
    if owner <= 0 or age is None:
        return owner, False, mtime_age
    creation = _UPDATE_LOCK_CREATION.fullmatch(lines[2]) if len(lines) > 2 else None
    candidates = [(owner, _optional_epoch(creation[1]) if creation else None)]
    for line in lines[3:]:
        match = _UPDATE_LOCK_DELEGATE.fullmatch(line)
        if match and (pid := _coerce_pid(match[1])) > 0:
            candidates.append((pid, _optional_epoch(match[2])))
            break
    live = {pid for pid, _ in candidates if pid_exists(pid)}
    with_birth = sorted({pid for pid, birth in candidates if pid in live and birth is not None})
    observed = process_start_times(with_birth) if with_birth else {}
    for pid, birth in candidates:
        verdict = _worker_identity(pid, birth, observed, live.__contains__)
        if verdict is WorkerIdentity.LIVE or (
            verdict is WorkerIdentity.UNVERIFIED and age <= _UPDATE_LOCK_MAX_UNVERIFIED_AGE_SECONDS
        ):
            return pid, True, age
    return owner, False, age


def _read_update_runtime_markers(
    root_home: Path,
    *,
    now: float,
    pid_exists: Callable[[int], bool],
    process_start_times: Callable[[Sequence[int]], dict[int, float]],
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
        in_progress_pid, in_progress_live, in_progress_age = _update_marker_holder(
            marker,
            root_home,
            now=now,
            pid_exists=pid_exists,
            process_start_times=process_start_times,
        )

    paused_total = 0
    owners: list[tuple[int, float | None]] = []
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
                    data = _read_ephemeral_json(path, root_home)
                    owner = _as_dict(data.get("owner"))
                    if "pid" not in owner:
                        continue
                    owner_pid = _coerce_pid(owner.get("pid"))
                    creation = owner.get("ct")
                    if isinstance(creation, str):
                        creation = creation.strip().removeprefix("ct:")
                    owners.append(
                        (
                            owner_pid,
                            None if isinstance(creation, bool) else _optional_epoch(creation),
                        )
                    )
    live_owners = {pid for pid, _ in owners if pid > 0 and pid_exists(pid)}
    with_birth = sorted({pid for pid, birth in owners if pid in live_owners and birth is not None})
    observed = process_start_times(with_birth) if with_birth else {}
    paused_orphaned = sum(
        _worker_identity(pid, birth, observed, live_owners.__contains__)
        in {WorkerIdentity.NONE, WorkerIdentity.DEAD, WorkerIdentity.REUSED}
        for pid, birth in owners
    )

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
                pending, failed = _read_bootstrap_counts(bdir, root_home, now)
                boot_pending += pending
                boot_failed += failed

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


def _matches_plugin_update_install(row: JsonMapping, install: JsonMapping) -> bool:
    """Check the cadence fingerprint against the current installer-owned row."""
    kind = row.get("class")
    latest = row.get("latest")
    if (
        kind not in ("git", "catalog")
        or row.get("update_available") is not True
        or not isinstance(latest, str)
        or not latest.strip()
    ):
        return False
    source = install.get("source")
    revision = install.get("revision")
    pinned = install.get("pinned") is True
    checked = _as_dict(row.get("checked_install"))
    if (
        not isinstance(source, str)
        or not source.strip()
        or not isinstance(revision, str)
        or not revision.strip()
        or checked.get("pinned") is not pinned
        or checked != {"source": source, "revision": revision, "pinned": pinned}
    ):
        return False
    if kind == "git":
        return not pinned
    # A catalog install held at a user-selected ref has no catalog pin.
    catalog = catalog_provenance_from_install(install)
    return (
        catalog is not None
        and bool(catalog.pin)
        and latest.strip().lower() not in (catalog.sha, catalog.pin, revision.strip().lower())
    )


def _read_plugin_update_checks(
    profile_home: Path,
    *,
    now: float,
    read_json_list: Callable[[Path], JsonObjectList],
    read_install_metadata: Callable[[], JsonMapping],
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
        installs = read_install_metadata()
        for row in read_json_list(results_path):
            raw_name = row.get("name")
            if isinstance(raw_name, str) and _matches_plugin_update_install(
                row, _as_dict(installs.get(raw_name))
            ):
                name = _printable_capped(raw_name, 80)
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
    results: list[tuple[int, Path]] = []
    with contextlib.suppress(OSError), os.scandir(cache_dir) as entries:
        # This directory also holds unrelated caches. Budget name checks
        # separately from the number of result payloads actually read.
        for entry in islice(entries, _DEFAULT_PLUGIN_RESULT_ENTRY_LIMIT):
            if not (
                entry.name.startswith("default-plugins.result-") and entry.name.endswith(".json")
            ):
                continue
            with contextlib.suppress(OSError):
                if entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    results.append((info.st_mtime_ns, Path(entry.path)))
    owed: list[str] = []
    for _mtime_ns, candidate in heapq.nlargest(_DEFAULT_PLUGIN_RESULTS_TO_TRY, results):
        if not _safe_capped_file(candidate, root_home):
            continue
        items = read_json(candidate).get("owed")
        if isinstance(items, list):
            owed = [_excerpt(item, 80) for item in items[:_OWED_LIMIT] if item]
            break
    return {
        "default_plugins_settled": settled,
        "default_plugins_lock_present": lock_present,
        "default_plugins_rerun_requested": rerun,
        "default_plugins_owed": owed,
    }
