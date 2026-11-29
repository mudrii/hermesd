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
import stat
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
    _directory_entries,
    _DirectoryEntries,
    _excerpt,
    _mtime,
    _open_regular_file,
    _optional_epoch,
    _printable_capped,
    _read_text_capped_strict,
    _safe_child_path,
    _safe_or_absent_child_path,
)
from hermesd.collect.plugins import catalog_provenance_from_install
from hermesd.collect.redaction import _redact_url_capped
from hermesd.collect.system import _fingerprint_start_epoch, _worker_identity
from hermesd.file_cache import JsonMapping, JsonObjectList
from hermesd.models import FleetRelayState, GatewayConnectionSummary, WorkerIdentity

_SCAN_LIMIT = 200
_HOME_ENTRY_SCAN_LIMIT = 4096
_PROCESS_MARKER_CLAIM = re.compile(r".+\.json\.[1-9][0-9]*\.reporting")
_CONNECTION_LIMIT = 32
_HEADER_NAME_LIMIT = 16
_BOOTSTRAP_INSTALL_LIMIT = 32
_BOOTSTRAP_FILE_LIMIT = 32
_BOOTSTRAP_LOCK_STALE_SECONDS = 600.0
_CLOCK_SKEW_SECONDS = 1.0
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


def _fleet_metadata(path: Path, root: Path, *, directory: bool = False) -> os.stat_result | None:
    if not _safe_child_path(path, root):
        raise OSError("Fleet state path is unsafe")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid:
        raise OSError("Fleet state path has an unexpected file type")
    return info


def _matching_home_records(
    root: Path, prefix: str, suffix: str = "", *, entries: _DirectoryEntries | None = None
) -> list[Path]:
    try:
        with _directory_entries(root, entries) as scanned:
            matches = (
                Path(entry.path)
                for entry in islice(scanned, _HOME_ENTRY_SCAN_LIMIT)
                if entry.name.startswith(prefix)
                and entry.name.endswith(suffix)
                and entry.is_file(follow_symlinks=False)
            )
            return list(islice(matches, _SCAN_LIMIT))
    except FileNotFoundError:
        return []


