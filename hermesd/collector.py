"""Public façade for the ~/.hermes collectors.

The per-domain readers live in ``hermesd.collect.*``; this module owns the
``Collector`` orchestration and re-exports the reader helpers so that
``from hermesd.collector import ...`` keeps resolving every public and
private name it resolved before the package split.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import heapq
import json
import math
import os
import re
import socket
import sqlite3
import subprocess  # also re-exported: tests patch hermesd.collector.subprocess.run
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path, PurePath
from stat import S_ISDIR
from typing import Any, Literal, NamedTuple, Never, TypeVar

from pydantic import BaseModel

from hermesd.collect.api_runs import _ApiRunReadout, _read_api_run_readout
from hermesd.collect.common import (
    _MAX_TEXT_READ_BYTES,
    _age_seconds,
    _as_dict,
    _as_list,
    _bounded_directory_paths,
    _coerce_bool,
    _coerce_finite_float_or_none,
    _coerce_float,
    _coerce_int,
    _coerce_pid,
    _db_source_signature,
    _DbSourceSignature,
    _DirectoryEntries,
    _excerpt,
    _exists_strict,
    _file_signature,
    _file_size,
    _FileSignature,
    _int_mapping,
    _is_directory_strict,
    _is_regular_file_strict,
    _iso_to_epoch,
    _len_if_sized,
    _local_date,
    _mtime,
    _open_regular_file,
    _optional_epoch,
    _path_resolves_under,
    _printable_capped,
    _read_db_source_signature,
    _read_tail_text,
    _read_text_capped,
    _read_text_capped_strict,
    _resolve_path_or_oserror,
    _safe_capped_file,
    _safe_child_path,
    _safe_mtime,
    _safe_or_absent_child_path,
    _shared_directory_entries,
    _today_epoch,
)
from hermesd.collect.config import (
    _CONFIG_BACKUP_ENTRY_LIMIT,
    SESSION_RESET_POLICY_PLUGIN,
    _active_model_cooldowns,
    _active_personality_name,
    _channel_capabilities,
    _config_agent_limits,
    _config_backup_groups,
    _credential_auth_type,
    _credential_cooldown_remaining,
    _credential_expiry,
    _doctor_config_findings,
    _duplicate_platform_credentials,
    _env_platform_credential_keys,
    _integration_flags,
    _mcp_tool_filter_summary,
    _moa_config_summary,
    _platform_family_label,
    _pool_entries,
    _provider_free_tier,
    _provider_model_label,
    _provider_routing_summary,
    _read_env_text,
    _scale_to_zero_relay_only,
    _security_and_webapp_config,
    _select_pool_entry,
    _stale_alias_count,
)
from hermesd.collect.cron import (
    _RECOVERY_LEDGERS,
    _BotChatReceipt,
    _BotChatSignature,
    _chronos_configured,
    _cron_catch_up_occurrences,
    _cron_catch_up_policy,
    _cron_job_dispatch,
    _cron_job_fire_claim,
    _cron_job_fire_error,
    _cron_job_last_failure,
    _cron_job_model,
    _cron_job_paused,
    _cron_job_pending_slot,
    _cron_job_quota_hold,
    _cron_job_repeat,
    _cron_job_unreachable_retry,
    _cron_suggestion_count,
    _cron_ticker_health,
    _cron_ticker_last_error,
    _cron_ticker_status,
    _cron_usage_state,
    _cron_wedge_timeout,
    _CronDeliveryReadout,
    _delivery_target_label,
    _latest_cron_output_excerpt,
    _latest_cron_output_file,
    _read_cron_admissions,
    _read_cron_bot_chat,
    _read_cron_cancels,
    _read_cron_delivery_readout,
    _read_cron_dispatch_held,
    _read_cron_executions_state,
    _read_cron_notepad,
    _read_cron_timeout_env,
    _read_recovery_ledger,
    _read_usage_audit_records,
    _recovery_ledger,
    _tail_latest_cron_output,
)
from hermesd.collect.curator import (
    _LEDGER_TAIL_BYTES,
    _curator_thresholds,
    _curator_with_scheduler_state,
    _ledger_recent,
    _read_run_claim,
    _skill_curation_hygiene,
    _state_transition_label,
    _suppressed_count,
)
from hermesd.collect.desktop_plugins import (
    DesktopPluginScan,
    read_desktop_installed_app_count,
    scan_desktop_plugins,
)
from hermesd.collect.fleet import (
    _BOOTSTRAP_INSTALL_LIMIT,
    _HOME_ENTRY_SCAN_LIMIT,
    _project_backend_migration,
    _read_bot_live_delivery,
    _read_default_plugins_preflight,
    _read_fleet_connections,
    _read_fleet_relay,
    _read_plugin_update_checks,
    _read_process_markers,
    _read_update_runtime_markers,
)
from hermesd.collect.gateway import (
    _LOOP_TICK_SILENCE_STRIKES,
    _claims_serving,
    _config_generation,
    _config_stale,
    _current_instantiation_epoch,
    _dashboard_client_status,
    _dead_target_fields,
    _dead_target_rows,
    _default_loop_tick_probe,
    _drain_request_status,
    _gateway_ledger_fields,
    _gateway_start_epoch,
    _GatewayLedgerRows,
    _heartbeat_liveness,
    _heartbeat_memory,
    _is_pm_receipt,
    _lifecycle_status,
    _local_pid_namespace,
    _loop_tick_probe_plan,
    _loop_tick_verdict,
    _multiplex_standalone_reason,
    _platform_status,
    _pm_receipt_fields,
    _read_exit_diag,
    _read_forensic_companions,
    _read_gateway_ledger_rows,
    _read_start_storm,
    _receipt_history_row,
    _record_writer,
    _respawn_storm_policy,
    _restart_loop_fields,
    _restart_loop_policy,
    _restart_notice_fields,
    _serve_obligation_fields,
    _serve_obligation_paths,
    _serve_obligation_row,
    _update_history_fields,
    _update_history_paths,
    _update_receipt_status,
    _watchdog_exit_reason,
)
from hermesd.collect.hosted_rooms import (
    MAX_HOSTED_ROOM_LIST,
    _hosted_rooms_from_raw,
    _HostedRoomsRaw,
    _known_room_handoff_ids,
    _merge_hosted_rooms,
    _PendingRoomHandoffs,
    _read_handoff_room_ids,
    _read_hosted_rooms,
    _read_hosted_rooms_raw,
    _read_hosted_rooms_readout,
    _read_pending_room_handoffs,
    _read_standalone_room_ids,
)
from hermesd.collect.integrations import (
    PAIRING_SUFFIXES,
    RATE_LIMIT_NAMES,
    pairing_platforms,
    pairing_summary,
    rate_limit_hold,
    shared_metrics_readout,
    webhook_summary,
)
from hermesd.collect.kanban import (
    _kanban_claim_ttl_seconds,
    _read_kanban_board_summary,
    _read_kanban_dir_depth,
    _read_kanban_notify,
    _read_kanban_state,
)
from hermesd.collect.local_runtime import (
    _INSTALL_SCAN_LIMIT,
    GGUFInventory,
    GGUFInventoryCache,
    _LocalRuntimeServerRecord,
    _PendingPastes,
    _read_local_runtime,
    _read_local_runtime_server,
    _read_package_facts,
    _read_package_manager,
    _read_pending_pastes,
)
from hermesd.collect.logs import (
    _ERROR_LOG_TAIL_LINES,
    _LOG_LINE_PATTERN,
    _LOG_TAIL_LINES,
    _MAX_LOG_LINE_CHARS,
    LOG_HEALTH_SPECS,
    IncrementalLogScanner,
    _extract_session_id,
    _latest_log_mtime,
)
from hermesd.collect.migration import (
    _MANIFEST_NAME,
    _migration_state,
)
from hermesd.collect.operations import (
    _BOUNDED_SCAN_LIMIT,
    InventoryBudget,
    LogGrowthSamples,
    ProcessReceiptCache,
    StateDbRead,
    TreeSizeCache,
    _checkpoint_prune_interval_seconds,
    _count_delegation_live_logs,
    _is_dashboard_process,
    _iso_age_seconds,
    _live_log_tail,
    _moa_latest_record_summary,
    _model_cache_counts,
    _pending_record_created_at,
    _read_checkpoint_prune_marker,
    _read_corrupt_ledger_marker,
    _read_delegation_live_manifests,
    _read_disk_usage,
    _read_journal_mode,
    _read_pending_actions,
    _read_process_receipts,
    _read_projects_state,
    _read_state_snapshots,
    _read_verification_evidence,
    _snapshot_manifest_update,
    _state_db_update,
)
from hermesd.collect.operations import (
    _read_state_db as _read_state_db_tables,
)
from hermesd.collect.plugins import (
    FOREIGN_HARNESS_DIRS,
    INSTALL_METADATA_NAME,
    LIVE_CATALOG_MAX_STALE_SECONDS,
    MAX_PLUGIN_SCAN_DEPTH,
    PLUGIN_CATALOG_MAX_BYTES,
    PLUGIN_KIND_STANDALONE,
    CatalogCacheEntry,
    ManifestChoice,
    RemovedCatalogIndex,
    catalog_provenance_from_install,
    catalog_update_available,
    category_prefix,
    choose_manifest,
    declared_capabilities,
    gate_plugin,
    install_provenance,
    parse_catalog_cache,
    parse_portable_manifest,
    plugin_key,
    plugin_name_set,
    requires_hermes_spec,
    resolve_plugin_kind,
)
from hermesd.collect.recovery import _read_db_recovery
from hermesd.collect.redaction import (
    _has_secret_material,
    _redact_command_string,
    _redact_secret_args,
    _redact_secret_text,
    _redact_secret_url,
    _redact_url_capped,
    _safe_exception_text,
)
from hermesd.collect.security import (
    _read_advisory_banner_seen,
    _read_lsp_installed_servers,
    _read_managed_config,
    _read_mcp_event_subscriptions,
    _read_shell_hooks_allowlist,
    _read_telegram_flood_cooldowns,
    _read_vault_status,
    _read_webapp_sign_in_registered,
)
from hermesd.collect.sessions import (
    _authority_fields,
    _background_process_from_ledger,
    _context_limit_for,
    _count_cost_statuses,
    _estimate_cost,  # noqa: F401  # re-exported for hermesd.collector compatibility
    _gateway_route_fields,
    _generation_fields,
    _hygiene_fields,
    _parse_prompt_cache_clock,
    _parse_prompt_cache_routes,
    _read_session_coordination_rows,
    _read_session_tools,
    _resolved_session_cost,
    _session_cost_is_reported,
    _session_lease_fields,
    _SessionCoordinationRows,
    _subagent_expired_count,
    _summarize_breakdown,
    _summarize_tokens,
    _summarize_window,
    _tool_names_from_entries,
    _usage_analytics,
)
from hermesd.collect.skills import (
    _char_count,
    _count_skills,
    _learning_summary,
    _mcp_schema_cache_summary,
    _memory_card_count,
    _read_soul_excerpt,
    _skill_description,
    _skill_entries,
    _skill_frontmatter,
    _skills_prompt_summary,
    _toolset_availability,
    _word_count,
)
from hermesd.collect.sqlite_util import (
    _column_exists,
    _connect_readonly_sqlite,
    _count_rows,
    _snapshot_wal_if_present,
    _table_count_or_zero,
    clear_snapshot_cache,
)
from hermesd.collect.system import (
    _RECENT_ACTIVITY_WINDOW_SECONDS,
    GitCheckpointRef,
    GitStoreSignature,
    _confined_git_signature,
    _darwin_boot_epoch,
    _fingerprint_start_epoch,
    _git_checkpoint_count,
    _git_checkpoint_summary,
    _git_ref_signature,
    _git_v2_project_refs,
    _is_safe_checkpoint_hash,
    _kanban_worker_identity,
    _latest_runtime_activity_age,
    _lease_age_seconds,
    _linked_git_checkout,
    _observed_process_start_times,
    _pid_exists,
    _proc_boot_epoch,
    _read_estop,
    _read_installed_git_identity,
    _surface_liveness,
    _validate_confined_git_contents,
    _worker_identity,
)
from hermesd.db import HermesDB
from hermesd.defaults import DEFAULT_LOG_TAIL_BYTES
from hermesd.file_cache import JsonMapping, JsonObjectList, LastGoodFileCache, _load_json_mapping
from hermesd.models import (
    MANIFEST_NAMES,
    PORTABLE_MANIFEST_NAME,
    ActiveSurface,
    BackgroundProcessInfo,
    ChannelDirectoryState,
    ChannelPlatformInfo,
    CheckpointInfo,
    ConfigSummary,
    CredentialPoolEntry,
    CronBotChatState,
    CronDeliveryQueueState,
    CronExecutionsState,
    CronJob,
    CronRecoveryState,
    CronState,
    CronUsageState,
    CuratorRun,
    DashboardState,
    DiskUsageState,
    GatewayLoopHealth,
    GatewayState,
    HealthSummary,
    HookInfo,
    HostedRoomState,
    IntegrationsState,
    KanbanBoardSummary,
    KanbanState,
    KanbanTaskSummary,
    LogLine,
    LogState,
    LogStream,
    MCPSchemaCache,
    MCPServerInfo,
    MemoryOverview,
    MigrationState,
    ModelCacheSummary,
    ModelUsage,
    ModelUsageTotals,
    OperationsState,
    PluginActivation,
    PluginInfo,
    PRMonitorSummary,
    ProfilesState,
    ProfileSummary,
    ProviderInfo,
    RuntimeStatus,
    SessionCoordinationState,
    SessionInfo,
    SkillInfo,
    SkillsMemory,
    SkillsPromptSnapshot,
    SourceScope,
    TerminalBreadcrumb,
    TerminalSessionReadout,
    TokenAnalytics,
    TokenSummary,
    ToolGatewayRoute,
    ToolsetAvailability,
    ToolStats,
    UpdateCheckStatus,
    UsageAnalytics,
    WorkerIdentity,
)
from hermesd.paths import HermesPaths, default_hermes_home
from hermesd.theme import normalize_skin_name

T = TypeVar("T")
M = TypeVar("M", bound=BaseModel)


def _closing_source() -> Never:
    raise RuntimeError("collector is closing")


@dataclass(frozen=True, slots=True)
class _StateDbReadout:
    """One state.db pass: operations tables, gateway ledgers, session-side
    coordination rows, and WA-19 gateway hosted rooms."""

    state: StateDbRead
    ledgers: _GatewayLedgerRows
    coordination: _SessionCoordinationRows
    hosted_rooms: _HostedRoomsRaw | None = None
    # sqlite errors keyed by the source that owns the failed table group: each
    # source re-raises only its own, so one broken table cannot fail the others.
    errors: Mapping[str, sqlite3.Error] = field(default_factory=dict)

    def raise_for(self, source_name: str) -> None:
        error = self.errors.get(source_name)
        if error is not None:
            raise error


# Every source that reads its rows out of the shared state.db readout.
_STATE_DB_SOURCES = frozenset(
    {
        "operations",
        "gateway_ledgers",
        "session_leases",
        "gateway_hygiene",
        "gateway_routes",
        "generation_churn",
        "authority",
    }
)
_EMPTY_STATE_DB_READ = StateDbRead(
    goal_update={}, delegation_rows=[], delegation_counts={}, meta={}, schema_version=0
)


def _state_db_readout(conn: sqlite3.Connection, *, now: float) -> _StateDbReadout:
    """Every state.db-backed source's raw rows, read from one connection.

    Each table group is read independently; a failed group reads as empty and
    its error is recorded for the owning source to raise.
    """
    errors: dict[str, sqlite3.Error] = {}
    state = _EMPTY_STATE_DB_READ
    ledgers = _GatewayLedgerRows()
    hosted_rooms: _HostedRoomsRaw | None = None
    try:
        state = _read_state_db_tables(conn)
    except sqlite3.Error as exc:
        errors["operations"] = exc
    try:
        ledgers = _read_gateway_ledger_rows(conn)
    except sqlite3.Error as exc:
        errors["gateway_ledgers"] = exc
    coordination = _read_session_coordination_rows(conn, errors)
    try:
        hosted_rooms = _read_hosted_rooms_raw(conn, now=now)
    except sqlite3.Error as exc:
        errors["hosted_rooms_state_db"] = exc
    if errors.keys() >= _STATE_DB_SOURCES:
        # Nothing readable at all is a connection-level failure: raise it so
        # HermesDB counts it toward its reconnect threshold.
        raise next(iter(errors.values()))
    return _StateDbReadout(
        state=state,
        ledgers=ledgers,
        coordination=coordination,
        hosted_rooms=hosted_rooms,
        errors=errors,
    )


# Fields each gateway sub-source owns, used to restore just that source's
# values from the last good state when it fails.
_HEARTBEAT_FIELDS = (
    "heartbeat_age_seconds",
    "loop_health",
    "memory_rss_kib",
    "memory_total_kib",
    "memory_available_kib",
    "memory_swap_used_kib",
    "memory_pressure",
    "heartbeat_host_oom_kills",
    "heartbeat_cgroup_oom_kills",
)
# The probe refines the same verdict the heartbeat ages into, plus the armed stamp.
_LOOP_TICK_FIELDS = ("loop_health", "loop_tick_armed")
# Upper bound on runtime/active_sessions.json entries turned into surfaces. Each
# entry costs a liveness syscall per refresh, so an oversized file must not be
# able to stall the collector thread.
_ACTIVE_SURFACE_LIMIT = 200
# plugins/ scan bounds. The tree is walked at most two levels deep (one level of
# category recursion, matching upstream), and both the per-directory listing and
# the retained plugin list are capped because ~/.hermes is untrusted input read
# every refresh. Hitting either cap sets SkillsMemory.plugin_scan_truncated, so a
# bounded inventory never presents itself as a complete one.
_PLUGIN_DIR_ENTRY_LIMIT = 200
_PLUGIN_LIMIT = 200
_PLUGIN_UPDATE_FIELDS = (
    "plugin_update_check_age_seconds",
    "plugin_update_available_names",
    "plugin_update_lock_count",
)
_DEFAULT_PLUGIN_FIELDS = (
    "default_plugins_settled",
    "default_plugins_lock_present",
    "default_plugins_rerun_requested",
    "default_plugins_owed",
)
_BACKEND_MIGRATION_FIELDS = (
    "backend_migration_state",
    "backend_migration_old_address",
    "backend_migration_new_address",
    "backend_migration_message",
)
_PROCESS_MARKER_FIELDS = (
    "process_marker_running",
    "process_marker_killed",
    "process_marker_crash",
    "process_marker_watchdog",
)
_GATEWAY_UPDATE_MARKER_FIELDS = (
    "update_in_progress",
    "update_in_progress_pid",
    "update_in_progress_live",
    "update_in_progress_age_seconds",
    "paused_gateways_record_count",
    "paused_gateways_orphaned_count",
    "bootstrap_pending_count",
    "bootstrap_failed_count",
)
_GATEWAY_VERSION_FIELDS = (
    "hermes_version",
    "updates_behind",
    "update_available",
    "update_check_status",
    "update_channel",
    "update_source_version",
    "update_ahead_of_release",
    "update_rollback",
    "update_held",
    "update_dirty",
)
# Match the tagged Agent source-check cache validity windows.
_SOURCE_CHECK_TTL_SECONDS = 24 * 3600
_SOURCE_CHECK_ERROR_TTL_SECONDS = 3600


def _legacy_update_check_status(
    record: JsonMapping, installed_commit: str, now: float
) -> UpdateCheckStatus:
    """Apply the pre-v0.23 banner cache's own validity rules to `.update_check`.

    The legacy reader trusted the file only for the HEAD it was written at,
    for 24 hours after a completed check, and for one hour after a failed
    check (`behind` is null). v0.23 no longer writes it, so a leftover file
    must satisfy those rules before it can drive a current badge.

    One deliberate deviation: upstream compares ``head`` to ``git rev-parse
    HEAD`` exactly, so a record without ``head`` matched only a non-git
    install. hermesd's installed commit can come from a packaged install's
    stamp, so a record without ``head`` is accepted on age alone, and a record
    naming a HEAD while the installed commit is unknown reads as stale.
    """
    if record.get("error"):
        return "unavailable"
    observed_at = record.get("ts")
    if (
        not isinstance(observed_at, (int, float))
        or isinstance(observed_at, bool)
        or (isinstance(observed_at, float) and not math.isfinite(observed_at))
        or observed_at < 0
        or observed_at > now
    ):
        return "unavailable"
    head = record.get("head")
    if isinstance(head, str) and head != installed_commit:
        return "stale"
    failed = record.get("behind") is None
    ttl = _SOURCE_CHECK_ERROR_TTL_SECONDS if failed else _SOURCE_CHECK_TTL_SECONDS
    if observed_at <= now - ttl:
        return "stale"
    return "unavailable" if failed else "current"


_FLEET_RELAY_FIELDS = ("fleet_relay",)
_FLEET_CONNECTION_FIELDS = (
    "connections_present",
    "launch_mode",
    "connection_count",
    "remote_connection_count",
    "quarantined_connection_count",
    "corrupt_connections_backup_count",
    "connections",
)
_BOT_LIVE_DELIVERY_FIELDS = (
    "live_delivery_present",
    "live_delivery_status_counts",
    "live_delivery_pending_count",
    "live_delivery_oldest_pending_age_seconds",
    "live_delivery_failed_count",
)
_LOCAL_RUNTIME_FIELDS = ("local_runtime",)
_PACKAGE_MANAGER_FIELDS = ("package_manager",)
_PACKAGE_FACT_FIELDS = ("tools_facts_present", "tools_facts_count", "tools_facts_corrupt")
_INVENTORY_ENTRIES_PER_REFRESH = 12000
_INSTALLED_GIT_RETRY_SECONDS = 15.0
# skills/.hub — the fields the `skills_hub` source owns on SkillsMemory.
_SKILLS_HUB_FIELDS = ("hub_lock_present", "hub_installed_count", "hub_quarantine_count")
# skills/.hub/quarantine/ listing bound: one entry per quarantined skill.
_HUB_QUARANTINE_LIST_LIMIT = 1000
# Each integration store's fields on IntegrationsState, restored per source.
_PAIRING_FIELDS = ("pairing_platforms",)
_WEBHOOK_SUBSCRIPTION_FIELDS = (
    "webhook_subscriptions_present",
    "webhook_subscription_count",
    "webhook_enabled_count",
    "webhook_route_names",
)
_SHARED_METRICS_FIELDS = (
    "shared_metrics_present",
    "shared_metrics_counter_rows",
    "shared_metrics_pending_periods",
    "shared_metrics_outbox_by_state",
    "shared_metrics_outbox_error_count",
    "shared_metrics_consent_marks",
    "shared_metrics_consent_windows",
    "shared_metrics_open_consent_windows",
)
_RATE_LIMIT_FIELDS = ("rate_limit_holds",)
_SHELL_HOOK_ALLOWLIST_FIELDS = (
    "shell_hook_allowlist_present",
    "shell_hook_allowlist_count",
    "shell_hook_mtime_drift_count",
)
_VAULT_FIELDS = ("vault_present", "vault_key_storage", "vault_key_mode_safe")
_MCP_EVENT_SUBSCRIPTION_FIELDS = (
    "mcp_event_subscription_count",
    "mcp_event_subscription_expired_count",
    "mcp_event_subscription_renewal_due_count",
)
_TELEGRAM_FLOOD_FIELDS = (
    "telegram_flood_active_count",
    "telegram_flood_max_remaining_seconds",
)
_MANAGED_CONFIG_FIELDS = ("managed_config_present", "managed_locked_key_count")
_CONFIG_PROFILE_POSTURE_FIELDS = (
    "security_advisory_banner_seen",
    "webapp_sign_in_registered",
    "lsp_installed_servers",
)
# Pairing store listing bounds: files examined, platforms summarized.
_PAIRING_DIR_ENTRY_LIMIT = 400
_PAIRING_PLATFORM_LIMIT = 40
# The `profile_credentials` source's field on ProfilesState.
_PROFILE_CREDENTIAL_FIELDS = ("duplicate_platform_credentials",)
# The `curator_activity` source's fields on CuratorRun.
_CURATOR_ACTIVITY_FIELDS = (
    "suppressed_count",
    "ledger_present",
    "ledger_recent",
    "run_claim_present",
    "run_claim_pid",
    "run_claim_age_seconds",
    "run_claim_live",
)
# backups/config/ scan — the fields the config-backups source owns on
# ConfigSummary, so its last-good fallback restores exactly those.
_CONFIG_BACKUP_FIELDS = (
    "config_backups_present",
    "config_backup_groups",
    "config_backup_groups_truncated",
)
# The catalog-cache enrichment owns these SkillsMemory fields plus the flags it
# stamps onto the plugin rows. The rows themselves belong to the skills source,
# so its last-good fallback restores these fields and re-stamps the flags by
# plugin name onto the freshly discovered list (see _last_plugin_catalog).
_PLUGIN_CATALOG_FIELDS = (
    "plugin_catalog_cache_present",
    "plugin_catalog_cache_usable",
    "plugin_catalog_cache_stale",
    "plugin_catalog_cache_age_seconds",
    "plugin_catalog_update_count",
    "plugin_catalog_removed_count",
)
_PLUGIN_CATALOG_FLAGS = ("catalog_update_available", "catalog_removed", "catalog_removed_reason")
# cache/blocked-scripts/ scan bounds and the fields the source owns.
_BLOCKED_SCRIPT_SCAN_LIMIT = 200
_BLOCKED_SCRIPT_NAME_LIMIT = 3
_MAX_FILE_LABEL_CHARS = 40
_BLOCKED_SCRIPT_FIELDS = (
    "blocked_script_count",
    "newest_blocked_script_age_seconds",
    "blocked_script_names",
)
_MOA_TRACE_FIELDS = (
    "moa_trace_count",
    "moa_trace_size_bytes",
    "moa_trace_newest_session_id",
    "moa_trace_newest_mtime",
    "moa_trace_latest_record_summary",
    "moa_trace_latest_record_keys",
)
# The recovery source owns exactly one nested field, so a corrupt repair ledger or
# retired-WAL manifest restores that whole value from its own last-good read.
_DB_RECOVERY_FIELDS = ("db_recovery",)
# Same shape for the two coordination databases: each source owns one nested
# field, so a corrupt shared-state.db or runs_idempotency.db degrades only itself.
_HOSTED_ROOM_FIELDS = ("hosted_rooms",)
_KANBAN_ARTIFACT_FIELDS = ("task_log_count", "task_log_bytes", "dispatcher_lock_present")
# Fields the kanban_notify source owns on KanbanState, used to restore just
# that source's values from the last good state when it fails.
_KANBAN_NOTIFY_FIELDS = (
    "notify_sub_count",
    "notify_platform_counts",
    "notify_platforms_truncated",
    "notify_backlog_total",
    "notify_max_backlog",
    "notify_backlog_sub_count",
    "notify_backlog_subs",
    "notify_orphan_profile_count",
    "notify_orphan_profiles",
)
_DELEGATION_LIVE_FIELDS = (
    "delegation_live_manifests",
    "delegation_live_manifest_count",
    "delegation_live_unparsed_count",
)
_PROCESS_RECEIPT_FIELDS = ("process_receipts",)
_ESTOP_FIELDS = ("estop_engaged", "estop_reason", "estop_age_seconds", "estop_scope")
_PENDING_ACTION_FIELDS = ("pending_actions", "pending_action_total")
_STATE_SNAPSHOT_FIELDS = (
    "snapshot_count",
    "snapshot_total_bytes",
    "newest_snapshot_age_seconds",
    "snapshots",
    "snapshot_failed_count",
)
_LIFECYCLE_FIELDS = (
    "lifecycle_phase",
    "last_exit_code",
    "last_exit_reason",
    "unclean_previous_exit",
    "prior_unclean_exit",
    "prior_suspected_oom",
    "prior_oom_kill_seen",
    "prior_oom_kill_scope",
    "prior_exit_reason",
    "prior_host_memory_pressure",
    "previous_exit_class",
)
# gateway-starts.log: the respawn-storm ledger's fields.
_RESTART_STORM_FIELDS = (
    "gateway_starts_recorded",
    "gateway_starts_window",
    "gateway_starts_1h",
    "restart_storm_cap",
    "restart_storm_window_seconds",
    "seconds_since_last_gateway_start",
    "in_respawn_backoff",
)
# state/dashboard_clients.heartbeat: web client attachment by mtime only.
_DASHBOARD_CLIENT_FIELDS = (
    "dashboard_client_attached",
    "dashboard_client_last_frame_age_seconds",
)
# logs/gateway-exit-diag.log: crash forensics tail plus the event-only
# companion logs that are stat'd but never read.
_EXIT_DIAG_FIELDS = (
    "exit_diag_recorded",
    "exit_diag_last_tag",
    "exit_diag_last_age_seconds",
    "exit_diag_unclean_24h",
    "exit_diag_size_bytes",
    "exit_diag_oversized",
    "exit_diag_state_db_integrity",
    "forensic_files",
)
_UPDATE_RECEIPT_FIELDS = (
    "last_update_outcome",
    "last_update_finished_age_seconds",
    "last_update_from_version",
    "last_update_to_version",
    "last_update_failed_step",
    "runtime_code_skew",
    "runtime_code_skew_source",
    "update_receipt_unfinished",
    "update_fleet_states",
    "update_fleet_runtime_count",
    "update_fleet_external_roots",
    "update_post_swap_pid",
    "update_pending_manual_serve_count",
    "update_settled_from_live_fleet_age_seconds",
    "update_runtime_outcomes",
    "update_skip_count",
    "update_skip_names",
    "pm_receipt_kind",
    "pm_receipt_outcome",
    "pm_receipt_age_seconds",
)
_RESTART_NOTICE_FIELDS = (
    "restart_notice_pending",
    "restart_notice_requested_age_seconds",
    "restart_notice_via_service",
    "restart_notice_detached",
    "restart_notice_delivered_count",
)
_SERVE_OBLIGATION_FIELDS = (
    "serve_restart_pending_count",
    "serve_restart_stale_count",
    "serve_restart_pending",
    "serve_restart_scan_truncated",
)
_UPDATE_HISTORY_FIELDS = ("update_history_scanned", "update_history_failed", "update_failures")
_DEAD_TARGET_FIELDS = ("dead_target_count", "dead_target_platforms", "dead_targets")
_RESTART_LOOP_FIELDS = (
    "restart_loop_boots_recorded",
    "restart_loop_chain",
    "restart_loop_max_restarts",
    "restart_loop_chain_gap_seconds",
    "restart_loop_tripped",
    "restart_loop_last_boot_age_seconds",
)
_LEDGER_FIELDS = (
    "gateway_incarnation_count",
    "gateway_restarts_24h",
    "current_incarnation_uptime_seconds",
    "pending_delivery_count",
    "failed_delivery_count",
    "pending_deliveries",
    "gateway_backend_groups",
    "gateway_backend_groups_truncated",
)


# Fields each session-coordination sub-source owns within
# SessionCoordinationState, so a corrupt coordination table degrades only its
# own group instead of blanking the others.
_SESSION_LEASE_FIELDS = ("leases", "lease_total")
_HYGIENE_FIELDS = ("hygiene", "hygiene_total")
_GATEWAY_ROUTE_FIELDS = ("routes", "route_total")
_GENERATION_FIELDS = (
    "generations",
    "generation_chat_total",
    "generation_reset_total",
    "generation_count_shrank",
)
_AUTHORITY_FIELDS = ("authority",)
_PROMPT_CACHE_ROUTES_FIELDS = ("prompt_cache_routes",)
_CRON_ADMISSION_FIELDS = (
    "admission_count",
    "admission_paused_count",
    "admission_refused_count",
    "admission_oldest_age_seconds",
)
_CRON_DISPATCH_HOLD_FIELDS = ("dispatch_held", "dispatch_held_age_seconds")
_CRON_NOTEPAD_FIELDS = (
    "notepad_present",
    "notepad_job_count",
    "notepad_key_count",
    "notepad_bytes",
    "notepad_at_cap_count",
    "notepad_over_cap_count",
)
# terminal-sessions/ scan bounds. One file per terminal identity upstream
# (writer hermes_cli/terminal_breadcrumbs.py:85-92); the count is an upper
# bound on live terminals, and only the newest rows are retained for display.
_TERMINAL_SESSION_SCAN_LIMIT = 200
_TERMINAL_SESSION_ROW_LIMIT = 12
# Curator run dirs (``logs/curator/<stamp>``) are listed up to this many
# entries per refresh, and only the lexically newest few are stat'ed.
_CURATOR_RUN_LIST_LIMIT = 10_000
_CURATOR_RUN_STAT_LIMIT = 50
_TERMINAL_SESSION_WINDOW_SECONDS = 24 * 60 * 60
# A file read successfully and then found missing fails its source on the
# first absent pass (keeping last-good: it may be mid-rewrite), and the absence
# is accepted as the new state after this many consecutive absent passes, so an
# intentionally deleted file cannot keep its source failed forever.
_ABSENCE_CONFIRM_PASSES = 2
# Bucket for the time-dependent part of derived-cache keys: sliding 7d/30d
# window cutoffs recompute at most this often when nothing else changed
# (matches the 60s cutoff bucketing in db.py's model-usage reads).
_DERIVED_WINDOW_BUCKET_SECONDS = 60


class _SourceSpec(NamedTuple):
    """One entry in the dashboard-state collection table.

    ``field`` is the DashboardState field the result lands in; ``source_name``
    keys the per-source last-good baseline read by the default fallback.
    ``fallback`` overrides that default for the sources whose fallback is not a
    plain per-source value read.
    """

    field: str
    source_name: str
    collect: Callable[[], Any]
    default_factory: Callable[[], Any]
    fallback: Callable[[], Any] | None = None


@dataclass(frozen=True, slots=True)
class _ModelUsageBundle:
    """Per-model usage rows for the all-time, 24h and 7d windows."""

    usage_source: Literal["session_model_usage", "sessions"] = "sessions"
    all_time: tuple[ModelUsage, ...] = ()
    last_24h: tuple[ModelUsage, ...] = ()
    last_7d: tuple[ModelUsage, ...] = ()
    totals_24h: ModelUsageTotals | None = None
    totals_7d: ModelUsageTotals | None = None


_EMPTY_MODEL_USAGE_BUNDLE = _ModelUsageBundle()


@dataclass(frozen=True, slots=True)
class _ActiveSurfaceReadout:
    """Bounded lease rows plus the selected registry's complete occupancy."""

    surfaces: tuple[ActiveSurface, ...] = ()
    total_count: int = 0


@dataclass(frozen=True, slots=True)
class _StandaloneRoomsReadout:
    rooms: HostedRoomState
    handed_off: frozenset[str]
    standalone: frozenset[str] | None
    pending: _PendingRoomHandoffs
    observed_at: float


@dataclass(frozen=True, slots=True)
class _StandaloneRoomsCache:
    # None marks a read raced by a writer: not a cache hit, but still the
    # last-good base for projecting ages.
    signature: _DbSourceSignature | None
    include_standalone_ids: bool
    raw: _HostedRoomsRaw
    db_size_bytes: int
    handed_off: frozenset[str]
    standalone: frozenset[str] | None
    pending: _PendingRoomHandoffs

    def at(self, now: float) -> _StandaloneRoomsReadout:
        return _StandaloneRoomsReadout(
            _hosted_rooms_from_raw(self.raw, now=now, db_size_bytes=self.db_size_bytes),
            self.handed_off,
            self.standalone,
            self.pending,
            now,
        )


_EMPTY_ACTIVE_SURFACE_READOUT = _ActiveSurfaceReadout()


def _model_usage_from_rows(rows: list[dict[str, Any]]) -> tuple[ModelUsage, ...]:
    return tuple(
        ModelUsage(
            model=str(row.get("model") or ""),
            provider=str(row.get("provider") or ""),
            task=str(row.get("task") or ""),
            api_calls=_coerce_int(row.get("api_calls")),
            input_tokens=_coerce_int(row.get("input_tokens")),
            output_tokens=_coerce_int(row.get("output_tokens")),
            cache_read_tokens=_coerce_int(row.get("cache_read_tokens")),
            cache_write_tokens=_coerce_int(row.get("cache_write_tokens")),
            reasoning_tokens=_coerce_int(row.get("reasoning_tokens")),
            estimated_cost_usd=_coerce_float(row.get("estimated_cost_usd")),
            actual_cost_usd=_coerce_float(row.get("actual_cost_usd")),
            has_actual_cost=_coerce_float(row.get("actual_cost_usd")) > 0,
            reported_cost_usd=_coerce_float(row.get("reported_cost_usd")),
            estimated_only_cost_usd=_coerce_float(row.get("estimated_only_cost_usd")),
            reported_row_count=_coerce_int(row.get("reported_row_count")),
            row_count=_coerce_int(row.get("row_count")),
            last_seen=_coerce_float(row.get("last_seen")),
        )
        for row in rows
    )


def _model_usage_totals(rows: list[dict[str, Any]] | None) -> ModelUsageTotals | None:
    if rows is None:
        return None
    if not rows:
        return ModelUsageTotals()
    first = rows[0]
    if "window_model_count" not in first or "window_token_count" not in first:
        return None
    return ModelUsageTotals(
        model_count=_coerce_int(first.get("window_model_count")),
        token_count=_coerce_int(first.get("window_token_count")),
    )


def _read_blocked_scripts(
    root: Path, home: Path, *, now: float, had_last_good: bool = False
) -> dict[str, Any]:
    """Stat ``cache/blocked-scripts/`` (bounded); contents are never read.

    These are shell scripts the agent refused to run, so only the file name,
    the count and the newest mtime are surfaced.
    """
    if not _safe_child_path(root, home):
        if had_last_good:
            raise RuntimeError("blocked-scripts directory became unsafe")
        return {
            "blocked_script_count": 0,
            "newest_blocked_script_age_seconds": None,
            "blocked_script_names": [],
        }
    if not root.is_dir():
        return {
            "blocked_script_count": 0,
            "newest_blocked_script_age_seconds": None,
            "blocked_script_names": [],
        }
    entries: list[tuple[float, str]] = []
    for entry in sorted(_bounded_directory_paths(root, _BLOCKED_SCRIPT_SCAN_LIMIT)):
        if entry.is_symlink() or not entry.is_file() or not _path_resolves_under(entry, home):
            continue
        entries.append((_mtime(entry) or 0.0, entry.name))
    entries.sort(key=lambda item: (-item[0], item[1]))
    newest = entries[0][0] if entries else None
    return {
        "blocked_script_count": len(entries),
        "newest_blocked_script_age_seconds": max(0.0, now - newest) if newest else None,
        "blocked_script_names": [
            _printable_capped(name, _MAX_FILE_LABEL_CHARS)
            for _, name in entries[:_BLOCKED_SCRIPT_NAME_LIMIT]
        ],
    }


def _path_confirmed_gone(path: Path) -> bool:
    """True only when the path is verifiably absent; stat errors keep the entry."""
    try:
        return not _exists_strict(path)
    except OSError:
        return False


def _is_memory_drift_backup(name: str) -> bool:
    """True for v0.23 drift-protection backups like ``MEMORY.md.bak.<ts>``."""
    return ".bak." in name or name.endswith(".bak")


def _scan_memory_dir(memories_dir: Path, *, root: Path) -> tuple[list[str], list[str]]:
    """Active memory files and drift backups from the same bounded listing."""
    if not _safe_child_path(memories_dir, root) or not memories_dir.is_dir():
        return [], []
    active: list[str] = []
    backups: list[str] = []
    with os.scandir(memories_dir) as entries:
        for entry in islice(entries, _BOUNDED_SCAN_LIMIT):
            if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
                continue
            if _is_memory_drift_backup(entry.name):
                backups.append(entry.name)
            elif not entry.name.endswith(".lock"):
                active.append(entry.name)
    return sorted(active), sorted(backups)


def _pr_monitor_summary(filename: str, data: Mapping[str, Any]) -> PRMonitorSummary:
    """One pr-monitor document, in either the repo/prs or the PR-keyed shape."""
    entries = _pr_keyed_entries(data)
    if entries is None:
        return PRMonitorSummary(
            filename=filename,
            repo=str(data.get("repo") or ""),
            checked_at=str(data.get("checked_at") or ""),
            monitored_count=_len_if_sized(data.get("prs")) or _len_if_sized(data.get("monitored")),
            tracked_count=_len_if_sized(data.get("tracked_numbers"))
            or _len_if_sized(data.get("tracked")),
            author_pr_count=_len_if_sized(data.get("author_prs"))
            or _len_if_sized(data.get("author_pr_numbers")),
        )
    updated = [str(entry.get("updatedAt") or "") for entry in entries]
    return PRMonitorSummary(
        filename=filename,
        checked_at=max(updated, default=""),
        monitored_count=len(entries),
        tracked_count=len(entries),
        open_count=sum(1 for entry in entries if str(entry.get("state") or "").upper() == "OPEN"),
        conflicting_count=sum(
            1 for entry in entries if str(entry.get("mergeable") or "").upper() == "CONFLICTING"
        ),
    )


def _pr_keyed_entries(data: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """The PR entries when every top-level key is a PR number, else ``None``."""
    if not data:
        return None
    if not all(str(key).isdigit() and isinstance(value, dict) for key, value in data.items()):
        return None
    return [value for value in data.values() if isinstance(value, dict)]


@dataclass(slots=True)
class _CollectionHealth:
    failed_sources: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    total_sources: int = 0

    def mark_failed(self, source_name: str, error: str) -> None:
        if source_name not in self.failed_sources:
            self.failed_sources.append(source_name)
        self.errors[source_name] = error

    def collect(
        self,
        fallback: Callable[[], T],
        source_name: str,
        fn: Callable[[], T],
        default_factory: Callable[[], T],
    ) -> T:
        self.total_sources += 1
        try:
            return fn()
        except Exception as exc:
            self.mark_failed(source_name, _safe_exception_text(exc))
            try:
                return fallback()
            except Exception as fallback_exc:
                self.errors[source_name] = (
                    f"{_safe_exception_text(exc)}; fallback={_safe_exception_text(fallback_exc)}"
                )
                return default_factory()


class _ProfileDirectoryReadout(NamedTuple):
    live: tuple[Path, ...]
    deleted_count: int
    incomplete: tuple[str, ...]
    truncated: bool


class _ConfigYamlReadout(NamedTuple):
    data: JsonMapping
    stale: bool = False
    error: str = ""


# hermes_constants.py declares the named-profile grammar and identity files.
_PROFILE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_PROFILE_IDENTITY_MARKERS = (
    "config.yaml",
    ".env",
    "SOUL.md",
    "profile.yaml",
    "auth.json",
    "state.db",
)


def _has_profile_identity(home: Path) -> bool:
    # A dangling legacy marker still identifies the directory. Inspect only
    # the link itself, and leave every content read to its confined reader.
    return any(
        (path := home / marker).is_symlink() or path.is_file()
        for marker in _PROFILE_IDENTITY_MARKERS
    )


def _named_profile_id(name: str) -> bool:
    return name != "default" and _PROFILE_ID_RE.fullmatch(name) is not None


class Collector:
    def __init__(
        self,
        hermes_home: Path,
        pid_exists: Callable[[int], bool] | None = None,
        process_start_times: Callable[[Sequence[int]], dict[int, float]] | None = None,
        profile_name: str | None = None,
        log_tail_bytes: int = DEFAULT_LOG_TAIL_BYTES,
        db_factory: Callable[[Path], HermesDB] | None = None,
        file_cache: LastGoodFileCache | None = None,
        clock: Callable[[], float] = time.time,
        env: Mapping[str, str] | None = None,
        loop_tick_probe: Callable[[int, int | None], bool | None] | None = None,
        hostname: str | None = None,
        text_reader: Callable[[Path, Path | None], str] | None = None,
        live_log_tail: Callable[[Path, Path], list[str]] | None = None,
        host_rendezvous_path: Path | None = None,
        managed_config_path: Path | None = None,
    ):
        # File readers and open databases must share the same home for this
        # Collector's lifetime, even if the caller later retargets an alias.
        self._configured_home = hermes_home.absolute()
        with contextlib.suppress(OSError):
            hermes_home = _resolve_path_or_oserror(hermes_home)
        self._host_rendezvous_path = host_rendezvous_path
        self._gateway_launch_readout: tuple[int, tuple[Path, str]] | None = None
        self._installed_git_probe: (
            tuple[tuple[GitStoreSignature, str], float, tuple[str, str]] | None
        ) = None
        # (commit, release) of the last probe that resolved a release name.
        self._installed_git_release: tuple[str, str] = ("", "")
        self._managed_config_path = managed_config_path
        self._config_yaml_pass: tuple[int, _ConfigYamlReadout] | None = None
        self._desktop_plugin_scan = DesktopPluginScan()
        self._desktop_installed_app_count = 0
        self._hosted_rooms_primary: _HostedRoomsRaw | None = None
        self._hosted_rooms_shared: _StandaloneRoomsReadout | None = None
        self._hosted_rooms_shared_cache: _StandaloneRoomsCache | None = None
        self._hosted_rooms_imported: tuple[frozenset[str], HostedRoomState | None] | None = None
        self._hosted_rooms_resolved_pending: frozenset[str] = frozenset()
        self._hosted_rooms_default_projection: HostedRoomState | None = None
        self._file_cache = file_cache if file_cache is not None else LastGoodFileCache()
        self._log_cache: dict[str, list[LogLine]] = {}
        self._pid_exists = pid_exists or _pid_exists
        self._process_start_times = process_start_times or _observed_process_start_times
        # Loop-tick witness probe (state/gateway.loop-tick.<pid>.sock or 127.0.0.1
        # TCP): True answered, False silent, None no node. Injectable so the suite
        # never opens real sockets; the default probe is read-only by protocol.
        self._loop_tick_probe = loop_tick_probe or self._probed_loop_tick
        self._loop_tick_silent_strikes = 0
        # Which witness those strikes belong to. The socket node is named after
        # the gateway pid, so a restart means a new witness: carrying a dead
        # life's strikes over would wedge a gateway on its first silent probe.
        self._loop_tick_strike_pid: int | None = None
        self._log_tail_bytes = max(1, log_tail_bytes)
        self._paths = HermesPaths(hermes_home, profile_name)
        self._custom_db_factory = db_factory
        if db_factory is None:
            # Wire allowed_root so profile db targets are re-validated against
            # symlink swaps on every (re)connect, not just at startup. Confine
            # the active profile's state.db strictly to profile_home so a
            # symlink into a sibling profile is refused.
            db_factory = functools.partial(
                HermesDB,
                allowed_root=self._paths.profile_home,
                protected_home=self._paths.root_home,
            )
        self._db = db_factory(self._paths.profile_path("state.db"))
        self._env = env if env is not None else os.environ
        self._env_is_injected = env is not None
        self._clock = clock
        # This host's name, as the cron fire-claim owner stamps it. Injected so
        # the claim parser is testable off a fixed host instead of the machine
        # running the suite.
        self._hostname = hostname or socket.gethostname()
        # Capped text reader for untrusted files. Injectable for the same reason
        # as the clock and pid check: a test that pins "this scanner stopped at
        # its bound" has to count the reads without patching a module attribute.
        self._text_reader = text_reader or _read_text_capped
        # Same reason: a test that pins "tails are read only for the displayed
        # slice" has to count the reads, and a count is not a fixture.
        self._live_log_tail = live_log_tail or _live_log_tail
        self._available_tools_cache_key: (
            tuple[
                _FileSignature | None,
                tuple[_FileSignature | None, ...],
            ]
            | None
        ) = None
        self._available_tools_cache_value: tuple[int, list[str]] = (0, [])
        self._gateway_last_good_state_path: Path | None = None
        # Once a gateway_state.json writer is observed dead, the unchanged file
        # cannot become authoritative merely because that numeric PID reappears.
        self._invalidated_gateway_state_signature: _FileSignature | None = None
        self._session_tool_names_cache: dict[
            str, tuple[_FileSignature | None, tuple[str, ...]]
        ] = {}
        # Last successful value per source name. A source's fallback baseline
        # advances whenever that source succeeds, so one permanently failing
        # source cannot freeze every other source's last-good data (which a
        # whole-state snapshot taken only on fully clean passes did).
        self._last_good_by_source: dict[str, Any] = {}
        self._last_local_runtime_server: _LocalRuntimeServerRecord | None = None
        self._last_pending_pastes: _PendingPastes | None = None
        self._last_session_rows: list[dict[str, Any]] = []
        # conversation_generations is never pruned upstream, so its row count
        # must never shrink between refreshes; remembering the high-water count
        # is what turns a shrink into a visible warning — one that stands until
        # the table recovers — instead of a silent "fewer chats than last tick".
        self._last_generation_chat_count: int | None = None
        self._log_stream_cache: dict[str, tuple[tuple[int, int, int], LogStream]] = {}
        # Keyed by (output root, job id): a job id may itself contain ':'.
        # Per-receipt parse cache for cron/bot_chat_pending/, by file signature.
        self._bot_chat_cache: dict[str, tuple[_BotChatSignature, _BotChatReceipt | None]] = {}
        self._cron_excerpt_cache: dict[
            tuple[Path, str],
            tuple[
                _FileSignature | tuple[str, float | None],
                tuple[str, bool, str, float | None],
            ],
        ] = {}
        self._profile_count_cache: dict[str, tuple[_DbSourceSignature | None, int]] = {}
        self._profile_directory_readout: tuple[int, _ProfileDirectoryReadout | None] | None = None
        self._kanban_board_cache: dict[str, KanbanBoardSummary] = {}
        # One state.db readout per changed mtime, shared by the goal/delegation
        # state and the gateway ledgers so a pass snapshots the (large, WAL)
        # db only once.
        self._state_db_cache: tuple[_DbSourceSignature, _StateDbReadout] | None = None
        self._authority_had_state_db = False
        # Consecutive passes each previously-read file has been found absent,
        # keyed by its label — see _present_or_confirmed_absent.
        self._absent_passes: dict[str, int] = {}
        # A readout that carried a group error (or failed outright) is reused
        # only within the pass that read it, so each state.db source re-raises
        # the same failure instead of re-reading the database, while the next
        # pass retries.
        self._collect_pass = 0
        self._memory_listing_pass: tuple[int, Path] | None = None
        # Last successful PR monitor listing per directory, reused while that
        # directory is unreadable.
        self._pr_monitor_listings: dict[Path, list[Path]] = {}
        self._memory_listing: tuple[list[str], list[str]] = ([], [])
        self._plugin_idle_task_cache: dict[Path, tuple[tuple[int, int, int], int]] = {}
        self._state_db_pass_readout: tuple[int, _StateDbReadout | sqlite3.Error] | None = None
        # kanban.db's shared WAL snapshots, keyed by source path: each entry is
        # (source mtime, path to read, temp-dir owner). One per database, so the
        # boards' own stores do not evict the root one.
        self._kanban_snapshots: dict[Path, tuple[_DbSourceSignature | None, Path, Any]] = {}
        # Bounded recursive directory sizes (state snapshots, disk usage),
        # memoized per directory signature with a TTL.
        self._tree_size_cache: TreeSizeCache = {}
        self._inventory_budget = InventoryBudget(_INVENTORY_ENTRIES_PER_REFRESH)
        self._gguf_inventory_cache = GGUFInventoryCache()
        self._gguf_inventory_pass = (-1, GGUFInventory())
        # Per-file (observed-at, size) samples behind the log growth rates.
        self._log_growth_samples: LogGrowthSamples = {}
        # One incremental scanner per health-scanned log file (byte offset,
        # inode and 24h event window survive between refreshes).
        self._log_health_scanners: dict[str, IncrementalLogScanner] = {}
        self._checkpoint_summary_cache: dict[
            str, tuple[tuple[object, ...], tuple[int, float | None, str]]
        ] = {}
        self._checkpoint_v2_counts: dict[str, int] = {}
        self._checkpoint_v2_history: tuple[object, ...] | None = None
        self._checkpoint_v2_refs_cache: (
            tuple[GitStoreSignature, dict[str, GitCheckpointRef]] | None
        ) = None
        # Derived values (word counts, card counts, excerpts, frontmatter)
        # keyed on the source file's signature, so an unchanged SKILL.md /
        # MEMORY.md / USER.md / SOUL.md is not re-read on every tick.
        self._derived_file_cache: dict[str, tuple[_FileSignature | None, Any]] = {}
        self._kanban_board_errors: list[str] = []
        self._checkpoint_errors: list[str] = []
        # Last successful scans of directories whose read failure must not
        # read as "empty": kanban/boards/_archived and checkpoints/store/projects.
        self._kanban_archive_slugs: frozenset[str] = frozenset()
        self._checkpoint_v2_project_meta: dict[str, dict[str, Any]] = {}
        # telemetry/shared_metrics/metrics.sqlite3 readout keyed on the db+WAL
        # signature, so an idle store is not re-queried every refresh.
        self._shared_metrics_cache: tuple[_DbSourceSignature, dict[str, Any]] | None = None
        self._sqlite_summary_cache: dict[Path, tuple[_DbSourceSignature, dict[str, Any]]] = {}
        self._api_run_cache: tuple[_DbSourceSignature | None, _ApiRunReadout] | None = None
        # A None signature marks a read raced by a writer: never reused as a
        # cache hit, but still the last-good base for projecting ages.
        self._cron_delivery_cache: tuple[_DbSourceSignature | None, _CronDeliveryReadout] | None = (
            None
        )
        self._process_receipt_cache: ProcessReceiptCache = {}
        self._plugin_catalog_cache: (
            tuple[
                _FileSignature,
                tuple[dict[str, CatalogCacheEntry], RemovedCatalogIndex] | None,
            ]
            | None
        ) = None
        self._update_history_cache: (
            tuple[
                tuple[tuple[str, _FileSignature | None], ...],
                list[tuple[str, float | None, str, bool]],
            ]
            | None
        ) = None
        # Session-row-derived values, one entry per derived name: the rows
        # list itself (compared by identity), then (local date, entry-specific
        # deps) — see _derived_from_rows.
        self._derived_cache: dict[str, tuple[list[dict[str, Any]], tuple[object, ...], Any]] = {}
        self._closed = False
        # Set by close() before it queues for _lock; an in-flight collect pass
        # checks it between sources and stops doing new work.
        self._closing = threading.Event()
        # _lock serializes collect() passes and guards the collector-internal
        # caches mutated during a pass (_file_cache, _log_cache,
        # _log_stream_cache, _available_tools_cache_*, _profile_count_cache,
        # _derived_*) plus _last_good_by_source/_last_session_rows. It is
        # deliberately NOT taken by search_session_ids_by_message(): HermesDB
        # serializes its own access, so a slow collect pass (git subprocesses,
        # per-profile DB snapshots) must not stall message search.
        self._lock = threading.RLock()

    @property
    def root_home(self) -> Path:
        """Return the home shared by this Collector's readers."""
        return self._paths.root_home

    def collect(self) -> DashboardState:
        with self._lock:
            if self._closed or self._closing.is_set():
                raise RuntimeError("collector is closed")
            if _resolve_path_or_oserror(self.root_home) != self.root_home:
                raise OSError("Hermes home changed. Restart hermesd to read the new home.")
            self._prune_stale_caches()
            self._collect_pass += 1
            self._inventory_budget.remaining = _INVENTORY_ENTRIES_PER_REFRESH
            health = _CollectionHealth()
            session_rows = self._collect_session_rows(health)
            with (
                _shared_directory_entries(
                    self._paths.shared_path(), _HOME_ENTRY_SCAN_LIMIT
                ) as home_entries,
                _shared_directory_entries(
                    self._paths.shared_path("installs"),
                    max(_BOOTSTRAP_INSTALL_LIMIT, _INSTALL_SCAN_LIMIT + 1),
                ) as install_entries,
            ):
                return self._build_dashboard_state(
                    health, session_rows, home_entries=home_entries, install_entries=install_entries
                )

    def _prune_stale_caches(self) -> None:
        """Evict path-keyed cache entries whose backing file or board is gone."""
        boards_dir = self._paths.shared_path("kanban", "boards")
        self._kanban_board_cache = {
            slug: summary
            for slug, summary in self._kanban_board_cache.items()
            if not _path_confirmed_gone(boards_dir / slug)
        }
        for db_path in [path for path in self._kanban_snapshots if _path_confirmed_gone(path)]:
            owner = self._kanban_snapshots.pop(db_path)[2]
            if owner is not None:
                with contextlib.suppress(OSError):
                    owner.cleanup()
        self._derived_file_cache = {
            key: entry
            for key, entry in self._derived_file_cache.items()
            if not _path_confirmed_gone(Path(key.split(":", 1)[1]))
        }
        self._cron_excerpt_cache = {
            key: entry
            for key, entry in self._cron_excerpt_cache.items()
            if not _path_confirmed_gone(key[0] / key[1])
        }
        self._checkpoint_summary_cache = {
            key: entry
            for key, entry in self._checkpoint_summary_cache.items()
            if not _path_confirmed_gone(Path(key))
        }
        profiles_dir = self._paths.shared_path("profiles")
        self._profile_count_cache = {
            name: entry
            for name, entry in self._profile_count_cache.items()
            if not _path_confirmed_gone(profiles_dir / name)
        }
        self._log_stream_cache = {
            key: entry
            for key, entry in self._log_stream_cache.items()
            if not _path_confirmed_gone(Path(key))
        }
        self._session_tool_names_cache = {
            key: entry
            for key, entry in self._session_tool_names_cache.items()
            if not _path_confirmed_gone(Path(key))
        }
        self._tree_size_cache = {
            key: entry
            for key, entry in self._tree_size_cache.items()
            if not _path_confirmed_gone(Path(key))
        }
        self._process_receipt_cache = {
            key: entry
            for key, entry in self._process_receipt_cache.items()
            if not _path_confirmed_gone(Path(key))
        }

    def _build_dashboard_state(
        self,
        health: _CollectionHealth,
        session_rows: list[dict[str, Any]],
        *,
        home_entries: tuple[_DirectoryEntries, _DirectoryEntries],
        install_entries: tuple[_DirectoryEntries, _DirectoryEntries],
    ) -> DashboardState:
        session_rows_stale = "sessions" in health.failed_sources
        results: dict[str, Any] = {}
        gateway_home, fleet_home = home_entries
        gateway_installs, package_installs = install_entries

        def derived(
            name: str,
            compute: Callable[[list[dict[str, Any]]], T],
            deps: Callable[[], tuple[object, ...]] | None = None,
        ) -> Callable[[], T]:
            # Shared shape for every session-row-derived source: memoized via
            # _derived_from_rows on fresh (non-stale) rows. `deps` supplies the
            # extra per-entry key parts (config file signatures, time buckets)
            # beyond rows identity and the local date.
            return lambda: self._derived_from_rows(
                name,
                self._fresh_session_rows(session_rows, session_rows_stale),
                compute,
                deps=deps() if deps is not None else (),
            )

        def last_good(source_name: str, default_factory: Callable[[], Any]) -> Callable[[], Any]:
            # Per-source baseline: the value this source last produced
            # successfully, regardless of how other sources fared that pass.
            return lambda: self._last_good_by_source.get(source_name, default_factory())

        # Collected in order: entries below may read an earlier source's result
        # out of `results` (channels/runtime need gateway, operations needs the
        # background processes).
        specs = (
            _SourceSpec(
                "sessions",
                "session_models",
                # Session rows join context_length_cache.yaml, so that file's
                # signature is part of the derived-entry key: editing it must
                # not wait on a SQLite data_version change.
                derived(
                    "sessions",
                    self._collect_sessions,
                    deps=self._context_length_signature,
                ),
                list,
            ),
            _SourceSpec(
                "available_tools",
                "tools_index",
                self._collect_available_tools,
                lambda: (0, []),
                # One source feeds two state fields, so its last-good fallback
                # cannot be a plain per-source value read.
                fallback=self._last_available_tools,
            ),
            _SourceSpec(
                "toolset_availability",
                "toolset_availability",
                self._collect_toolset_availability,
                ToolsetAvailability,
            ),
            _SourceSpec("gateway", "gateway", self._collect_gateway, GatewayState),
            _SourceSpec(
                "gateway",
                "gateway_update_markers",
                lambda: self._with_gateway_update_markers(
                    results["gateway"], home_entries=gateway_home, install_entries=gateway_installs
                ),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "gateway_update_markers", results["gateway"], _GATEWAY_UPDATE_MARKER_FIELDS
                ),
            ),
            # Four sources enrich the same `gateway` field in place: each one
            # fails (and falls back) independently, so a corrupt heartbeat file
            # cannot discard the freshly read gateway_state.json.
            _SourceSpec(
                "gateway",
                "gateway_heartbeat",
                lambda: self._with_heartbeat(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "gateway_heartbeat", results["gateway"], _HEARTBEAT_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "gateway_loop_tick",
                lambda: self._with_loop_tick(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "gateway_loop_tick", results["gateway"], _LOOP_TICK_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "gateway_lifecycle",
                lambda: self._with_lifecycle(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "gateway_lifecycle", results["gateway"], _LIFECYCLE_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "gateway_restart_storm",
                lambda: self._with_restart_storm(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "gateway_restart_storm", results["gateway"], _RESTART_STORM_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "gateway_exit_diag",
                lambda: self._with_exit_diag(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "gateway_exit_diag", results["gateway"], _EXIT_DIAG_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "dashboard_client",
                lambda: self._with_dashboard_client(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "dashboard_client", results["gateway"], _DASHBOARD_CLIENT_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "update_receipt",
                lambda: self._with_update_receipt(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "update_receipt", results["gateway"], _UPDATE_RECEIPT_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "gateway_ledgers",
                lambda: self._with_gateway_ledgers(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "gateway_ledgers", results["gateway"], _LEDGER_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "dead_targets",
                lambda: self._with_dead_targets(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "dead_targets", results["gateway"], _DEAD_TARGET_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "restart_loop",
                lambda: self._with_restart_loop(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "restart_loop", results["gateway"], _RESTART_LOOP_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "restart_pending",
                lambda: self._with_restart_notice(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "restart_pending", results["gateway"], _RESTART_NOTICE_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "serve_restart_pending",
                lambda: self._with_serve_obligations(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "serve_restart_pending", results["gateway"], _SERVE_OBLIGATION_FIELDS
                ),
            ),
            _SourceSpec(
                "gateway",
                "update_receipt_history",
                lambda: self._with_update_history(results["gateway"]),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "update_receipt_history", results["gateway"], _UPDATE_HISTORY_FIELDS
                ),
            ),
            # Own source_name so a malformed gateway_migration.json (upstream writes
            # it atomically, so hand-edited or foreign) degrades only the migration
            # verdict and keeps its own last-good value, leaving the gateway fresh.
            _SourceSpec(
                "migration",
                "migration",
                lambda: self._collect_migration(
                    results["gateway"], gateway_fresh="gateway" not in health.failed_sources
                ),
                MigrationState,
            ),
            _SourceSpec(
                "migration",
                "backend_migration",
                lambda: self._with_backend_migration(results["migration"]),
                lambda: results["migration"],
                fallback=lambda: self._last_source_fields(
                    "backend_migration", results["migration"], _BACKEND_MIGRATION_FIELDS
                ),
            ),
            _SourceSpec(
                "tokens_today",
                "tokens_today",
                derived("tokens_today", self._collect_tokens_today),
                TokenSummary,
            ),
            _SourceSpec(
                "tokens_total",
                "tokens_total",
                derived("tokens_total", self._collect_tokens_total),
                TokenSummary,
            ),
            _SourceSpec(
                "token_analytics",
                "token_analytics",
                # The 7d/30d windows slide with the clock; the time bucket lets
                # a session age out of a window without waiting for midnight.
                derived(
                    "token_analytics",
                    self._collect_token_analytics,
                    deps=self._window_time_bucket,
                ),
                TokenAnalytics,
            ),
            _SourceSpec(
                "token_analytics",
                "prompt_cache_routes",
                lambda: self._with_prompt_cache_routes(results["token_analytics"]),
                lambda: results["token_analytics"],
                fallback=lambda: self._last_source_fields(
                    "prompt_cache_routes",
                    results["token_analytics"],
                    _PROMPT_CACHE_ROUTES_FIELDS,
                ),
            ),
            _SourceSpec(
                "usage_analytics",
                "usage_analytics",
                derived(
                    "usage_analytics",
                    self._collect_usage_analytics,
                    deps=self._window_time_bucket,
                ),
                UsageAnalytics,
            ),
            _SourceSpec(
                "tool_stats",
                "tool_stats",
                lambda: self._collect_tool_stats(
                    session_rows,
                    session_rows_stale=session_rows_stale,
                ),
                list,
            ),
            _SourceSpec(
                "total_tool_calls",
                "tool_call_total",
                derived("tool_call_total", self._collect_total_tool_calls),
                int,
            ),
            _SourceSpec(
                "background_processes",
                "background_processes",
                self._collect_background_processes,
                list,
            ),
            # Second writer of `background_processes`: ledger identity (pid vs
            # create_time) and orphaned helpers whose spawner is gone.
            _SourceSpec(
                "background_processes",
                "process_identity",
                lambda: self._with_process_identity(results["background_processes"]),
                lambda: results["background_processes"],
                fallback=lambda: self._last_process_identity(results["background_processes"]),
            ),
            _SourceSpec("checkpoints", "checkpoints", self._collect_checkpoints, list),
            _SourceSpec("config", "config", self._collect_config, ConfigSummary),
            _SourceSpec(
                "config",
                "managed_config",
                lambda: self._with_managed_config(results["config"]),
                lambda: results["config"],
                fallback=lambda: self._last_source_fields(
                    "managed_config", results["config"], _MANAGED_CONFIG_FIELDS
                ),
            ),
            # Second writer of the `config` field: backups/config/ is scanned and
            # grouped on its own source so a hostile directory (or a symlink
            # swap) degrades only the backup audit trail, not the settings read
            # out of config.yaml itself.
            _SourceSpec(
                "config",
                "config_backups",
                lambda: self._with_config_backups(results["config"]),
                lambda: results["config"],
                fallback=lambda: self._last_source_fields(
                    "config_backups", results["config"], _CONFIG_BACKUP_FIELDS
                ),
            ),
            _SourceSpec(
                "config",
                "config_profile_posture",
                lambda: self._with_config_profile_posture(results["config"]),
                lambda: results["config"],
                fallback=lambda: self._last_source_fields(
                    "config_profile_posture", results["config"], _CONFIG_PROFILE_POSTURE_FIELDS
                ),
            ),
            _SourceSpec("cron", "cron", self._collect_cron, CronState),
            _SourceSpec(
                "cron",
                "cron_admissions",
                lambda: self._with_cron_admissions(results["cron"]),
                lambda: results["cron"],
                fallback=lambda: self._last_source_fields(
                    "cron_admissions", results["cron"], _CRON_ADMISSION_FIELDS
                ),
            ),
            _SourceSpec(
                "cron",
                "cron_cancels",
                lambda: self._with_cron_cancels(results["cron"]),
                lambda: results["cron"],
                fallback=lambda: self._last_source_fields(
                    "cron_cancels", results["cron"], ("cancel_pending_count",)
                ),
            ),
            _SourceSpec(
                "cron",
                "cron_dispatch_hold",
                lambda: self._with_cron_dispatch_hold(results["cron"]),
                lambda: results["cron"],
                fallback=lambda: self._last_source_fields(
                    "cron_dispatch_hold", results["cron"], _CRON_DISPATCH_HOLD_FIELDS
                ),
            ),
            _SourceSpec(
                "cron",
                "cron_notepad",
                lambda: self._with_cron_notepad(results["cron"]),
                lambda: results["cron"],
                fallback=lambda: self._last_source_fields(
                    "cron_notepad", results["cron"], _CRON_NOTEPAD_FIELDS
                ),
            ),
            # Split from "cron" so a corrupt executions.db keeps jobs.json data.
            _SourceSpec(
                "cron_executions",
                "cron_executions",
                lambda: self._collect_cron_executions(results["cron"]),
                CronExecutionsState,
            ),
            _SourceSpec(
                "cron_usage",
                "cron_usage_audit",
                lambda: self._collect_cron_usage(results["cron"]),
                CronUsageState,
            ),
            _SourceSpec(
                "cron_deliveries",
                "cron_deliveries",
                self._collect_cron_deliveries,
                CronDeliveryQueueState,
                fallback=self._last_cron_deliveries,
            ),
            _SourceSpec(
                "cron_bot_chat",
                "cron_bot_chat_pending",
                self._collect_cron_bot_chat,
                CronBotChatState,
            ),
            _SourceSpec(
                "cron_recovery",
                "cron_recovery_ledgers",
                self._collect_cron_recovery,
                CronRecoveryState,
            ),
            _SourceSpec(
                "channels",
                "channels",
                lambda: self._collect_channels(results["gateway"]),
                ChannelDirectoryState,
            ),
            _SourceSpec("kanban", "kanban", self._collect_kanban, KanbanState),
            _SourceSpec(
                "kanban",
                "kanban_artifacts",
                lambda: self._with_kanban_artifacts(results["kanban"]),
                lambda: results["kanban"],
                fallback=lambda: self._last_source_fields(
                    "kanban_artifacts", results["kanban"], _KANBAN_ARTIFACT_FIELDS
                ),
            ),
            # Notify subscriptions share kanban.db but fail independently, so a
            # torn notifier-cursor read cannot blank the board already shown.
            _SourceSpec(
                "kanban",
                "kanban_notify",
                lambda: self._with_kanban_notify(results["kanban"]),
                lambda: results["kanban"],
                fallback=lambda: self._last_source_fields(
                    "kanban_notify", results["kanban"], _KANBAN_NOTIFY_FIELDS
                ),
            ),
            # Worker identity verdicts need a live process probe on every pass;
            # a failed probe keeps the last verdicts on the fresh board rows.
            _SourceSpec(
                "kanban",
                "kanban_worker_identity",
                lambda: self._with_kanban_worker_identity(results["kanban"]),
                lambda: results["kanban"],
                fallback=lambda: self._last_kanban_worker_identity(results["kanban"]),
            ),
            _SourceSpec(
                "operations",
                "operations",
                lambda: self._collect_operations(results["background_processes"]),
                OperationsState,
            ),
            # Second writer of the `operations` field: state-snapshots/ can hold
            # gigabytes, so a failed scan degrades to the operations state
            # collected above instead of blanking the whole panel.
            _SourceSpec(
                "operations",
                "state_snapshots",
                lambda: self._with_state_snapshots(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "state_snapshots", results["operations"], _STATE_SNAPSHOT_FIELDS
                ),
            ),
            # Disk footprint and retention checks: bounded, cached walks of
            # several stores, so a failure keeps the last-good readout.
            _SourceSpec("disk", "disk_usage", self._collect_disk_usage, DiskUsageState),
            # Third writer of `operations`: an unreadable blocked-scripts dir
            # keeps the last-good counts rather than reporting a false zero.
            _SourceSpec(
                "operations",
                "blocked_scripts",
                lambda: self._with_blocked_scripts(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "blocked_scripts", results["operations"], _BLOCKED_SCRIPT_FIELDS
                ),
            ),
            # Staged writes awaiting operator review (pending/<subsystem>/):
            # a failed scan keeps the last-good counts instead of a false zero.
            _SourceSpec(
                "operations",
                "pending_actions",
                lambda: self._with_pending_actions(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "pending_actions", results["operations"], _PENDING_ACTION_FIELDS
                ),
            ),
            # Fourth writer of `operations`: the state.db recovery artifacts are
            # read as presence and metadata only, and a torn repair ledger or
            # retired-WAL manifest must never read as "no failed repairs".
            _SourceSpec(
                "operations",
                "db_recovery",
                lambda: self._with_db_recovery(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "db_recovery", results["operations"], _DB_RECOVERY_FIELDS
                ),
            ),
            # Fifth writer of `operations`: the room stores refresh independently.
            _SourceSpec(
                "operations",
                "hosted_rooms",
                lambda: self._with_hosted_rooms(results["operations"], health),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "hosted_rooms", results["operations"], _HOSTED_ROOM_FIELDS
                ),
            ),
            # Sixth writer of `operations`: the API run replay window is a
            # separate PROFILE-scoped database again, and it fails independently
            # for the same reason.
            _SourceSpec(
                "operations",
                "api_runs",
                lambda: self._with_api_runs(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_api_runs(results["operations"]),
            ),
            # Seventh writer of `operations`: process receipts live under the
            # profile's logs/, upstream's own location, so a vanished receipt
            # (7-day retention) keeps the last-good list instead of a false zero.
            _SourceSpec(
                "operations",
                "process_receipts",
                lambda: self._with_process_receipts(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "process_receipts", results["operations"], _PROCESS_RECEIPT_FIELDS
                ),
            ),
            _SourceSpec(
                "operations",
                "moa_traces",
                lambda: self._with_moa_traces(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_moa_traces(results["operations"]),
            ),
            _SourceSpec(
                "operations",
                "process_markers",
                lambda: self._with_process_markers(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "process_markers", results["operations"], _PROCESS_MARKER_FIELDS
                ),
            ),
            _SourceSpec(
                "operations",
                "fleet_relay",
                lambda: self._with_fleet_relay(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "fleet_relay", results["operations"], _FLEET_RELAY_FIELDS
                ),
            ),
            _SourceSpec(
                "operations",
                "fleet_connections",
                lambda: self._with_fleet_connections(results["operations"], fleet_home),
                lambda: results["operations"],
                fallback=lambda: self._last_fleet_fields(
                    "fleet_connections", results["operations"], _FLEET_CONNECTION_FIELDS
                ),
            ),
            _SourceSpec(
                "operations",
                "bot_live_delivery",
                lambda: self._with_bot_live_delivery(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_fleet_fields(
                    "bot_live_delivery", results["operations"], _BOT_LIVE_DELIVERY_FIELDS
                ),
            ),
            _SourceSpec(
                "operations",
                "local_runtime",
                lambda: self._with_local_runtime(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "local_runtime", results["operations"], _LOCAL_RUNTIME_FIELDS
                ),
            ),
            _SourceSpec(
                "operations",
                "local_runtime_server",
                lambda: self._with_local_runtime_server(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._with_local_runtime_server(
                    results["operations"], use_last_good=True
                ),
            ),
            _SourceSpec(
                "operations",
                "package_manager",
                lambda: self._with_package_manager(results["operations"], package_installs),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "package_manager", results["operations"], _PACKAGE_MANAGER_FIELDS
                ),
            ),
            _SourceSpec(
                "operations",
                "package_manager_facts",
                lambda: self._with_package_facts(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_runtime_package_fields(
                    "package_manager_facts",
                    results["operations"],
                    "package_manager",
                    _PACKAGE_FACT_FIELDS,
                ),
            ),
            _SourceSpec(
                "operations",
                "pending_pastes",
                lambda: self._with_pending_pastes(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._with_pending_pastes(
                    results["operations"], use_last_good=True
                ),
            ),
            # Eighth writer of `operations`: the live delegation manifests are a
            # ROOT-scoped cache directory (the same open divergence as the
            # delegation_live_log_count read inside `operations`), and a torn
            # manifest must keep the last-good cards instead of blanking them.
            _SourceSpec(
                "operations",
                "delegation_live",
                lambda: self._with_delegation_live(results["operations"]),
                lambda: results["operations"],
                fallback=lambda: self._last_source_fields(
                    "delegation_live", results["operations"], _DELEGATION_LIVE_FIELDS
                ),
            ),
            _SourceSpec("skills_memory", "skills", self._collect_skills_memory, SkillsMemory),
            _SourceSpec(
                "skills_memory",
                "desktop_plugins",
                lambda: self._with_desktop_plugins(results["skills_memory"], health),
                lambda: results["skills_memory"],
            ),
            # Second writer of the `skills_memory` field: the live catalog cache
            # adds drift/removal verdicts on top of the discovered plugins. An
            # unreadable cache fails only this enrichment — the discovered
            # plugin inventory beside it stays fresh.
            _SourceSpec(
                "skills_memory",
                "plugin_catalog",
                lambda: self._with_plugin_catalog(results["skills_memory"]),
                lambda: results["skills_memory"],
                fallback=lambda: self._last_plugin_catalog(results["skills_memory"]),
            ),
            _SourceSpec(
                "skills_memory",
                "skills_hub",
                lambda: self._with_skills_hub(results["skills_memory"]),
                lambda: results["skills_memory"],
                fallback=lambda: self._last_source_fields(
                    "skills_hub", results["skills_memory"], _SKILLS_HUB_FIELDS
                ),
            ),
            _SourceSpec(
                "skills_memory",
                "plugin_updates",
                lambda: self._with_plugin_updates(results["skills_memory"], health),
                lambda: results["skills_memory"],
                fallback=lambda: self._last_source_fields(
                    "plugin_updates", results["skills_memory"], _PLUGIN_UPDATE_FIELDS
                ),
            ),
            _SourceSpec(
                "skills_memory",
                "default_plugins",
                lambda: self._with_default_plugins(results["skills_memory"]),
                lambda: results["skills_memory"],
                fallback=lambda: self._last_source_fields(
                    "default_plugins", results["skills_memory"], _DEFAULT_PLUGIN_FIELDS
                ),
            ),
            # Four stores enrich `integrations`, each failing (and falling back)
            # on its own so one corrupt store cannot blank the others.
            _SourceSpec(
                "integrations",
                "pairing",
                lambda: self._with_pairing(results.get("integrations") or IntegrationsState()),
                IntegrationsState,
                fallback=lambda: self._last_source_fields(
                    "pairing",
                    results.get("integrations") or IntegrationsState(),
                    _PAIRING_FIELDS,
                ),
            ),
            _SourceSpec(
                "integrations",
                "webhook_subscriptions",
                lambda: self._with_webhook_subscriptions(results["integrations"]),
                lambda: results["integrations"],
                fallback=lambda: self._last_source_fields(
                    "webhook_subscriptions", results["integrations"], _WEBHOOK_SUBSCRIPTION_FIELDS
                ),
            ),
            _SourceSpec(
                "integrations",
                "shared_metrics",
                lambda: self._with_shared_metrics(results["integrations"]),
                lambda: results["integrations"],
                fallback=lambda: self._last_source_fields(
                    "shared_metrics", results["integrations"], _SHARED_METRICS_FIELDS
                ),
            ),
            _SourceSpec(
                "integrations",
                "rate_limits",
                lambda: self._with_rate_limits(results["integrations"]),
                lambda: results["integrations"],
                fallback=lambda: self._last_source_fields(
                    "rate_limits", results["integrations"], _RATE_LIMIT_FIELDS
                ),
            ),
            _SourceSpec(
                "integrations",
                "shell_hook_allowlist",
                lambda: self._with_shell_hook_allowlist(results["integrations"]),
                lambda: results["integrations"],
                fallback=lambda: self._last_source_fields(
                    "shell_hook_allowlist", results["integrations"], _SHELL_HOOK_ALLOWLIST_FIELDS
                ),
            ),
            _SourceSpec(
                "integrations",
                "vault",
                lambda: self._with_vault_status(results["integrations"]),
                lambda: results["integrations"],
                fallback=lambda: self._last_source_fields(
                    "vault", results["integrations"], _VAULT_FIELDS
                ),
            ),
            _SourceSpec(
                "integrations",
                "mcp_event_subscriptions",
                lambda: self._with_mcp_event_subscriptions(results["integrations"]),
                lambda: results["integrations"],
                fallback=lambda: self._last_source_fields(
                    "mcp_event_subscriptions",
                    results["integrations"],
                    _MCP_EVENT_SUBSCRIPTION_FIELDS,
                ),
            ),
            _SourceSpec(
                "integrations",
                "telegram_flood_cooldowns",
                lambda: self._with_telegram_flood_cooldowns(results["integrations"]),
                lambda: results["integrations"],
                fallback=lambda: self._last_source_fields(
                    "telegram_flood_cooldowns", results["integrations"], _TELEGRAM_FLOOD_FIELDS
                ),
            ),
            _SourceSpec("mcp_cache", "mcp_cache", self._collect_mcp_cache, MCPSchemaCache),
            _SourceSpec(
                "skills_prompt",
                "skills_prompt",
                self._collect_skills_prompt,
                SkillsPromptSnapshot,
            ),
            _SourceSpec("memory", "memory", self._collect_memory, MemoryOverview),
            _SourceSpec("profiles", "profiles", self._collect_profiles, ProfilesState),
            _SourceSpec(
                "profiles",
                "profile_credentials",
                lambda: self._with_profile_credentials(results["profiles"]),
                lambda: results["profiles"],
                fallback=lambda: self._last_source_fields(
                    "profile_credentials", results["profiles"], _PROFILE_CREDENTIAL_FIELDS
                ),
            ),
            _SourceSpec("logs", "logs", self._collect_logs, LogState),
            # Second writer of `logs`: incremental health counters over the big
            # unrotated logs. A read failure keeps the last-good counters while
            # the tails beside them stay fresh.
            _SourceSpec(
                "logs",
                "log_health",
                lambda: self._with_log_health(results["logs"]),
                lambda: results["logs"],
                fallback=lambda: self._last_source_fields(
                    "log_health", results["logs"], ("health",)
                ),
            ),
            _SourceSpec(
                "gateway",
                "version_check",
                lambda: (
                    self._with_version_check(results["gateway"])
                    if "gateway" in health.failed_sources
                    else results["gateway"]
                ),
                lambda: results["gateway"],
                fallback=lambda: self._last_source_fields(
                    "version_check", results["gateway"], _GATEWAY_VERSION_FIELDS
                ),
            ),
            # Without a last good read the fallback is the shipped skin name,
            # not the "" that the str default factory would yield.
            _SourceSpec("active_skin", "skin", self._collect_skin, str, fallback=self._last_skin),
            _SourceSpec("curator", "curator", self._collect_curator, CuratorRun),
            _SourceSpec(
                "curator",
                "curator_activity",
                lambda: self._with_curator_activity(results["curator"]),
                lambda: results["curator"],
                fallback=lambda: self._last_source_fields(
                    "curator_activity", results["curator"], _CURATOR_ACTIVITY_FIELDS
                ),
            ),
            _SourceSpec(
                "model_usage",
                "model_usage",
                self._collect_model_usage,
                lambda: _EMPTY_MODEL_USAGE_BUNDLE,
                # The bundle is merged into token_analytics below, so its
                # last-good value is not a plain per-source value read.
                fallback=self._last_model_usage,
            ),
            _SourceSpec(
                "active_surface_readout",
                "active_sessions",
                self._collect_active_surfaces,
                lambda: _EMPTY_ACTIVE_SURFACE_READOUT,
            ),
            # Four sources enrich the same `session_coordination` field: each
            # fails (and falls back) independently, so one corrupt coordination
            # table cannot blank the panel's other groups.
            _SourceSpec(
                "session_coordination",
                "session_leases",
                lambda: self._with_session_leases(
                    results.get("session_coordination") or SessionCoordinationState()
                ),
                SessionCoordinationState,
                fallback=lambda: self._last_source_fields(
                    "session_leases",
                    results.get("session_coordination") or SessionCoordinationState(),
                    _SESSION_LEASE_FIELDS,
                ),
            ),
            _SourceSpec(
                "session_coordination",
                "gateway_hygiene",
                lambda: self._with_gateway_hygiene(results["session_coordination"]),
                lambda: results["session_coordination"],
                fallback=lambda: self._last_source_fields(
                    "gateway_hygiene", results["session_coordination"], _HYGIENE_FIELDS
                ),
            ),
            _SourceSpec(
                "session_coordination",
                "gateway_routes",
                lambda: self._with_gateway_routes(results["session_coordination"]),
                lambda: results["session_coordination"],
                fallback=lambda: self._last_source_fields(
                    "gateway_routes", results["session_coordination"], _GATEWAY_ROUTE_FIELDS
                ),
            ),
            _SourceSpec(
                "session_coordination",
                "generation_churn",
                lambda: self._with_generation_churn(results["session_coordination"]),
                lambda: results["session_coordination"],
                fallback=lambda: self._last_source_fields(
                    "generation_churn", results["session_coordination"], _GENERATION_FIELDS
                ),
            ),
            _SourceSpec(
                "session_coordination",
                "authority",
                lambda: self._with_authority(results["session_coordination"]),
                lambda: results["session_coordination"],
                fallback=lambda: self._last_source_fields(
                    "authority", results["session_coordination"], _AUTHORITY_FIELDS
                ),
            ),
            _SourceSpec(
                "terminal_sessions",
                "terminal_sessions",
                self._collect_terminal_sessions,
                TerminalSessionReadout,
            ),
            _SourceSpec(
                "runtime",
                "runtime",
                lambda: self._collect_runtime_status(results["gateway"], results["sessions"]),
                RuntimeStatus,
            ),
            # Second writer of `runtime`: the ESTOP sentinel is a separate file
            # read on its own source, so a stat failure keeps the last-good pause
            # state instead of silently reporting "not paused".
            _SourceSpec(
                "runtime",
                "estop",
                lambda: self._with_estop(results["runtime"]),
                lambda: results["runtime"],
                fallback=lambda: self._last_source_fields(
                    "estop", results["runtime"], _ESTOP_FIELDS
                ),
            ),
        )

        self._kanban_board_errors = []
        self._checkpoint_errors = []
        pass_good: dict[str, Any] = {}
        for spec in specs:
            # close() sets _closing before it queues for the collect lock, so a
            # quit does not wait out a full pass: every source after the current
            # one falls straight back to its last-good value.
            fn = _closing_source if self._closing.is_set() else spec.collect
            results[spec.field] = health.collect(
                spec.fallback or last_good(spec.source_name, spec.default_factory),
                spec.source_name,
                fn,
                spec.default_factory,
            )
            if spec.source_name not in health.failed_sources:
                pass_good[spec.source_name] = results[spec.field]
        if self._kanban_board_errors:
            health.mark_failed("kanban", "; ".join(self._kanban_board_errors))
        if self._checkpoint_errors:
            health.mark_failed("checkpoints", "; ".join(self._checkpoint_errors))
        # Advance each source's last-good baseline only when that source
        # succeeded this pass; a failed source's fallback/default value must
        # never become the next pass's baseline. Kanban board errors are
        # reported after the loop, so the merge re-checks failed_sources.
        for source_name, value in pass_good.items():
            if source_name not in health.failed_sources:
                self._last_good_by_source[source_name] = value

        tool_count, tool_names = results.pop("available_tools")
        gateway: GatewayState = results["gateway"]
        model_usage = results.pop("model_usage")
        active_surface_readout = results.pop("active_surface_readout")
        results["token_analytics"] = results["token_analytics"].model_copy(
            update={
                "usage_source": model_usage.usage_source,
                "model_usage_all": list(model_usage.all_time),
                "model_usage_24h": list(model_usage.last_24h),
                "model_usage_7d": list(model_usage.last_7d),
                "model_usage_24h_totals": model_usage.totals_24h,
                "model_usage_7d_totals": model_usage.totals_7d,
            }
        )
        config: ConfigSummary = results["config"]
        skills: SkillsMemory = results["skills_memory"]
        if (
            config.retired_session_reset_warning
            and "skills" not in health.failed_sources
            and any(p.name == SESSION_RESET_POLICY_PLUGIN and p.enabled for p in skills.plugins)
        ):
            results["config"] = config.model_copy(update={"retired_session_reset_warning": ""})
        health_summary = HealthSummary(
            total_sources=health.total_sources,
            ok_sources=health.total_sources - len(health.failed_sources),
            failed_sources=sorted(health.failed_sources),
            errors={source: health.errors[source] for source in sorted(health.errors)},
        )
        # Every remaining `results` key is a DashboardState field name by
        # construction: _SourceSpec.field is what this expansion keys off.
        return DashboardState(
            version_behind=gateway.updates_behind,
            update_available=gateway.update_available,
            hermes_home=self._paths.root_home,
            selected_profile=self._paths.profile_name,
            profile_mode_label=self._paths.profile_mode_label,
            collected_at=self._clock(),
            health=health_summary,
            available_tools=tool_count,
            available_tool_names=tool_names,
            active_surfaces=list(active_surface_readout.surfaces),
            active_surface_count=active_surface_readout.total_count,
            active_surfaces_truncated=(
                active_surface_readout.total_count > len(active_surface_readout.surfaces)
            ),
            **results,
        )

    def _last_available_tools(self) -> tuple[int, list[str]]:
        cached: tuple[int, list[str]] = self._last_good_by_source.get("tools_index", (0, []))
        return cached

    def _last_skin(self) -> str:
        skin: str = self._last_good_by_source.get("skin", "default")
        return skin

    def _last_source_fields(self, source_name: str, current: M, fields: tuple[str, ...]) -> M:
        """Restore one source's fields from its own last successful result."""
        last: M | None = self._last_good_by_source.get(source_name)
        if last is None:
            return current
        return current.model_copy(update={name: getattr(last, name) for name in fields})

    def _last_plugin_catalog(self, current: SkillsMemory) -> SkillsMemory:
        """Restore the catalog verdicts onto the current plugin rows, by name."""
        restored = self._last_source_fields("plugin_catalog", current, _PLUGIN_CATALOG_FIELDS)
        last: SkillsMemory | None = self._last_good_by_source.get("plugin_catalog")
        if last is None:
            return restored

        def receipt_identity(plugin: PluginInfo) -> tuple[str, str, str, str, str, str | None]:
            return (
                plugin.manifest_key,
                plugin.name,
                plugin.catalog_name,
                plugin.catalog_repo,
                plugin.catalog_sha,
                plugin.catalog_pin,
            )

        flags = {
            receipt_identity(plugin): {
                name: getattr(plugin, name) for name in _PLUGIN_CATALOG_FLAGS
            }
            for plugin in last.plugins
        }
        plugins = [
            plugin.model_copy(update=previous)
            if (previous := flags.get(receipt_identity(plugin))) is not None
            else plugin
            for plugin in current.plugins
        ]
        return restored.model_copy(
            update={
                "plugins": plugins,
                "plugin_catalog_update_count": sum(p.catalog_update_available for p in plugins),
                "plugin_catalog_removed_count": sum(p.catalog_removed for p in plugins),
            }
        )

    def _fresh_session_rows(
        self,
        rows: list[dict[str, Any]],
        session_rows_stale: bool,
    ) -> list[dict[str, Any]]:
        if session_rows_stale:
            raise RuntimeError("session rows are stale")
        return rows

    def _context_length_signature(self) -> tuple[object, ...]:
        return (_file_signature(self._paths.shared_path("context_length_cache.yaml")),)

    def _window_time_bucket(self) -> tuple[object, ...]:
        return (int(self._clock() // _DERIVED_WINDOW_BUCKET_SECONDS),)

    def _derived_from_rows(
        self,
        name: str,
        rows: list[dict[str, Any]],
        compute: Callable[[list[dict[str, Any]]], T],
        *,
        deps: tuple[object, ...] = (),
    ) -> T:
        # HermesDB returns the same cached list object while data_version is
        # unchanged, so row identity is a cheap invalidation key. The entry
        # holds the list itself and compares with `is`: an id() alone can be
        # recycled by a later list once the one it named is freed (an entry
        # left behind by a stale pass outlives _last_session_rows' reference).
        # The local date is part of every key because "today"
        # aggregates shift at midnight; deps carry the entry-specific
        # dependencies (config file signatures, time buckets for the sliding
        # windows) so a change there recomputes only the entries that consume
        # it instead of invalidating the whole cache.
        key = (_local_date(self._clock()), deps)
        cached = self._derived_cache.get(name)
        if cached is not None and cached[0] is rows and cached[1] == key:
            # type-ignore[no-any-return]: heterogeneous per-name cache; each
            # call site pins T via its compute callable.
            return cached[2]  # type: ignore[no-any-return]
        value = compute(rows)
        self._derived_cache[name] = (rows, key, value)
        return value

    def _collect_session_rows(
        self,
        health: _CollectionHealth,
    ) -> list[dict[str, Any]]:
        def empty_rows() -> list[dict[str, Any]]:
            return []

        session_rows = health.collect(
            lambda: self._last_session_rows,
            "sessions",
            self._db.read_sessions,
            empty_rows,
        )
        if self._db.last_read_sessions_stale:
            health.mark_failed("sessions", "read_sessions returned cached rows after sqlite error")
        self._last_session_rows = session_rows
        return session_rows

    def _signature_cached(self, kind: str, path: Path, compute: Callable[[], T]) -> T:
        """Memoize a value derived from path until the file's signature changes.

        A file that cannot be stat'd has no usable key, so its value is
        recomputed; that path is also the cheap one (no successful open).
        """
        key = f"{kind}:{path}"
        signature = _file_signature(path)
        cached = self._derived_file_cache.get(key)
        if cached is not None and signature is not None and cached[0] == signature:
            # type-ignore[no-any-return]: heterogeneous per-kind cache; each
            # call site pins T via its compute callable.
            return cached[1]  # type: ignore[no-any-return]
        value = compute()
        if signature is not None:
            self._derived_file_cache[key] = (signature, value)
        return value

    def _cached_word_count(self, path: Path, root: Path) -> int:
        return self._signature_cached("words", path, lambda: _word_count(path, root))

    def _cached_char_count(self, path: Path, root: Path) -> int:
        return self._signature_cached("chars", path, lambda: _char_count(path, root))

    def _cached_card_count(self, path: Path, root: Path) -> int:
        return self._signature_cached("cards", path, lambda: _memory_card_count(path, root))

    def _cached_soul_excerpt(self, path: Path, root: Path) -> str:
        return self._signature_cached("soul", path, lambda: _read_soul_excerpt(path, root))

    def _cached_frontmatter(self, path: Path, root: Path | None = None) -> dict[str, Any]:
        return self._signature_cached("frontmatter", path, lambda: _skill_frontmatter(path, root))

    def _read_json_cached(self, path: Path, *, max_bytes: int | None = None) -> JsonMapping:
        if max_bytes is None:
            return self._file_cache.read_json_mapping(path)
        return self._file_cache.read_json_mapping(path, max_bytes=max_bytes)

    def _read_json_confined(
        self, path: Path, *, root: Path | None = None, max_bytes: int | None = None
    ) -> JsonMapping:
        """Read a JSON mapping under ``root`` (default ~/.hermes); escapes read as absent."""
        confinement = root if root is not None else self._paths.root_home
        if not _safe_child_path(path, confinement):
            return {}
        return self._read_json_cached(path, max_bytes=max_bytes)

    def _read_json_reporting_stale(
        self, path: Path, *, allow_unparsed: bool = False, max_bytes: int | None = None
    ) -> JsonMapping:
        """Read a JSON mapping, distinguishing a failed read from a missing file.

        Silently reusing the cached value would leave a corrupt source invisible
        in ``health.failed_sources``; raising names the source while the caller's
        fallback still preserves the cached data.
        """
        data = self._read_json_cached(path, max_bytes=max_bytes)
        failed = (
            self._file_cache.last_read_was_stale(path)
            if allow_unparsed
            else self._file_cache.last_read_failed(path)
        )
        if failed:
            raise RuntimeError(f"{path.name} is unreadable")
        return data

    def _read_json_list_cached(self, path: Path) -> JsonObjectList:
        return self._file_cache.read_json_list(path)

    def _read_config_yaml(self) -> _ConfigYamlReadout:
        previous = self._config_yaml_pass
        if previous is not None and previous[0] == self._collect_pass:
            return previous[1]

        path = self._paths.shared_path("config.yaml")
        prior = previous[1].data if previous is not None else {}

        def confirm_absence() -> None:
            self._present_or_confirmed_absent(path.name, False, had_last_good=bool(prior))

        # config.yaml is the one shared file explicitly permitted to be a
        # dotfiles symlink (see tests/test_collector_config.py).
        try:
            data = self._file_cache.read_yaml_mapping(
                path, follow_symlinks=True, confirm_absence=confirm_absence
            )
        except RuntimeError as exc:
            # During the removal grace, consumers can still use the same
            # mapping while Config reports the unconfirmed absence.
            readout = _ConfigYamlReadout(prior, error=str(exc))
        else:
            if self._file_cache.last_read_failed(path):
                stale = self._file_cache.last_read_was_stale(path)
                error = "config.yaml is unreadable"
                if stale:
                    error += ". Keeping last-good values"
                readout = _ConfigYamlReadout(data, stale, error)
            else:
                self._absent_passes.pop(path.name, None)
                readout = _ConfigYamlReadout(data)

        self._config_yaml_pass = (self._collect_pass, readout)
        return readout

    def _read_yaml_cached(self) -> JsonMapping:
        return self._read_config_yaml().data

    def _read_yaml_reporting_stale(self) -> JsonMapping:
        """Read config.yaml, raising when the file cache had to serve last-good.

        Same contract as ``_read_json_reporting_stale``: a config that was once
        readable and is now malformed or unreadable must degrade the reading
        source's health instead of silently showing the stale mapping. A file
        that was never readable (or is absent) is not stale and does not raise.
        """
        readout = self._read_config_yaml()
        if readout.stale:
            raise RuntimeError(readout.error)
        return readout.data

    def search_session_ids_by_message(self, query: str) -> set[str]:
        # Intentionally no self._lock here: HermesDB serializes its own reads,
        # and taking the collect lock would block searches for the full
        # duration of a slow collect pass (see _lock comment in __init__).
        session_ids = self._db.search_session_ids_by_message(query)
        if self._db.last_message_search_stale:
            raise RuntimeError("message search returned cached rows after sqlite error")
        return session_ids

    def _session_rows_or_read(self, rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        return rows if rows is not None else self._db.read_sessions()

    def _is_default_home(self) -> bool:
        try:
            return self._paths.shared_path().resolve() == default_hermes_home().resolve()
        except (OSError, RuntimeError):
            return False

    def _host_rendezvous_file(self) -> Path | None:
        """Path to ``host-gateway.json``, gated to default home unless injected.

        A custom ``--hermes-home /tmp/...`` must never leak host-global state
        from the machine's ``$XDG_STATE_HOME``.
        """
        if self._host_rendezvous_path is not None:
            return self._host_rendezvous_path
        if not self._is_default_home():
            return None
        override = (self._env.get("HERMES_GATEWAY_LOCK_DIR") or "").strip()
        if override and "\x00" not in override and Path(override).is_absolute():
            return Path(override) / "host-gateway.json"
        state_home = (self._env.get("XDG_STATE_HOME") or "").strip()
        if state_home and "\x00" not in state_home and Path(state_home).is_absolute():
            base = Path(state_home)
        else:
            base = Path.home() / ".local" / "state"
        return base / "hermes" / "gateway-locks" / "host-gateway.json"

    def _managed_config_file(self) -> Path | None:
        """Path to IT-managed ``config.yaml``, gated to default home unless injected."""
        if self._managed_config_path is not None:
            return self._managed_config_path
        if not self._is_default_home():
            return None
        override = (self._env.get("HERMES_MANAGED_DIR") or "").strip()
        if override and "\x00" not in override and Path(override).is_absolute():
            return Path(override) / "config.yaml"
        return Path("/etc/hermes/config.yaml")

    def _gateway_launch_home(self) -> tuple[Path, str]:
        prior = self._gateway_launch_readout
        if prior is not None and prior[0] == self._collect_pass:
            return prior[1]
        resolved = self._resolve_gateway_launch_home()
        self._gateway_launch_readout = (self._collect_pass, resolved)
        return resolved

    def _resolve_gateway_launch_home(self) -> tuple[Path, str]:
        """``(launch_home, launch_profile)`` for the active host gateway.

        Always resolves through ``self._paths.shared_path()`` by default; when
        ``host-gateway.json`` names a live gateway launched from a profile
        directory strictly inside ``root_home``, returns that profile home and
        its profile name.
        """
        default_root = self._paths.shared_path()
        rendezvous = self._host_rendezvous_file()
        if rendezvous is None:
            return default_root, ""
        try:
            if rendezvous.is_symlink() or not _exists_strict(rendezvous):
                return default_root, ""
        except (OSError, ValueError):
            return default_root, ""
        try:
            data = _as_dict(json.loads(_read_text_capped(rendezvous, rendezvous.parent)))
        except (OSError, ValueError, RecursionError):
            return default_root, ""
        if not data or data.get("role") != "gateway":
            return default_root, ""
        if data.get("protocolVersion", 1) != 1:
            return default_root, ""
        recorded_epoch = data.get("bootEpoch")
        if recorded_epoch and recorded_epoch != _current_instantiation_epoch():
            return default_root, ""
        if not recorded_epoch:
            created = _coerce_finite_float_or_none(data.get("createTime"))
            if created is not None:
                boot = _proc_boot_epoch() or _darwin_boot_epoch()
                # Legacy records from before this boot cannot establish ownership
                # without probing the Agent's lock, which we do not take.
                if boot is not None and created < boot - 120.0:
                    return default_root, ""
        pid = _coerce_pid(data.get("pid"))
        if (
            self._gateway_process_matches(
                pid,
                data.get("startTime"),
                create_time=data.get("createTime"),
            )
            is not True
        ):
            return default_root, ""
        raw_home = data.get("home")
        if not isinstance(raw_home, str) or not raw_home.strip() or "\x00" in raw_home:
            return default_root, ""
        candidate = Path(raw_home.strip())
        if not candidate.is_absolute() or candidate.is_symlink():
            return default_root, ""
        if not _path_resolves_under(candidate, self._paths.root_home):
            return default_root, ""
        try:
            if not candidate.is_dir():
                return default_root, ""
            resolved_cand = candidate.resolve()
            resolved_root = self._paths.root_home.resolve()
        except (OSError, ValueError, RuntimeError):
            return default_root, ""
        if resolved_cand == resolved_root:
            return default_root, ""
        if resolved_cand.parent != resolved_root / "profiles":
            return default_root, ""
        state = self._read_json_confined(resolved_cand / "gateway_state.json")
        runtime_namespace = state.get("pidns")
        if runtime_namespace and runtime_namespace != _local_pid_namespace():
            return default_root, ""
        return resolved_cand, resolved_cand.name

    def _gateway_process_matches(
        self, pid: int, start_time: object, *, create_time: object = None
    ) -> bool | None:
        if pid <= 0 or not self._pid_exists(pid):
            return False
        start = _coerce_int(start_time)
        expected = None
        if start > 0 and not isinstance(start_time, bool):
            expected = _fingerprint_start_epoch(str(start))
        elif not isinstance(create_time, bool):
            expected = _coerce_finite_float_or_none(create_time)
        if expected is None or expected <= 0:
            return None
        observed = self._process_start_times((pid,)).get(pid)
        return None if observed is None else abs(observed - expected) <= 2.0

    def _with_gateway_update_markers(
        self,
        current: GatewayState,
        *,
        home_entries: _DirectoryEntries,
        install_entries: _DirectoryEntries,
    ) -> GatewayState:
        return current.model_copy(
            update=_read_update_runtime_markers(
                self._paths.shared_path(),
                now=self._clock(),
                pid_exists=self._pid_exists,
                process_start_times=self._process_start_times,
                home_entries=home_entries,
                install_entries=install_entries,
            )
        )

    def _collect_gateway(self) -> GatewayState:
        launch_home, launch_profile = self._gateway_launch_home()
        now = self._clock()
        version, source_check = self._collect_hermes_version_and_source_check(
            launch_home=launch_home
        )
        update_state = {
            "hermes_version": version,
            "gateway_launch_profile": _printable_capped(launch_profile, 64),
            **source_check,
        }
        path = launch_home / "gateway_state.json"
        had_gw = self._gateway_last_good_state_path == path
        if not self._present_or_confirmed_absent(
            path.name,
            path.is_symlink() or _exists_strict(path),
            had_last_good=had_gw,
        ):
            self._gateway_last_good_state_path = None
            return GatewayState(**update_state, **self._gateway_drain_fields(launch_home, now))
        if not _safe_child_path(path, self._paths.root_home):
            if had_gw:
                raise RuntimeError(f"{path.name} became unsafe")
            return GatewayState(**update_state)
        data = self._read_json_reporting_stale(path)
        if not data:
            self._gateway_last_good_state_path = None
            return GatewayState(**update_state, **self._gateway_drain_fields(launch_home, now))
        state_signature = _file_signature(path)
        if (
            state_signature is not None
            and self._invalidated_gateway_state_signature is not None
            and state_signature != self._invalidated_gateway_state_signature
        ):
            self._invalidated_gateway_state_signature = None
        writer = _record_writer(data)
        # A non-positive PID is absent, never a target: os.kill(0)/os.kill(-1)
        # would signal a process group or every process the user owns.
        recorded_pid = writer.pid or 0
        pid = recorded_pid
        recorded_state = str(data.get("gateway_state") or "unknown")
        recorded_namespace = data.get("pidns")
        same_namespace = not recorded_namespace or recorded_namespace == _local_pid_namespace()
        recorded_home = data.get("hermes_home")
        same_home = not recorded_home or recorded_home == str(_resolve_path_or_oserror(launch_home))
        local_record = same_namespace and same_home
        if not local_record:
            pid = 0
        claims_serving = _claims_serving(recorded_state)
        running = claims_serving and local_record
        writer_verified = False
        recorded_writer_live = False
        # The PID in gateway_state.json can be stale if launchd restarted
        # the gateway. A replacement PID proves a process is running, but it does
        # not make topology written by the previous process current.
        if running:
            match = self._gateway_process_matches(pid, writer.start_time)
            invalidated = self._invalidated_gateway_state_signature is not None
            if match is True or (match is None and not invalidated):
                writer_verified = match is True
                recorded_writer_live = not invalidated
            else:
                if state_signature is not None:
                    self._invalidated_gateway_state_signature = state_signature
                launchd_pid = self._find_gateway_launchd_pid(disproved_pid=recorded_pid)
                if launchd_pid:
                    pid = launchd_pid
                else:
                    running = False
        # Tri-state: an absent or non-list `served_profiles` is no record at all,
        # while a real list (even []) from a live gateway is authoritative — the
        # distinction upstream's recorded_served_profiles() makes by returning
        # None instead of []. The names are kept either way; only the marker is
        # gated on state-writer liveness, so an old writer's record stays preserved.
        raw_served = data.get("served_profiles")
        served_recorded = recorded_writer_live and isinstance(raw_served, list)
        served_names = [str(profile) for profile in _as_list(raw_served) if profile]
        # Built after liveness resolution because a platform entry's recorded
        # ingress URL (and its synthesized listener mirrors) are surfaced only
        # while the state-file writer is still live.
        platforms = [
            _platform_status(
                str(name),
                info,
                now,
                writer,
                record_current=recorded_writer_live,
                served_profiles=served_names,
            )
            for name, raw_info in _as_dict(data.get("platforms")).items()
            if (info := _as_dict(raw_info))
        ]
        cfg = self._read_yaml_reporting_stale()
        gateway_cfg = _as_dict(cfg.get("gateway"))
        scale_cfg = _as_dict(cfg.get("scale_to_zero")) or _as_dict(gateway_cfg.get("scale_to_zero"))
        active_agents = _coerce_int(data.get("active_agents"))
        legacy_epoch = (
            str(data.get("boot_epoch") or data.get("epoch") or "") if local_record else ""
        )
        drain_fields = self._gateway_drain_fields(
            launch_home,
            now,
            # A stopped record can outlive a namespace restart. The local boot
            # can judge the marker unless a foreign writer still claims to serve.
            compare_epoch=local_record or not claims_serving,
            legacy_epoch=legacy_epoch,
        )
        config_generation = _config_generation(data)
        raw_parked = _as_dict(data.get("parked_profiles"))
        parked_profiles = {
            _printable_capped(k, 64): _printable_capped(
                _redact_secret_text(_redact_secret_url(str(v or "")[:1024])), 200
            )
            for k, v in list(raw_parked.items())[:32]
            if str(k).strip()
        }
        raw_active_work = _as_list(data.get("active_work"))
        active_work_kinds: dict[str, int] = {}
        for item in raw_active_work[:200]:
            kind = _printable_capped(_as_dict(item).get("kind") or "work", 32) or "work"
            active_work_kinds[kind] = active_work_kinds.get(kind, 0) + 1
        api_metrics = _as_dict(
            _as_dict(_as_dict(data.get("platforms")).get("api_server")).get("metrics")
        )
        api_today = _as_dict(api_metrics.get("metrics_today"))
        api_counts = api_today or api_metrics
        api_p95_ms = _coerce_finite_float_or_none(
            api_counts.get("latency_p95_ms" if api_today else "p95_ms")
        )
        reported_version = _excerpt(data.get("code_version") or "", 64)
        state = GatewayState(
            code_sha=_excerpt(data.get("code_sha") or "", 64),
            code_version=reported_version,
            running_code_version=(
                reported_version
                if recorded_writer_live
                and writer_verified
                and reported_version not in {"0.0.0", "unknown"}
                else ""
            ),
            writer_identity_verified=recorded_writer_live and writer_verified,
            config_fingerprint=config_generation.fingerprint,
            config_generation_short=config_generation.short,
            config_sources=config_generation.sources,
            config_stale=self._config_stale(data, now, launch_home=launch_home),
            session_store_status=_excerpt(
                _as_dict(data.get("session_store")).get("status") or "", 64
            ),
            exit_reason=_excerpt(data.get("exit_reason") or "", 200),
            pid=pid,
            running=running,
            state=recorded_state,
            watchdog_exit_reason=_watchdog_exit_reason(data, running=running),
            platforms=platforms,
            active_agents=active_agents,
            restart_requested=_coerce_bool(data.get("restart_requested")),
            busy=running and active_agents > 0,
            drainable=running and active_agents == 0,
            served_profiles=served_names,
            served_profiles_recorded=served_recorded,
            multiplex_standalone_reason=_multiplex_standalone_reason(
                data, record_current=recorded_writer_live
            ),
            scale_to_zero_idle_timeout_minutes=_coerce_int(scale_cfg.get("idle_timeout_minutes")),
            scale_to_zero_relay_only=_scale_to_zero_relay_only(platforms),
            parked_profiles=parked_profiles,
            active_work_count=len(raw_active_work),
            active_work_kinds=active_work_kinds,
            api_requests_total=max(0, _coerce_int(api_counts.get("requests"))),
            api_errors_total=max(0, _coerce_int(api_metrics.get("errors"))),
            api_errors_recorded="errors" in api_metrics and api_metrics.get("errors") is not None,
            api_p95_ms=api_p95_ms,
            api_metrics_day=_excerpt(api_today.get("day") or "", 16),
            api_messages_today=max(0, _coerce_int(api_today.get("messages"))),
            api_tokens_today=max(0, _coerce_int(api_today.get("tokens"))),
            api_active_runs=max(0, _coerce_int(api_metrics.get("active_runs"))),
            api_stored_runs=max(0, _coerce_int(api_metrics.get("stored_runs"))),
            **drain_fields,
            **update_state,
        )
        self._gateway_last_good_state_path = path
        return state

    def _gateway_drain_fields(
        self, launch_home: Path, now: float, *, compare_epoch: bool = True, legacy_epoch: str = ""
    ) -> dict[str, Any]:
        root = self._paths.root_home
        path = launch_home / ".drain_request.json"
        present = _safe_child_path(path, root) and _exists_strict(path)
        if not present and launch_home != root:
            path = self._paths.shared_path(".drain_request.json")
            present = _safe_child_path(path, root) and _exists_strict(path)
        request = self._read_json_confined(path) if present else {}
        current_epoch = ""
        if compare_epoch and request.get("epoch"):
            current_epoch = _current_instantiation_epoch() or legacy_epoch
        active, stale = _drain_request_status(
            request, present=present, now=now, current_epoch=current_epoch
        )
        return {
            "drain_active": active,
            "drain_stale": stale,
            "drain_requested_at": _excerpt(request.get("requested_at") or "", 64) if active else "",
            "drain_principal": (
                _excerpt(request.get("principal") or request.get("requested_by") or "", 120)
                if active
                else ""
            ),
            "drain_suppress_notification": active
            and _coerce_bool(request.get("suppress_notification")),
        }

    def _config_stale(
        self, gateway_state: JsonMapping, now: float, *, launch_home: Path | None = None
    ) -> bool:
        """Whether config.yaml changed since the running gateway started.

        The recorded ``config_generation`` mtimes are not used: no current
        hermes-agent writes them, so the stamps left in gateway_state.json are
        months old and would report stale forever.
        """
        home = launch_home if launch_home is not None else self._paths.shared_path()
        start_epoch = _gateway_start_epoch(
            self._read_json_confined(home / "state" / "gateway.heartbeat"),
            self._read_json_confined(home / "state" / "gateway.lifecycle.json"),
            gateway_state,
            now,
        )
        return _config_stale(
            self._paths.shared_path("config.yaml"), self._paths.root_home, start_epoch
        )

    def _read_liveness_json(
        self, path: Path, had_last_good: bool, *, root: Path | None = None
    ) -> JsonMapping:
        """Read a gateway liveness file, failing the source on a last-good fallback."""
        confinement = root if root is not None else self._paths.root_home
        if not _safe_child_path(path, confinement):
            if had_last_good:
                raise RuntimeError(f"{path.name} became unsafe")
            return {}
        data = self._read_json_cached(path)
        if self._file_cache.last_read_was_stale(path):
            raise RuntimeError(f"{path.name} is unreadable; keeping last-good values")
        return data

    def _with_heartbeat(self, gateway: GatewayState) -> GatewayState:
        launch_home, _ = self._gateway_launch_home()
        path = launch_home / "state" / "gateway.heartbeat"
        last = self._last_good_by_source.get("gateway_heartbeat")
        had_last_good = last is not None and last.loop_health is not GatewayLoopHealth.UNKNOWN
        data = self._read_liveness_json(path, had_last_good)
        file_mtime = _mtime(path) if _safe_child_path(path, self._paths.root_home) else None
        age, health = _heartbeat_liveness(
            data,
            file_mtime,
            self._clock(),
            running=_claims_serving(gateway.state),
        )
        return gateway.model_copy(
            update={
                "heartbeat_age_seconds": age,
                "loop_health": health,
                **_heartbeat_memory(data, age).as_update(),
            }
        )

    def _probed_loop_tick(self, pid: int, tcp_port: int | None) -> bool | None:
        launch_home, _ = self._gateway_launch_home()
        return _default_loop_tick_probe(pid, tcp_port, launch_home)

    def _with_loop_tick(self, gateway: GatewayState) -> GatewayState:
        """Refine the loop verdict with one loop-tick witness probe.

        The witness is served by the gateway's event loop itself, so its answer is
        direct dispatch evidence that the off-loop heartbeat write lost. Escalation
        to ``wedged`` needs silence on this many consecutive refreshes
        (``_LOOP_TICK_SILENCE_STRIKES``): one silent probe is never destructive
        evidence, mirroring upstream's sustained window without sleeping in the
        collector thread. Any answer, ambiguity, or non-probing pass resets the
        strike count, and so does a change of witness pid: the node is named after
        the gateway process, so a restart starts a fresh count.
        """
        launch_home, _ = self._gateway_launch_home()
        path = launch_home / "state" / "gateway.heartbeat"
        last_hb = self._last_good_by_source.get("gateway_heartbeat")
        had_hb = last_hb is not None and last_hb.loop_health is not GatewayLoopHealth.UNKNOWN
        if not _safe_child_path(path, self._paths.root_home):
            if had_hb:
                raise RuntimeError(f"{path.name} became unsafe")
            return gateway
        heartbeat = self._read_json_cached(path)
        if self._file_cache.last_read_was_stale(path):
            raise RuntimeError(f"{path.name} is unreadable; keeping last-good values")
        plan = _loop_tick_probe_plan(
            heartbeat,
            gateway.pid,
            running=gateway.running,
        )
        if plan is None:
            self._loop_tick_silent_strikes = 0
            self._loop_tick_strike_pid = None
            return gateway
        if plan.pid != self._loop_tick_strike_pid:
            self._loop_tick_strike_pid = plan.pid
            self._loop_tick_silent_strikes = 0
        # Only probe the witness when the gateway explicitly armed it; probing
        # a disarmed/unadvertised port or socket risks hitting unrelated services
        # or stalling the collector tick.
        if plan.armed is True:
            probe_result = self._loop_tick_probe(plan.pid, plan.tcp_port)
            if probe_result is False:
                self._loop_tick_silent_strikes += 1
            else:
                self._loop_tick_silent_strikes = 0
        else:
            probe_result = None
            self._loop_tick_silent_strikes = 0
        health = _loop_tick_verdict(
            gateway.loop_health,
            gateway.heartbeat_age_seconds,
            plan,
            probe_result,
            sustained_silence=self._loop_tick_silent_strikes >= _LOOP_TICK_SILENCE_STRIKES,
        )
        return gateway.model_copy(update={"loop_health": health, "loop_tick_armed": plan.armed})

    def _with_restart_storm(self, gateway: GatewayState) -> GatewayState:
        """Respawn-storm ledger facts from gateway-starts.log (read-only ring file).

        The cap and window are upstream's configurable policy
        (``gateway.respawn_storm``), read from the same root ``config.yaml`` the
        config source uses — mtime-cached, so this costs one stat on a steady
        install. config.yaml here is the ROOT file, like every other gateway
        launch input.
        """
        cap, window_seconds = _respawn_storm_policy(self._read_yaml_cached())
        launch_home, _ = self._gateway_launch_home()
        path = launch_home / "gateway-starts.log"
        storm = _read_start_storm(
            path,
            self._paths.root_home,
            self._clock(),
            cap=cap,
            window_seconds=window_seconds,
        )
        return gateway.model_copy(update=storm.as_update())

    def _with_exit_diag(self, gateway: GatewayState) -> GatewayState:
        """Crash forensics from the tail of the exit-diag ledger; metadata only.

        The extras each record carries (tracebacks, argv, cwd) are never parsed,
        so nothing secret-bearing reaches the model: only tags, timestamps,
        counts and file sizes. The tail cap is the same log-tail-bytes budget
        the log panels use, because upstream never rotates this file.
        """
        now = self._clock()
        launch_home, _ = self._gateway_launch_home()
        logs = launch_home / "logs"
        diag = _read_exit_diag(
            logs / "gateway-exit-diag.log",
            self._paths.root_home,
            now,
            self._log_tail_bytes,
        )
        # Companion logs are stat'd whether or not the ledger exists: the
        # ledger's writer can be disabled while the companions still grow.
        return gateway.model_copy(
            update={
                "exit_diag_recorded": diag.recorded,
                "exit_diag_last_tag": diag.last_tag,
                "exit_diag_last_age_seconds": diag.last_age_seconds,
                "exit_diag_unclean_24h": diag.unclean_24h,
                "exit_diag_size_bytes": diag.size_bytes,
                "exit_diag_oversized": diag.oversized,
                "exit_diag_state_db_integrity": diag.state_db_integrity,
                "forensic_files": _read_forensic_companions(logs, self._paths.root_home, now),
            }
        )

    def _with_dashboard_client(self, gateway: GatewayState) -> GatewayState:
        """Web dashboard attachment from the marker file's mtime; the socket is never touched."""
        launch_home, _ = self._gateway_launch_home()
        path = launch_home / "state" / "dashboard_clients.heartbeat"
        status = _dashboard_client_status(path, self._paths.root_home, self._clock())
        return gateway.model_copy(
            update={
                "dashboard_client_attached": status.attached,
                "dashboard_client_last_frame_age_seconds": status.age_seconds,
            }
        )

    def _with_lifecycle(self, gateway: GatewayState) -> GatewayState:
        launch_home, _ = self._gateway_launch_home()
        path = launch_home / "state" / "gateway.lifecycle.json"
        last = self._last_good_by_source.get("gateway_lifecycle")
        data = self._read_liveness_json(path, bool(last is not None and last.lifecycle_phase))
        recorded_namespace = data.get("pidns")
        status = _lifecycle_status(
            data,
            self._pid_exists,
            namespace_comparable=not recorded_namespace
            or recorded_namespace == _local_pid_namespace(),
        )
        return gateway.model_copy(
            update={
                "lifecycle_phase": status.phase,
                "last_exit_code": status.last_exit_code,
                "last_exit_reason": status.last_exit_reason,
                "unclean_previous_exit": status.unclean_previous_exit,
                "prior_unclean_exit": status.prior_unclean_exit,
                "prior_suspected_oom": status.prior_suspected_oom,
                "prior_oom_kill_seen": status.prior_oom_kill_seen,
                "prior_oom_kill_scope": status.prior_oom_kill_scope,
                "prior_exit_reason": status.prior_exit_reason,
                "prior_host_memory_pressure": status.prior_host_memory_pressure,
                "previous_exit_class": status.previous_exit_class,
            }
        )

    def _with_update_receipt(self, gateway: GatewayState) -> GatewayState:
        receipts_dir = self._paths.shared_path("logs", "update_receipts")
        path = receipts_dir / "latest.json"
        last = self._last_good_by_source.get("update_receipt")
        data = self._read_liveness_json(
            path,
            bool(last is not None and (last.last_update_outcome or last.update_receipt_unfinished)),
        )
        now = self._clock()
        pm_fields = _pm_receipt_fields(data, now)
        update_data = data
        if _is_pm_receipt(data):
            # pm sync overwrote latest.json: fall back to the newest archived
            # update_*.json receipt so update skew/version telemetry is preserved.
            update_data = {}
            for archived in _update_history_paths(receipts_dir, self._paths.root_home):
                if not _safe_child_path(archived, self._paths.root_home):
                    continue
                candidate = self._read_json_cached(archived)
                if candidate and not _is_pm_receipt(candidate):
                    update_data = candidate
                    break
        receipt = _update_receipt_status(update_data, now, gateway.code_sha)
        return gateway.model_copy(update={**receipt.as_update(), **pm_fields})

    def _with_gateway_ledgers(self, gateway: GatewayState) -> GatewayState:
        last = self._last_good_by_source.get("gateway_ledgers")
        readout = self._state_db_for(
            "gateway_ledgers",
            "state.db gateway ledgers",
            had_last_good=bool(
                last is not None
                and (
                    last.gateway_incarnation_count
                    or last.pending_delivery_count
                    or last.failed_delivery_count
                    or last.gateway_backend_groups
                )
            ),
        )
        if readout is None:
            return gateway
        return gateway.model_copy(
            update=_gateway_ledger_fields(readout.ledgers, self._clock(), running=gateway.running)
        )

    def _with_dead_targets(self, gateway: GatewayState) -> GatewayState:
        """Confirmed-unreachable delivery targets from ``gateway/dead_targets.json``.

        PROFILE-scoped: ``DeadTargetRegistry`` stores it at
        ``get_hermes_home()/"gateway"/"dead_targets.json"``
        (``gateway/dead_targets.py:54``), "a per-profile JSON file". The registry is
        unbounded upstream, so the counts and newest rows are memoized by file
        signature and only the ages are recomputed per tick.
        """
        path = self._paths.profile_path("gateway", "dead_targets.json")
        last = self._last_good_by_source.get("dead_targets")
        had_last_good = bool(last is not None and last.dead_target_count)
        # Capture signature BEFORE reading inside _signature_cached so a write
        # racing the read cannot pin V1 rows under V2's signature.
        rows = self._signature_cached(
            "dead_targets",
            path,
            lambda: _dead_target_rows(
                self._read_liveness_json(path, had_last_good, root=self._paths.profile_home)
            ),
        )
        return gateway.model_copy(update=_dead_target_fields(rows, self._clock()))

    def _with_restart_loop(self, gateway: GatewayState) -> GatewayState:
        """The auto-resume restart-loop breaker's boot chain, evaluated at now.

        PROFILE-scoped: ``get_hermes_home()/"gateway"/"restart_loop.json"``
        (``gateway/restart_loop_guard.py:37-38``). The policy is
        ``gateway.restart_loop_guard`` from the root ``config.yaml``, like the other
        gateway launch inputs (``gateway/run_shutdown.py:344-363``).
        """
        path = self._paths.profile_path("gateway", "restart_loop.json")
        last = self._last_good_by_source.get("restart_loop")
        data = self._read_liveness_json(
            path,
            bool(last is not None and last.restart_loop_boots_recorded),
            root=self._paths.profile_home,
        )
        policy = _restart_loop_policy(self._read_yaml_cached())
        return gateway.model_copy(update=_restart_loop_fields(data, self._clock(), policy))

    def _with_restart_notice(self, gateway: GatewayState) -> GatewayState:
        """The planned-restart back-online notice still owed (``.restart_pending.json``).

        PROFILE-scoped: ``_hermes_home / ".restart_pending.json"`` where
        ``_hermes_home = get_hermes_home()`` (``gateway/run.py:1585-1586,1602``).
        """
        path = self._paths.profile_path(".restart_pending.json")
        last = self._last_good_by_source.get("restart_pending")
        data = self._read_liveness_json(
            path,
            bool(last is not None and last.restart_notice_pending),
            root=self._paths.profile_home,
        )
        return gateway.model_copy(update=_restart_notice_fields(data, self._clock()))

    def _with_serve_obligations(self, gateway: GatewayState) -> GatewayState:
        """Manual serve restarts an update still owes (``serve_restart_pending/``).

        PROFILE-scoped: ``get_hermes_home()/"serve_restart_pending"``
        (``hermes_cli/update_serve_obligations.py:40,91``). Each record is judged
        like upstream's ``_pid_alive_matches``: a pid that is gone or now belongs to
        another process is not owed; one whose identity cannot be checked still is.
        """
        directory = self._paths.profile_path("serve_restart_pending")
        root = self._paths.profile_home
        paths, truncated = _serve_obligation_paths(directory, root)
        rows = [
            row
            for path in paths
            if _safe_child_path(path, root)
            and (row := _serve_obligation_row(self._read_json_cached(path))) is not None
        ]
        pids = sorted({row[2] for row in rows})
        observed = self._process_start_times(pids) if pids else {}
        return gateway.model_copy(
            update=_serve_obligation_fields(
                rows,
                lambda pid, created: _surface_liveness(pid, created, observed, self._pid_exists),
                truncated=truncated,
            )
        )

    def _with_update_history(self, gateway: GatewayState) -> GatewayState:
        """Failures among the newest archived update receipts.

        ROOT-scoped beside ``latest.json`` (the ``update_receipt`` source), so the
        history and the latest run always describe the same home; upstream writes
        both under ``get_hermes_home()/"logs"/"update_receipts"``
        (``hermes_cli/update_receipt.py:119-125``). Memoized by the directory's
        signature: archived receipts are never rewritten, only added and pruned.
        """
        directory = self._paths.shared_path("logs", "update_receipts")
        root = self._paths.root_home
        candidate_paths = [
            path for path in _update_history_paths(directory, root) if _safe_child_path(path, root)
        ]
        # Key on per-file signatures so in-place edits or permission recoveries
        # invalidate the cache even when the directory's own mtime is unchanged.
        file_sigs = tuple((path.name, _file_signature(path)) for path in candidate_paths)
        cached_hist = self._update_history_cache
        if cached_hist is not None and cached_hist[0] == file_sigs:
            rows = cached_hist[1]
        else:
            rows = []
            all_readable = True
            for path in candidate_paths:
                data = self._read_json_cached(path)
                if self._file_cache.last_read_was_stale(path) or (
                    not data and _exists_strict(path)
                ):
                    all_readable = False
                elif data and not _is_pm_receipt(data):
                    rows.append(_receipt_history_row(data))
            if all_readable:
                self._update_history_cache = (file_sigs, rows)
        return gateway.model_copy(update=_update_history_fields(rows, self._clock()))

    def _collect_migration(self, gateway: GatewayState, *, gateway_fresh: bool) -> MigrationState:
        """Read ``gateway_migration.json`` and judge it against the live artifacts.

        ROOT-scoped: upstream anchors the manifest at the *default* profile home
        (``hermes_cli/gateway_migrate.py:741-742``), never a secondary's, so a
        served profile has no copy of its own to read.

        Presence is checked separately from parseability because the two carry
        different meanings: absent is "never migrated, converged, or compensated",
        present means an unfinished migration, and present-but-unparseable is a
        hand-edited or foreign file (upstream writes it atomically). A file that was
        readable and then vanished or turned unsafe fails the source for one pass
        (see ``_present_or_confirmed_absent``) before the absence is accepted.
        """
        if not gateway_fresh:
            raise RuntimeError("gateway dependency is stale; keeping last-good migration verdict")

        path = self._paths.shared_path(_MANIFEST_NAME)
        last = self._last_good_by_source.get("migration")
        had_last_good = bool(last is not None and last.manifest_present)
        cfg = self._read_yaml_reporting_stale()
        now = self._clock()
        if not _safe_child_path(path, self._paths.root_home):
            if had_last_good:
                raise RuntimeError(f"{path.name} became unsafe")
            return _migration_state({}, now=now, cfg=cfg, gateway=gateway, manifest_present=False)
        if not self._present_or_confirmed_absent(
            path.name, _exists_strict(path), had_last_good=had_last_good
        ):
            return _migration_state({}, now=now, cfg=cfg, gateway=gateway, manifest_present=False)
        return _migration_state(
            self._read_json_reporting_stale(path, allow_unparsed=True),
            now=now,
            cfg=cfg,
            gateway=gateway,
        )

    def _with_backend_migration(self, current: MigrationState) -> MigrationState:
        """Read PROFILE ``backend_migration.json`` (never reads secret ``backend_migration/`` files)."""
        path = self._paths.profile_path("backend_migration.json")
        if not _safe_or_absent_child_path(path, self._paths.profile_home):
            raise RuntimeError(f"unsafe migration status file: {path.name}")
        last = self._last_good_by_source.get("backend_migration")
        if not self._present_or_confirmed_absent(
            path.name,
            _exists_strict(path),
            had_last_good=last is not None and bool(last.backend_migration_state),
        ):
            return current
        fields = self._signature_cached(
            "backend_migration", path, lambda: _project_backend_migration(_load_json_mapping(path))
        )
        return current.model_copy(update=fields)

    def _find_gateway_launchd_pid(self, *, disproved_pid: int = 0) -> int | None:
        """Use a live, same-home gateway PID marker when runtime state is stale."""
        launch_home, _ = self._gateway_launch_home()
        pid_file = launch_home / "gateway.pid"
        try:
            raw = json.loads(_read_text_capped(pid_file, launch_home))
            record = _as_dict(raw)
            pid = _coerce_pid(record.get("pid") if isinstance(raw, dict) else raw)
            if pid <= 0 or record.get("kind") not in (None, "", "hermes-gateway"):
                return None
            home = record.get("hermes_home")
            if home not in (None, "", str(launch_home.resolve())):
                return None
            namespace = record.get("pidns")
            if namespace not in (None, "") and namespace != _local_pid_namespace():
                return None
            start = record.get("start_time")
            if start is not None:
                return pid if self._gateway_process_matches(pid, start) is True else None
            # Old markers do not carry a birth stamp. They cannot overturn
            # evidence that this particular process incarnation is gone.
            if pid != disproved_pid and self._pid_exists(pid):
                return pid
        except (ValueError, RuntimeError, OSError):
            pass
        return None

    def _collect_hermes_version_and_source_check(
        self, *, launch_home: Path | None = None
    ) -> tuple[str, dict[str, Any]]:
        version, commit = self._read_installed_hermes_version()
        return version, self._read_source_check_info(
            launch_home=launch_home, installed_commit=commit
        )

    def _read_installed_hermes_version(self) -> tuple[str, str]:
        install = self._paths.shared_path("hermes-agent")
        stamp = self._read_json_confined(install / "install-stamp.json")
        commit = stamp.get("commit")
        if (
            isinstance(commit, str)
            and re.fullmatch(r"[0-9a-f]{7,64}", commit) is not None
            and commit.strip("0")
            and stamp.get("payload") != "light"
        ):
            version = _excerpt(stamp.get("displayVersion") or stamp.get("baseVersion") or "", 64)
            if version and version not in {"0.0.0", "unknown"}:
                if stamp.get("source") != "git" or not os.path.lexists(install / ".git"):
                    return version, commit
                git_version, git_commit = self._read_installed_git_version(install)
                if not git_commit or commit == git_commit:
                    return version, git_commit
                return git_version, git_commit
        version, git_commit = self._read_installed_git_version(install)
        if git_commit:
            return version, git_commit
        pyproject = install / "pyproject.toml"
        version = ""
        if _exists_strict(pyproject) and (
            # Bounded, confined, regular-file-only read. An I/O failure (FIFO,
            # unreadable file) propagates so the gateway source falls back to
            # its last-good state; a symlink or escaping path reads as absent,
            # matching the lenient readers.
            not pyproject.is_symlink() and _path_resolves_under(pyproject, self._paths.root_home)
        ):
            # Structured TOML must not parse a truncated prefix as a
            # complete document: read one byte past the cap and treat an
            # over-cap file as a failed read, not a partial parse.
            with _open_regular_file(pyproject) as handle:
                data = handle.read(_MAX_TEXT_READ_BYTES + 1)
            if len(data) > _MAX_TEXT_READ_BYTES:
                raise OSError(f"{pyproject} exceeds the {_MAX_TEXT_READ_BYTES}-byte read cap")
            # Malformed TOML is data, not a read failure.
            try:
                project = _as_dict(
                    tomllib.loads(data.decode("utf-8", errors="replace")).get("project")
                )
            except tomllib.TOMLDecodeError:
                project = {}
            version = _excerpt(project.get("version") or "", 64)
        return ("" if version == "0.0.0" else version), ""

    def _read_installed_git_version(self, install: Path) -> tuple[str, str]:
        git_dir = install / ".git"
        root = self._paths.root_home
        if not _safe_child_path(git_dir, root):
            return "", ""
        revision = "HEAD"
        try:
            if not git_dir.is_dir():
                linked = _linked_git_checkout(git_dir, root) if git_dir.is_file() else None
                if linked is None:
                    return "", ""
                git_dir, revision = linked
            signature = _confined_git_signature(git_dir)
        except (OSError, UnicodeError):
            return "", ""
        if not any(entry[0] == "HEAD" for entry in signature):
            return "", ""
        cache_key = signature, revision
        now = self._clock()
        previous = self._installed_git_probe
        if (
            previous is not None
            and previous[0] == cache_key
            and (previous[2][0] or 0 <= now - previous[1] < _INSTALLED_GIT_RETRY_SECONDS)
        ):
            version, commit = previous[2]
        else:
            version, commit = _read_installed_git_identity(git_dir, timeout=1.0, revision=revision)
            self._installed_git_probe = (cache_key, now, (version, commit))
            if version and commit:
                self._installed_git_release = (commit, version)
        if not version and commit and self._installed_git_release[0] == commit:
            # A timed-out tag scan (busy repo) still proves the commit. Keep the
            # release already resolved for it while the probe retries, instead
            # of flipping the header to ``git.<sha>`` for a retry window.
            version = self._installed_git_release[1]
        return version or (f"git.{commit[:8]}" if commit else ""), commit

    def _matching_source_check(
        self, home: Path, install: Path, installed_commit: str
    ) -> tuple[UpdateCheckStatus, JsonMapping]:
        no_match: tuple[UpdateCheckStatus, JsonMapping] = ("unknown", {})
        if not installed_commit:
            return no_match
        sc_dir = home / "source-checks"
        if not _safe_child_path(sc_dir, self._paths.root_home) or not sc_dir.is_dir():
            return no_match
        try:
            root = _resolve_path_or_oserror(self._paths.root_home)
            canonical_home = _resolve_path_or_oserror(home)
            canonical_install = _resolve_path_or_oserror(install)
        except OSError:
            return no_match
        if not canonical_install.is_relative_to(root) or not canonical_home.is_relative_to(root):
            return no_match
        install_id = hashlib.sha256(str(canonical_install).encode("utf-8")).hexdigest()[:16]
        expected = sc_dir / f"{install_id}.json"

        now = self._clock()

        def matching_status(path: Path) -> tuple[UpdateCheckStatus, JsonMapping]:
            raw = self._read_json_confined(path)
            identity = _as_dict(raw.get("identity"))
            if identity.get("root") != str(canonical_install) or identity.get("home") not in (
                None,
                str(canonical_home),
            ):
                return no_match
            if identity.get("head") != installed_commit:
                # Evidence for this install at an older head is superseded, not
                # missing: it must not fall through to the legacy cache file.
                return "stale", {}
            status = _as_dict(raw.get("status"))
            observed_at = raw.get("ts")
            if (
                status.get("supported") is not True
                or not isinstance(observed_at, (int, float))
                or isinstance(observed_at, bool)
                or (isinstance(observed_at, float) and not math.isfinite(observed_at))
                or observed_at < 0
                or observed_at > now
            ):
                return "unavailable", {}
            failed = bool(status.get("error"))
            ttl = _SOURCE_CHECK_ERROR_TTL_SECONDS if failed else _SOURCE_CHECK_TTL_SECONDS
            if observed_at <= now - ttl:
                return "stale", {}
            return ("unavailable" if failed else "current"), status

        result = matching_status(expected)
        if result[1]:
            return result
        candidates: list[tuple[float, str, Path]] = []
        with contextlib.suppress(OSError), os.scandir(sc_dir) as entries:
            for entry in islice(entries, _BOUNDED_SCAN_LIMIT):
                if not entry.name.endswith(".json") or entry.name == "release-runtime.json":
                    continue
                with contextlib.suppress(OSError):
                    if entry.is_file(follow_symlinks=False) and entry.path != str(expected):
                        candidate = (
                            entry.stat(follow_symlinks=False).st_mtime,
                            entry.name,
                            Path(entry.path),
                        )
                        if len(candidates) < 32:
                            heapq.heappush(candidates, candidate)
                        else:
                            heapq.heappushpop(candidates, candidate)
        for _, _, path in sorted(candidates, reverse=True):
            alternative = matching_status(path)
            if alternative[1]:
                return alternative
            if result[0] == "unknown":
                result = alternative
        return result

    def _read_source_check_info(
        self, *, launch_home: Path | None = None, installed_commit: str = ""
    ) -> dict[str, Any]:
        root = self._paths.shared_path()
        install = self._paths.shared_path("hermes-agent")
        check_status, status = self._matching_source_check(
            launch_home or root, install, installed_commit
        )
        if check_status != "current" and launch_home and launch_home != root:
            # Current root evidence for the same install and HEAD outranks a
            # missing, expired, failed, or superseded record in the launch home.
            root_status, root_values = self._matching_source_check(root, install, installed_commit)
            if root_status == "current" or check_status == "unknown":
                check_status, status = root_status, root_values
        if check_status == "unknown":
            status = self._read_json_confined(self._paths.shared_path(".update_check"))
            if status:
                check_status = _legacy_update_check_status(status, installed_commit, self._clock())
        if check_status != "current":
            status = {}
        raw_behind = status.get("behind")
        behind_int = (
            raw_behind
            if isinstance(raw_behind, int) and not isinstance(raw_behind, bool)
            else _coerce_int(raw_behind)
        )
        updates_behind = max(0, behind_int)
        update_available = bool(
            status.get("updateAvailable") is True or behind_int < 0 or updates_behind > 0
        )
        return {
            "updates_behind": updates_behind,
            "update_available": update_available,
            "update_check_status": check_status,
            "update_channel": _excerpt(status.get("channel") or "", 64),
            "update_source_version": _excerpt(status.get("sourceVersion") or "", 64),
            "update_ahead_of_release": status.get("aheadOfRelease") is True,
            "update_rollback": status.get("rollback") is True,
            "update_held": _excerpt(status.get("held") or "", 64),
            "update_dirty": status.get("dirty") is True,
        }

    def _read_context_lengths(self) -> dict[str, int]:
        path = self._paths.shared_path("context_length_cache.yaml")
        data = self._file_cache.read_yaml_mapping(path)
        if self._file_cache.last_read_was_stale(path):
            raise RuntimeError("context_length_cache.yaml is unreadable; keeping last-good values")
        raw = data.get("context_lengths")
        if not isinstance(raw, dict):
            return {}
        # Cache keys are "model@base_url" with case-mixed model names (do not
        # lowercase); normalize only a trailing slash on the base_url part.
        normalized: dict[str, int] = {}
        for key, value in raw.items():
            model, sep, base_url = str(key).partition("@")
            if not sep:
                continue
            normalized[f"{model}@{base_url.rstrip('/')}"] = _coerce_int(value)
        return normalized

    def _collect_sessions(self, rows: list[dict[str, Any]] | None = None) -> list[SessionInfo]:
        rows = self._session_rows_or_read(rows)
        context_lengths = self._read_context_lengths()
        return [
            SessionInfo(
                # NULL id must stay None so the row fails validation and the
                # source falls back to last-good; only a missing column defaults.
                session_id=r.get("id", ""),  # row-get-ok
                source=str(r.get("source") or ""),
                created_source=_redact_url_capped(r.get("created_source"), 64),
                model=str(r.get("model") or ""),
                parent_session_id=str(r.get("parent_session_id") or ""),
                billing_provider=str(r.get("billing_provider") or ""),
                billing_base_url=_redact_secret_url(str(r.get("billing_base_url") or "")[:4096]),
                billing_mode=str(r.get("billing_mode") or ""),
                end_reason=str(r.get("end_reason") or ""),
                context_limit=_context_limit_for(
                    context_lengths,
                    str(r.get("model") or ""),
                    str(r.get("billing_base_url") or ""),
                ),
                cost_status=str(r.get("cost_status") or ""),
                pricing_version=str(r.get("pricing_version") or ""),
                message_count=_coerce_int(r.get("message_count")),
                tool_call_count=_coerce_int(r.get("tool_call_count")),
                input_tokens=_coerce_int(r.get("input_tokens")),
                output_tokens=_coerce_int(r.get("output_tokens")),
                cache_read_tokens=_coerce_int(r.get("cache_read_tokens")),
                cache_write_tokens=_coerce_int(r.get("cache_write_tokens")),
                reasoning_tokens=_coerce_int(r.get("reasoning_tokens")),
                estimated_cost_usd=_resolved_session_cost(r),
                cost_is_estimated=not _session_cost_is_reported(r),
                api_call_count=_coerce_int(r.get("api_call_count")),
                cwd=str(r.get("cwd") or ""),
                # Strict, like every other flag read from a DB row: INTEGER
                # affinity converts a numeric spelling, but a text 'false'
                # survives as TEXT and bool() would call it archived.
                archived=_coerce_bool(r.get("archived")),
                auto_archived=_coerce_bool(r.get("auto_archived")),
                rewind_count=_coerce_int(r.get("rewind_count")),
                handoff_state=str(r.get("handoff_state") or ""),
                handoff_platform=str(r.get("handoff_platform") or ""),
                # Chat-controlled or exception-derived free text is bounded and
                # redacted at this boundary, before any panel clips it.
                handoff_error=_redact_secret_text(str(r.get("handoff_error") or "")[:4096])[:400],
                # SQLite columns are untyped: a text value in an epoch column must
                # coerce, not fail model validation and blank the whole source.
                started_at=_coerce_float(r.get("started_at")),
                ended_at=None if r.get("ended_at") is None else _coerce_float(r.get("ended_at")),
                title=(
                    None
                    if r.get("title") is None
                    else _redact_secret_text(str(r.get("title"))[:4096])[:400]
                ),
                is_active=r.get("ended_at") is None and not _coerce_bool(r.get("archived")),
                git_branch=str(r.get("git_branch") or ""),
                chat_type=str(r.get("chat_type") or ""),
                display_name=_redact_secret_text(str(r.get("display_name") or "")[:4096])[:200],
                title_source=str(r.get("title_source") or ""),
                profile_name=str(r.get("profile_name") or ""),
                pinned=_coerce_bool(r.get("pinned")),
                last_activity_at=_coerce_float(r.get("last_activity_at")),
                last_activity_description=_redact_secret_text(
                    str(r.get("last_activity_description") or "")[:4096]
                )[:400],
                actual_cost_usd=_coerce_float(r.get("actual_cost_usd")),
                cost_source=str(r.get("cost_source") or ""),
                transport_profile=str(r.get("transport_profile") or ""),
                compression_failure_error=_redact_secret_text(
                    str(r.get("compression_failure_error") or "")[:4096]
                )[:400],
                # 0 and NULL both mean "no deadline" — see _optional_epoch.
                compression_failure_cooldown_until=_optional_epoch(
                    r.get("compression_failure_cooldown_until")
                ),
                compression_fallback_streak=_coerce_int(r.get("compression_fallback_streak")),
                compression_ineffective_count=_coerce_int(r.get("compression_ineffective_count")),
                compression_overload_streak=_coerce_int(r.get("compression_overload_streak")),
                compression_recovery_deadline=_optional_epoch(
                    r.get("compression_recovery_deadline")
                ),
                **(
                    _parse_prompt_cache_clock(r["prompt_cache_clock"], session=r)
                    if "prompt_cache_clock" in r and "prompt_cache_fields" not in r
                    else _as_dict(r.get("prompt_cache_fields"))
                ),
                yolo_mode=_coerce_bool(r.get("yolo_mode")),
            )
            for r in rows
        ]

    def _collect_model_usage(self) -> _ModelUsageBundle:
        usage = self._db.read_model_usage(self._clock())
        if self._db.last_read_model_usage_stale:
            raise RuntimeError("model usage rows are stale")
        if not any(usage.values()):
            return _EMPTY_MODEL_USAGE_BUNDLE
        last_24h = usage.get("24h")
        last_7d = usage.get("7d")
        return _ModelUsageBundle(
            usage_source="session_model_usage",
            all_time=_model_usage_from_rows(usage["all"]),
            last_24h=_model_usage_from_rows(last_24h or []),
            last_7d=_model_usage_from_rows(last_7d or []),
            totals_24h=_model_usage_totals(last_24h),
            totals_7d=_model_usage_totals(last_7d),
        )

    def _collect_active_surfaces(self) -> _ActiveSurfaceReadout:
        """Lease entries from runtime/active_sessions.json.

        An existing pid is not the recorded process: pids get reused, so liveness
        compares the registry's ``process_start_time`` (epoch seconds — unlike
        gateway_state.json, which records centiseconds) against the start time
        observed for that pid on this host. Every pid is probed in one call rather
        than one per surface per tick.

        The lease's own metadata is carried beside that verdict: ``lease_id``,
        ``track_liveness``, and ``started_at``/``updated_at`` as *ages* against the
        injected clock. Ages are recomputed on every pass and are never stored in
        the mtime-keyed file cache, which only ever holds the raw JSON.

        Scope note (``.codex/rules/source-ownership.md``): this reads the selected
        profile's registry via ``profile_path``, matching upstream's
        ``_state_path`` (``hermes_cli/active_sessions.py:175-176``). Upstream's
        orphan reclamation sweeps the root home *and every profile home*
        (``release_orphaned_leases``, ``:660-687``), so the occupancy hermesd
        reports is one registry's — leases held under other profiles are invisible
        here and a cross-profile capacity picture would need every home read.
        """
        data = self._read_json_confined(
            self._paths.profile_path("runtime", "active_sessions.json"),
            root=self._paths.profile_home,
        )
        entries: list[dict[str, Any]] = []
        total_count = 0
        for raw_entry in _as_list(data.get("entries")):
            entry = _as_dict(raw_entry)
            if str(entry.get("session_id") or ""):
                total_count += 1
                if len(entries) < _ACTIVE_SURFACE_LIMIT:
                    entries.append(entry)
        pids = sorted({_coerce_pid(entry.get("pid")) for entry in entries} - {0})
        observed = self._process_start_times(pids) if pids else {}
        now = self._clock()
        surfaces = []
        for entry in entries:
            raw_pid = entry.get("pid")
            pid = 0 if isinstance(raw_pid, bool) else _coerce_int(raw_pid)
            raw_start = entry.get("process_start_time")
            recorded = _coerce_float(raw_start) if raw_start is not None else 0.0
            # Presence of metadata.shared_runtime_url is the whole joinable
            # signal (hermes_cli/shared_session_attach.py:32-47): the value is
            # never stored — only the boolean reaches the panel.
            metadata = _as_dict(entry.get("metadata"))
            surfaces.append(
                ActiveSurface(
                    session_id=str(entry.get("session_id") or ""),
                    surface=str(entry.get("surface") or ""),
                    pid=pid,
                    # A non-positive stamp was never recorded; treating 0 as a real
                    # epoch would compare against every observed start time.
                    process_start_time=recorded if recorded > 0 else None,
                    liveness=_surface_liveness(
                        pid, recorded if recorded > 0 else None, observed, self._pid_exists
                    ),
                    lease_id=str(entry.get("lease_id") or ""),
                    started_at_age_seconds=_lease_age_seconds(entry.get("started_at"), now),
                    updated_at_age_seconds=_lease_age_seconds(entry.get("updated_at"), now),
                    track_liveness=_coerce_bool(entry.get("track_liveness")),
                    joinable=bool(str(metadata.get("shared_runtime_url") or "")),
                )
            )
        return _ActiveSurfaceReadout(surfaces=tuple(surfaces), total_count=total_count)

    def _with_session_leases(self, coord: SessionCoordinationState) -> SessionCoordinationState:
        """Turn leases and compression locks from the profile's ``state.db``.

        PROFILE-scoped: upstream opens ``get_hermes_home()/"state.db"`` for
        both tables (``hermes_state.py:165,183``; writers
        ``hermes_state_compression.py:437-609``). See
        ``.codex/rules/source-ownership.md`` (``session_leases``).
        """
        last = self._last_good_by_source.get("session_leases")
        readout = self._state_db_for(
            "session_leases",
            "state.db session leases",
            had_last_good=last is not None and bool(last.lease_total),
        )
        if readout is None:
            return coord
        return coord.model_copy(
            update=_session_lease_fields(
                readout.coordination, now=self._clock(), pid_exists=self._pid_exists
            )
        )

    def _with_gateway_hygiene(self, coord: SessionCoordinationState) -> SessionCoordinationState:
        """Per-chat hygiene failure streaks (PROFILE ``state.db``, table
        ``gateway_hygiene_state`` — ``hermes_state.py:165,183``). The unfiltered
        sessions table joins the recorded compression failure to each streak."""
        last = self._last_good_by_source.get("gateway_hygiene")
        readout = self._state_db_for(
            "gateway_hygiene",
            "state.db gateway hygiene",
            had_last_good=last is not None and bool(last.hygiene),
        )
        if readout is None:
            return coord
        return coord.model_copy(
            update=_hygiene_fields(
                readout.coordination.hygiene_rows,
                readout.coordination.hygiene_errors,
                readout.coordination.hygiene_total,
            )
        )

    def _with_gateway_routes(self, coord: SessionCoordinationState) -> SessionCoordinationState:
        """Decoded routing entries (PROFILE ``state.db``, table
        ``gateway_routing`` — ``hermes_state.py:165,183``; payload writer
        ``gateway/session.py:540-552``). Dangling routes are those whose
        session id has no row at all: the target set is the *unfiltered* id
        list, because upstream hides a session from the default listing while
        keeping it resumable (``hermes_state_sessions.py:898-900``)."""
        last = self._last_good_by_source.get("gateway_routes")
        readout = self._state_db_for(
            "gateway_routes",
            "state.db gateway routes",
            had_last_good=last is not None and bool(last.route_total),
        )
        if readout is None:
            return coord
        return coord.model_copy(
            update=_gateway_route_fields(
                readout.coordination.routing_rows,
                route_total=readout.coordination.routing_total,
                now=self._clock(),
                known_session_ids=readout.coordination.session_ids,
            )
        )

    def _with_generation_churn(self, coord: SessionCoordinationState) -> SessionCoordinationState:
        """Conversation generations (PROFILE ``state.db`` —
        ``hermes_state.py:165,183``). The table is deliberately never
        garbage-collected upstream (``hermes_state_common.py:460-487``), so the
        row count is remembered across refreshes and a shrink sets the panel's
        invariant-break warning. The remembered count advances only on a
        successful read; a failed source never invents a shrink.

        The remembered count is a *high-water* mark, not last-seen: a shrink is
        an invariant break, so the warning has to stand until the table
        recovers to the count seen before it. Comparing against last-seen would
        clear the warning on the very next refresh, leaving the operator's only
        cue to the one interval that happened to observe the drop."""
        last = self._last_good_by_source.get("generation_churn")
        readout = self._state_db_for(
            "generation_churn",
            "state.db generations",
            had_last_good=last is not None and bool(last.generation_chat_total),
        )
        if readout is None:
            return coord
        rows = readout.coordination
        previous = self._last_generation_chat_count
        shrank = previous is not None and rows.generation_chat_total < previous
        self._last_generation_chat_count = max(previous or 0, rows.generation_chat_total)
        return coord.model_copy(
            update={
                **_generation_fields(rows),
                "generation_count_shrank": shrank,
            }
        )

    def _with_authority(self, coord: SessionCoordinationState) -> SessionCoordinationState:
        """Unified gateway authority, workers & durable subagents from PROFILE ``state.db``
        plus stat-only entry count of PROFILE ``worker-outboxes/``."""
        readout = self._state_db_for(
            "authority",
            "state.db unified authority",
            had_last_good=self._authority_had_state_db,
        )
        outbox_dir = self._paths.profile_path("worker-outboxes")
        outbox_count = 0
        if not _safe_child_path(outbox_dir, self._paths.profile_home):
            raise OSError("Worker outbox directory is unsafe or unreadable")
        with contextlib.suppress(FileNotFoundError), os.scandir(outbox_dir) as entries:
            for entry in islice(entries, _BOUNDED_SCAN_LIMIT):
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                outbox_count += 1
        rows = readout.coordination if readout is not None else _SessionCoordinationRows()
        if rows.authority_present or outbox_count:
            expired = rows.subagent_by_state.get("expired", 0)
            if rows.subagent_expiry_available and rows.subagent_total:
                # Deadlines pass even when the shared state.db readout stays cached.
                now = self._clock()
                expired = self._db.run_readout(lambda conn: _subagent_expired_count(conn, now))
            owner_pids = tuple(sorted({pid for pid, _, _ in rows.subagent_owner_rows}))
            coord = coord.model_copy(
                update=_authority_fields(
                    rows,
                    expired=expired,
                    pid_exists=self._pid_exists,
                    observed_owner_start_times=self._process_start_times(owner_pids)
                    if owner_pids
                    else {},
                    worker_outbox_count=outbox_count,
                )
            )
        self._authority_had_state_db = readout is not None
        return coord

    def _with_prompt_cache_routes(self, analytics: TokenAnalytics) -> TokenAnalytics:
        """Learned prompt-cache routes from PROFILE ``cache/prompt_cache_routes.json``."""
        path = self._paths.profile_path("cache", "prompt_cache_routes.json")
        if not _safe_or_absent_child_path(path, self._paths.profile_home):
            raise RuntimeError(f"unsafe prompt cache routes file: {path.name}")
        last = self._last_good_by_source.get("prompt_cache_routes")
        if not self._present_or_confirmed_absent(
            path.name,
            _exists_strict(path),
            had_last_good=last is not None and last.prompt_cache_routes.present,
        ):
            return analytics
        readout = self._signature_cached(
            "prompt_cache_routes",
            path,
            lambda: _parse_prompt_cache_routes(_load_json_mapping(path)),
        )
        return analytics.model_copy(
            update={"prompt_cache_routes": readout.summarize(self._clock())}
        )

    def _collect_terminal_sessions(self) -> TerminalSessionReadout:
        """Recent terminal breadcrumbs from ``terminal-sessions/``.

        PROFILE-scoped, agreeing with upstream: the writer resolves the
        directory through ``get_hermes_home()`` and prunes entries older than
        30 days (``hermes_cli/terminal_breadcrumbs.py:19-21,26-28,63-73,85-92``).
        Files within the last 24 hours are the "open CLI terminals" upper
        bound — a breadcrumb proves the terminal *recorded* a session recently,
        not that the terminal is still alive, so the copy says "at most".

        The listing and every file read are bounded: dotfiles (the writer's
        ``.{tid}.tmp`` intermediates) and symlinks are skipped, contents go
        through the capped reader, and junk payloads read as absent.
        """
        directory = self._paths.profile_path("terminal-sessions")
        home = self._paths.profile_home
        if not _safe_child_path(directory, home) or not directory.is_dir():
            return TerminalSessionReadout()
        now = self._clock()
        rows: list[TerminalBreadcrumb] = []
        # Bound the listing before sorting, like the config-backups scan: a
        # hostile directory must not be materialised whole, and one extra entry
        # is enough to know the scan was cut.
        examined = _bounded_directory_paths(directory, _TERMINAL_SESSION_SCAN_LIMIT + 1)
        truncated = len(examined) > _TERMINAL_SESSION_SCAN_LIMIT
        for entry in sorted(examined[:_TERMINAL_SESSION_SCAN_LIMIT], key=lambda path: path.name):
            if entry.name.startswith(".") or not entry.is_file():
                continue
            if entry.is_symlink() or not _path_resolves_under(entry, home):
                continue
            try:
                data = json.loads(self._text_reader(entry, home))
            except (json.JSONDecodeError, UnicodeError, RecursionError):
                # RecursionError is the deep-nesting refusal, not a parse error:
                # a nesting bomb is junk like any other unreadable breadcrumb.
                continue
            if not isinstance(data, dict):
                continue
            ts = _coerce_float(data.get("ts")) or _mtime(entry)
            age = _age_seconds(ts or None, now)
            if age is None or age > _TERMINAL_SESSION_WINDOW_SECONDS:
                continue
            rows.append(
                TerminalBreadcrumb(
                    terminal=_printable_capped(entry.name, _MAX_FILE_LABEL_CHARS),
                    session_id=_excerpt(data.get("session_id") or "", 120),
                    cwd=_excerpt(data.get("cwd") or "", 256),
                    age_seconds=age,
                )
            )
        # Every in-window row is kept until here (at most the scan bound), so
        # the displayed slice is the newest terminals rather than the first
        # names in directory order.
        rows.sort(key=lambda row: row.age_seconds or 0.0)
        return TerminalSessionReadout(
            sessions=rows[:_TERMINAL_SESSION_ROW_LIMIT], count=len(rows), truncated=truncated
        )

    def _last_model_usage(self) -> _ModelUsageBundle:
        bundle: _ModelUsageBundle = self._last_good_by_source.get(
            "model_usage", _EMPTY_MODEL_USAGE_BUNDLE
        )
        return bundle

    def _collect_tokens_today(self, rows: list[dict[str, Any]] | None = None) -> TokenSummary:
        rows = self._session_rows_or_read(rows)
        return _summarize_tokens(
            rows,
            started_at_min=_today_epoch(self._clock()),
        )

    def _collect_tokens_total(self, rows: list[dict[str, Any]] | None = None) -> TokenSummary:
        rows = self._session_rows_or_read(rows)
        return _summarize_tokens(rows)

    def _collect_token_analytics(self, rows: list[dict[str, Any]] | None = None) -> TokenAnalytics:
        rows = self._session_rows_or_read(rows)
        return TokenAnalytics(
            windows=[
                _summarize_window("7d", rows, days=7, now=self._clock()),
                _summarize_window("30d", rows, days=30, now=self._clock()),
            ],
            by_model=_summarize_breakdown(rows, key_name="model"),
            by_provider=_summarize_breakdown(rows, key_name="billing_provider"),
            by_endpoint=_summarize_breakdown(rows, key_name="billing_base_url"),
            cost_status_counts=_count_cost_statuses(rows),
        )

    def _collect_usage_analytics(self, rows: list[dict[str, Any]]) -> UsageAnalytics:
        return _usage_analytics(rows, now=self._clock())

    def _collect_tool_stats(
        self,
        session_rows: list[dict[str, Any]] | None = None,
        session_rows_stale: bool = False,
    ) -> list[ToolStats]:
        # Try messages table first (has per-tool breakdown)
        rows = self._db.read_tool_stats()
        if self._db.last_read_tool_stats_stale:
            raise RuntimeError("tool stats are stale")
        if rows:
            return [
                ToolStats(
                    name=str(r.get("tool_name") or ""),
                    call_count=_coerce_int(r.get("call_count")),
                )
                for r in rows
            ]
        # Fall back to per-session tool_call_count
        if session_rows_stale:
            raise RuntimeError("session rows are stale")
        sessions = session_rows if session_rows is not None else self._db.read_sessions()
        stats = []
        for s in sessions:
            tc = _coerce_int(s.get("tool_call_count"))
            if tc > 0:
                sid = str(s.get("id") or "?")
                src = str(s.get("source") or "?")
                label = f"{src}:{sid[-6:]}"
                stats.append(ToolStats(name=label, call_count=tc))
        return sorted(stats, key=lambda t: t.call_count, reverse=True)

    def _collect_total_tool_calls(self, rows: list[dict[str, Any]] | None = None) -> int:
        rows = self._session_rows_or_read(rows)
        return sum(_coerce_int(r.get("tool_call_count")) for r in rows)

    def _collect_background_processes(self) -> list[BackgroundProcessInfo]:
        # hermes-agent >= 0.21 registers live processes in spawn-ledger.json;
        # processes.json is the legacy (now usually empty) registry.
        ledger_path = self._paths.shared_path("spawn-ledger.json")
        ledger = (
            self._read_json_list_cached(ledger_path)
            if _safe_child_path(ledger_path, self._paths.root_home)
            else []
        )
        if self._file_cache.last_read_was_stale(ledger_path):
            raise RuntimeError(f"{ledger_path.name} is unreadable; keeping last-good values")
        if ledger:
            return [
                _background_process_from_ledger(entry, self._pid_exists)
                for entry in ledger[:500]
                if (
                    (0 if isinstance(entry.get("pid"), bool) else _coerce_int(entry.get("pid"))) > 0
                    or str(entry.get("session_id") or "")
                )
            ]
        processes_path = self._paths.shared_path("processes.json")
        entries = (
            self._read_json_list_cached(processes_path)
            if _safe_child_path(processes_path, self._paths.root_home)
            else []
        )
        if self._file_cache.last_read_was_stale(processes_path):
            raise RuntimeError(f"{processes_path.name} is unreadable; keeping last-good values")
        return [
            BackgroundProcessInfo(
                session_id=str(entry.get("session_id") or ""),
                command=_redact_command_string(str(entry.get("command") or "")[:4096])[:400],
                pid=(proc_pid := _coerce_pid(entry.get("pid"))),
                pid_scope=str(entry.get("pid_scope") or ""),
                cwd=str(entry.get("cwd") or ""),
                started_at=_coerce_float(entry.get("started_at")),
                task_id=str(entry.get("task_id") or ""),
                session_key=str(entry.get("session_key") or ""),
                notify_on_complete=_coerce_bool(entry.get("notify_on_complete")),
                watcher_platform=str(entry.get("watcher_platform") or ""),
                watcher_chat_id=str(entry.get("watcher_chat_id") or ""),
                watcher_user_id=str(entry.get("watcher_user_id") or ""),
                watcher_user_name=str(entry.get("watcher_user_name") or ""),
                watcher_thread_id=str(entry.get("watcher_thread_id") or ""),
                watcher_message_id=str(entry.get("watcher_message_id") or ""),
                watcher_interval=_coerce_int(entry.get("watcher_interval")),
                watch_patterns=[str(item) for item in _as_list(entry.get("watch_patterns"))[:50]],
                alive=self._process_alive(proc_pid),
            )
            for entry in entries[:500]
            if str(entry.get("session_id") or "")
        ]

    def _with_process_identity(
        self, processes: list[BackgroundProcessInfo]
    ) -> list[BackgroundProcessInfo]:
        """Check each ROOT ``spawn-ledger.json`` entry against its recorded identity.

        Upstream keys every entry by ``(pid, create_time)`` and records the
        spawner's ``(spawner_pid, spawner_create)`` (``hermes_cli/
        process_identity.py:174-191,280-302``). A helper is orphaned when it is
        still the recorded process but its spawner is provably gone — dead, or a
        live pid with another start time — which is exactly when upstream's
        startup sweep reaps it (``:325-360``). A spawner without a recorded
        ``spawner_create`` is judged by pid existence alone, as upstream's
        ``_same_incarnation`` treats ``None``. ``processes.json`` entries carry
        no identity and get no verdict. The ledger read is the cached one the
        ``background_processes`` source already made.
        """
        ledger_path = self._paths.shared_path("spawn-ledger.json")
        if not _safe_child_path(ledger_path, self._paths.root_home):
            return processes
        by_pid = {
            pid: entry
            for entry in self._read_json_list_cached(ledger_path)[:500]
            if (pid := _coerce_pid(entry.get("pid"))) > 0
        }
        if not by_pid:
            return processes
        spawners = {_coerce_pid(entry.get("spawner_pid")) for entry in by_pid.values()}
        observed = self._process_start_times(sorted((set(by_pid) | spawners) - {0}))
        enriched: list[BackgroundProcessInfo] = []
        for process in processes:
            entry = by_pid.get(process.pid)
            if entry is None:
                enriched.append(process)
                continue
            identity = _worker_identity(
                process.pid, _optional_epoch(entry.get("create_time")), observed, self._pid_exists
            )
            spawner_pid = _coerce_pid(entry.get("spawner_pid"))
            spawner_create = _optional_epoch(entry.get("spawner_create"))
            spawner = _worker_identity(
                spawner_pid,
                spawner_create,
                observed,
                self._pid_exists,
                legacy=spawner_create is None,
            )
            enriched.append(
                process.model_copy(
                    update={
                        "identity": identity,
                        "spawner_pid": spawner_pid,
                        "orphaned": identity is WorkerIdentity.LIVE
                        and spawner in (WorkerIdentity.DEAD, WorkerIdentity.REUSED),
                    }
                )
            )
        return enriched

    def _last_process_identity(
        self, processes: list[BackgroundProcessInfo]
    ) -> list[BackgroundProcessInfo]:
        """Re-apply the last verdicts by pid onto the freshly read process list."""
        last = {
            process.pid: process
            for process in self._last_good_by_source.get("process_identity", [])
        }
        return [
            process.model_copy(
                update={
                    "identity": last[process.pid].identity,
                    "spawner_pid": last[process.pid].spawner_pid,
                    "orphaned": last[process.pid].orphaned,
                }
            )
            if process.pid in last
            else process
            for process in processes
        ]

    def _process_alive(self, pid: int) -> bool:
        return bool(pid) and self._pid_exists(pid)

    def _collect_available_tools(self) -> tuple[int, list[str]]:
        banner_names = self._banner_snapshot_tool_names()
        if banner_names:
            return len(banner_names), banner_names
        return self._session_file_tool_names()

    def _banner_snapshot_tool_names(self) -> list[str]:
        """Tool names from cache/banner_snapshot.json, the live tool inventory."""
        return sorted(_tool_names_from_entries(self._banner_snapshot().get("tools")))

    def _collect_toolset_availability(self) -> ToolsetAvailability:
        return _toolset_availability(self._banner_snapshot())

    def _banner_snapshot(self) -> JsonMapping:
        path = self._paths.shared_path("cache", "banner_snapshot.json")
        if not _safe_child_path(path, self._paths.root_home):
            return {}
        return self._read_json_cached(path)

    def _session_file_tool_names(self) -> tuple[int, list[str]]:
        sessions_root = self._paths.profile_path("sessions")
        if not _safe_child_path(sessions_root, self._paths.profile_home):
            raise OSError("Refusing unsafe sessions directory")
        sessions_index = sessions_root / "sessions.json"
        if sessions_index.is_symlink() or not _path_resolves_under(sessions_index, sessions_root):
            raise OSError("Refusing unsafe sessions index")
        sessions_signature = _file_signature(sessions_index)
        sessions_data = self._read_json_cached(sessions_index)
        session_files: list[Path] = []
        for entry in sessions_data.values():
            if not isinstance(entry, dict) or "session_id" not in entry:
                continue
            session_file = sessions_root / f"session_{entry['session_id']}.json"
            if session_file.is_symlink() or not _path_resolves_under(session_file, sessions_root):
                raise OSError(f"Refusing unsafe session file: {session_file.name}")
            session_files.append(session_file)
        # Tool changes inside individual session_<sid>.json files must
        # invalidate the cache even when the index itself is not rewritten;
        # track each path with nanosecond mtime and size (not just the max) so
        # equal/coarse mtimes and filename swaps still invalidate correctly.
        # The directory mtime cannot replace these per-file stats: on POSIX it
        # only changes on create/delete/rename, never on a content-only edit.
        signatures = {str(path): _file_signature(path) for path in session_files}
        session_file_signatures = tuple(sorted(signatures.values(), key=str))
        cache_key = (sessions_signature, session_file_signatures)
        if sessions_signature is not None and self._available_tools_cache_key == cache_key:
            return self._available_tools_cache_value
        if not sessions_data:
            self._available_tools_cache_key = cache_key
            self._available_tools_cache_value = (0, [])
            return 0, []
        names: set[str] = set()
        # Cache the extracted names per file, not the parsed document: routing
        # every session file through the last-good file cache kept every session
        # JSON alive for the lifetime of the process.
        fresh_name_cache: dict[str, tuple[_FileSignature | None, tuple[str, ...]]] = {}
        for session_file in session_files:
            key = str(session_file)
            signature = signatures[key]
            cached = self._session_tool_names_cache.get(key)
            if cached is not None and signature is not None and cached[0] == signature:
                file_names = cached[1]
            else:
                file_names = tuple(
                    sorted(
                        _tool_names_from_entries(
                            _read_session_tools(session_file),
                            allow_bare_names=True,
                        )
                    )
                )
            fresh_name_cache[key] = (signature, file_names)
            names.update(file_names)
        self._session_tool_names_cache = fresh_name_cache
        tool_names = sorted(names)
        self._available_tools_cache_key = cache_key
        self._available_tools_cache_value = (len(tool_names), tool_names)
        return self._available_tools_cache_value

    def _collect_config(self) -> ConfigSummary:
        readout = self._read_config_yaml()
        if readout.error:
            raise RuntimeError(readout.error)
        cfg = readout.data
        config_backend_remote = self._config_backend_is_remote()
        if not cfg:
            return ConfigSummary(
                config_backend_remote=config_backend_remote,
            )
        model_cfg = _as_dict(cfg.get("model"))
        agent_cfg = _as_dict(cfg.get("agent"))
        comp_cfg = _as_dict(cfg.get("compression"))
        sec_cfg = _as_dict(cfg.get("security"))
        app_cfg = _as_dict(cfg.get("approvals"))
        smart_cfg = _as_dict(cfg.get("smart_model_routing"))
        provider_routing_cfg = _as_dict(cfg.get("provider_routing"))
        fallback_cfg = _as_dict(cfg.get("fallback_model"))
        dashboard_cfg = _as_dict(cfg.get("dashboard"))
        session_reset_cfg = _as_dict(cfg.get("session_reset"))
        memory_cfg = _as_dict(cfg.get("memory"))
        tool_search_cfg = _as_dict(cfg.get("tools")).get("tool_search")
        if not isinstance(tool_search_cfg, dict):
            tool_search_cfg = _as_dict(cfg.get("tool_search"))
        tool_search = _as_dict(tool_search_cfg)
        code_execution_cfg = _as_dict(cfg.get("code_execution"))
        kanban_cfg = _as_dict(cfg.get("kanban"))
        gateway_cfg = _as_dict(cfg.get("gateway"))
        auxiliary_cfg = _as_dict(cfg.get("auxiliary"))
        moa_cfg = _as_dict(cfg.get("moa"))
        moa_summary = _moa_config_summary(moa_cfg)
        dashboard_auth_provider = str(
            dashboard_cfg.get("auth_provider")
            or dashboard_cfg.get("auth")
            or self._env.get("HERMES_DASHBOARD_AUTH_PROVIDER", "")
        )
        return ConfigSummary(
            # Raw YAML may hold null or a wrong type for any of these keys; a
            # bare .get(key, default) would fail the whole config source.
            model=str(model_cfg.get("default") or ""),
            provider=str(model_cfg.get("provider") or ""),
            personality=_active_personality_name(cfg),
            max_turns=_coerce_int(agent_cfg.get("max_turns")),
            compression_threshold=_coerce_float(comp_cfg.get("threshold")),
            reasoning_effort=str(agent_cfg.get("reasoning_effort") or ""),
            security_redact=bool(sec_cfg.get("redact_secrets")),
            approvals_mode=str(app_cfg.get("mode") or ""),
            provider_routing_summary=_provider_routing_summary(provider_routing_cfg),
            smart_model_routing_enabled=bool(smart_cfg.get("enabled")),
            smart_model_routing_cheap_model=_provider_model_label(
                _as_dict(smart_cfg.get("cheap_model"))
            ),
            fallback_model_label=_provider_model_label(fallback_cfg),
            dashboard_theme=str(dashboard_cfg.get("theme") or ""),
            session_reset_mode=str(session_reset_cfg.get("mode") or ""),
            memory_provider=str(memory_cfg.get("provider") or ""),
            # These values come from the dashboard process environment, not Hermes runtime state.
            tool_gateway_domain=self._env.get("TOOL_GATEWAY_DOMAIN", ""),
            tool_gateway_scheme=self._env.get("TOOL_GATEWAY_SCHEME", ""),
            firecrawl_gateway_url=_redact_secret_url(self._env.get("FIRECRAWL_GATEWAY_URL", "")),
            tool_gateway_routes=self._collect_tool_gateway_routes(cfg),
            tool_search_enabled=str(tool_search.get("enabled") or ""),
            tool_search_threshold_pct=_coerce_int(tool_search.get("threshold_pct")),
            tool_search_default_limit=_coerce_int(tool_search.get("search_default_limit")),
            tool_search_max_limit=_coerce_int(tool_search.get("max_search_limit")),
            toolsets=[str(item) for item in _as_list(cfg.get("toolsets")) if item],
            code_execution_mode=str(code_execution_cfg.get("mode") or ""),
            code_execution_timeout=_coerce_int(code_execution_cfg.get("timeout")),
            code_execution_max_tool_calls=_coerce_int(code_execution_cfg.get("max_tool_calls")),
            dashboard_public_url=_redact_secret_url(str(dashboard_cfg.get("public_url") or "")),
            dashboard_auth_provider=dashboard_auth_provider,
            dashboard_basic_auth_configured=(
                bool(self._env.get("HERMES_DASHBOARD_BASIC_AUTH_USERNAME"))
                or bool(self._env.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"))
                or dashboard_auth_provider.endswith("basic")
                or dashboard_auth_provider == "basic"
            ),
            kanban_dispatch_in_gateway=bool(kanban_cfg.get("dispatch_in_gateway")),
            kanban_auto_decompose=bool(kanban_cfg.get("auto_decompose")),
            kanban_dispatch_interval_seconds=_coerce_int(
                kanban_cfg.get("dispatch_interval_seconds")
            ),
            kanban_failure_limit=_coerce_int(kanban_cfg.get("failure_limit")),
            gateway_strict_media_delivery=bool(gateway_cfg.get("strict")),
            gateway_trust_recent_files=bool(gateway_cfg.get("trust_recent_files")),
            gateway_trust_recent_files_seconds=_coerce_int(
                gateway_cfg.get("trust_recent_files_seconds")
            ),
            auxiliary_slots=sorted(str(name) for name in auxiliary_cfg if name),
            moa_default_preset=moa_summary["default_preset"],
            moa_active_preset=moa_summary["active_preset"],
            moa_preset_count=_coerce_int(moa_summary["preset_count"]),
            moa_reference_model_count=_coerce_int(moa_summary["reference_model_count"]),
            moa_aggregator_label=moa_summary["aggregator_label"],
            moa_save_traces=bool(moa_cfg.get("save_traces")),
            moa_trace_dir=str(moa_cfg.get("trace_dir") or ""),
            **_config_agent_limits(cfg),
            **_integration_flags(cfg),
            **_doctor_config_findings(cfg, probe_local_install_paths=self._is_default_home()),
            **_security_and_webapp_config(cfg),
            config_backend_remote=config_backend_remote,
        )

    def _config_backend_is_remote(self) -> bool:
        if (self._env.get("HERMES_CONFIG_BACKEND") or "").strip().lower() != "remote":
            return False
        if self._env_is_injected:
            return True
        return self._is_default_home()

    def _with_managed_config(self, current: ConfigSummary) -> ConfigSummary:
        present, locked = _read_managed_config(self._managed_config_file())
        return current.model_copy(
            update={"managed_config_present": present, "managed_locked_key_count": locked}
        )

    def _with_config_profile_posture(self, current: ConfigSummary) -> ConfigSummary:
        """Profile-scoped security & developer-tooling markers (advisory banner, webapp sign-in, LSP bins)."""
        profile_home = self._paths.profile_home
        advisory_seen = _read_advisory_banner_seen(
            self._paths.profile_path("cache", "advisory_banner_seen"), profile_home
        )
        webapp_registered = _read_webapp_sign_in_registered(
            self._paths.profile_path("webapp", "sign-in-registration.json"), profile_home
        )
        lsp_servers = _read_lsp_installed_servers(
            self._paths.profile_path("lsp", "bin"), profile_home
        )
        return current.model_copy(
            update={
                "security_advisory_banner_seen": advisory_seen,
                "webapp_sign_in_registered": webapp_registered,
                "lsp_installed_servers": lsp_servers,
            }
        )

    def _with_config_backups(self, current: ConfigSummary) -> ConfigSummary:
        """Group the point-in-time config copies recorded beside config.yaml.

        Upstream writes ``config.yaml.<reason>.<YYYYMMDD-HHMMSS>`` copies under
        ``<config dir>/backups/config`` (``hermes_cli/config_backups.py:29-69``),
        keeping the newest five per reason and skipping byte-identical repeats.
        The config path upstream copies is ``get_config_path()`` —
        ``hermes_constants.py:1430-1432`` — so the directory inherits whatever
        home that resolves to; hermesd keeps the ROOT copy on purpose, the same
        decision as the ``config`` source (see .codex/rules/source-ownership.md).

        Consequences worth rendering honestly: a "good" copy lands only when
        config.yaml's bytes change, so an old stamp means *unchanged*, not
        stale; and the stamps are the writer's local time.
        """
        backups_dir = self._paths.shared_path("backups", "config")
        if not _exists_strict(backups_dir) or not backups_dir.is_dir():
            return current.model_copy(
                update={
                    "config_backups_present": False,
                    "config_backup_groups": [],
                    "config_backup_groups_truncated": False,
                }
            )
        if backups_dir.is_symlink() or not _path_resolves_under(backups_dir, self._paths.root_home):
            # Same hardening as the curator run-dir scan: a planted symlink must
            # fail this source (keeping last-good) instead of being read.
            raise RuntimeError(f"unsafe config backups directory: {backups_dir.name}")
        # The directory scan is bounded before sorting: a hostile directory can
        # hold far more entries than the five-per-reason writer would leave.
        examined = _bounded_directory_paths(backups_dir, _CONFIG_BACKUP_ENTRY_LIMIT + 1)
        scan_truncated = len(examined) > _CONFIG_BACKUP_ENTRY_LIMIT
        entries = sorted(
            entry.name
            for entry in examined[:_CONFIG_BACKUP_ENTRY_LIMIT]
            if entry.is_file() and not entry.is_symlink()
        )
        groups, groups_truncated = _config_backup_groups(entries, now=self._clock())
        return current.model_copy(
            update={
                "config_backups_present": True,
                "config_backup_groups": groups,
                "config_backup_groups_truncated": scan_truncated or groups_truncated,
            }
        )

    def _collect_tool_gateway_routes(self, cfg: dict[str, Any]) -> list[ToolGatewayRoute]:
        token_present = bool(self._env.get("TOOL_GATEWAY_USER_TOKEN"))
        routes = []
        for tool_name in ("web", "image_gen", "tts", "browser"):
            tool_cfg = _as_dict(cfg.get(tool_name))
            mode = "gateway" if bool(tool_cfg.get("use_gateway")) else "direct"
            routes.append(
                ToolGatewayRoute(
                    tool=tool_name,
                    mode=mode,
                    token_present=token_present,
                )
            )
        return routes

    def _collect_cron(self) -> CronState:
        cfg = self._read_yaml_reporting_stale()
        cron_cfg = _as_dict(cfg.get("cron"))
        tick_path = self._paths.shared_path("cron", ".tick.lock")
        last_tick: float | None = None
        if _safe_child_path(tick_path, self._paths.root_home) and tick_path.exists():
            try:
                mtime = tick_path.stat().st_mtime
                last_tick = max(0.0, self._clock() - mtime)
            except OSError:
                pass

        jobs: list[CronJob] = []
        error_count = 0
        now = self._clock()
        jobs_path = self._paths.shared_path("cron", "jobs.json")
        data = (
            self._read_json_reporting_stale(jobs_path)
            if _safe_child_path(jobs_path, self._paths.root_home)
            else {}
        )
        if data:
            directory = self._read_json_confined(self._paths.shared_path("channel_directory.json"))
            for j in _as_list(data.get("jobs")):
                if not isinstance(j, dict):
                    continue
                state = str(j.get("state") or "")
                if j.get("last_status") == "error" or j.get("last_error"):
                    error_count += 1
                (
                    output_excerpt,
                    silent_run,
                    output_path,
                    output_mtime,
                ) = self._latest_cron_output_excerpt(
                    self._paths.shared_path("cron", "output"),
                    str(j.get("id") or ""),
                    self._log_tail_bytes,
                )
                last_status = j.get("last_status")
                # A raw null must fall back to the model default, not fail the
                # job; anything else is read strictly, like the sibling
                # no_agent/preflight_alerted flags in the same machine-written
                # record (`cron/jobs.py` stores `not paused` as a real bool).
                raw_enabled = j.get("enabled", True)
                enabled = True if raw_enabled is None else _coerce_bool(raw_enabled)
                dispatch_lateness, dispatch_kind = _cron_job_dispatch(j)
                repeat_times, repeat_completed = _cron_job_repeat(j)
                paused, paused_reason = _cron_job_paused(j)
                fire_claim_age, fire_claim_state = _cron_job_fire_claim(
                    j, now=now, pid_exists=self._pid_exists, hostname=self._hostname
                )
                pending_slot_at, pending_slot_age = _cron_job_pending_slot(j, now=now)
                fire_error, fire_error_age = _cron_job_fire_error(j, now=now)
                last_failure_detail, last_failure_age = _cron_job_last_failure(j, now=now)
                effective_model, model_source = _cron_job_model(j, cfg)
                unverified_deliveries = j.get("last_delivery_unverified")
                jobs.append(
                    CronJob(
                        job_id=str(j.get("id") or ""),
                        name=str(j.get("name") or ""),
                        schedule_display=str(j.get("schedule_display") or ""),
                        state=state,
                        enabled=enabled,
                        deliver=str(j.get("deliver") or ""),
                        delivery_target_label=_delivery_target_label(
                            directory,
                            str(j.get("deliver") or ""),
                        ),
                        latest_output_excerpt=output_excerpt,
                        latest_output_path=output_path,
                        latest_output_mtime=output_mtime,
                        silent_run=silent_run,
                        next_run_at=str(j.get("next_run_at") or ""),
                        last_status=str(last_status) if last_status is not None else None,
                        last_error=_redact_secret_text(str(j.get("last_error") or "")[:4096])[:400],
                        failure_streak=_coerce_int(j.get("failure_streak")),
                        paused=paused,
                        paused_reason=paused_reason,
                        last_delivery_error=_redact_secret_text(
                            str(j.get("last_delivery_error") or "")[:4096]
                        )[:400],
                        dispatch_lateness_seconds=dispatch_lateness,
                        dispatch_kind=dispatch_kind,
                        repeat_times=repeat_times,
                        repeat_completed=repeat_completed,
                        no_agent=_coerce_bool(j.get("no_agent")),
                        model=str(j.get("model") or ""),
                        provider=str(j.get("provider") or ""),
                        fire_claim_age_seconds=fire_claim_age,
                        fire_claim_state=fire_claim_state,
                        pending_slot_scheduled_at=pending_slot_at,
                        pending_slot_age_seconds=pending_slot_age,
                        last_fire_error=fire_error,
                        last_fire_error_age_seconds=fire_error_age,
                        preflight_alerted=_coerce_bool(j.get("preflight_alerted")),
                        last_failure_detail=last_failure_detail,
                        last_failure_age_seconds=last_failure_age,
                        unreachable_retry_count=_cron_job_unreachable_retry(j),
                        last_delivery_unverified=bool(_as_list(unverified_deliveries))
                        or _coerce_bool(unverified_deliveries),
                        effective_model=effective_model,
                        model_source=model_source,
                        quota_hold_until=_cron_job_quota_hold(j, now=now),
                    )
                )

        cron_dir = self._paths.shared_path("cron")
        root = self._paths.root_home
        heartbeat_age, last_success_age, heartbeat_pid = _cron_ticker_status(
            cron_dir, now=now, root=root
        )
        heartbeat_pid_alive = (
            self._process_alive(heartbeat_pid) if heartbeat_pid is not None else None
        )
        ticker_error, ticker_error_age = _cron_ticker_last_error(cron_dir, now=now, root=root)
        catch_up_count, catch_up_recorded = _cron_catch_up_occurrences(cron_dir, root)
        catch_up_missed, catch_up_missed_set = _cron_catch_up_policy(cron_cfg)
        disk_free_bytes: int | None = None
        statvfs = getattr(os, "statvfs", None)
        if statvfs is not None:
            stat_target = (
                cron_dir if _safe_child_path(cron_dir, root) and _exists_strict(cron_dir) else root
            )
            if _exists_strict(stat_target):
                with contextlib.suppress(OSError):
                    vfs = statvfs(stat_target)
                    disk_free_bytes = int(vfs.f_frsize) * int(vfs.f_bavail)
        disk_low_space = disk_free_bytes is not None and disk_free_bytes < 100 * 1024 * 1024
        return CronState(
            last_tick_ago_seconds=last_tick,
            ticker_heartbeat_age_seconds=heartbeat_age,
            ticker_heartbeat_pid=heartbeat_pid,
            ticker_heartbeat_pid_alive=heartbeat_pid_alive,
            ticker_last_success_age_seconds=last_success_age,
            ticker_health=_cron_ticker_health(
                heartbeat_age,
                last_success_age,
                heartbeat_pid_alive=heartbeat_pid_alive,
                ticker_error_recorded=bool(ticker_error),
            ),
            ticker_last_error=ticker_error,
            ticker_last_error_age_seconds=ticker_error_age,
            catch_up_occurrences=catch_up_count,
            catch_up_occurrences_recorded=catch_up_recorded,
            catch_up_missed=catch_up_missed,
            catch_up_missed_set=catch_up_missed_set,
            job_count=len(jobs),
            error_count=error_count,
            max_parallel_jobs=_coerce_int(cron_cfg.get("max_parallel_jobs")),
            wrap_response=bool(cron_cfg.get("wrap_response")),
            provider=str(cron_cfg.get("provider") or "builtin"),
            chronos_configured=_chronos_configured(_as_dict(cron_cfg.get("chronos"))),
            chronos_portal_configured=bool(_as_dict(cron_cfg.get("chronos")).get("portal_url")),
            chronos_callback_configured=bool(_as_dict(cron_cfg.get("chronos")).get("callback_url")),
            chronos_audience_configured=bool(
                _as_dict(cron_cfg.get("chronos")).get("expected_audience")
            ),
            chronos_jwks_configured=bool(_as_dict(cron_cfg.get("chronos")).get("nas_jwks_url")),
            suggestion_count=_cron_suggestion_count(cron_dir),
            disk_free_bytes=disk_free_bytes,
            disk_low_space=disk_low_space,
            jobs=jobs,
        )

    def _with_cron_admissions(self, cron: CronState) -> CronState:
        return cron.model_copy(
            update=_read_cron_admissions(
                self._paths.shared_path("cron"), self._paths.root_home, now=self._clock()
            )
        )

    def _with_cron_cancels(self, cron: CronState) -> CronState:
        count = _read_cron_cancels(
            self._paths.shared_path("cron"), self._paths.root_home, now=self._clock()
        )
        return cron.model_copy(update={"cancel_pending_count": count})

    def _with_cron_dispatch_hold(self, cron: CronState) -> CronState:
        active, age = _read_cron_dispatch_held(
            self._paths.shared_path("cron"), self._paths.root_home, now=self._clock()
        )
        return cron.model_copy(update={"dispatch_held": active, "dispatch_held_age_seconds": age})

    def _with_cron_notepad(self, cron: CronState) -> CronState:
        db_path = self._paths.shared_path("cron", "notepad.db")
        root = self._paths.root_home
        if not _safe_or_absent_child_path(db_path, root):
            raise RuntimeError("unsafe cron notepad database path")
        last = self._last_good_by_source.get("cron_notepad")
        if not self._present_or_confirmed_absent(
            "cron/notepad.db",
            _exists_strict(db_path),
            had_last_good=last is not None and last.notepad_present,
        ):
            self._sqlite_summary_cache.pop(db_path, None)
            return cron
        update = self._cached_sqlite_summary(db_path, lambda: _read_cron_notepad(db_path, root))
        return cron.model_copy(update=update)

    def _collect_cron_executions(self, cron: CronState) -> CronExecutionsState:
        """Execution history and incidents, named from the already-collected jobs."""
        job_names = {job.job_id: job.name for job in cron.jobs if job.job_id}
        db_path = self._paths.shared_path("cron", "executions.db")
        # A symlink is an unsafe replacement even when its target is absent.
        if not db_path.is_symlink() and not _exists_strict(db_path):
            return CronExecutionsState()
        if not _safe_child_path(db_path, self._paths.root_home):
            last = self._last_good_by_source.get("cron_executions")
            if last is not None and last.db_present:
                raise RuntimeError("cron/executions.db replaced by unsafe path")
            return CronExecutionsState()
        config = self._read_config_yaml()
        env_settings = (
            None
            if config.error
            else _read_cron_timeout_env(self._paths.shared_path(".env"), self._paths.root_home)
        )
        return _read_cron_executions_state(
            db_path,
            job_names,
            now=self._clock(),
            root=self._paths.root_home,
            wedge_timeout=None
            if env_settings is None
            else _cron_wedge_timeout(self._env, _as_dict(config.data.get("cron")), env_settings),
            pid_exists=self._pid_exists,
            process_start_times=self._process_start_times,
        )

    def _collect_cron_usage(self, cron: CronState) -> CronUsageState:
        """Per-job token rollup from ``cron/usage_audit.jsonl``.

        Upstream appends one line per fire at ``get_hermes_home()/cron``
        (``_usage_audit_path``, ``cron/scheduler.py:1196-1197``; record keys
        ``_FireAudit.write``, ``:2415-2433``); read from the root store with the
        rest of ``cron``. The capped-tail parse is cached by file signature.
        """
        path = self._paths.shared_path("cron", "usage_audit.jsonl")
        if not _exists_strict(path):
            return CronUsageState()
        if not _safe_child_path(path, self._paths.root_home):
            raise RuntimeError("cron/usage_audit.jsonl escapes the Hermes home")
        audit = self._signature_cached(
            "cron_usage_audit", path, lambda: _read_usage_audit_records(path)
        )
        job_names = {job.job_id: job.name for job in cron.jobs if job.job_id and job.name}
        return _cron_usage_state(audit, job_names, now=self._clock())

    def _last_cron_deliveries(self) -> CronDeliveryQueueState:
        cached = self._cron_delivery_cache
        now = self._clock()
        if cached is not None and cached[1].covers_window(now):
            return cached[1].at(now)
        last = self._last_good_by_source.get("cron_deliveries")
        return last if isinstance(last, CronDeliveryQueueState) else CronDeliveryQueueState()

    def _collect_cron_deliveries(self) -> CronDeliveryQueueState:
        """The cron delivery handoff queue, ``cron/deliveries.db``.

        Upstream resolves ``get_hermes_home()/cron/deliveries.db``
        (``queue_path``, ``cron/delivery_queue.py:74-80``); read from the root
        store with the rest of ``cron``.
        """
        db_path = self._paths.shared_path("cron", "deliveries.db")
        if not db_path.is_symlink() and not _exists_strict(db_path):
            self._cron_delivery_cache = None
            return CronDeliveryQueueState()
        if not _safe_child_path(db_path, self._paths.root_home) or not db_path.is_file():
            raise RuntimeError("cron/deliveries.db replaced by unsafe path")
        signature = _read_db_source_signature(db_path)
        now = self._clock()
        cached = self._cron_delivery_cache
        if (
            cached is not None
            and cached[0] == signature
            and cached[1].failure_epochs is not None
            and cached[1].covers_window(now)
        ):
            return cached[1].at(now)
        readout = _read_cron_delivery_readout(
            db_path, now=now, protected_home=self._paths.root_home
        )
        stable = _read_db_source_signature(db_path) == signature
        self._cron_delivery_cache = (signature if stable else None, readout)
        return readout.at(now)

    def _collect_cron_bot_chat(self) -> CronBotChatState:
        """Deferred Bot Chat receipts under ``cron/bot_chat_pending/``.

        Upstream writes ``get_hermes_home()/cron/bot_chat_pending/<key>.json``
        (``_root``/``defer``, ``cron/bot_chat_delivery.py:24-25,60-82``) and
        never prunes it; read from the root store with the rest of ``cron``.
        """
        root_dir = self._paths.shared_path("cron", "bot_chat_pending")
        if not _exists_strict(root_dir):
            return CronBotChatState()
        if not _safe_child_path(root_dir, self._paths.root_home) or not root_dir.is_dir():
            raise RuntimeError("cron/bot_chat_pending escapes the Hermes home")
        return _read_cron_bot_chat(root_dir, now=self._clock(), cache=self._bot_chat_cache)

    def _collect_cron_recovery(self) -> CronRecoveryState:
        """Fire-path recovery ledgers under ``cron/``.

        Upstream appends ``persisted_error_recoveries.jsonl`` and
        ``timezone_migration_catchups.jsonl`` to ``_current_cron_store().cron_dir``
        (``cron/jobs.py:1011-1036,1110-1126``) and ``inflight_forced_releases.jsonl``
        to ``get_hermes_home()/cron`` (``cron/scheduler.py:868-884``); read from
        the root store with the rest of ``cron``. Each capped-tail parse is
        cached by file signature.
        """
        ledgers = []
        for name, label, stamp_key in _RECOVERY_LEDGERS:
            path = self._paths.shared_path("cron", name)
            if not _exists_strict(path):
                continue
            if not _safe_child_path(path, self._paths.root_home):
                raise RuntimeError(f"cron/{name} escapes the Hermes home")
            kind = name.removesuffix(".jsonl")
            read = self._signature_cached(
                "cron_recovery",
                path,
                functools.partial(_read_recovery_ledger, path, kind, stamp_key),
            )
            ledgers.append(_recovery_ledger(read, kind, label, now=self._clock()))
        return CronRecoveryState(ledgers=ledgers)

    def _collect_channels(self, gateway: GatewayState) -> ChannelDirectoryState:
        directory_path = self._paths.shared_path("channel_directory.json")
        directory = (
            self._read_json_reporting_stale(directory_path)
            if _safe_child_path(directory_path, self._paths.root_home)
            else {}
        )
        aliases = _as_dict(
            self._read_json_confined(self._paths.shared_path("channel_aliases.json"))
        )
        platforms = _as_dict(directory.get("platforms"))
        gateway_states = {platform.name: platform.state for platform in gateway.platforms}
        missing_platforms = sorted(name for name in gateway_states if name not in platforms)
        platform_infos: list[ChannelPlatformInfo] = []
        for name, raw_entries in sorted(platforms.items()):
            entries = raw_entries if isinstance(raw_entries, list) else []
            states = sorted(
                {
                    str(_as_dict(entry).get("state") or "")
                    for entry in entries
                    if str(_as_dict(entry).get("state") or "")
                }
            )
            gateway_state = gateway_states.get(str(name), "")
            if gateway_state and gateway_state not in states:
                states.append(gateway_state)
            platform_infos.append(
                ChannelPlatformInfo(
                    name=str(name),
                    entry_count=len(entries),
                    states=states,
                    connected=gateway_state == "connected",
                    capabilities=_channel_capabilities(str(name)),
                    family_label=_platform_family_label(str(name)),
                )
            )
        for name in missing_platforms:
            platform_infos.append(
                ChannelPlatformInfo(
                    name=name,
                    states=[gateway_states[name]] if gateway_states[name] else [],
                    connected=gateway_states[name] == "connected",
                    capabilities=_channel_capabilities(name),
                    family_label=_platform_family_label(name),
                    missing_from_directory=True,
                )
            )
        return ChannelDirectoryState(
            updated_at=str(directory.get("updated_at") or ""),
            platform_count=len(platform_infos),
            alias_count=sum(len(_as_dict(entries)) for entries in aliases.values()),
            alias_platform_count=sum(1 for entries in aliases.values() if _as_dict(entries)),
            stale_alias_count=_stale_alias_count(aliases),
            missing_directory_platforms=missing_platforms,
            platforms=platform_infos,
        )

    def _kanban_read_path(self, db_path: Path) -> tuple[Path, bool]:
        """A path to read kanban.db from, copying its WAL at most once per change.

        Three readers touch this database in a refresh — the board state, one
        summary per board, and the notify subscriptions — and each used to
        snapshot the WAL on its own, copying a multi-megabyte file per reader.
        The snapshot is keyed by the source's mtime (db plus sidecar) and shared
        by all of them; without a WAL there is nothing to copy and the real path
        is returned.

        The second element says whether the first is that shared snapshot. A
        snapshot may be opened ``mode=ro`` directly (``resolved=True``). A real
        path must go through the ordinary route (``resolved=False``), whose
        sidecar check re-runs and whose immutable open neither recreates
        ``-wal``/``-shm`` beside the monitored database — a write into the
        Hermes home, and a failure on SQLite builds that refuse read-only WAL
        opens — nor serves stale data when a WAL appears mid-refresh.
        """
        key = _db_source_signature(db_path)
        cached = self._kanban_snapshots.get(db_path)
        if cached is not None and key is not None and cached[0] == key:
            # owner is a TemporaryDirectory exactly when the path is a snapshot.
            return cached[1], cached[2] is not None
        if cached is not None:
            owner = cached[2]
            if owner is not None:
                owner.cleanup()
            del self._kanban_snapshots[db_path]
        snapshot = _snapshot_wal_if_present(db_path, protected_home=self._paths.root_home)
        if snapshot is None:
            self._kanban_snapshots[db_path] = (key, db_path, None)
            return db_path, False
        snapshot_dir, snapshot_db = snapshot
        self._kanban_snapshots[db_path] = (key, snapshot_db, snapshot_dir)
        return snapshot_db, True

    def _collect_kanban(self) -> KanbanState:
        cfg = self._read_yaml_reporting_stale()
        kanban_cfg = _as_dict(cfg.get("kanban"))
        db_path = self._paths.shared_path("kanban.db")
        symlinked = db_path.is_symlink()
        base_state = KanbanState(
            db_present=symlinked or _exists_strict(db_path),
            current_board=self._read_current_kanban_board(),
            dispatch_in_gateway=bool(kanban_cfg.get("dispatch_in_gateway")),
            dispatch_interval_seconds=_coerce_int(kanban_cfg.get("dispatch_interval_seconds")),
            claim_ttl_seconds=_kanban_claim_ttl_seconds(kanban_cfg),
            auto_decompose=bool(kanban_cfg.get("auto_decompose")),
            failure_limit=_coerce_int(kanban_cfg.get("failure_limit")),
        )
        last_kanban = self._last_good_by_source.get("kanban")
        if not self._present_or_confirmed_absent(
            "kanban.db",
            base_state.db_present,
            had_last_good=last_kanban is not None and last_kanban.db_present,
        ):
            return self._with_kanban_boards(base_state)
        if symlinked or not _path_resolves_under(db_path, self._paths.root_home):
            if last_kanban is not None and last_kanban.db_present:
                raise RuntimeError("kanban.db replaced by unsafe path")
            # Keep the rejected entry out of the last-good database baseline.
            return self._with_kanban_boards(base_state.model_copy(update={"db_present": False}))
        read_path, snapshotted = self._kanban_read_path(db_path)
        return self._with_kanban_boards(
            _read_kanban_state(
                read_path,
                base_state,
                now=self._clock(),
                resolved=snapshotted,
                protected_home=self._paths.root_home,
            )
        )

    def _read_current_kanban_board(self) -> str:
        path = self._paths.shared_path("kanban", "current")
        last_kanban = self._last_good_by_source.get("kanban")
        if path.is_symlink() or not _path_resolves_under(path, self._paths.root_home):
            if last_kanban is not None and last_kanban.current_board:
                raise RuntimeError("kanban current board replaced by unsafe path")
            return ""
        had_last_good = last_kanban is not None and bool(last_kanban.current_board)
        try:
            # A FIFO here has no writer to satisfy the open; the regular-file
            # guard refuses it before the collector thread can block on one.
            with _open_regular_file(path) as handle:
                raw = handle.read(_MAX_TEXT_READ_BYTES)
        except FileNotFoundError:
            self._present_or_confirmed_absent(
                "kanban current board", False, had_last_good=had_last_good
            )
            return ""
        except OSError:
            if had_last_good:
                raise
            return ""
        self._present_or_confirmed_absent("kanban current board", True, had_last_good=had_last_good)
        return raw.decode("utf-8", errors="replace").strip()

    def _with_kanban_boards(self, state: KanbanState) -> KanbanState:
        boards = list(state.boards)
        archived_slugs: set[str] = set()
        archive_slugs: set[str] = set()
        archive_seen = False
        active_slugs: set[str] = set()

        boards_dir = self._paths.shared_path("kanban", "boards")
        if (
            boards_dir.exists()
            and boards_dir.is_dir()
            and not boards_dir.is_symlink()
            and _path_resolves_under(boards_dir, self._paths.root_home)
        ):
            for board_dir in sorted(_bounded_directory_paths(boards_dir, _BOUNDED_SCAN_LIMIT)):
                if not board_dir.is_dir() or board_dir.is_symlink():
                    continue
                if board_dir.name == "_archived":
                    archive_seen = True
                    try:
                        for child in _bounded_directory_paths(board_dir, _BOUNDED_SCAN_LIMIT):
                            if _is_directory_strict(child):
                                archive = re.fullmatch(r"(.+)-[0-9]{9,}(?:-[0-9]+)?", child.name)
                                archive_slugs.add(archive[1] if archive else child.name)
                    except (FileNotFoundError, NotADirectoryError):
                        # Removed mid-scan: confirmed absence, not a failure.
                        archive_slugs.clear()
                        self._kanban_archive_slugs = frozenset()
                    except OSError as exc:
                        # An unreadable archive is a failed read, not "no
                        # archives": disclose it and keep the last-good set.
                        self._kanban_board_errors.append(f"_archived: {_safe_exception_text(exc)}")
                        archive_slugs |= self._kanban_archive_slugs
                    else:
                        self._kanban_archive_slugs = frozenset(archive_slugs)
                    archived_slugs |= archive_slugs
                    continue
                slug = board_dir.name
                if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", slug) or slug == "default":
                    continue
                board_meta_path = board_dir / "board.json"
                if (
                    not _safe_child_path(board_meta_path, self._paths.root_home)
                    or not board_meta_path.is_file()
                ):
                    continue
                if _coerce_bool(self._read_json_cached(board_meta_path).get("archived")):
                    archived_slugs.add(slug)
                    continue
                active_slugs.add(slug)
                db_path = board_dir / "kanban.db"
                if (
                    not db_path.exists()
                    or db_path.is_symlink()
                    or not _path_resolves_under(db_path, self._paths.root_home)
                ):
                    board = self._kanban_board_cache.get(slug) or KanbanBoardSummary(slug=slug)
                    boards.append(board.model_copy(update={"current": slug == state.current_board}))
                    continue
                try:
                    read_path, snapshotted = self._kanban_read_path(db_path)
                    summary = _read_kanban_board_summary(
                        read_path,
                        slug=slug,
                        current=slug == state.current_board,
                        now=self._clock(),
                        resolved=snapshotted,
                        protected_home=self._paths.root_home,
                    )
                except (sqlite3.Error, OSError) as exc:
                    self._kanban_board_errors.append(f"{slug}: {_safe_exception_text(exc)}")
                    cached = self._kanban_board_cache.get(slug)
                    if cached is not None:
                        boards.append(
                            cached.model_copy(update={"current": slug == state.current_board})
                        )
                    continue
                self._kanban_board_cache[slug] = summary
                boards.append(summary)
        if not archive_seen:
            # A removed archive must not be revived by a later read failure.
            self._kanban_archive_slugs = frozenset()
        return state.model_copy(
            update={
                "board_count": len(boards),
                "archived_board_count": len(archived_slugs),
                "current_board_archived": state.current_board in archived_slugs
                and state.current_board not in active_slugs,
                "boards": boards,
            }
        )

    def _with_kanban_artifacts(self, state: KanbanState) -> KanbanState:
        fields = _read_kanban_dir_depth(self._paths.shared_path("kanban"), self._paths.root_home)
        return state.model_copy(update=fields)

    def _with_kanban_notify(self, state: KanbanState) -> KanbanState:
        """Merge notify-subscription health into the board state.

        Both the store and the profile names live at the root: kanban.db is
        root-anchored upstream ("Shared across profiles BY DESIGN",
        ``hermes_cli/kanban_db.py:399-407``) and ``profiles/`` is the root
        profile store. An absent or unsafe kanban.db reads as no
        subscriptions; the kanban source itself reports path problems.
        """
        db_path = self._paths.shared_path("kanban.db")
        if (
            db_path.is_symlink()
            or not _exists_strict(db_path)
            or not _path_resolves_under(db_path, self._paths.root_home)
        ):
            return state
        read_path, snapshotted = self._kanban_read_path(db_path)
        return state.model_copy(
            update=_read_kanban_notify(
                read_path,
                known_profiles=self._kanban_notifier_profile_names(),
                resolved=snapshotted,
                protected_home=self._paths.root_home,
            )
        )

    def _with_kanban_worker_identity(self, state: KanbanState) -> KanbanState:
        """Verify each listed worker pid against its ``worker_started_at``.

        Upstream refuses to trust bare pid existence: ``_worker_alive`` requires
        the pid AND its spawn fingerprint to agree (``hermes_cli/
        kanban_db_dispatch.py:381-413``, columns ``hermes_cli/kanban_db.py:
        897-904,1011-1015``). The pids come from the rows the ``kanban`` source
        already read; only one batched start-time probe runs per pass.
        """
        task_lists = (state.active_tasks, state.problem_tasks, state.recent_tasks)
        pairs = {
            (task.worker_pid, task.worker_started_at) for tasks in task_lists for task in tasks
        } | {(run.worker_pid, run.worker_started_at) for run in state.recent_runs}
        pids = sorted({pid for pid, _ in pairs if pid > 0})
        observed = self._process_start_times(pids) if pids else {}
        epoch = _current_instantiation_epoch() if any("|" in item for _, item in pairs) else ""
        verdicts = {
            pair: _kanban_worker_identity(
                pair[0], pair[1], observed, self._pid_exists, current_epoch=epoch
            )
            for pair in pairs
        }
        return self._kanban_with_verdicts(
            state,
            verdicts,
            reused_count=sum(
                1 for verdict in verdicts.values() if verdict is WorkerIdentity.REUSED
            ),
        )

    def _last_kanban_worker_identity(self, state: KanbanState) -> KanbanState:
        """Re-apply the last verdicts onto the fresh rows, keyed by pid and fingerprint."""
        last: KanbanState | None = self._last_good_by_source.get("kanban_worker_identity")
        if last is None:
            return state
        verdicts = {
            (task.worker_pid, task.worker_started_at): task.worker_identity
            for tasks in (last.active_tasks, last.problem_tasks, last.recent_tasks)
            for task in tasks
        } | {
            (run.worker_pid, run.worker_started_at): run.worker_identity for run in last.recent_runs
        }
        return self._kanban_with_verdicts(
            state, verdicts, reused_count=last.worker_pid_reused_count
        )

    @staticmethod
    def _kanban_with_verdicts(
        state: KanbanState,
        verdicts: Mapping[tuple[int, str], WorkerIdentity],
        *,
        reused_count: int,
    ) -> KanbanState:
        def tasks(entries: list[KanbanTaskSummary]) -> list[KanbanTaskSummary]:
            return [
                task.model_copy(
                    update={
                        "worker_identity": verdicts.get(
                            (task.worker_pid, task.worker_started_at), WorkerIdentity.NONE
                        )
                    }
                )
                for task in entries
            ]

        runs = [
            run.model_copy(
                update={
                    "worker_identity": verdicts.get(
                        (run.worker_pid, run.worker_started_at), WorkerIdentity.NONE
                    )
                }
            )
            for run in state.recent_runs
        ]
        return state.model_copy(
            update={
                "active_tasks": tasks(state.active_tasks),
                "problem_tasks": tasks(state.problem_tasks),
                "recent_tasks": tasks(state.recent_tasks),
                "recent_runs": runs,
                # Distinct (pid, fingerprint) pairs: a task and its run share one.
                "worker_pid_reused_count": reused_count,
            }
        )

    def _kanban_notifier_profile_names(self) -> frozenset[str] | None:
        """Profile names under the root ``profiles/`` store, or None when the
        store cannot be read safely (orphan detection stays silent rather than
        reporting every stamped subscription orphaned)."""
        listing = self._read_named_profiles()
        if listing is None or listing.truncated:
            return None
        return frozenset(path.name for path in listing.live)

    def _collect_operations(
        self,
        background_processes: list[BackgroundProcessInfo],
    ) -> OperationsState:
        dashboard_process_count = sum(
            1 for process in background_processes if _is_dashboard_process(process.command)
        )
        desktop_stamp = self._read_json_confined(
            self._paths.shared_path("desktop-build-stamp.json")
        )
        stamp_label = str(
            desktop_stamp.get("version")
            or desktop_stamp.get("stamp")
            or desktop_stamp.get("builtAt")
            or desktop_stamp.get("built_at")
            or desktop_stamp.get("created_at")
            or str(desktop_stamp.get("contentHash") or "")[:12]
            or ""
        )
        web_ui_stamp = self._read_json_confined(self._paths.shared_path("web-ui-build-stamp.json"))
        subagent_timeout_count = 0
        profile_logs = self._paths.profile_path("logs")
        if _safe_child_path(profile_logs, self._paths.profile_home) and profile_logs.is_dir():
            with contextlib.suppress(OSError), os.scandir(profile_logs) as entries:
                for entry in islice(entries, _BOUNDED_SCAN_LIMIT):
                    if (
                        entry.name.startswith("subagent-timeout-")
                        and entry.name.endswith(".log")
                        and not entry.is_symlink()
                        and entry.is_file(follow_symlinks=False)
                    ):
                        subagent_timeout_count += 1
        pr_monitors, pr_monitor_scan_incomplete = self._collect_pr_monitors()
        operations = OperationsState(
            dashboard_process_count=dashboard_process_count,
            desktop_build_stamp=stamp_label,
            model_caches=self._collect_model_caches(),
            pr_monitors=pr_monitors,
            pr_monitor_scan_incomplete=pr_monitor_scan_incomplete,
            web_ui_build_hash=str(web_ui_stamp.get("contentHash") or "")[:12],
            web_ui_built_age_seconds=_iso_age_seconds(
                str(web_ui_stamp.get("builtAt") or ""), self._clock()
            ),
            subagent_timeout_log_count=subagent_timeout_count,
        )
        operations = self._with_response_store(operations)
        operations = self._with_verification_evidence(operations)
        operations = self._with_goals(operations)
        operations = self._with_projects(operations)
        # Two small marker stats that belong with the panel's forensics rows:
        # the PROFILE checkpoint auto-prune marker and the ROOT corrupt
        # spawn-ledger parking bay. Both degrade to "absent", never to an error.
        return operations.model_copy(
            update={
                **_read_checkpoint_prune_marker(
                    self._paths.profile_path("checkpoints", ".last_prune"),
                    self._paths.profile_home,
                    now=self._clock(),
                    interval_seconds=_checkpoint_prune_interval_seconds(self._read_yaml_cached()),
                ),
                **_read_corrupt_ledger_marker(
                    self._paths.shared_path("spawn-ledger.json.corrupt"),
                    self._paths.root_home,
                    now=self._clock(),
                ),
            }
        )

    def _with_response_store(self, operations: OperationsState) -> OperationsState:
        """Read PROFILE-scoped ``response_store.db`` (``gateway/platforms/api_server.py:714``)."""
        db_path = self._paths.profile_path("response_store.db")
        last = self._last_good_by_source.get("operations")
        if not self._present_or_confirmed_absent(
            db_path.name,
            db_path.is_symlink() or _exists_strict(db_path),
            had_last_good=last is not None and last.response_store_present,
        ):
            self._sqlite_summary_cache.pop(db_path, None)
            return operations
        if db_path.is_symlink() or not _path_resolves_under(db_path, self._paths.profile_home):
            if last is not None and last.response_store_present:
                raise RuntimeError("response_store.db replaced by unsafe path")
            return operations
        update = self._cached_sqlite_summary(db_path, lambda: self._response_store_fields(db_path))
        return operations.model_copy(update=update)

    def _response_store_fields(self, db_path: Path) -> dict[str, Any]:
        with _connect_readonly_sqlite(db_path, protected_home=self._paths.root_home) as conn:
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            response_id_column = next(
                (
                    column
                    for column in ("response_id", "id")
                    if _column_exists(conn, "responses", column)
                ),
                None,
            )
            if response_id_column is not None:
                counts = conn.execute(
                    f"SELECT SUM({response_id_column} NOT GLOB 'idem:*'), "
                    f"SUM({response_id_column} GLOB 'idem:*') FROM responses"
                ).fetchone()
                response_count, response_idem_count = (int(count or 0) for count in counts)
            else:
                response_count = _table_count_or_zero(conn, "responses")
                response_idem_count = 0
            if _column_exists(conn, "response_keys", "settled_at"):
                unsettled_key_count = _count_rows(
                    conn, "SELECT COUNT(*) FROM response_keys WHERE settled_at IS NULL"
                )
            else:
                unsettled_key_count = _table_count_or_zero(conn, "response_keys")
            return {
                "response_store_present": True,
                "conversation_count": _table_count_or_zero(conn, "conversations"),
                "response_count": response_count,
                "response_idem_count": response_idem_count,
                "response_unsettled_key_count": unsettled_key_count,
                "response_store_size_bytes": _file_size(db_path),
            }

    def _cached_sqlite_summary(
        self, db_path: Path, read: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """Reuse only content-derived aggregates from an unchanged local DB and its sidecars."""
        signature = _read_db_source_signature(db_path)
        cached = self._sqlite_summary_cache.get(db_path)
        if cached is not None and cached[0] == signature:
            return cached[1]
        fields = read()
        if _read_db_source_signature(db_path) == signature:
            self._sqlite_summary_cache[db_path] = (signature, fields)
        return fields

    def _with_verification_evidence(self, operations: OperationsState) -> OperationsState:
        db_path = self._paths.profile_path("verification_evidence.db")
        last = self._last_good_by_source.get("operations")
        if not self._present_or_confirmed_absent(
            db_path.name,
            db_path.is_symlink() or _exists_strict(db_path),
            had_last_good=last is not None and last.verification_db_present,
        ):
            return operations
        # Confined to profile_home, not root_home: a path that resolves into a
        # *sibling* profile is still under the root, and this source is
        # profile-scoped (see .codex/rules/source-ownership.md).
        if db_path.is_symlink() or not _path_resolves_under(db_path, self._paths.profile_home):
            if last is not None and last.verification_db_present:
                raise RuntimeError("verification_evidence.db replaced by unsafe path")
            return operations
        with _connect_readonly_sqlite(db_path, protected_home=self._paths.root_home) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            return _read_verification_evidence(conn, operations)

    def _last_moa_traces(self, operations: OperationsState) -> OperationsState:
        retained = self._last_source_fields("moa_traces", operations, _MOA_TRACE_FIELDS)
        return retained.model_copy(update={"moa_trace_scan_status": "unreadable"})

    def _with_moa_traces(self, operations: OperationsState) -> OperationsState:
        cfg = self._read_yaml_reporting_stale()
        moa_cfg = _as_dict(cfg.get("moa"))
        trace_dir_value = str(moa_cfg.get("trace_dir") or "")
        trace_dir = (
            Path(trace_dir_value).expanduser()
            if trace_dir_value
            else self._paths.shared_path("moa-traces")
        )
        if not trace_dir.is_absolute():
            trace_dir = self._paths.shared_path(trace_dir_value)
        last = self._last_good_by_source.get("moa_traces")
        had_last_good = last is not None and bool(last.moa_trace_count)
        if not self._present_or_confirmed_absent(
            "MoA trace directory",
            trace_dir.is_symlink() or _exists_strict(trace_dir),
            had_last_good=had_last_good,
        ):
            return operations
        if (
            trace_dir.is_symlink()
            or not _path_resolves_under(trace_dir, self._paths.root_home)
            or not trace_dir.is_dir()
        ):
            if had_last_good:
                raise RuntimeError("MoA trace directory became unsafe")
            return operations
        # Bounded like the sibling cache scans: the directory is untrusted and
        # listed every refresh.
        entries = _bounded_directory_paths(trace_dir, _BOUNDED_SCAN_LIMIT)
        # Reaching the limit leaves completeness unverified without another visit.
        scan_status = "incomplete" if len(entries) == _BOUNDED_SCAN_LIMIT else "complete"
        traces = [
            path
            for path in entries
            if path.name.endswith(".jsonl")
            and _is_regular_file_strict(path)
            and _path_resolves_under(path, self._paths.root_home)
        ]
        if not traces:
            return operations.model_copy(update={"moa_trace_scan_status": scan_status})
        # A trace deleted after the listing stats as mtime 0 rather than raising;
        # one rotated away between selection and read yields to the next newest.
        # Other read errors still fail the source to its last-good details.
        while True:
            newest = max(traces, key=_safe_mtime)
            try:
                latest_record = _moa_latest_record_summary(newest, self._log_tail_bytes)
                break
            except FileNotFoundError:
                traces.remove(newest)
                if not traces:
                    return operations.model_copy(update={"moa_trace_scan_status": scan_status})
        return operations.model_copy(
            update={
                "moa_trace_count": len(traces),
                "moa_trace_scan_status": scan_status,
                "moa_trace_size_bytes": sum(_file_size(path) for path in traces),
                "moa_trace_newest_session_id": newest.stem,
                "moa_trace_newest_mtime": _mtime(newest),
                "moa_trace_latest_record_summary": latest_record[0],
                "moa_trace_latest_record_keys": latest_record[1],
            }
        )

    def _with_projects(self, operations: OperationsState) -> OperationsState:
        db_path = self._paths.profile_path("projects.db")
        last = self._last_good_by_source.get("operations")
        if not self._present_or_confirmed_absent(
            db_path.name,
            db_path.is_symlink() or _exists_strict(db_path),
            had_last_good=last is not None and last.projects_db_present,
        ):
            return operations
        # Confined to profile_home, not root_home: a sibling profile's projects.db
        # is still under the root, and this source is profile-scoped.
        if db_path.is_symlink() or not _path_resolves_under(db_path, self._paths.profile_home):
            if last is not None and last.projects_db_present:
                raise RuntimeError("projects.db replaced by unsafe path")
            return operations
        with _connect_readonly_sqlite(db_path, protected_home=self._paths.root_home) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            return _read_projects_state(conn, operations, self._paths)

    def _with_goals(self, operations: OperationsState) -> OperationsState:
        """Apply every state.db-backed operations source from one open.

        Goals, delegations and DB-maintenance metadata all live in state.db, so
        they share the single (signature-cached) readout with the gateway ledgers
        rather than taking a WAL snapshot each.
        """
        last = self._last_good_by_source.get("operations")
        readout = self._state_db_for(
            "operations",
            "state.db operations data",
            had_last_good=last is not None
            and bool(last.goal_count or last.delegation_count or last.state_db_schema_version),
        )
        if readout is None:
            return operations
        db_path = self._paths.profile_path("state.db")
        update = _state_db_update(
            readout.state,
            now=self._clock(),
            pid_exists=self._pid_exists,
            process_start_times=self._process_start_times,
        )
        update["state_db_size_bytes"] = _file_size(db_path)
        update["state_db_wal_size_bytes"] = _file_size(db_path.with_name(f"{db_path.name}-wal"))
        update["delegation_live_log_count"] = _count_delegation_live_logs(
            self._paths.shared_path("cache", "delegation", "live"),
            self._paths.root_home,
        )
        return operations.model_copy(update=update)

    def _present_or_confirmed_absent(
        self, label: str, present: bool, *, had_last_good: bool
    ) -> bool:
        """Return ``present``, raising on the first absent pass after a good read.

        A second consecutive absent pass accepts the absence, so the source
        reports the file gone instead of staying failed forever.
        """
        if present or not had_last_good:
            self._absent_passes.pop(label, None)
            return present
        passes = self._absent_passes.get(label, 0) + 1
        self._absent_passes[label] = passes
        if passes < _ABSENCE_CONFIRM_PASSES:
            raise RuntimeError(f"{label} disappeared")
        return False

    def _state_db_for(
        self, source_name: str, label: str, *, had_last_good: bool
    ) -> _StateDbReadout | None:
        """The shared readout for one state.db source; None when absent or unsafe.

        An absent state.db goes through the absence guard; one made unsafe after
        a good read raises; a table-group error owned by this source re-raises.
        """
        db_path = self._paths.profile_path("state.db")
        present = db_path.is_symlink() or _exists_strict(db_path)
        if not self._present_or_confirmed_absent(label, present, had_last_good=had_last_good):
            return None
        readout = self._read_state_db()
        if readout is None:
            if had_last_good:
                raise RuntimeError(f"{label} became unsafe")
            return None
        readout.raise_for(source_name)
        return readout

    def _read_state_db(self) -> _StateDbReadout | None:
        """Operations tables and gateway ledgers from one state.db pass; None when absent.

        Runs on the connection HermesDB already holds for the very same
        state.db, so the WAL is snapshotted once per change instead of twice
        per tick. Every source shares that pass's readout. Unchanged
        databases can reuse it when the projection can advance all deadlines.
        """
        db_path = self._paths.profile_path("state.db")
        if (
            db_path.is_symlink()
            or not _exists_strict(db_path)
            # Confined to profile_home, not root_home: a sibling profile's
            # state.db is still under the root, and this source is
            # profile-scoped. In root mode profile_home is root_home.
            or not _path_resolves_under(db_path, self._paths.profile_home)
        ):
            return None
        signature = _db_source_signature(db_path)
        cached = self._state_db_cache
        if cached is not None and signature is not None and cached[0] == signature:
            return cached[1]
        this_pass = self._state_db_pass_readout
        if this_pass is not None and this_pass[0] == self._collect_pass:
            if isinstance(this_pass[1], sqlite3.Error):
                raise this_pass[1]
            return this_pass[1]
        try:
            now = self._clock()
            readout = self._db.run_readout(lambda conn: _state_db_readout(conn, now=now))
        except sqlite3.Error as exc:
            self._state_db_pass_readout = (self._collect_pass, exc)
            raise
        hosted = readout.hosted_rooms
        has_timed_counts = hosted is not None and hosted.peer_counts_at_read is not None
        if readout.errors or signature is None or has_timed_counts:
            self._state_db_pass_readout = (self._collect_pass, readout)
        else:
            self._state_db_cache = (signature, readout)
        return readout

    def _with_blocked_scripts(self, operations: OperationsState) -> OperationsState:
        last = self._last_good_by_source.get("blocked_scripts")
        had_last_good = bool(last is not None and last.blocked_script_count)
        return operations.model_copy(
            update=_read_blocked_scripts(
                self._paths.shared_path("cache", "blocked-scripts"),
                self._paths.root_home,
                now=self._clock(),
                had_last_good=had_last_good,
            )
        )

    def _cached_pending_created_at(self, path: Path, home: Path) -> float | None:
        """Signature-cached pending created_at that never caches transient OSError."""
        try:
            return self._signature_cached(
                "pending-created-at",
                path,
                lambda: _pending_record_created_at(path, home),
            )
        except OSError:
            return None

    def _with_pending_actions(self, operations: OperationsState) -> OperationsState:
        """Staged writes under PROFILE ``pending/`` (``tools/write_approval.py:64-65``).

        Each record is parsed at most once per file signature: a staged skill
        write carries its whole payload, so re-reading every record on every
        refresh would cost far more than the two numbers it yields.
        """
        return operations.model_copy(
            update=_read_pending_actions(
                self._paths.profile_path("pending"),
                self._paths.profile_home,
                now=self._clock(),
                created_at=self._cached_pending_created_at,
            )
        )

    def _cached_journal_mode(self, path: Path) -> tuple[str, str]:
        """Signature-cached SQLite header probe that never caches transient OSError."""
        try:
            return self._signature_cached(
                "journal-mode",
                path,
                lambda: _read_journal_mode(path, raise_io_error=True),
            )
        except OSError as exc:
            return "", exc.strerror or str(exc) or type(exc).__name__

    def _collect_disk_usage(self) -> DiskUsageState:
        """Disk & retention readout (``hermes doctor``'s size checks, read-only)."""
        inventory = self._gguf_inventory()
        return _read_disk_usage(
            root_logs=self._paths.shared_path("logs"),
            root_home=self._paths.root_home,
            # profile_path() re-validates the profile home on every call.
            profile_home=self._paths.profile_path(),
            cfg=self._read_yaml_cached(),
            now=self._clock(),
            tree_cache=self._tree_size_cache,
            log_samples=self._log_growth_samples,
            inventory_budget=self._inventory_budget,
            gguf_models_bytes=inventory.size_bytes,
            gguf_models_truncated=inventory.truncated,
            journal_mode=self._cached_journal_mode,
        )

    def _cached_snapshot_manifest(self, snap: Path, home: Path) -> dict[str, Any]:
        """Signature-cached snapshot manifest that never caches transient OSError."""
        try:
            return self._signature_cached(
                "snapshot-manifest",
                snap / "manifest.json",
                lambda: _snapshot_manifest_update(snap, home, strict=True),
            )
        except OSError:
            return {}

    def _with_state_snapshots(self, operations: OperationsState) -> OperationsState:
        return operations.model_copy(
            update=_read_state_snapshots(
                self._paths.shared_path("state-snapshots"),
                self._paths.root_home,
                now=self._clock(),
                size_cache=self._tree_size_cache,
                manifest_reader=self._cached_snapshot_manifest,
            )
        )

    def _with_db_recovery(self, operations: OperationsState) -> OperationsState:
        """Recovery artifacts beside the profile-scoped ``state.db``.

        PROFILE-scoped, and it agrees with upstream: the database hermes-agent
        repairs is ``get_hermes_home()/"state.db"`` (``hermes_state.py:165``,
        repair invoked at ``:535``), and every artifact is written as a sibling of
        it (``hermes_state_repair.py:317``, ``hermes_state_dbfile.py:228``). The
        scan is therefore confined to ``profile_home``, not ``root_home``: a
        sibling profile's ledger is that profile's evidence, not this one's. See
        ``.codex/rules/source-ownership.md``.

        Nothing here repairs, checkpoints, integrity-checks or hashes the
        database — only a bounded directory listing, ``stat`` on name-matched
        entries, and two small JSON manifests. Read errors and corrupt manifests
        propagate so this source alone falls back to its last-good value.
        """
        db_path = self._paths.profile_path("state.db")
        return operations.model_copy(
            update={
                "db_recovery": _read_db_recovery(
                    db_path, self._paths.profile_home, now=self._clock()
                )
            }
        )

    def _with_hosted_rooms(
        self, operations: OperationsState, health: _CollectionHealth
    ) -> OperationsState:
        """Read selected-profile, shared standalone, and default-imported rooms."""
        now = self._clock()
        profile_db = self._paths.profile_path("state.db")
        root_db = self._paths.shared_path("state.db")
        errors: list[str] = []
        primary_fresh = True
        readout: _StateDbReadout | None = None
        try:
            readout = self._state_db_for(
                "hosted_rooms_state_db",
                "profile hosted rooms state.db",
                had_last_good=(
                    self._hosted_rooms_primary is not None
                    or (profile_db == root_db and bool(self._hosted_rooms_resolved_pending))
                ),
            )
            self._hosted_rooms_primary = readout.hosted_rooms if readout is not None else None
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            primary_fresh = False
            errors.append(f"profile state.db: {_safe_exception_text(exc)}")
        primary = (
            _hosted_rooms_from_raw(self._hosted_rooms_primary, now=now)
            if self._hosted_rooms_primary is not None
            else None
        )

        shared_fresh = True
        try:
            self._hosted_rooms_shared = self._read_standalone_hosted_rooms(
                self._paths.shared_path("shared-state.db"),
                now=now,
                include_standalone_ids=profile_db == root_db,
            )
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            shared_fresh = False
            errors.append(f"shared-state.db: {_safe_exception_text(exc)}")
        cached_shared = self._hosted_rooms_shared_cache
        shared = (
            cached_shared.at(now)
            if not shared_fresh and cached_shared is not None
            else self._hosted_rooms_shared
        )
        standalone = shared.rooms if shared is not None else None
        pending = shared.pending if shared is not None else _PendingRoomHandoffs()
        known_pending_ids = self._hosted_rooms_resolved_pending & pending.room_ids

        imported = None
        if profile_db == root_db:
            # When the shared store is stale, its standalone rooms still own
            # their totals. An unbounded set cannot be reconciled safely.
            standalone_ids = (
                shared.standalone if not shared_fresh and shared is not None else frozenset()
            )
            if standalone_ids is None:
                primary = self._hosted_rooms_default_projection
            elif primary_fresh and readout is None:
                known_pending_ids = frozenset()
            elif standalone_ids or pending.room_ids:
                if primary_fresh:
                    try:
                        # Use the same target snapshot for totals and evidence
                        # that a pending room has been copied or retired.
                        primary, known_pending_ids = self._db.run_readout(
                            lambda conn: (
                                _read_hosted_rooms(
                                    conn, now=now, db_size_bytes=0, exclude_room_ids=standalone_ids
                                ),
                                _known_room_handoff_ids(conn, pending.room_ids),
                            )
                        )
                    except (OSError, sqlite3.Error, RuntimeError) as exc:
                        errors.append(f"handoff projection: {_safe_exception_text(exc)}")
                        primary = self._hosted_rooms_default_projection
                else:
                    primary = self._hosted_rooms_default_projection
            self._hosted_rooms_default_projection = primary
        elif shared is not None and shared.handed_off:
            handed_off = shared.handed_off
            try:
                imported, known_pending_ids = self._read_imported_hosted_rooms(
                    root_db, handed_off, pending_ids=pending.room_ids, now=now
                )
                self._hosted_rooms_imported = (handed_off, imported)
            except (OSError, sqlite3.Error, RuntimeError) as exc:
                errors.append(f"default state.db: {_safe_exception_text(exc)}")
                prior = self._hosted_rooms_imported
                if prior is not None and prior[0] <= handed_off:
                    imported = prior[1]
        else:
            self._hosted_rooms_imported = None

        self._hosted_rooms_resolved_pending = known_pending_ids
        remaining_pending_ids = pending.room_ids - known_pending_ids
        if shared is not None and remaining_pending_ids:
            pending_leases = sum(
                room_id in remaining_pending_ids and expiry > shared.observed_at
                for room_id, expiry in pending.lease_expiries
            )
            standalone = shared.rooms.model_copy(
                update={
                    "driver_active_lease_count": max(
                        0, shared.rooms.driver_active_lease_count - pending_leases
                    )
                }
            )
        if errors:
            health.mark_failed("hosted_rooms", "; ".join(errors))
        rooms = _merge_hosted_rooms(primary, standalone)
        all_rooms = _merge_hosted_rooms(rooms, imported).model_copy(
            update={
                "pending_handoff_count": len(remaining_pending_ids),
                "pending_handoff_rooms": [
                    room
                    for room_id, room in pending.room_labels
                    if room_id in remaining_pending_ids
                ][:MAX_HOSTED_ROOM_LIST],
            }
        )
        return operations.model_copy(update={"hosted_rooms": all_rooms})

    def _read_standalone_hosted_rooms(
        self, db_path: Path, *, now: float, include_standalone_ids: bool
    ) -> _StandaloneRoomsReadout | None:
        had_last_good = self._hosted_rooms_shared is not None
        if not self._present_or_confirmed_absent(
            db_path.name,
            db_path.is_symlink() or _exists_strict(db_path),
            had_last_good=had_last_good,
        ):
            self._hosted_rooms_shared_cache = None
            return None
        if db_path.is_symlink() or not _path_resolves_under(db_path, self._paths.root_home):
            if had_last_good:
                raise RuntimeError("shared-state.db replaced by unsafe path")
            return None
        signature = _read_db_source_signature(db_path)
        cached = self._hosted_rooms_shared_cache
        if (
            cached is not None
            and cached.signature == signature
            and cached.include_standalone_ids == include_standalone_ids
            and cached.raw.peer_counts_at_read is None
        ):
            return cached.at(now)

        with _connect_readonly_sqlite(db_path, protected_home=self._paths.root_home) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            raw = _read_hosted_rooms_readout(
                conn, now=now, exclude_handoffs=True, retain_peer_expiries=True
            )
            readout = _StandaloneRoomsCache(
                signature=signature,
                include_standalone_ids=include_standalone_ids,
                raw=raw,
                db_size_bytes=_file_size(db_path),
                handed_off=frozenset() if include_standalone_ids else _read_handoff_room_ids(conn),
                standalone=_read_standalone_room_ids(conn)
                if include_standalone_ids
                else frozenset(),
                pending=_read_pending_room_handoffs(conn),
            )
        if _read_db_source_signature(db_path) != signature:
            readout = replace(readout, signature=None)
        self._hosted_rooms_shared_cache = readout
        return readout.at(now)

    def _read_imported_hosted_rooms(
        self, root_db: Path, room_ids: frozenset[str], *, pending_ids: frozenset[str], now: float
    ) -> tuple[HostedRoomState | None, frozenset[str]]:
        prior = self._hosted_rooms_imported
        had_last_good = prior is not None and prior[1] is not None
        if not self._present_or_confirmed_absent(
            "default hosted rooms state.db",
            root_db.is_symlink() or _exists_strict(root_db),
            had_last_good=had_last_good,
        ):
            return None, frozenset()
        if root_db.is_symlink() or not _path_resolves_under(root_db, self._paths.root_home):
            if had_last_good:
                raise RuntimeError("default hosted rooms state.db replaced by unsafe path")
            return None, frozenset()
        with _connect_readonly_sqlite(root_db, protected_home=self._paths.root_home) as conn:
            conn.row_factory = sqlite3.Row
            return (
                _read_hosted_rooms(conn, now=now, db_size_bytes=0, imported_room_ids=room_ids),
                _known_room_handoff_ids(conn, pending_ids),
            )

    def _with_api_runs(self, operations: OperationsState) -> OperationsState:
        """Retained API run reservations from ``runs_idempotency.db``.

        PROFILE-scoped, and it agrees with upstream:
        ``gateway/platforms/api_server_run_idempotency.py:67`` resolves
        ``get_hermes_home()/"runs_idempotency.db"``. That is the opposite of the
        ROOT-scoped ``shared-state.db`` read beside it, and the two are documented
        as separate rows in ``.codex/rules/source-ownership.md`` for exactly that
        reason.

        ``fingerprint``, ``idempotency_key`` and ``scope`` are never selected. An
        absent or empty store is *not* reported as "no API activity": upstream
        prunes an aged row only once its status is terminal, and falls back to
        process memory when the file cannot be opened — a fallback hermesd cannot
        observe, because the ``durable`` capability is only served over HTTP.
        """
        db_path = self._paths.profile_path("runs_idempotency.db")
        last = self._last_good_by_source.get("api_runs")
        if not self._present_or_confirmed_absent(
            db_path.name,
            db_path.is_symlink() or _exists_strict(db_path),
            had_last_good=last is not None and last.api_runs.db_present,
        ):
            self._api_run_cache = None
            return operations
        # Confined to profile_home, not root_home: a sibling profile's store is
        # still under the root, and this source is profile-scoped.
        if db_path.is_symlink() or not _path_resolves_under(db_path, self._paths.profile_home):
            if last is not None and last.api_runs.db_present:
                raise RuntimeError("runs_idempotency.db replaced by unsafe path")
            return operations
        signature = _read_db_source_signature(db_path)
        now = self._clock()
        cached = self._api_run_cache
        if cached is not None and cached[0] == signature:
            readout = cached[1]
        else:
            with _connect_readonly_sqlite(db_path, protected_home=self._paths.root_home) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
                readout = _read_api_run_readout(conn, now=now, db_size_bytes=_file_size(db_path))
            # Even when a fresh read is required next time, preserve this bounded
            # readout so ages and process liveness can advance during a read error.
            reusable = (
                readout.retention_epochs is not None
                and _read_db_source_signature(db_path) == signature
            )
            self._api_run_cache = (signature if reusable else None, readout)
        return self._project_api_runs(operations, readout, now)

    def _last_api_runs(self, operations: OperationsState) -> OperationsState:
        cached = self._api_run_cache
        if cached is None:
            return operations
        return self._project_api_runs(operations, cached[1], self._clock(), source_failed=True)

    def _project_api_runs(
        self,
        operations: OperationsState,
        readout: _ApiRunReadout,
        now: float,
        *,
        source_failed: bool = False,
    ) -> OperationsState:
        return operations.model_copy(
            update={
                "api_runs": readout.at(
                    now, self._pid_exists, self._process_start_times, source_failed=source_failed
                )
            }
        )

    def _with_delegation_live(self, operations: OperationsState) -> OperationsState:
        """Live delegation manifests from ``cache/delegation/live/``.

        ROOT-scoped, matching the ``delegation_live_log_count`` read beside it in
        `_with_goals` — an existing open divergence recorded in
        ``.codex/rules/source-ownership.md``: upstream resolves the directory
        through ``get_hermes_dir("cache/delegation", "delegation_cache")/live``
        (``tools/delegation_live_log.py:40-43``), i.e. the profile home, while
        hermesd keeps the whole delegation cluster on the root resolver.

        The manifest is written at dispatch and amended after the batch joins
        (``tools/delegation_live_log.py:255-287``). Nothing here reads the live
        roster: per-task tool counts, steer state and depth exist only in
        gateway memory and over RPC. Absent directory, junk manifests and
        symlinked run dirs are healthy empty defaults, never errors.
        """
        live_root = self._paths.shared_path("cache", "delegation", "live")
        return operations.model_copy(
            update=_read_delegation_live_manifests(
                live_root,
                self._paths.root_home,
                now=self._clock(),
                log_tail=self._live_log_tail,
            )
        )

    def _with_process_receipts(self, operations: OperationsState) -> OperationsState:
        """Recently finished background processes from ``logs/process-results/``.

        PROFILE-scoped, and it agrees with upstream:
        ``tools/process_registry_results.py:30,58`` resolves
        ``get_hermes_home()/"logs"/"process-results"`` — the same
        ``get_hermes_home()`` anchor as the registry checkpoint at
        ``tools/process_registry.py:42,46-51`` that the ownership table already
        records. That is the opposite of the ROOT ``spawn-ledger.json``: the two
        registries are deliberately not the same scope.

        Absence is normal (7-day retention, 64-file cap), so a missing or
        unsafe directory reads as an empty state rather than a failed source.
        """
        receipts_dir = self._paths.profile_path("logs", "process-results")
        return operations.model_copy(
            update={
                "process_receipts": _read_process_receipts(
                    receipts_dir,
                    self._paths.profile_home,
                    now=self._clock(),
                    cache=self._process_receipt_cache,
                )
            }
        )

    def _with_process_markers(self, operations: OperationsState) -> OperationsState:
        """Read PROFILE ``telemetry/shared_metrics/process_markers/`` exit markers."""
        markers_dir = self._paths.profile_path("telemetry", "shared_metrics", "process_markers")
        return operations.model_copy(
            update=_read_process_markers(
                markers_dir,
                self._paths.profile_home,
                pid_exists=self._pid_exists,
                process_start_times=self._process_start_times,
                read_json=lambda path: self._read_json_reporting_stale(
                    path, max_bytes=_MAX_TEXT_READ_BYTES
                ),
            )
        )

    def _with_fleet_relay(self, operations: OperationsState) -> OperationsState:
        """Read ROOT ``bot_relay/``."""
        return operations.model_copy(
            update={
                "fleet_relay": _read_fleet_relay(
                    root_home=self._paths.shared_path(),
                    now=self._clock(),
                )
            }
        )

    def _with_fleet_connections(
        self, operations: OperationsState, home_entries: _DirectoryEntries
    ) -> OperationsState:
        fields = _read_fleet_connections(self._paths.shared_path(), home_entries=home_entries)
        return operations.model_copy(
            update={"fleet_relay": operations.fleet_relay.model_copy(update=fields)}
        )

    def _with_bot_live_delivery(self, operations: OperationsState) -> OperationsState:
        profile_home = self._paths.profile_path()
        fields = _read_bot_live_delivery(
            profile_home / "runtime" / "bot_live_delivery", profile_home, now=self._clock()
        )
        return operations.model_copy(
            update={"fleet_relay": operations.fleet_relay.model_copy(update=fields)}
        )

    def _last_fleet_fields(
        self, source_name: str, operations: OperationsState, fields: tuple[str, ...]
    ) -> OperationsState:
        previous: OperationsState | None = self._last_good_by_source.get(source_name)
        if previous is None:
            return operations
        updates = {name: getattr(previous.fleet_relay, name) for name in fields}
        return operations.model_copy(
            update={"fleet_relay": operations.fleet_relay.model_copy(update=updates)}
        )

    def _gguf_inventory(self) -> GGUFInventory:
        if self._gguf_inventory_pass[0] != self._collect_pass:
            inventory = self._gguf_inventory_cache.read(
                self._paths.shared_path(), self._clock(), self._inventory_budget
            )
            self._gguf_inventory_pass = (self._collect_pass, inventory)
        return self._gguf_inventory_pass[1]

    def _with_local_runtime(self, operations: OperationsState) -> OperationsState:
        """Read machine-root runtime and models plus ``local_runtime.*`` config."""
        return operations.model_copy(
            update={
                "local_runtime": _read_local_runtime(
                    self._paths.shared_path(),
                    cfg=self._read_yaml_cached(),
                    inventory=self._gguf_inventory(),
                )
            }
        )

    def _with_local_runtime_server(
        self, operations: OperationsState, *, use_last_good: bool = False
    ) -> OperationsState:
        if not use_last_good:
            root = self._paths.shared_path()
            path = root / "runtimes" / "llamacpp" / "server.json"
            if not _safe_child_path(path, root):
                raise OSError("Local runtime server record path is unsafe")
            self._last_local_runtime_server = self._signature_cached(
                "local_runtime_server", path, lambda: _read_local_runtime_server(path, root)
            )
        record = self._last_local_runtime_server
        if record is None:
            return operations
        fields = record.live_fields(self._pid_exists, self._process_start_times)
        return self._overlay_runtime_package_fields(operations, "local_runtime", fields)

    def _with_package_manager(
        self, operations: OperationsState, install_entries: _DirectoryEntries
    ) -> OperationsState:
        """Read root package and backup inventory, and profile sandbox, paste and scratch state."""
        return operations.model_copy(
            update={
                "package_manager": _read_package_manager(
                    root_home=self._paths.shared_path(),
                    profile_home=self._paths.profile_path(),
                    now=self._clock(),
                    tree_cache=self._tree_size_cache,
                    budget=self._inventory_budget,
                    install_entries=install_entries,
                )
            }
        )

    def _with_package_facts(self, operations: OperationsState) -> OperationsState:
        fields = _read_package_facts(self._paths.shared_path())
        return self._overlay_runtime_package_fields(operations, "package_manager", fields)

    def _with_pending_pastes(
        self, operations: OperationsState, *, use_last_good: bool = False
    ) -> OperationsState:
        if not use_last_good:
            home = self._paths.profile_path()
            path = home / "pastes" / "pending.json"
            if not _safe_child_path(path, home):
                raise OSError("Pending paste journal path is unsafe")
            self._last_pending_pastes = self._signature_cached(
                "pending_pastes", path, lambda: _read_pending_pastes(path, home)
            )
        journal = self._last_pending_pastes
        if journal is None:
            return operations
        return self._overlay_runtime_package_fields(
            operations, "package_manager", journal.fields_at(self._clock())
        )

    @staticmethod
    def _overlay_runtime_package_fields(
        operations: OperationsState,
        component: Literal["local_runtime", "package_manager"],
        fields: Mapping[str, Any],
    ) -> OperationsState:
        if not fields:
            return operations
        current = getattr(operations, component)
        updates = {**fields, "present": current.present or any(fields.values())}
        return operations.model_copy(update={component: current.model_copy(update=updates)})

    def _last_runtime_package_fields(
        self,
        source_name: str,
        operations: OperationsState,
        component: Literal["local_runtime", "package_manager"],
        field_names: tuple[str, ...],
    ) -> OperationsState:
        previous: OperationsState | None = self._last_good_by_source.get(source_name)
        if previous is None:
            return operations
        last = getattr(previous, component)
        fields = {name: getattr(last, name) for name in field_names}
        return self._overlay_runtime_package_fields(operations, component, fields)

    def _collect_curator(self) -> CuratorRun:
        # Read the scheduler state and curator config once for the whole pass;
        # both the no-run fallback and the populated run apply the same overlay.
        scheduler_state = self._read_json_confined(
            self._paths.profile_path("skills", ".curator_state"),
            root=self._paths.profile_home,
        )
        curator_cfg = _as_dict(self._read_yaml_reporting_stale().get("curator"))
        stale_days, archive_days, thresholds_customized = _curator_thresholds(curator_cfg)
        # skills/.usage.json is PROFILE-scoped (tools/skill_usage.py:50): the
        # patch-reuse loop and per-skill threshold windows describe the
        # selected profile's library, while the thresholds themselves are the
        # ROOT config's curator overrides — the existing mixed `curator` row.
        hygiene = _skill_curation_hygiene(
            self._read_json_confined(
                self._paths.profile_path("skills", ".usage.json"),
                root=self._paths.profile_home,
            ),
            now=self._clock(),
            stale_after_days=stale_days,
            archive_after_days=archive_days,
        )
        # One overlay for both shapes: the thresholds and the usage rollup come
        # from files the run report does not contain, so a populated run must
        # keep them exactly like the empty one does. Applied through a single
        # dict so a new field cannot land on only one branch.
        overlay = {
            "stale_after_days": stale_days,
            "archive_after_days": archive_days,
            "thresholds_customized": thresholds_customized,
            **hygiene,
        }
        base_run = _curator_with_scheduler_state(
            CuratorRun(), scheduler_state, curator_cfg
        ).model_copy(update=overlay)
        curator_dir = self._paths.shared_path("logs", "curator")
        if (
            curator_dir.is_symlink()
            or not _path_resolves_under(curator_dir, self._paths.root_home)
            or not curator_dir.is_dir()
        ):
            return base_run
        # Run dirs are timestamp-named, so list a bounded number of entries and
        # stat only the lexically newest few rather than the whole (unpruned)
        # directory each refresh. Skip symlinked run dirs and any path that
        # escapes the Hermes home, matching the cron/checkpoint readers.
        newest_named = heapq.nlargest(
            _CURATOR_RUN_STAT_LIMIT,
            _bounded_directory_paths(curator_dir, _CURATOR_RUN_LIST_LIMIT),
            key=lambda p: p.name,
        )
        run_dirs = sorted(
            p
            for p in newest_named
            if p.is_dir() and not p.is_symlink() and _path_resolves_under(p, self._paths.root_home)
        )
        if not run_dirs:
            return base_run
        data: JsonMapping = {}
        newest: Path | None = None
        for candidate in reversed(run_dirs):
            run_json = candidate / "run.json"
            if run_json.is_symlink():
                continue
            data = self._read_json_cached(run_json)
            if data:
                newest = candidate
                break
        if newest is None:
            return base_run
        counts = _as_dict(data.get("counts"))
        tool_call_counts = _int_mapping(data.get("tool_call_counts"))
        state_transitions = [
            _state_transition_label(entry)
            for entry in _as_list(data.get("state_transitions"))
            if isinstance(entry, dict)
        ]
        return _curator_with_scheduler_state(
            CuratorRun(
                run_present=True,
                stamp=newest.name,
                started_at=str(data.get("started_at") or ""),
                duration_seconds=_coerce_float(data.get("duration_seconds")),
                model=str(data.get("model") or ""),
                provider=str(data.get("provider") or ""),
                count_before=_coerce_int(counts.get("before")),
                count_after=_coerce_int(counts.get("after")),
                count_delta=_coerce_int(counts.get("delta")),
                archived_count=_coerce_int(counts.get("archived_this_run"))
                or _len_if_sized(data.get("archived")),
                added_count=_coerce_int(counts.get("added_this_run"))
                or _len_if_sized(data.get("added")),
                pruned_count=_coerce_int(counts.get("pruned_this_run"))
                or _len_if_sized(data.get("pruned")),
                consolidated_count=_coerce_int(counts.get("consolidated_this_run"))
                or _len_if_sized(data.get("consolidated")),
                tool_calls_total=_coerce_int(counts.get("tool_calls_total")),
                tool_call_counts=tool_call_counts,
                state_transitions=state_transitions,
                llm_summary=_redact_secret_text(str(data.get("llm_summary") or "")[:4096])[:1000],
                llm_error=_excerpt(data.get("llm_error") or "", 400),
            ),
            scheduler_state,
            curator_cfg,
        ).model_copy(update=overlay)

    def _with_curator_activity(self, current: CuratorRun) -> CuratorRun:
        """Suppression list, ledger tail and run claim beside the curator state.

        All three resolve through ``get_hermes_home()/"skills"`` upstream —
        ``tools/skill_usage.py:194-207`` (``.curator_suppressed``),
        ``tools/skill_ledger.py:79-84`` (``.curator_ledger.jsonl``) and
        ``agent/curator.py:1121-1141`` (``.locks/curator-run``, the pid of an
        ``O_EXCL`` claim taken over after an hour) — so they are PROFILE-scoped.
        """
        skills = self._paths.profile_path("skills")
        root = self._paths.profile_home
        suppressed = skills / ".curator_suppressed"
        ledger = skills / ".curator_ledger.jsonl"
        claim = skills / ".locks" / "curator-run"
        for path in (suppressed, ledger, claim):
            if not _safe_or_absent_child_path(path, root):
                raise RuntimeError(f"unsafe curator file: {path.name}")
        strict_reader = (
            _read_text_capped_strict
            if self._text_reader is _read_text_capped
            else self._text_reader
        )
        suppressed_count = (
            self._signature_cached(
                "curator_suppressed",
                suppressed,
                lambda: _suppressed_count(strict_reader(suppressed, root)),
            )
            if _exists_strict(suppressed)
            else 0
        )
        ledger_present = _exists_strict(ledger)
        recent = (
            self._signature_cached(
                "curator_ledger",
                ledger,
                lambda: _ledger_recent(_read_tail_text(ledger, _LEDGER_TAIL_BYTES)),
            )
            if ledger_present
            else ()
        )
        claim_pid: int | None = None
        claim_age: float | None = None
        claim_held = False
        claim_present = _exists_strict(claim)
        if claim_present:
            claim_age = _age_seconds(_mtime(claim), self._clock())
            claim_pid, claim_held = _read_run_claim(
                strict_reader(claim, root)[:4096],
                age=claim_age,
                pid_exists=self._pid_exists,
                process_start_times=self._process_start_times,
            )
        return current.model_copy(
            update={
                "suppressed_count": suppressed_count,
                "ledger_present": ledger_present,
                "ledger_recent": list(recent),
                "run_claim_present": claim_present,
                "run_claim_pid": claim_pid,
                "run_claim_age_seconds": claim_age,
                "run_claim_live": claim_held,
            }
        )

    def _collect_model_caches(self) -> list[ModelCacheSummary]:
        root_cache_names = [
            "models_dev_cache.json",
            "provider_models_cache.json",
            "ollama_cloud_models_cache.json",
        ]
        profile_cache_names = [
            "model_catalog.json",
            "endpoint_model_metadata.json",
            "image_token_costs.json",
            "nous_recommended_cache.json",
        ]
        summaries = []
        candidates: list[tuple[str, Path, Path]] = [
            (name, self._paths.shared_path(name), self._paths.root_home)
            for name in root_cache_names
        ]
        candidates.extend(
            (name, self._paths.profile_path("cache", name), self._paths.profile_home)
            for name in profile_cache_names
        )
        for cache_name, path, home in candidates:
            if not _safe_child_path(path, home):
                continue
            data = self._read_json_cached(path)
            if not data and not path.exists():
                continue
            provider_count, model_count = _model_cache_counts(data, cache_name=cache_name)
            summaries.append(
                ModelCacheSummary(
                    name=cache_name,
                    provider_count=provider_count,
                    model_count=model_count,
                    size_bytes=_file_size(path),
                    mtime=_mtime(path),
                )
            )
        return summaries

    def _collect_pr_monitors(self) -> tuple[list[PRMonitorSummary], bool]:
        base = self._paths.shared_path()
        # Scan each Agent storage directory once, including the two flat
        # naming families. Apply the visit limit before checking filenames.
        locations = (
            (base, ("pr-monitor-", "pr_monitor_")),
            (base / "pr-monitor", ("",)),
            (base / "pr_monitor", ("",)),
            (base / "cron" / "state", ("pr_monitor",)),
        )
        paths: list[Path] = []
        incomplete = False
        listings: dict[Path, list[Path]] = {}
        for directory, prefixes in locations:
            if not _path_resolves_under(directory, base):
                continue
            try:
                entries = _bounded_directory_paths(directory, _BOUNDED_SCAN_LIMIT)
                incomplete |= len(entries) == _BOUNDED_SCAN_LIMIT
                listed = [
                    path
                    for path in entries
                    if path.name.startswith(prefixes)
                    and path.name.endswith(".json")
                    and _is_regular_file_strict(path)
                    and _path_resolves_under(path, base)
                ]
            except (FileNotFoundError, NotADirectoryError):
                continue
            except PermissionError:
                # An unreadable directory hides its members, not their last-good
                # rows: re-read the previous listing through the file cache.
                incomplete = True
                listed = self._pr_monitor_listings.get(directory, [])
            listings[directory] = listed
            paths.extend(listed)
        self._pr_monitor_listings = listings
        # Collapse the same repo (seen across families) to its newest state;
        # files without a repo stay distinct, keyed by filename.
        deduped: dict[str, PRMonitorSummary] = {}
        for path in sorted(paths):
            data = self._read_json_cached(path)
            incomplete |= self._file_cache.last_read_failed(path)
            if not data:
                continue
            summary = _pr_monitor_summary(path.name, data)
            key = summary.repo or f"::{path.name}"
            existing = deduped.get(key)
            if existing is None or summary.checked_at > existing.checked_at:
                deduped[key] = summary
        return sorted(deduped.values(), key=lambda s: (s.repo, s.filename)), incomplete

    def _profile_memory_listing(
        self, memories_dir: Path, root: Path
    ) -> tuple[list[str], list[str]]:
        key = (self._collect_pass, memories_dir)
        if self._memory_listing_pass != key:
            self._memory_listing = _scan_memory_dir(memories_dir, root=root)
            self._memory_listing_pass = key
        return self._memory_listing

    def _count_plugin_idle_tasks(self, plugin_data: Path, profile_home: Path) -> int:
        previous = self._plugin_idle_task_cache
        counts: dict[Path, tuple[tuple[int, int, int], int]] = {}
        if _safe_child_path(plugin_data, profile_home) and plugin_data.is_dir():
            with os.scandir(plugin_data) as plugins:
                for plugin in islice(plugins, _PLUGIN_DIR_ENTRY_LIMIT):
                    if not plugin.is_dir(follow_symlinks=False):
                        continue
                    idle_dir = Path(plugin.path) / "idle-tasks"
                    if not _safe_child_path(idle_dir, plugin_data):
                        continue
                    try:
                        info = idle_dir.lstat()
                    except FileNotFoundError:
                        continue
                    if not S_ISDIR(info.st_mode):
                        continue
                    signature = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                    cached = previous.get(idle_dir)
                    if cached is not None and cached[0] == signature:
                        counts[idle_dir] = cached
                        continue
                    try:
                        with os.scandir(idle_dir) as items:
                            count = sum(
                                not item.name.startswith(".")
                                and item.name.endswith(".json")
                                and item.is_file(follow_symlinks=False)
                                for item in islice(items, _PLUGIN_DIR_ENTRY_LIMIT)
                            )
                    except FileNotFoundError:
                        continue
                    counts[idle_dir] = (signature, count)
        self._plugin_idle_task_cache = counts
        return sum(count for _signature, count in counts.values())

    def _collect_skills_memory(self) -> SkillsMemory:
        categories: set[str] = set()
        skills: list[SkillInfo] = []
        skills_dir = self._paths.profile_path("skills")
        profile_home = self._paths.profile_home

        # Build skill list from actual directory structure (authoritative)
        for entry in _skill_entries(skills_dir, root=profile_home):
            if entry.category:
                categories.add(entry.category)
            # The description lookup joins its first argument as a relative
            # path, so the skill's full parent path finds a nested SKILL.md.
            desc = self._read_skill_description(entry.parent, entry.name)
            skills.append(SkillInfo(name=entry.name, category=entry.category, description=desc))

        mem_dir = self._paths.profile_path("memories")
        memory_files, _ = self._profile_memory_listing(mem_dir, profile_home)

        auth_data = self._read_json_confined(self._paths.shared_path("auth.json"))
        cfg = self._read_yaml_reporting_stale()
        boot_md = self._paths.shared_path("BOOT.md")
        boot_safe = _safe_child_path(boot_md, self._paths.root_home)
        providers = self._collect_providers(auth_data)
        plugins, plugin_scan_truncated = self._collect_plugins(cfg)
        plugins_cfg = _as_dict(cfg.get("plugins"))
        check_hours = _coerce_finite_float_or_none(plugins_cfg.get("auto_update_check_hours"))
        plugin_data_dir = self._paths.profile_path("plugin-data")
        return SkillsMemory(
            skill_count=len(skills),
            skill_categories=len(categories),
            memory_file_count=len(memory_files),
            providers=providers,
            credential_pools=self._collect_credential_pools(auth_data),
            hooks=self._collect_hooks(),
            plugins=plugins,
            plugin_scan_truncated=plugin_scan_truncated,
            plugin_auto_apply=plugins_cfg.get("auto_apply") is True,
            plugin_auto_update_check_hours=check_hours,
            plugin_isolation=_printable_capped(plugins_cfg.get("isolation"), 32),
            plugin_idle_task_count=self._count_plugin_idle_tasks(plugin_data_dir, profile_home),
            mcp_servers=self._collect_mcp_servers(cfg),
            boot_md_present=boot_safe and boot_md.exists(),
            boot_md_mtime=_mtime(boot_md) if boot_safe else None,
            skills=skills,
        )

    def _collect_mcp_cache(self) -> MCPSchemaCache:
        path = self._paths.shared_path("cache", "mcp_schema_cache.json")
        if not _safe_or_absent_child_path(path, self._paths.root_home):
            return MCPSchemaCache()
        if not path.is_file() or path.is_symlink():
            return MCPSchemaCache()
        return _mcp_schema_cache_summary(
            self._read_json_reporting_stale(path),
            self._file_age_seconds(path),
            self._configured_mcp_server_names(),
            # Entry TTL is evaluated against the injected clock, not the file
            # mtime and not time.time(), so a frozen clock is testable.
            self._clock(),
        )

    def _configured_mcp_server_names(self) -> list[str]:
        """Every configured MCP server name, for cache-membership comparison.

        ``ConfigSummary.mcp_server_names`` is display-bounded, so membership has
        to be computed from the full set here: comparing against the truncated
        list would report every configured server past the cap as uncached.
        """
        servers = _as_dict(self._read_yaml_reporting_stale().get("mcp_servers"))
        return sorted(str(name) for name in servers)

    def _collect_skills_prompt(self) -> SkillsPromptSnapshot:
        path = self._paths.shared_path(".skills_prompt_snapshot.json")
        if not _safe_or_absent_child_path(path, self._paths.root_home):
            return SkillsPromptSnapshot()
        return _skills_prompt_summary(
            self._read_json_reporting_stale(path), self._file_age_seconds(path)
        )

    def _file_age_seconds(self, path: Path) -> float | None:
        """Age of ``path`` against the injected clock, clamped at zero."""
        return _age_seconds(_mtime(path), self._clock())

    def _collect_memory(self) -> MemoryOverview:
        cfg = self._read_yaml_reporting_stale()
        memory_cfg = _as_dict(cfg.get("memory"))
        memories_dir = self._paths.profile_path("memories")
        soul_path = self._paths.profile_path("SOUL.md")
        root = self._paths.profile_home

        memory_files, drift_backups = self._profile_memory_listing(memories_dir, root)
        memory_md = memories_dir / "MEMORY.md"
        user_md = memories_dir / "USER.md"
        learning_summary = _learning_summary(
            self._paths.profile_path("skills"),
            self._read_json_confined(self._paths.profile_path("skills", ".usage.json"), root=root),
            frontmatter=self._cached_frontmatter,
            root=root,
        )
        raw_mem_limit = _coerce_int(memory_cfg.get("memory_char_limit"))
        raw_user_limit = _coerce_int(memory_cfg.get("user_char_limit"))
        provider = str(memory_cfg.get("provider") or "").strip()
        disabled_plugins = plugin_name_set(_as_dict(cfg.get("plugins")).get("disabled"))
        provider_disabled = bool(
            provider and (provider in disabled_plugins or f"memory/{provider}" in disabled_plugins)
        )
        provider_migration_failures = 0
        if (
            provider
            and "\x00" not in provider
            and PurePath(provider).name == provider
            and provider not in {".", ".."}
        ):
            failed_marker = self._paths.profile_path("cache", f"left-core-{provider}.failed")
            if _safe_capped_file(failed_marker, root):
                with contextlib.suppress(OSError):
                    stamp = _read_text_capped_strict(failed_marker, root).lstrip("\ufeff").strip()
                    provider_migration_failures = _coerce_int(stamp) if stamp.isdecimal() else 1

        return MemoryOverview(
            provider=provider,
            memory_file_count=len(memory_files),
            memory_word_count=self._cached_word_count(memory_md, root),
            user_word_count=self._cached_word_count(user_md, root),
            memory_char_count=self._cached_char_count(memory_md, root),
            user_char_count=self._cached_char_count(user_md, root),
            memory_char_limit=raw_mem_limit if raw_mem_limit > 0 else 2200,
            user_char_limit=raw_user_limit if raw_user_limit > 0 else 1375,
            soul_size_bytes=_file_size(soul_path) if _safe_child_path(soul_path, root) else 0,
            soul_excerpt=self._cached_soul_excerpt(soul_path, root),
            memory_files=memory_files,
            drift_backup_count=len(drift_backups),
            drift_backup_files=drift_backups[:10],
            provider_disabled=provider_disabled,
            provider_migration_failures=provider_migration_failures,
            skill_usage_count=learning_summary["used"],
            learned_skill_count=learning_summary["learned"],
            pinned_skill_count=learning_summary["pinned"],
            agent_created_skill_count=learning_summary["agent"],
            memory_card_count=self._cached_card_count(memory_md, root)
            + self._cached_card_count(user_md, root),
        )

    def _collect_hooks(self) -> list[HookInfo]:
        hooks_dir = self._paths.shared_path("hooks")
        # The per-hook reads are confined to hooks_dir, so hooks_dir itself must
        # be a real directory under the home or those checks confine nothing.
        if not _safe_child_path(hooks_dir, self._paths.root_home) or not hooks_dir.is_dir():
            return []

        hooks: list[HookInfo] = []
        for hook_dir in sorted(_bounded_directory_paths(hooks_dir, _BOUNDED_SCAN_LIMIT)):
            if not hook_dir.is_dir():
                continue
            manifest_path = hook_dir / "HOOK.yaml"
            if not _safe_capped_file(manifest_path, hooks_dir):
                continue
            manifest = self._file_cache.read_yaml_mapping(manifest_path)
            if not manifest or not (hook_dir / "handler.py").exists():
                continue
            events = manifest.get("events") or []
            if not isinstance(events, list):
                events = []
            hooks.append(
                HookInfo(
                    name=str(manifest.get("name") or hook_dir.name),
                    description=str(manifest.get("description") or ""),
                    events=[str(event) for event in events if event],
                )
            )
        return hooks

    def _collect_plugins(self, cfg: dict[str, Any]) -> tuple[list[PluginInfo], bool]:
        """Discovered plugins, plus whether the directory walk was cut short.

        Both directory shapes upstream scans (``plugins_discovery.py:102-131``): a
        flat ``<root>/<name>/`` keyed by its manifest name, and a category
        ``<root>/<cat>/<name>/`` keyed by the path ``<cat>/<name>``. A directory
        with no manifest is a *category*, not a plugin, and is recursed into once;
        it is never reported on its own account.

        Three manifest filenames are accepted, in upstream's precedence order, and
        the losers are recorded rather than silently dropped. Every read is
        confined to the plugins root and byte-capped, so — unlike upstream, which
        accepts a symlinked ``plugin.json`` — a symlinked manifest is refused.
        """
        plugins_dir = self._paths.shared_path("plugins")
        if not _safe_child_path(plugins_dir, self._paths.root_home) or not plugins_dir.is_dir():
            return [], False

        plugins_cfg = _as_dict(cfg.get("plugins"))
        enabled = plugin_name_set(plugins_cfg.get("enabled"))
        disabled = plugin_name_set(plugins_cfg.get("disabled"))
        disabled_by_update = plugin_name_set(plugins_cfg.get("disabled_by_update"))
        # One file keyed by dir name (or legacy manifest name): read once per pass.
        install_metadata = self._read_install_metadata(plugins_dir)

        found, truncated = self._scan_plugin_dirs(plugins_dir)
        plugins = [
            self._read_plugin(
                plugin_dir,
                prefix,
                choice,
                plugins_dir,
                enabled=enabled,
                disabled=disabled,
                disabled_by_update=disabled_by_update,
                install_metadata=install_metadata,
            )
            for plugin_dir, prefix, choice in found
        ]
        return plugins, truncated

    def _with_desktop_plugins(
        self, current: SkillsMemory, health: _CollectionHealth
    ) -> SkillsMemory:
        """Add the root app-extension inventory without coupling its health to skills."""
        try:
            self._desktop_plugin_scan = scan_desktop_plugins(
                self._paths.shared_path("desktop-plugins"),
                self._paths.root_home,
                previous=self._desktop_plugin_scan.plugins,
            )
        except (OSError, RuntimeError) as exc:
            health.mark_failed("desktop_plugins", _safe_exception_text(exc))
        else:
            if self._desktop_plugin_scan.metadata_error:
                health.mark_failed("desktop_plugins", self._desktop_plugin_scan.metadata_error)

        path = self._paths.shared_path("desktop-installed-apps.json")
        try:
            if not _safe_or_absent_child_path(path, self._paths.root_home):
                raise RuntimeError("desktop installed-app registry is unsafe")
            self._desktop_installed_app_count = self._signature_cached(
                "desktop_installed_app_count",
                path,
                lambda: read_desktop_installed_app_count(path, self._paths.root_home),
            )
        except (OSError, RuntimeError) as exc:
            health.mark_failed("desktop_plugins", _safe_exception_text(exc))

        return current.model_copy(
            update={
                "desktop_plugins": list(self._desktop_plugin_scan.plugins.values()),
                "desktop_plugin_scan_truncated": self._desktop_plugin_scan.truncated,
                "desktop_installed_app_count": self._desktop_installed_app_count,
            }
        )

    def _with_plugin_updates(
        self, current: SkillsMemory, health: _CollectionHealth
    ) -> SkillsMemory:
        """Read PROFILE update checks against the installs in the same home."""

        def read_results(path: Path) -> JsonObjectList:
            rows = self._read_json_list_cached(path)
            if self._file_cache.last_read_failed(path):
                # Cached results can still be checked against freshly read installs.
                health.mark_failed("plugin_updates", "Plugin check results are unreadable")
            return rows

        return current.model_copy(
            update=_read_plugin_update_checks(
                self._paths.profile_path(),
                now=self._clock(),
                read_json_list=read_results,
                read_install_metadata=lambda: self._read_install_metadata(
                    self._paths.profile_path("plugins"), root=self._paths.profile_home
                ),
                pid_exists=self._pid_exists,
            )
        )

    def _with_default_plugins(self, current: SkillsMemory) -> SkillsMemory:
        """Read ROOT ``cache/default-plugins.*`` preflight status."""
        return current.model_copy(
            update=_read_default_plugins_preflight(
                self._paths.shared_path(),
                lambda path: self._read_json_reporting_stale(path, max_bytes=_MAX_TEXT_READ_BYTES),
                pid_exists=self._pid_exists,
            )
        )

    def _with_skills_hub(self, current: SkillsMemory) -> SkillsMemory:
        """Hub-installed and quarantined skill counts, as ``hermes doctor`` reports them.

        ``tools/skills_hub.py:59-62`` resolves ``skills/.hub/lock.json`` and
        ``skills/.hub/quarantine/`` under ``get_hermes_home()`` (PROFILE);
        ``hermes_cli/doctor_state.py:452-464`` counts ``installed`` entries and
        quarantined directories. Names inside the lock are not surfaced.
        """
        hub = self._paths.profile_path("skills", ".hub")
        root = self._paths.profile_home
        lock = hub / "lock.json"
        quarantine = hub / "quarantine"
        for path in (lock, quarantine):
            if not _safe_or_absent_child_path(path, root):
                raise RuntimeError(f"unsafe skills hub path: {path.name}")
        lock_present = _exists_strict(lock)
        installed = (
            len(_as_dict(self._read_json_reporting_stale(lock).get("installed")))
            if lock_present
            else 0
        )
        quarantined = 0
        if _exists_strict(quarantine) and quarantine.is_dir():
            quarantined = sum(
                1
                for entry in _bounded_directory_paths(quarantine, _HUB_QUARANTINE_LIST_LIMIT)
                if entry.is_dir() and not entry.is_symlink()
            )
        return current.model_copy(
            update={
                "hub_lock_present": lock_present,
                "hub_installed_count": installed,
                "hub_quarantine_count": quarantined,
            }
        )

    def _pairing_dir(self) -> Path:
        """``get_hermes_dir("platforms/pairing", "pairing")`` (``hermes_constants.py:376-388``).

        A populated legacy ``pairing/`` wins; an empty one never shadows
        ``platforms/pairing/``. Both are PROFILE-scoped (``gateway/pairing.py:58-59``).
        """
        legacy = self._paths.profile_path("pairing")
        modern = self._paths.profile_path("platforms", "pairing")
        for path in (legacy, modern):
            if not _safe_or_absent_child_path(path, self._paths.profile_home):
                raise RuntimeError(f"unsafe pairing directory: {path.name}")
        if _exists_strict(legacy) and legacy.is_dir() and _bounded_directory_paths(legacy, 1):
            return legacy
        return modern

    def _with_pairing(self, current: IntegrationsState) -> IntegrationsState:
        """Per-platform live pending and approved counts; codes and ids stay unread."""
        directory = self._pairing_dir()
        if not _exists_strict(directory) or not directory.is_dir():
            return current.model_copy(update={"pairing_platforms": []})
        files = {
            entry.name
            for entry in _bounded_directory_paths(directory, _PAIRING_DIR_ENTRY_LIMIT)
            if entry.is_file() and not entry.is_symlink()
        }
        now = self._clock()
        summaries = []
        for platform in pairing_platforms(sorted(files))[:_PAIRING_PLATFORM_LIMIT]:
            stores = []
            for suffix in PAIRING_SUFFIXES:
                name = f"{platform}{suffix}"
                stores.append(
                    self._read_json_reporting_stale(directory / name) if name in files else {}
                )
            summaries.append(pairing_summary(platform, stores[0], stores[1], now=now))
        return current.model_copy(update={"pairing_platforms": summaries})

    def _with_webhook_subscriptions(self, current: IntegrationsState) -> IntegrationsState:
        """Route names and enabled counts (``hermes_cli/webhook.py:18-35``, PROFILE)."""
        path = self._paths.profile_path("webhook_subscriptions.json")
        if not _safe_or_absent_child_path(path, self._paths.profile_home):
            raise RuntimeError("unsafe webhook_subscriptions.json")
        present = _exists_strict(path)
        subscriptions = self._read_json_reporting_stale(path) if present else {}
        return current.model_copy(
            update={"webhook_subscriptions_present": present, **webhook_summary(subscriptions)}
        )

    def _with_shared_metrics(self, current: IntegrationsState) -> IntegrationsState:
        """Counts over ``telemetry/shared_metrics/metrics.sqlite3`` (PROFILE).

        ``SharedMetricsStore`` roots at ``get_hermes_home()/"telemetry"/
        "shared_metrics"`` (``hermes_cli/observability/shared_metrics.py:179``).
        The readout is reused until the db or its WAL changes.
        """
        path = self._paths.profile_path("telemetry", "shared_metrics", "metrics.sqlite3")
        last_metrics = self._last_good_by_source.get("shared_metrics")
        had_metrics = bool(last_metrics is not None and last_metrics.shared_metrics_present)
        if not self._present_or_confirmed_absent(
            path.name,
            path.is_symlink() or _exists_strict(path),
            had_last_good=had_metrics,
        ):
            self._shared_metrics_cache = None
            empty = IntegrationsState()
            return current.model_copy(
                update={name: getattr(empty, name) for name in _SHARED_METRICS_FIELDS}
            )
        if not _safe_or_absent_child_path(path, self._paths.profile_home):
            raise RuntimeError("unsafe shared metrics database")
        if not _exists_strict(path):
            self._shared_metrics_cache = None
            empty = IntegrationsState()
            return current.model_copy(
                update={name: getattr(empty, name) for name in _SHARED_METRICS_FIELDS}
            )
        signature = _db_source_signature(path)
        cached = self._shared_metrics_cache
        if cached is not None and signature is not None and cached[0] == signature:
            readout = cached[1]
        else:
            with _connect_readonly_sqlite(path, protected_home=self._paths.root_home) as conn:
                readout = shared_metrics_readout(conn)
            self._shared_metrics_cache = (signature, readout) if signature is not None else None
        return current.model_copy(update={"shared_metrics_present": True, **readout})

    def _with_rate_limits(self, current: IntegrationsState) -> IntegrationsState:
        """Active provider holds from ``rate_limits/*.json`` (``agent/nous_rate_guard.py:37-46``)."""
        now = self._clock()
        holds = []
        for name in RATE_LIMIT_NAMES:
            path = self._paths.profile_path("rate_limits", f"{name}.json")
            if not _safe_or_absent_child_path(path, self._paths.profile_home):
                raise RuntimeError(f"unsafe rate limit file: {path.name}")
            if not _exists_strict(path):
                continue
            hold = rate_limit_hold(name, self._read_json_reporting_stale(path), now=now)
            if hold is not None:
                holds.append(hold)
        return current.model_copy(update={"rate_limit_holds": holds})

    def _with_shell_hook_allowlist(self, current: IntegrationsState) -> IntegrationsState:
        profile_alias = self._configured_home
        if self._paths.profile_name is not None:
            profile_alias = profile_alias / "profiles" / self._paths.profile_name
        allow_present, allow_count, allow_drift = _read_shell_hooks_allowlist(
            self._paths.profile_path("shell-hooks-allowlist.json"),
            self._paths.profile_home,
            profile_alias=profile_alias,
        )
        return current.model_copy(
            update={
                "shell_hook_allowlist_present": allow_present,
                "shell_hook_allowlist_count": allow_count,
                "shell_hook_mtime_drift_count": allow_drift,
            }
        )

    def _with_vault_status(self, current: IntegrationsState) -> IntegrationsState:
        vault_present, vault_storage, vault_safe = _read_vault_status(
            self._paths.profile_path("vault"), self._paths.profile_home
        )
        return current.model_copy(
            update={
                "vault_present": vault_present,
                "vault_key_storage": vault_storage,
                "vault_key_mode_safe": vault_safe,
            }
        )

    def _with_mcp_event_subscriptions(self, current: IntegrationsState) -> IntegrationsState:
        sub_count, sub_expired, sub_renewal_due = _read_mcp_event_subscriptions(
            self._paths.profile_path("mcp_event_subscriptions.json"),
            self._paths.profile_home,
            now=self._clock(),
        )
        return current.model_copy(
            update={
                "mcp_event_subscription_count": sub_count,
                "mcp_event_subscription_expired_count": sub_expired,
                "mcp_event_subscription_renewal_due_count": sub_renewal_due,
            }
        )

    def _with_telegram_flood_cooldowns(self, current: IntegrationsState) -> IntegrationsState:
        tg_active, tg_max_rem = _read_telegram_flood_cooldowns(
            self._paths.profile_path(), now=self._clock()
        )
        return current.model_copy(
            update={
                "telegram_flood_active_count": tg_active,
                "telegram_flood_max_remaining_seconds": tg_max_rem,
            }
        )

    def _with_plugin_catalog(self, current: SkillsMemory) -> SkillsMemory:
        """Flag catalog drift, catalog removals and unmanaged installs.

        Upstream compares the install receipt's peeled sha and certified pin
        with the live catalog's pin (``plugins_cmd_catalog.py:181-186``) and
        blocks installs whose name/catalog name/repo is on the kill list
        (``plugin_catalog.py:198-211``, ``plugins_cmd_catalog.py:96-103``). The
        live catalog reaches disk through ``cache/plugin-catalog.json``
        (``plugin_catalog.py:216-218``), refreshed on a 6h mtime TTL. hermesd
        reads that cache from the ROOT home — the same divergence as the
        ``plugins/`` directory it describes, kept so both sides of the
        comparison describe one home (see .codex/rules/source-ownership.md).

        No cache means no claims: update/removal flags stay False and the panel
        says the checks are unavailable, never "everything is current". The same
        rule applies to a cache that is present but unreadable: upstream refuses
        any payload that is not ``{"entries": [...], ...}``
        (``plugin_catalog.py:238-239``), so ``parse_catalog_cache`` returns None
        and the panel reports the cache as unreadable rather than as agreement.
        """
        cache_path = self._paths.shared_path("cache", "plugin-catalog.json")
        if not _exists_strict(cache_path) or not cache_path.is_file():
            return current.model_copy(
                update={
                    "plugin_catalog_cache_present": False,
                    "plugin_catalog_cache_usable": False,
                    "plugin_catalog_cache_stale": False,
                    "plugin_catalog_cache_age_seconds": None,
                    "plugin_catalog_update_count": 0,
                    "plugin_catalog_removed_count": 0,
                }
            )
        if cache_path.is_symlink() or not _path_resolves_under(cache_path, self._paths.root_home):
            raise RuntimeError(f"unsafe plugin catalog cache: {cache_path.name}")
        sig = _file_signature(cache_path)
        raw_catalog = self._read_json_reporting_stale(
            cache_path, max_bytes=PLUGIN_CATALOG_MAX_BYTES
        )
        cached_catalog = self._plugin_catalog_cache
        if cached_catalog is not None and sig is not None and cached_catalog[0] == sig:
            indexed = cached_catalog[1]
        else:
            parsed = parse_catalog_cache(raw_catalog)
            indexed = (
                None if parsed is None else (parsed[0], RemovedCatalogIndex.from_rows(parsed[1]))
            )
            if sig is not None:
                self._plugin_catalog_cache = (sig, indexed)
        cache_age = self._file_age_seconds(cache_path)
        if indexed is None:
            # Present but unusable: keep the discovered plugins unevaluated and
            # make the panel say so instead of claiming a match.
            return current.model_copy(
                update={
                    "plugin_catalog_cache_present": True,
                    "plugin_catalog_cache_usable": False,
                    "plugin_catalog_cache_stale": False,
                    "plugin_catalog_cache_age_seconds": cache_age,
                    "plugin_catalog_update_count": 0,
                    "plugin_catalog_removed_count": 0,
                }
            )
        entries, removed_index = indexed
        # Upstream drops offline entries past 24h while keeping cached removals
        # as a permanent kill list (hermes_cli/plugin_catalog.py:42-43,390-392).
        fetched_epoch = _iso_to_epoch(raw_catalog.get("fetched_at")) if raw_catalog else None
        if fetched_epoch is None and raw_catalog:
            fetched_num = _coerce_float(raw_catalog.get("fetched_at"))
            if fetched_num > 0:
                fetched_epoch = fetched_num
        effective_age = (
            _age_seconds(fetched_epoch, self._clock()) if fetched_epoch is not None else cache_age
        )
        cache_stale = effective_age is not None and effective_age > LIVE_CATALOG_MAX_STALE_SECONDS
        effective_entries = {} if cache_stale else entries
        plugins = [
            self._flag_plugin_with_catalog(plugin, effective_entries, removed_index)
            for plugin in current.plugins
        ]
        return current.model_copy(
            update={
                "plugins": plugins,
                "plugin_catalog_cache_present": True,
                "plugin_catalog_cache_usable": True,
                "plugin_catalog_cache_stale": cache_stale,
                "plugin_catalog_cache_age_seconds": cache_age,
                "plugin_catalog_update_count": sum(
                    1 for plugin in plugins if plugin.catalog_update_available
                ),
                "plugin_catalog_removed_count": sum(
                    1 for plugin in plugins if plugin.catalog_removed
                ),
            }
        )

    def _flag_plugin_with_catalog(
        self,
        plugin: PluginInfo,
        entries: dict[str, CatalogCacheEntry],
        removed_index: RemovedCatalogIndex,
    ) -> PluginInfo:
        entry = entries.get(plugin.catalog_name) if plugin.catalog_name else None
        update = catalog_update_available(plugin.catalog_sha, plugin.catalog_pin, entry)
        match = removed_index.match(plugin.name, plugin.catalog_name, plugin.catalog_repo)
        if not update and match is None:
            return plugin
        return plugin.model_copy(
            update={
                "catalog_update_available": update,
                "catalog_removed": match is not None,
                "catalog_removed_reason": match.reason if match else "",
            }
        )

    def _scan_plugin_dirs(self, base: Path) -> tuple[list[tuple[Path, str, ManifestChoice]], bool]:
        """``(plugin_dir, key prefix, winning manifest)`` triples under ``base``.

        Bounded twice over, because ``~/.hermes`` is untrusted: at most
        ``_PLUGIN_DIR_ENTRY_LIMIT`` entries of any one directory are examined, and
        at most ``_PLUGIN_LIMIT`` plugin directories are retained. Either cap
        firing sets the truncation flag the panel reports — a capped list must
        never read as a complete inventory.
        """
        found: list[tuple[Path, str, ManifestChoice]] = []
        truncated = False

        def walk(scan: Path, prefix: str, depth: int) -> None:
            nonlocal truncated
            entries = sorted(_bounded_directory_paths(scan, _PLUGIN_DIR_ENTRY_LIMIT + 1))
            if len(entries) > _PLUGIN_DIR_ENTRY_LIMIT:
                truncated = True
            for child in entries[:_PLUGIN_DIR_ENTRY_LIMIT]:
                if (
                    not child.is_dir()
                    or child.name.startswith("__")
                    or child.name in FOREIGN_HARNESS_DIRS
                ):
                    continue
                choice = choose_manifest(self._plugin_manifest_names(child, base))
                if choice is not None:
                    if len(found) >= _PLUGIN_LIMIT:
                        truncated = True
                        return
                    found.append((child, prefix, choice))
                elif depth < MAX_PLUGIN_SCAN_DEPTH and _path_resolves_under(child, base):
                    # No manifest: a category, recursed into once. Past the cap
                    # upstream logs "no plugin.yaml, depth cap reached" and stops.
                    walk(child, category_prefix(prefix, child.name), depth + 1)

        walk(base, "", 0)
        return found, truncated

    def _plugin_manifest_names(self, plugin_dir: Path, base: Path) -> tuple[str, ...]:
        """Manifest filenames present in one plugin directory.

        Returned in ``MANIFEST_NAMES`` order rather than in the order they were
        stat'd, so :func:`choose_manifest` cannot be fed a readdir-order-dependent
        candidate list. A symlink is refused outright and an oversized manifest is
        refused by the byte cap: upstream accepts a symlinked ``plugin.json``,
        hermesd does not, because this check is what stops a plugin tree from
        steering a read outside ``~/.hermes``.
        """
        present: list[str] = []
        for name in MANIFEST_NAMES:
            path = plugin_dir / name
            if _exists_strict(path) and _safe_capped_file(path, base):
                present.append(name)
        return tuple(present)

    def _read_plugin(
        self,
        plugin_dir: Path,
        prefix: str,
        choice: ManifestChoice,
        base: Path,
        *,
        enabled: frozenset[str],
        disabled: frozenset[str],
        disabled_by_update: frozenset[str] = frozenset(),
        install_metadata: JsonMapping,
    ) -> PluginInfo:
        """Build one plugin's record from its winning manifest and its sidecars."""
        portable = choice.filename == PORTABLE_MANIFEST_NAME
        manifest_path = plugin_dir / choice.filename
        raw = (
            self._read_json_cached(manifest_path)
            if portable
            else self._file_cache.read_yaml_mapping(manifest_path)
        )
        if not raw:
            # Present but did not parse (or parsed to nothing). Reported rather
            # than dropped: this directory is a plugin, and the manifest that
            # would have named it is the thing that failed.
            return self._unusable_plugin(plugin_dir, choice, f"{choice.filename} is unreadable")

        caps: list[str] = []
        cap_count = 0
        tools: object = []
        hooks: object = []
        if portable:
            parsed, error = parse_portable_manifest(raw)
            if parsed is None:
                return self._unusable_plugin(plugin_dir, choice, error)
            name, version, description = parsed.name, parsed.version, parsed.description
            # portable_plugin_manifest maps only name/version/description, and
            # never sets kind — so there is no __init__.py scan and no capability
            # or version-gate declaration to read here, however plausible the
            # plugin.json looks.
            kind = PLUGIN_KIND_STANDALONE
            key = plugin_key(prefix=prefix, dirname=plugin_dir.name, name=name)
            requires = ""
        else:
            name = str(raw.get("name") or plugin_dir.name)
            version = _excerpt(raw.get("version") or "", 64)
            description = _excerpt(raw.get("description") or "", 200)
            kind = resolve_plugin_kind(
                raw.get("kind"),
                self._plugin_init_source(plugin_dir),
                declared_present="kind" in raw,
            )
            key = plugin_key(prefix=prefix, dirname=plugin_dir.name, name=name)
            requires = requires_hermes_spec(raw.get("requires_hermes"))
            caps, cap_count = declared_capabilities(raw.get("capabilities"))
            tools = raw.get("provides_tools") or []
            hooks = raw.get("provides_hooks") or raw.get("hooks") or []

        gate = gate_plugin(key=key, name=name, kind=kind, enabled=enabled, disabled=disabled)
        # The installer publishes only directly beneath plugins/. Catalog
        # review belongs to that exact directory's receipt, never a name the
        # plugin manifest chose or a file copied from its tree.
        directory_receipt = None
        install_entry = None
        if plugin_dir.parent == base and not plugin_dir.is_symlink():
            directory_receipt = install_metadata.get(plugin_dir.name)
            # Older receipts keyed by manifest name can still supply the install
            # source and revision without borrowing a reviewed catalog identity.
            install_entry = (
                directory_receipt if directory_receipt is not None else install_metadata.get(name)
            )
        install = install_provenance(install_entry)
        catalog = catalog_provenance_from_install(directory_receipt)
        names_set = {candidate for candidate in (key, name, plugin_dir.name) if candidate}
        dashboard_path = plugin_dir / "dashboard" / "manifest.json"
        dashboard_manifest = (
            self._read_json_confined(dashboard_path)
            if _safe_capped_file(dashboard_path, base)
            else {}
        )
        return PluginInfo(
            name=name,
            version=version,
            description=description,
            source="user",
            activation=gate.activation,
            activation_reason=gate.reason,
            in_both_lists=gate.in_both_lists,
            disabled_by_update=bool(names_set & disabled_by_update),
            kind=kind,
            manifest_key=key,
            manifest_file=choice.filename,
            manifest_shadowed=list(choice.shadowed),
            tool_count=len(tools) if isinstance(tools, list) else 0,
            hook_count=len(hooks) if isinstance(hooks, list) else 0,
            dashboard_enabled=bool(dashboard_manifest),
            requires_hermes=requires,
            declared_capabilities=caps,
            declared_capability_count=cap_count,
            installed_revision=install.revision,
            pinned_revision=install.pinned_revision,
            install_source=install.source,
            catalog_name=catalog.name if catalog else "",
            catalog_repo=catalog.repo if catalog else "",
            catalog_sha=catalog.sha if catalog else "",
            catalog_pin=catalog.pin if catalog else None,
            catalog_tier=catalog.tier if catalog else "",
            catalog_installed_at=catalog.installed_at if catalog else "",
        )

    def _unusable_plugin(self, plugin_dir: Path, choice: ManifestChoice, reason: str) -> PluginInfo:
        """A manifest that is present but unusable: reported, never dropped.

        The directory name is all hermesd can state with evidence, because the
        manifest that would have named the plugin is the thing that failed.
        """
        return PluginInfo(
            name=plugin_dir.name,
            activation=PluginActivation.UNKNOWN,
            activation_reason=reason,
            manifest_file=choice.filename,
            manifest_shadowed=list(choice.shadowed),
        )

    def _read_install_metadata(self, plugins_dir: Path, *, root: Path | None = None) -> JsonMapping:
        """``plugins/.install-metadata.json`` — one read per pass, keyed by name.

        Upstream raises ``PluginOperationError`` on a copy it cannot parse
        (``plugins_cmd.py:434-441``). hermesd treats it as no provenance instead:
        a read-only viewer must not fail a whole panel over a sidecar it reads
        only to annotate that panel, and "no provenance recorded" is the truthful
        reading of a file hermesd cannot parse.
        """
        confinement = root if root is not None else self._paths.root_home
        if not _safe_child_path(plugins_dir, confinement):
            return {}
        path = plugins_dir / INSTALL_METADATA_NAME
        if not _exists_strict(path) or not _safe_capped_file(path, plugins_dir):
            return {}
        return self._read_json_confined(path, root=confinement)

    def _plugin_init_source(self, plugin_dir: Path) -> str:
        """Text of a plugin's ``__init__.py``, for import-free kind detection.

        Upstream routes an undeclared memory/model provider to its own discovery
        by scanning this file; reading it is what lets hermesd agree without
        importing plugin code.
        """
        path = plugin_dir / "__init__.py"
        if not _safe_capped_file(path, plugin_dir):
            return ""
        return _read_text_capped(path, self._paths.root_home)

    def _collect_mcp_servers(self, cfg: dict[str, Any]) -> list[MCPServerInfo]:
        servers = _as_dict(cfg.get("mcp_servers"))
        result: list[MCPServerInfo] = []
        for name, raw_server in sorted(servers.items()):
            server = _as_dict(raw_server)
            if not server:
                continue
            args = server.get("args") or []
            command = _redact_command_string(str(server.get("command") or ""))
            env = _as_dict(server.get("env") or server.get("environment"))
            url = _redact_secret_url(str(server.get("url") or ""))
            target = url
            transport = "url" if url else ""
            if not target and command:
                rendered_env = "env:[REDACTED]" if _has_secret_material(env) else ""
                rendered_args = (
                    " ".join(_redact_secret_args(args)) if isinstance(args, list) else ""
                )
                target = " ".join(part for part in [rendered_env, command, rendered_args] if part)
                transport = "command"
            result.append(
                MCPServerInfo(
                    name=str(name),
                    enabled=bool(server.get("enabled", True)),
                    transport=transport,
                    target=target,
                    tool_filter=_mcp_tool_filter_summary(_as_dict(server.get("tools"))),
                )
            )
        return result

    def _collect_checkpoints(self) -> list[CheckpointInfo]:
        checkpoints_dir = self._paths.profile_path("checkpoints")
        # Each entry is summarised by subprocesses run inside it, so a
        # checkpoints/ link out of the profile home must not be followed.
        if (
            not _safe_child_path(checkpoints_dir, self._paths.profile_home)
            or not checkpoints_dir.is_dir()
        ):
            self._checkpoint_v2_counts.clear()
            self._checkpoint_v2_refs_cache = None
            self._checkpoint_v2_project_meta = {}
            return []

        prior_by_id = {
            cp.repo_id: cp for cp in (self._last_good_by_source.get("checkpoints") or ())
        }
        checkpoints: list[CheckpointInfo] = []
        seen_ids: set[str] = set()

        # v2 shared store: checkpoints/store/ with refs/hermes/<hash16> and projects/<hash16>.json
        store_dir = checkpoints_dir / "store"
        if (
            not store_dir.is_symlink()
            and store_dir.is_dir()
            and _path_resolves_under(store_dir, self._paths.profile_home)
        ):
            checkpoints.extend(self._collect_checkpoints_v2(store_dir, prior_by_id))
            seen_ids.update(cp.repo_id for cp in checkpoints)
        else:
            self._checkpoint_v2_counts.clear()
            self._checkpoint_v2_refs_cache = None
            self._checkpoint_v2_project_meta = {}

        # Legacy v1 per-workdir bare repos directly under checkpoints/<hash16>/
        for repo_dir in sorted(_bounded_directory_paths(checkpoints_dir, _BOUNDED_SCAN_LIMIT)):
            if repo_dir.is_symlink() or not repo_dir.is_dir():
                continue
            if repo_dir.name == "store" or repo_dir.name.startswith(("legacy-", ".")):
                continue
            if repo_dir.name in seen_ids:
                continue
            try:
                checkpoints.append(self._summarize_checkpoint(repo_dir))
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._checkpoint_errors.append(f"{repo_dir.name}: {_safe_exception_text(exc)}")
                cached = prior_by_id.get(repo_dir.name)
                if cached is not None:
                    checkpoints.append(cached)
        return checkpoints

    def _collect_checkpoints_v2(
        self, store_dir: Path, prior_by_id: Mapping[str, CheckpointInfo]
    ) -> list[CheckpointInfo]:
        """Enumerate per-project checkpoint refs inside a v2 shared git store."""
        gc_marker = store_dir / ".gc-pending"
        gc_pending = (
            _safe_child_path(gc_marker, store_dir)
            and _exists_strict(gc_marker)
            and gc_marker.is_file()
        )
        project_meta: dict[str, dict[str, Any]] = {}
        projects_dir = store_dir / "projects"
        if (
            not projects_dir.is_symlink()
            and projects_dir.is_dir()
            and _path_resolves_under(projects_dir, store_dir)
        ):
            try:
                for entry in sorted(_bounded_directory_paths(projects_dir, _BOUNDED_SCAN_LIMIT)):
                    if (
                        entry.suffix != ".json"
                        or not _is_regular_file_strict(entry)
                        or not _is_safe_checkpoint_hash(entry.stem)
                        or not _path_resolves_under(entry, projects_dir)
                    ):
                        continue
                    data = self._read_json_confined(entry, root=self._paths.profile_home)
                    if data:
                        project_meta[entry.stem] = data
            except (FileNotFoundError, NotADirectoryError):
                # Removed mid-scan: confirmed absence, not a failure.
                project_meta = {}
                self._checkpoint_v2_project_meta = {}
            except OSError as exc:
                # An unreadable metadata directory must not blank every workdir
                # label while health stays green: disclose it, keep last-good.
                self._checkpoint_errors.append(f"projects: {_safe_exception_text(exc)}")
                project_meta = {**self._checkpoint_v2_project_meta, **project_meta}
            else:
                self._checkpoint_v2_project_meta = project_meta
        else:
            # A removed metadata directory must not be revived by a later failure.
            self._checkpoint_v2_project_meta = {}
        signature = _confined_git_signature(store_dir)
        cached_refs = self._checkpoint_v2_refs_cache
        if not any(entry[0] == "HEAD" for entry in signature):
            if cached_refs is not None:
                raise OSError("Checkpoint store HEAD is missing")
            refs = {}
        elif cached_refs is not None and cached_refs[0] == signature:
            refs = cached_refs[1]
        else:
            refs = _git_v2_project_refs(store_dir)
            self._checkpoint_v2_refs_cache = (signature, refs)
        store_stat = store_dir.stat()
        history = (
            store_stat.st_dev,
            store_stat.st_ino,
            _file_signature(store_dir / "shallow"),
            _file_signature(store_dir / "info" / "grafts"),
        )
        if history != self._checkpoint_v2_history:
            self._checkpoint_v2_counts.clear()
            self._checkpoint_v2_history = history
        hash_ids = sorted(refs.keys() | project_meta.keys())[:_BOUNDED_SCAN_LIMIT]
        active_oids = {tip.oid for tip in refs.values()}
        self._checkpoint_v2_counts = {
            oid: count for oid, count in self._checkpoint_v2_counts.items() if oid in active_oids
        }
        if (
            cached_refs is not None
            and cached_refs[0] == signature
            and any(
                (tip := refs.get(hash_id)) is not None and tip.oid not in self._checkpoint_v2_counts
                for hash_id in hash_ids
            )
        ):
            # A retried history read can spawn Git even with cached refs.
            _validate_confined_git_contents(store_dir)
        results: list[CheckpointInfo] = []
        for hash_id in hash_ids:
            try:
                results.append(
                    self._summarize_checkpoint_v2(
                        store_dir,
                        hash_id,
                        project_meta.get(hash_id) or {},
                        refs.get(hash_id),
                        gc_pending=gc_pending,
                    )
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._checkpoint_errors.append(f"{hash_id}: {_safe_exception_text(exc)}")
                cached = prior_by_id.get(hash_id)
                if cached is not None:
                    results.append(cached)
        return results

    def _summarize_checkpoint_v2(
        self,
        store_dir: Path,
        hash_id: str,
        meta: Mapping[str, Any],
        tip: GitCheckpointRef | None,
        *,
        gc_pending: bool,
    ) -> CheckpointInfo:
        raw_workdir = str(meta.get("workdir") or "").strip()
        workdir = _printable_capped(_redact_secret_text(raw_workdir[:4096]), 256)
        commit_count = 0
        last_checkpoint_at = None
        last_reason = ""
        if tip is not None:
            cached_count = self._checkpoint_v2_counts.get(tip.oid)
            if cached_count is None:
                cached_count = _git_checkpoint_count(store_dir, tip.oid)
                self._checkpoint_v2_counts[tip.oid] = cached_count
            commit_count = cached_count
            last_checkpoint_at = tip.timestamp
            last_reason = tip.reason
        if last_checkpoint_at is None:
            last_touch = _coerce_float(meta.get("last_touch"))
            if last_touch > 0:
                last_checkpoint_at = last_touch
        workdir_name = Path(workdir).name if workdir else ""
        return CheckpointInfo(
            repo_id=hash_id,
            workdir=workdir,
            workdir_name=workdir_name,
            commit_count=commit_count,
            last_reason=_excerpt(last_reason, 200),
            last_checkpoint_at=last_checkpoint_at,
            storage_version=2,
            gc_pending=gc_pending,
        )

    def _summarize_checkpoint(self, repo_dir: Path) -> CheckpointInfo:
        workdir_file = repo_dir / "HERMES_WORKDIR"
        raw_workdir = _read_text_capped(workdir_file, repo_dir).strip()
        workdir = _printable_capped(_redact_secret_text(raw_workdir[:4096]), 256)
        commit_count, last_checkpoint_at, last_reason = self._checkpoint_summary(repo_dir)
        workdir_name = Path(workdir).name if workdir else ""
        return CheckpointInfo(
            repo_id=repo_dir.name,
            workdir=workdir,
            workdir_name=workdir_name,
            commit_count=commit_count,
            last_reason=_excerpt(last_reason, 200),
            last_checkpoint_at=last_checkpoint_at,
        )

    def _checkpoint_summary(self, repo_dir: Path) -> tuple[int, float | None, str]:
        # A shallow fetch or graft can change the ancestry of an unchanged ref.
        key = str(repo_dir)
        head_path = repo_dir / "HEAD"
        if head_path.is_symlink():
            raise OSError(f"Refusing to inspect symlinked checkpoint HEAD: {head_path}")
        if not _exists_strict(head_path):
            return 0, None, ""
        signature = (
            _git_ref_signature(repo_dir),
            _file_signature(repo_dir / "shallow"),
            _file_signature(repo_dir / "info" / "grafts"),
        )
        cached = self._checkpoint_summary_cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        summary = _git_checkpoint_summary(repo_dir)
        self._checkpoint_summary_cache[key] = (signature, summary)
        return summary

    def _read_skill_description(self, category: str, name: str) -> str:
        """Read the description from a skill's SKILL.md frontmatter."""
        skills_dir = self._paths.profile_path("skills")
        profile_home = self._paths.profile_home
        if not _safe_child_path(skills_dir, profile_home):
            return ""
        # ``category`` may be empty (flat skill) or a nested relative path;
        # see _skill_entries for the enumeration rules.
        skill_md = skills_dir / category / name / "SKILL.md"
        return self._signature_cached(
            "skill_desc",
            skill_md,
            lambda: _skill_description(skill_md, profile_home),
        )

    def _collect_providers(self, data: dict[str, Any]) -> list[ProviderInfo]:
        if not data:
            return []
        active = str(data.get("active_provider") or "")
        pool = _as_dict(data.get("credential_pool"))
        providers_section = _as_dict(data.get("providers"))
        all_names = set(pool.keys()) | set(providers_section.keys())
        return [
            ProviderInfo(
                name=name,
                is_active=(name == active),
                free_tier=_provider_free_tier(_as_dict(providers_section.get(name))),
            )
            for name in sorted(all_names)
        ]

    def _collect_credential_pools(self, data: dict[str, Any]) -> list[CredentialPoolEntry]:
        if not data:
            return []

        providers_section = _as_dict(data.get("providers"))
        entries = []
        now = self._clock()
        for name, raw_entry in sorted(_as_dict(data.get("credential_pool")).items()):
            entry = _select_pool_entry(raw_entry)
            pool_entries = _pool_entries(raw_entry)
            provider_entry = _as_dict(providers_section.get(name))
            entries.append(
                CredentialPoolEntry(
                    name=str(name),
                    label=str(entry.get("label") or name),
                    auth_type=_credential_auth_type(entry, provider_entry),
                    source=str(entry.get("source") or ""),
                    last_status=str(entry.get("last_status") or entry.get("status") or ""),
                    request_count=_coerce_int(entry.get("request_count") or entry.get("requests")),
                    cooldown_remaining_seconds=_credential_cooldown_remaining(
                        entry,
                        sole_credential=sum(
                            1 for item in pool_entries if item.get("last_status") != "dead"
                        )
                        <= 1,
                        now=now,
                    ),
                    model_cooldowns=_active_model_cooldowns(pool_entries, now=now),
                    priority=_coerce_int(entry.get("priority")),
                    token_present=_has_secret_material(entry)
                    or _has_secret_material(provider_entry),
                    expires_at=_credential_expiry(entry, provider_entry),
                    last_refresh=str(
                        entry.get("last_refresh")
                        or entry.get("refreshed_at")
                        or provider_entry.get("last_refresh")
                        or ""
                    ),
                )
            )
        return entries

    def _collect_logs(self) -> LogState:
        # Each entry carries the scope that owns it: `profile_path` streams live
        # under the selected profile, `shared_path` streams under the root. The
        # two cannot be told apart from `LogStream.path` (a bare file name), so
        # the scope travels with the stream — see
        # .codex/rules/source-ownership.md.
        root = SourceScope.ROOT
        profile = SourceScope.PROFILE
        stream_specs = [
            ("agent", self._paths.profile_path("logs", "agent.log"), _LOG_TAIL_LINES, profile),
            ("gateway", self._paths.profile_path("logs", "gateway.log"), _LOG_TAIL_LINES, profile),
            (
                "errors",
                self._paths.profile_path("logs", "errors.log"),
                _ERROR_LOG_TAIL_LINES,
                profile,
            ),
            ("desktop", self._paths.shared_path("logs", "desktop.log"), _LOG_TAIL_LINES, root),
            ("dashboard", self._paths.shared_path("logs", "dashboard.log"), _LOG_TAIL_LINES, root),
            # No upstream writer in the checkout, written beside dashboard.log
            # on real installs: ROOT by observation, like dashboard.log.
            (
                "dashboard.error",
                self._paths.shared_path("logs", "dashboard.error.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            # get_hermes_home()/"logs"/"dashboard-restart.log" —
            # hermes_cli/main_dashboard.py:360-368.
            (
                "dashboard.restart",
                self._paths.profile_path("logs", "dashboard-restart.log"),
                _LOG_TAIL_LINES,
                profile,
            ),
            ("gui", self._paths.shared_path("logs", "gui.log"), _LOG_TAIL_LINES, root),
            ("update", self._paths.shared_path("logs", "update.log"), _LOG_TAIL_LINES, root),
            (
                "gateway.error",
                self._paths.shared_path("logs", "gateway.error.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            (
                "tui crash",
                self._paths.shared_path("logs", "tui_gateway_crash.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            # The real audit trails (nothing upstream writes logs/audit.log):
            # skills hub installs/uninstalls under get_hermes_home()/skills/.hub
            # (tools/skills_hub.py:59-63,386-399) and dashboard auth events under
            # get_hermes_home()/logs (hermes_cli/dashboard_auth/audit.py:46-53).
            (
                "skills.audit",
                self._paths.profile_path("skills", ".hub", "audit.log"),
                _LOG_TAIL_LINES,
                profile,
            ),
            (
                "auth.audit",
                self._paths.profile_path("logs", "dashboard-auth.log"),
                _LOG_TAIL_LINES,
                profile,
            ),
            (
                "managed.worker",
                self._paths.profile_path("logs", "managed-worker.log"),
                _LOG_TAIL_LINES,
                profile,
            ),
            (
                "backend.migration",
                self._paths.profile_path("logs", "backend-migration.log"),
                _LOG_TAIL_LINES,
                profile,
            ),
            (
                "default.plugins",
                self._paths.shared_path("logs", "default-plugins.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            (
                "llama.server",
                self._paths.shared_path("logs", "llama-server.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            (
                "desktop.update",
                self._paths.shared_path("logs", "desktop-update-handoff.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            (
                "gateway.stdout",
                self._paths.shared_path("logs", "gateway.stdout.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            (
                "mcp.stderr",
                self._paths.shared_path("logs", "mcp-stderr.log"),
                _LOG_TAIL_LINES,
                root,
            ),
            ("workspace", self._paths.shared_path("logs", "workspace.log"), _LOG_TAIL_LINES, root),
            (
                "workspace.error",
                self._paths.shared_path("logs", "workspace.error.log"),
                _LOG_TAIL_LINES,
                root,
            ),
        ]
        launch_home, _ = self._gateway_launch_home()
        tool_calls_log = launch_home / "logs" / "tool_calls.log"
        if _safe_child_path(tool_calls_log, launch_home):
            stream_specs.append(("tool.calls", tool_calls_log, _LOG_TAIL_LINES, root))
        streams = [
            self._tail_log_stream(name, path, max_lines, scope)
            for name, path, max_lines, scope in stream_specs
            if _exists_strict(path) or str(path) in self._log_cache
        ]
        cron_lines = self._tail_latest_cron_output(
            self._paths.shared_path("cron", "output"), _LOG_TAIL_LINES
        )
        if cron_lines:
            streams.append(
                LogStream(
                    name="cron",
                    path="cron/output",
                    scope=SourceScope.ROOT,
                    lines=cron_lines,
                )
            )
        stream_map = {stream.name: stream.lines for stream in streams}
        return LogState(
            agent_lines=stream_map.get("agent", []),
            gateway_lines=stream_map.get("gateway", []),
            error_lines=stream_map.get("errors", []),
            cron_lines=cron_lines,
            streams=streams,
        )

    def _with_log_health(self, logs: LogState) -> LogState:
        """Health counters over ROOT ``logs/mcp-stderr.log``, ``gateway.error.log``
        and ``workspace.log``, read incrementally (only appended bytes).

        The same root copies the Logs panel tails: ``tools/mcp_tool_config.py:
        31-35,62-67`` (MCP server banners), ``hermes_cli/gateway_launchd.py:
        265-278`` with ``hermes_cli/stderr_timestamp.py:19-30`` (timestamped
        gateway stderr); ``workspace.log`` has no upstream writer in the
        checkout and is read by observation, as the ``logs`` source reads it.
        """
        now = self._clock()
        health = []
        for filename, spec in LOG_HEALTH_SPECS:
            scanner = self._log_health_scanners.get(filename)
            if scanner is None:
                scanner = self._log_health_scanners[filename] = IncrementalLogScanner(spec)
            result = scanner.scan(
                self._paths.shared_path("logs", filename), self._paths.root_home, now
            )
            if result is not None:
                health.append(result)
        return logs.model_copy(update={"health": health})

    def _collect_profiles(self) -> ProfilesState:
        listing = self._read_named_profiles()
        if listing is None:
            return ProfilesState()
        profiles = [self._summarize_profile(path.name, path) for path in listing.live]
        return ProfilesState(
            profile_count=len(profiles),
            profiles=profiles,
            deleted_tombstone_count=listing.deleted_count,
            incomplete_delete_profiles=list(listing.incomplete),
        )

    def _read_named_profiles(self) -> _ProfileDirectoryReadout | None:
        previous = self._profile_directory_readout
        if previous is not None and previous[0] == self._collect_pass:
            return previous[1]
        listing = self._scan_named_profiles()
        self._profile_directory_readout = (self._collect_pass, listing)
        return listing

    def _scan_named_profiles(self) -> _ProfileDirectoryReadout | None:
        profiles_dir = self._paths.shared_path("profiles")
        if not _safe_child_path(profiles_dir, self._paths.root_home) or not profiles_dir.is_dir():
            return None
        entries = sorted(_bounded_directory_paths(profiles_dir, _BOUNDED_SCAN_LIMIT + 1))
        directories = {
            entry.name: entry
            for entry in entries[:_BOUNDED_SCAN_LIMIT]
            if _named_profile_id(entry.name)
            and _safe_child_path(entry, profiles_dir)
            and entry.is_dir()
        }
        identified = {name for name, path in directories.items() if _has_profile_identity(path)}
        tombstones: set[str] = set()
        incomplete: list[str] = []
        deleted_dir = profiles_dir / ".deleted"
        if deleted_dir.is_symlink():
            raise RuntimeError("profile tombstone directory became unsafe")
        if _safe_child_path(deleted_dir, profiles_dir) and deleted_dir.is_dir():
            names = {
                entry.name for entry in _bounded_directory_paths(deleted_dir, _BOUNDED_SCAN_LIMIT)
            }
            # Check every discovered dir's own tombstone even when the deleted
            # roster exceeded its scan limit.
            for name in sorted(names | directories.keys()):
                if not _named_profile_id(name):
                    continue
                marker = deleted_dir / name
                if not _safe_child_path(marker, deleted_dir) or not marker.is_file():
                    continue
                tombstones.add(name)
                with _open_regular_file(marker) as handle:
                    content = handle.read(64).strip().lower()
                if (
                    content == b"incomplete"
                    or name in identified
                    or (name in directories and content != b"deleted")
                ):
                    incomplete.append(name)
        return _ProfileDirectoryReadout(
            tuple(directories[name] for name in sorted(identified - tombstones)),
            len(tombstones),
            tuple(incomplete),
            len(entries) > _BOUNDED_SCAN_LIMIT,
        )

    def _collect_runtime_status(
        self, gateway: GatewayState, sessions: list[SessionInfo]
    ) -> RuntimeStatus:
        last_activity_age = _latest_runtime_activity_age(self._paths, self._clock())
        has_active_sessions = any(session.is_active for session in sessions)
        recent_activity = (
            last_activity_age is not None and last_activity_age <= _RECENT_ACTIVITY_WINDOW_SECONDS
        )
        agent_running = gateway.running or has_active_sessions or recent_activity
        banner = "" if agent_running else "AGENT OFFLINE"
        return RuntimeStatus(
            agent_running=agent_running,
            last_activity_age_seconds=last_activity_age,
            banner=banner,
        )

    def _with_estop(self, runtime: RuntimeStatus) -> RuntimeStatus:
        """Merge the ESTOP sentinel (``agent/estop.py``) into the runtime status."""
        return runtime.model_copy(update=_read_estop(self._paths, self._clock()))

    def _summarize_profile(self, name: str, profile_home: Path) -> ProfileSummary:
        db_path = profile_home / "state.db"
        logs_path = profile_home / "logs"
        skills_path = profile_home / "skills"
        soul_path = profile_home / "SOUL.md"
        config_path = profile_home / "config.yaml"
        env_path = profile_home / ".env"
        db_safe = _safe_child_path(db_path, profile_home)
        logs_safe = _safe_child_path(logs_path, profile_home)
        skills_safe = _safe_child_path(skills_path, profile_home)
        soul_safe = _safe_child_path(soul_path, profile_home)
        if self._last_profile_exists(name) and not all(
            (
                _safe_or_absent_child_path(db_path, profile_home),
                _safe_or_absent_child_path(logs_path, profile_home),
                _safe_or_absent_child_path(skills_path, profile_home),
                _safe_or_absent_child_path(soul_path, profile_home),
            )
        ):
            raise RuntimeError(f"profile {name} contains an unsafe replacement path")
        session_count = self._profile_session_count(name, db_path) if db_safe else 0
        profile_yaml = profile_home / "profile.yaml"
        meta: JsonMapping = {}
        if _safe_capped_file(profile_yaml, profile_home):
            meta = self._file_cache.read_yaml_mapping(profile_yaml)
        return ProfileSummary(
            name=name,
            display_name=_excerpt(meta.get("display_name") or "", 120),
            description=_excerpt(meta.get("description") or "", 200),
            session_count=session_count,
            latest_log_mtime=_latest_log_mtime(logs_path) if logs_safe else None,
            skill_count=_count_skills(skills_path) if skills_safe else 0,
            db_size_bytes=_file_size(db_path) if db_safe else 0,
            soul_excerpt=(self._cached_soul_excerpt(soul_path, profile_home) if soul_safe else ""),
            config_present=config_path.is_symlink() or config_path.is_file(),
            env_present=env_path.is_symlink() or env_path.is_file(),
        )

    def _with_profile_credentials(self, current: ProfilesState) -> ProfilesState:
        """Platform credential key names held by more than one profile's .env.

        ``hermes doctor`` names duplicates across the default home and every
        named profile (``hermes_cli/doctor_state.py:576-581`` via
        ``gateway_migrate.duplicate_credential_findings``, ``:434-443``); the
        default profile's ``.env`` is the root one. Only key names leave the
        read: values are checked for blankness and dropped. A symlinked ``.env``
        is skipped rather than followed.
        """
        root = self._paths.root_home
        homes = [("default", root)]
        homes.extend(
            (profile.name, self._paths.shared_path("profiles", profile.name))
            for profile in current.profiles
        )
        holders: list[tuple[str, frozenset[str]]] = []
        for name, home in homes:
            env_path = home / ".env"
            if env_path.is_symlink() or not _exists_strict(env_path):
                continue
            if not _path_resolves_under(env_path, root):
                raise RuntimeError(f"unsafe .env for profile {name}")
            holders.append((name, self._cached_env_credential_keys(env_path)))
        return current.model_copy(
            update={"duplicate_platform_credentials": _duplicate_platform_credentials(holders)}
        )

    def _cached_env_credential_keys(self, env_path: Path) -> frozenset[str]:
        """Key names only are cached — the value set never outlives the read."""
        return self._signature_cached(
            "env_credential_keys",
            env_path,
            lambda: _env_platform_credential_keys(_read_env_text(env_path)),
        )

    def _last_profile_exists(self, name: str) -> bool:
        last = self._last_good_by_source.get("profiles")
        if last is None:
            return False
        return any(profile.name == name for profile in last.profiles)

    def _profile_session_count(self, name: str, db_path: Path) -> int:
        # Opening a profile DB snapshots WAL files to a temp dir, so only
        # re-open and re-count when the db (or its -wal) signature changes.
        signature = _db_source_signature(db_path)
        cached = self._profile_count_cache.get(name)
        if cached is not None and signature is not None and cached[0] == signature:
            return cached[1]
        if cached is not None and signature is None:
            return cached[1]
        db = (
            self._custom_db_factory(db_path)
            if self._custom_db_factory is not None
            else HermesDB(
                db_path, allowed_root=db_path.parent, protected_home=self._paths.root_home
            )
        )
        try:
            session_count = db.read_session_count()
            if getattr(db, "last_read_session_count_stale", False):
                raise RuntimeError("profile db returned cached count after sqlite error")
        finally:
            db.close()
        self._profile_count_cache[name] = (signature, session_count)
        return session_count

    def _tail_log_stream(
        self, name: str, path: Path, max_lines: int, scope: SourceScope
    ) -> LogStream:
        key = str(path)
        # Each stream is confined to the home that owns it: a profile log that
        # resolves elsewhere under the root is outside the profile's scope, and
        # an in-home symlink (e.g. logs/agent.log -> ../.env) must be refused.
        home = self._paths.profile_home if scope is SourceScope.PROFILE else self._paths.root_home
        if not _safe_child_path(path, home):
            return LogStream(
                name=name, path=path.name, scope=scope, lines=self._log_cache.get(key, [])
            )
        try:
            st = path.stat()
        except OSError:
            self._log_stream_cache.pop(key, None)
            return LogStream(
                name=name, path=path.name, scope=scope, lines=self._log_cache.get(key, [])
            )
        size_bytes = st.st_size
        mtime = st.st_mtime
        sig = (st.st_mtime_ns, size_bytes, st.st_ino)
        cached_stream = self._log_stream_cache.get(key)
        if cached_stream is not None and cached_stream[0] == sig:
            return cached_stream[1]
        if size_bytes == 0:
            stream = LogStream(
                name=name,
                path=path.name,
                scope=scope,
                size_bytes=0,
                mtime=mtime,
                lines=self._log_cache.get(key, []),
            )
            self._log_stream_cache[key] = (sig, stream)
            return stream
        try:
            text = _read_tail_text(path, self._log_tail_bytes)
            lines = text.strip().splitlines()[-max_lines:]
            result = []
            for raw_line in lines:
                match = _LOG_LINE_PATTERN.match(raw_line)
                if match:
                    ts = match.group(1).split()[-1]
                    # Redact before capping so a credential crossing the line cap
                    # cannot survive as a truncated prefix.
                    message = _redact_secret_text(match.group(4).strip()[:4096])[
                        :_MAX_LOG_LINE_CHARS
                    ]
                    result.append(
                        LogLine(
                            timestamp=ts,
                            component=match.group(2).strip()[:120],
                            level=match.group(3),
                            session_id=_extract_session_id(message),
                            message=message,
                        )
                    )
                elif raw_line.strip():
                    redacted_line = _redact_secret_text(raw_line.strip()[:4096])[
                        :_MAX_LOG_LINE_CHARS
                    ]
                    result.append(LogLine(message=redacted_line))
            if result:
                self._log_cache[key] = result
            stream = LogStream(
                name=name,
                path=path.name,
                scope=scope,
                size_bytes=size_bytes,
                mtime=mtime,
                lines=result or self._log_cache.get(key, []),
            )
            self._log_stream_cache[key] = (sig, stream)
            return stream
        except OSError:
            return LogStream(
                name=name, path=path.name, scope=scope, lines=self._log_cache.get(key, [])
            )

    def _tail_latest_cron_output(self, output_root: Path, max_lines: int) -> list[LogLine]:
        key = f"cron:{output_root}"
        result = _tail_latest_cron_output(
            output_root,
            max_lines,
            self._log_tail_bytes,
            stop_at=self._paths.root_home,
        )
        if result:
            self._log_cache[key] = result
            return result
        return self._log_cache.get(key, [])

    def _latest_cron_output_excerpt(
        self,
        output_root: Path,
        job_id: str,
        max_bytes: int,
    ) -> tuple[str, bool, str, float | None]:
        cache_key = (output_root, job_id)
        cached = self._cron_excerpt_cache.get(cache_key)
        latest = _latest_cron_output_file(output_root, job_id, stop_at=self._paths.root_home)
        if latest is None:
            if cached is not None:
                return cached[1]
            return "", False, "", None
        output_signature: _FileSignature | tuple[str, float | None]
        output_signature = _file_signature(latest) or (latest.name, _mtime(latest))
        if cached is not None and cached[0] == output_signature:
            return cached[1]
        excerpt = _latest_cron_output_excerpt(
            output_root,
            job_id,
            max_bytes,
            stop_at=self._paths.root_home,
        )
        if not excerpt[2]:
            if cached is not None:
                return cached[1]
            return "", False, "", None
        redacted = (
            _redact_secret_text(excerpt[0]),
            excerpt[1],
            excerpt[2],
            excerpt[3],
        )
        # Key on the mtime of the file actually read (excerpt[3]), not the
        # earlier independent directory scan, so key and content never diverge
        # when a newer output lands between the two scans.
        actual_path = output_root / job_id / excerpt[2]
        actual_signature = _file_signature(actual_path) or (excerpt[2], excerpt[3])
        self._cron_excerpt_cache[cache_key] = (actual_signature, redacted)
        return redacted

    def _with_version_check(self, gateway: GatewayState) -> GatewayState:
        """Refresh version evidence independently when the runtime read fails."""
        version, status = self._collect_hermes_version_and_source_check(
            launch_home=self._gateway_launch_home()[0]
        )
        return gateway.model_copy(update={"hermes_version": version, **status})

    def _collect_skin(self) -> str:
        cfg = self._read_yaml_reporting_stale()
        skin = _as_dict(cfg.get("display")).get("skin", "default")
        if not skin:
            return "default"
        return normalize_skin_name(str(skin))

    def interrupt_searches(self) -> None:
        """Abort any in-flight SQLite query (e.g. a long message search)."""
        self._db.interrupt()

    def close(self) -> None:
        self._closing.set()
        with self._lock:
            self._closed = True
            for snapshot in self._kanban_snapshots.values():
                if snapshot[2] is not None:
                    with contextlib.suppress(OSError):
                        snapshot[2].cleanup()
            self._kanban_snapshots.clear()
            with contextlib.suppress(OSError):
                clear_snapshot_cache()
            self._db.close()