def _read_fleet_connections(
    root_home: Path, *, home_entries: _DirectoryEntries | None = None
) -> dict[str, Any]:
    """Public metadata from ROOT ``gateway-connections.json`` + ``.corrupt-*`` count."""
    corrupt_count = len(
        _matching_home_records(root_home, "gateway-connections.json.corrupt-", entries=home_entries)
    )
    path = root_home / "gateway-connections.json"
    try:
        data = _read_ephemeral_json_strict(path, root_home, description="Gateway connections store")
    except FileNotFoundError:
        return {"corrupt_connections_backup_count": corrupt_count}
    for key in ("connections", "quarantined"):
        if key not in data:
            continue
        collection = data[key]
        if not isinstance(collection, list) or any(
            not isinstance(item, dict) or not item for item in collection
        ):
            raise ValueError("Gateway connections store has invalid collections")
    raw_conns = _as_list(data.get("connections"))
    quarantined = _as_list(data.get("quarantined"))
    summaries: list[GatewayConnectionSummary] = []
    remote_count = 0
    for item in raw_conns:
        conn_entry = _as_dict(item)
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
    if _fleet_metadata(directory, root, directory=True) is None:
        return 0, None
    count = 0
    oldest_mtime: float | None = None
    with contextlib.suppress(FileNotFoundError), os.scandir(directory) as entries:
        for entry in islice(entries, _SCAN_LIMIT):
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except FileNotFoundError:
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
) -> dict[str, Any]:
    """ROOT ``bot_relay/`` roster summary + stat-only outbox/claimed/replies counts."""
    if _fleet_metadata(relay_dir, root_home, directory=True) is None:
        return {}
    roster_total = 0
    roster_online = 0
    roster_age: float | None = None
    roster_path = relay_dir / "roster.json"
    roster_stat = _fleet_metadata(roster_path, root_home)
    if roster_stat is not None:
        try:
            data = _read_ephemeral_json_strict(
                roster_path, root_home, description="Bot relay roster"
            )
        except FileNotFoundError:
            data = {}
        agents = data.get("agents")
        if agents is None:
            agents = []
        elif not isinstance(agents, list):
            raise ValueError("Bot relay roster agents are not a list")
        roster_total = len(agents)
        roster_online = sum(1 for a in agents if _as_dict(a).get("online") is True)
        updated = _coerce_float(data.get("updated_at"))
        if data:
            roster_age = _age_seconds(updated if updated > 0 else roster_stat.st_mtime, now)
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
    return stamp if 1e9 <= stamp <= now + _CLOCK_SKEW_SECONDS else None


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
) -> FleetRelayState:
    return FleetRelayState(**_read_bot_relay(root_home / "bot_relay", root_home, now=now))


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
    with contextlib.suppress(FileNotFoundError), os.scandir(bootstrap) as files:
        for entry in islice(files, _BOOTSTRAP_FILE_LIMIT):
            if not entry.name.endswith((".json", ".json.lock")):
                continue
            path = Path(entry.path)
            info = _fleet_metadata(path, home)
            if info is None:
                continue
            if info.st_size > _MAX_TEXT_READ_BYTES:
                raise ValueError("Bootstrap record exceeds the read limit")
            lock = entry.name.endswith(".lock")
            try:
                record = _read_ephemeral_json_strict(path, home, description="Bootstrap record")
            except FileNotFoundError:
                continue
            except ValueError:
                if not lock:
                    raise
                # The writer creates the lock before filling it, falling back to mtime.
                record = {}
            if lock:
                started = _coerce_float(record.get("startedAt")) or info.st_mtime
                if -_CLOCK_SKEW_SECONDS <= now - started <= _BOOTSTRAP_LOCK_STALE_SECONDS:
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
    mtime: float,
    pid_exists: Callable[[int], bool],
    process_start_times: Callable[[Sequence[int]], dict[int, float]],
) -> tuple[int, bool, float | None]:
    raw = _read_text_capped_strict(marker, root)
    mtime_age = _age_seconds(mtime, now)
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
    home_entries: _DirectoryEntries | None = None,
    install_entries: _DirectoryEntries | None = None,
) -> dict[str, Any]:
    """ROOT ``.hermes-update-in-progress``, ``.hermes-update-paused-gateways.*.json``,
    and ``installs/*/bootstrap/*.json``."""
    in_progress = False
    in_progress_pid = 0
    in_progress_live = False
    in_progress_age: float | None = None
    marker = root_home / ".hermes-update-in-progress"
    marker_stat = _fleet_metadata(marker, root_home)
    if marker_stat is not None:
        if marker_stat.st_size > _MAX_TEXT_READ_BYTES:
            raise ValueError("Update marker exceeds the read limit")
        with contextlib.suppress(FileNotFoundError):
            in_progress_pid, in_progress_live, in_progress_age = _update_marker_holder(
                marker,
                root_home,
                now=now,
                mtime=marker_stat.st_mtime,
                pid_exists=pid_exists,
                process_start_times=process_start_times,
            )
            in_progress = True

    paused_total = 0
    owners: list[tuple[int, float | None]] = []
    for path in _matching_home_records(
        root_home, ".hermes-update-paused-gateways.", ".json", entries=home_entries
    ):
        try:
            data = _read_ephemeral_json_strict(path, root_home, description="Paused gateway record")
        except FileNotFoundError:
            continue
        paused_total += 1
        owner = _as_dict(data.get("owner"))
        if "pid" not in owner:
            continue
        owner_pid = _coerce_pid(owner.get("pid"))
        creation = owner.get("ct")
        if isinstance(creation, str):
            creation = creation.strip().removeprefix("ct:")
        owners.append(
            (owner_pid, None if isinstance(creation, bool) else _optional_epoch(creation))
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
    if _fleet_metadata(installs_dir, root_home, directory=True) is not None:
        with (
            contextlib.suppress(FileNotFoundError),
            _directory_entries(installs_dir, install_entries) as installs,
        ):
            for inst in islice(installs, _BOOTSTRAP_INSTALL_LIMIT):
                if inst.is_symlink() or not inst.is_dir(follow_symlinks=False):
                    continue
                bdir = Path(inst.path) / "bootstrap"
                if _fleet_metadata(bdir, root_home, directory=True) is None:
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
    if _fleet_metadata(path, root) is None:
        return False
    try:
        with _open_regular_file(path) as handle:
            raw = handle.read(_PLUGIN_LOCK_STAMP_MAX_BYTES + 1)
    except FileNotFoundError:
        return False
    if len(raw) > _PLUGIN_LOCK_STAMP_MAX_BYTES:
        raise ValueError("Plugin lock stamp exceeds the read limit")
    try:
        fields = raw.decode("utf-8-sig").split(maxsplit=1)
    except UnicodeError:
        raise ValueError("Plugin lock stamp is not UTF-8") from None
    pid = _coerce_pid(fields[0]) if fields else 0
    return pid > 0 and pid_exists(pid)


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
    last_run_stat = _fleet_metadata(last_run, profile_home)
    if last_run_stat is not None:
        if last_run_stat.st_size > _MAX_TEXT_READ_BYTES:
            raise ValueError("Plugin last-run marker exceeds the read limit")
        with contextlib.suppress(FileNotFoundError):
            epoch = _coerce_float(_read_text_capped_strict(last_run, profile_home).strip())
            if epoch <= 0:
                raise ValueError("Plugin last-run marker has no valid timestamp")
            check_age = _age_seconds(epoch, now)

    available: list[str] = []
    results_path = checks_dir / "results.json"
    results_stat = _fleet_metadata(results_path, profile_home)
    if results_stat is not None and results_stat.st_size > _MAX_TEXT_READ_BYTES:
        raise ValueError("Plugin check results exceed the read limit")
    if rows := read_json_list(results_path):
        installs = read_install_metadata()
        for row in rows:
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
    if _fleet_metadata(locks_dir, profile_home, directory=True) is not None:
        with contextlib.suppress(FileNotFoundError), os.scandir(locks_dir) as entries:
            lock_count = sum(
                entry.name.endswith(".lock")
                and not entry.is_symlink()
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
    if _fleet_metadata(cache_dir, root_home, directory=True) is None:
        return {
            "default_plugins_settled": False,
            "default_plugins_lock_present": False,
            "default_plugins_rerun_requested": False,
            "default_plugins_owed": [],
        }
    settled = _fleet_metadata(cache_dir / "default-plugins.settled", root_home) is not None
    lock_present = _plugin_lock_has_live_stamp(
        cache_dir / "default-plugins.lock", root_home, pid_exists
    )
    rerun = _fleet_metadata(cache_dir / "default-plugins.rerun", root_home) is not None
    results: list[tuple[int, Path]] = []
    with contextlib.suppress(FileNotFoundError), os.scandir(cache_dir) as entries:
        # This directory also holds unrelated caches. Budget name checks
        # separately from the number of result payloads actually read.
        for entry in islice(entries, _DEFAULT_PLUGIN_RESULT_ENTRY_LIMIT):
            if not (
                entry.name.startswith("default-plugins.result-") and entry.name.endswith(".json")
            ):
                continue
            with contextlib.suppress(FileNotFoundError):
                if entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    results.append((info.st_mtime_ns, Path(entry.path)))
    owed: list[str] = []
    failed_result = False
    for _mtime_ns, candidate in heapq.nlargest(_DEFAULT_PLUGIN_RESULTS_TO_TRY, results):
        try:
            candidate_info = _fleet_metadata(candidate, root_home)
            if candidate_info is None:
                continue
            if candidate_info.st_size > _MAX_TEXT_READ_BYTES:
                raise ValueError("Default plugin result exceeds the read limit")
            items = read_json(candidate).get("owed")
        except (OSError, RuntimeError, ValueError):
            failed_result = True
            continue
        if isinstance(items, list):
            owed = [_excerpt(item, 80) for item in items[:_OWED_LIMIT] if item]
            break
        failed_result = True
    else:
        if failed_result:
            raise ValueError("Default plugin results are unreadable")
    return {
        "default_plugins_settled": settled,
        "default_plugins_lock_present": lock_present,
        "default_plugins_rerun_requested": rerun,
        "default_plugins_owed": owed,
    }
