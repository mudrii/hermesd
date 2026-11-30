# Source Ownership: which Hermes home each source is read from

Every on-disk source hermesd reads is resolved through exactly two methods on
`HermesPaths` (`hermesd/paths.py`). This file records **which of the two owns
which source**, and why. Read it before adding a reader; the ownership table at
the bottom is checked against the code by
`tests/test_collector_profiles.py::test_source_ownership_doc_matches_resolver_call_sites`,
so a new reader that is not in the table fails the suite.

The reason this file exists: hermes-agent's default is *profile*-scoped. Its
`hermes_constants.get_hermes_home()` returns the profile home whenever a profile
is active, and the root is the exception — always explicitly justified at the
call site (`get_default_hermes_root()`). hermesd inverts the default: it stays
root-only unless `--profile`/`HERMES_PROFILE` opts in, and it deliberately does
not follow the `active_profile` file. So "where does upstream put this?" and
"where does hermesd look for it?" are two different questions, and conflating
them silently produces a panel that reads the wrong profile's data — or no data
at all, with green health.

## Scope vocabulary

The Collector resolves the configured home at startup and uses that location for both file and database reads. A refresh rejects a redirect of the resolved path, so the dashboard can retain its last coherent view until the next valid refresh or restart.

There are exactly three classes. Do not add a fourth.

| class | meaning |
| --- | --- |
| `ROOT` | `~/.hermes` — `HermesPaths.shared_path()`. Same directory whether or not a profile is selected. |
| `PROFILE` | `~/.hermes/profiles/<name>` when a profile is selected, `~/.hermes` otherwise — `HermesPaths.profile_path()`. |
| `PROCESS-ENV` | Not on disk at all: a value from hermesd's own process environment. |

There is deliberately **no `SHARED` class**. `HermesPaths.shared_home` is a hard
alias for `root_home` — `shared_path()` *is* the root resolver — so a `SHARED`
label would name a distinction the code does not have and would misdocument it.

`SourceScope` in `hermesd/models.py` carries `ROOT` and `PROFILE` only.
`PROCESS-ENV` has no model consumer yet, so it has no enum member; add one when a
model needs to distinguish a value that did not come from disk.

A row whose scope is `MIXED` is not a fourth class: it is one `source_name` that
resolves some of its paths `ROOT` and others `PROFILE`. Those rows are the ones
that need the mixed-model register below.

`PROFILE (derived)` marks a source that resolves no path of its own — it computes
from the session rows another source already read — and therefore inherits that
source's scope.

## Scope is re-derived per call, never cached

`profile_path()` calls `_validate_profile_home()` on **every** call. That is not
redundant work: it is what defeats a symlink swapped in *after* the `HermesPaths`
was constructed, which construction-time validation alone cannot see. Pinned by
`test_profiled_collector_rejects_profile_root_swapped_to_outside` and
`test_collect_profiles_preserves_last_good_when_profile_child_becomes_unsafe_symlink`.

Do not "optimize" a reader by hoisting a resolved path into `Collector.__init__`
or a module-level constant. Agent resolves the active profile at call time for
checkpoints (`agent/checkpoints/manager.py:76-80`), cron (`cron/jobs.py:175-190`),
and hooks (`gateway/hooks.py:25-35`) because a multiplexed gateway serves every
profile from one process. hermesd also resolves per call.

## Rule for new readers (normative)

1. Default to `profile_path()`. If hermes-agent resolves the source through
   `get_hermes_home()`, it is `PROFILE` — that is the overwhelming majority of
   sources (see the table: upstream is profile-scoped for `cron`, `logs`,
   `cache/`, `state/`, `processes.json`, `plugins/`, `hooks/`, `config.yaml`).
2. Use `shared_path()` only when one of these is true:
   - upstream explicitly anchors at `get_default_hermes_root()` (or an equivalent
     root derivation) *and says why* — e.g. `hermes_cli/kanban_db.py:399-402`
     ("Shared across profiles BY DESIGN"), `hermes_cli/process_identity.py:128-133`
     ("Machine-root ledger path");
   - the source is machine-global rather than per-home — e.g. the desktop app's
     `HERMES_HOME` *is* the root (`apps/desktop/electron/main.ts:896,935`), so
     `desktop.log` and `hermes-agent/` live at the root.
3. Cite the upstream `file.py:line` in the reader's docstring, not just in this
   file. The citation is what makes the choice reviewable two years later.
4. If you choose `shared_path()` for something upstream scopes per profile, add a
   pinning test to `tests/test_collector_profiles.py` that names the intent, and
   add the row to the intentional-divergence register below. A divergence with no
   test and no register entry is a bug, not a decision.
5. Add the row to the ownership table with its `source_name`. The test fails
   until you do.

## Ownership table

Keyed by the `source_name` string from the `_SourceSpec` table in
`collector.py::_build_dashboard_state` — that is exactly what appears in
`health.failed_sources`, so an operator can grep a health failure straight to its
owner here. "resolver" is what the scope class means in code: `ROOT` →
`shared_path`, `PROFILE` → `profile_path`, `MIXED` → both.

"verdict" compares hermesd's resolver with upstream's, per path:
`agrees` = same home; `diverges` = different home; `ambiguous` = upstream has
both anchors, or no upstream writer was found. A divergence is **not** an
endorsement: only the rows in the intentional-divergence register are decided.
Everything else that diverges is listed under open divergences.

Upstream paths are relative to the Hermes Agent repository. The updated
persistence, checkpoint, and Bot Chat references below are pinned to
[Agent v0.23.5 (`a428f5344f777ccafe389c79d5b09384abef1437`)](https://github.com/NousResearch/hermes-agent/tree/a428f5344f777ccafe389c79d5b09384abef1437).

| source_name | scope | DashboardState field(s) | on-disk path(s) | resolver | upstream resolver (file:line) | verdict | pinned by |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `sessions` | PROFILE | (raw session rows; no field of its own) | `state.db` | `profile_path` | profile scope and `state.db` path — `persistence_assembly.py:102-116,182-183` | agrees | `test_profiled_collector_reads_profile_scoped_runtime_data` |
| `session_models` | MIXED | `sessions` | `state.db` (profile); `context_length_cache.yaml` (root) | both | `persistence_assembly.py:102-116,182-183`; `get_hermes_home()/"context_length_cache.yaml"` — `agent/model_metadata.py:1132-1135` | diverges (context cache) | UNPINNED |
| `tools_index` | MIXED | `available_tools`, `available_tool_names` | `cache/banner_snapshot.json` (root); `sessions/`, `sessions/session_*.json` (profile) | both | `hermes_cli/banner.py:660-661`; `hermes_cli/status.py:295` | diverges (banner snapshot) | `test_profiled_collector_reads_profile_scoped_runtime_data` (sessions half only) |
| `toolset_availability` | ROOT | `toolset_availability` | `cache/banner_snapshot.json` | `shared_path` | `get_hermes_home()/"cache"/"banner_snapshot.json"` — `hermes_cli/banner.py:660-661` | diverges | UNPINNED |
| `gateway` | ROOT | `gateway` | Launch home: `gateway_state.json`, `gateway.pid`, `.drain_request.json`, `source-checks/<install_id>.json`; root: `config.yaml`, `hermes-agent/install-stamp.json`, local Git metadata; `.update_check` is a legacy fallback | `shared_path` | `gateway/host_rendezvous.py:298-341`; `gateway/status.py:793-825`; `hermes_cli/source_check.py:455-479,581-606` | The verified launch home takes precedence. The shared root remains the fallback. | `test_profiled_collector_reads_root_scoped_cron_kanban_and_gateway` (behaviour pin) |
| `gateway_update_markers` | ROOT | `gateway.update_in_progress*`, `gateway.paused_gateways_*`, `gateway.bootstrap_*` | `.hermes-update-in-progress`, `.hermes-update-paused-gateways.*.json`, `installs/*/bootstrap/*.json` and adjacent locks | `shared_path` | `hermes_cli/update_lock.py:5-17,59`; `hermes_cli/update_pause_record.py:47,62-64`; `hermes_cli/boot_bootstrap.py:102-125,157-182` | agrees | `test_bootstrap_scan_failure_preserves_update_fields_without_freezing_gateway` |
| `gateway_heartbeat` | ROOT | `gateway.heartbeat_age_seconds`, `gateway.loop_health`, `gateway.memory_*` | `state/gateway.heartbeat` (incl. its `mem` block) | `shared_path` | `<HERMES_HOME>/state/gateway.heartbeat` — `gateway/shutdown_watchdog.py:26,44`; `mem` from `gateway/lifecycle_ledger.py:64-74` embedded at `gateway/shutdown_watchdog.py:208-210` | Launch-home path validated by rendezvous, with shared root fallback | UNPINNED |
| `gateway_loop_tick` | ROOT | `gateway.loop_health`, `gateway.loop_tick_armed` | `state/gateway.heartbeat` (reread), witness node `state/gateway.loop-tick.<pid>.sock` (POSIX) / 127.0.0.1:`loop_tick_tcp_port` (Windows) | `shared_path` | `<HERMES_HOME>/state/gateway.loop-tick.<pid>.sock` — `gateway/shutdown_watchdog.py:179-189`; probe client `hermes_cli/gateway.py:373-396`, verdict classify `:444-519` | Launch-home path validated by rendezvous, with shared root fallback | `test_loop_tick_witness_is_probed_from_the_root_home_under_a_profile`, `test_probed_loop_tick_resolves_the_node_under_the_root_home` (behaviour pins) |
| `gateway_restart_storm` | ROOT | `gateway.gateway_starts_recorded`, `gateway.gateway_starts_window`, `gateway.gateway_starts_1h`, `gateway.restart_storm_cap`, `gateway.restart_storm_window_seconds`, `gateway.seconds_since_last_gateway_start`, `gateway.in_respawn_backoff` | `gateway-starts.log` | `shared_path` | `get_hermes_home()/"gateway-starts.log"` — `gateway/status.py:197-203` | Launch-home path validated by rendezvous, with shared root fallback | `test_gateway_launch_files_are_root_scoped_under_a_profile` (behaviour pin) |
| `dashboard_client` | ROOT | `gateway.dashboard_client_attached`, `gateway.dashboard_client_last_frame_age_seconds` | `state/dashboard_clients.heartbeat` | `shared_path` | `<HERMES_HOME>/state/dashboard_clients.heartbeat` — `gateway/scale_to_zero.py:43,92-111` | Launch-home path validated by rendezvous, with shared root fallback | `test_gateway_launch_files_are_root_scoped_under_a_profile` (behaviour pin) |
| `gateway_exit_diag` | ROOT | `gateway.exit_diag_*`, `gateway.forensic_files` | `logs/gateway-exit-diag.log` (tail-read); stat-only: `logs/gateway-shutdown-diag.log`, `logs/gateway-shutdown-watchdog.log`, `logs/gateway_faulthandler.log`, `logs/launchd-reload.log` | `shared_path` | `_exit_diag` writes `get_hermes_home()/"logs"/"gateway-exit-diag.log"` — `hermes_cli/gateway.py:4016-4028`; `_append_exit_diag` `gateway/lifecycle_ledger.py:98-104` | Launch-home path validated by rendezvous, with shared root fallback | `test_gateway_launch_files_are_root_scoped_under_a_profile` (behaviour pin) |
| `gateway_lifecycle` | ROOT | `gateway.lifecycle_phase`, `gateway.last_exit_code`, `gateway.last_exit_reason`, `gateway.unclean_previous_exit`, `gateway.prior_unclean_exit`, `gateway.prior_suspected_oom` | `state/gateway.lifecycle.json` | `shared_path` | `gateway/lifecycle_ledger.py:27-41` (`HERMES_HOME` env, else `get_hermes_home()`) | Launch-home path validated by rendezvous, with shared root fallback | `test_gateway_launch_files_are_root_scoped_under_a_profile` (behaviour pin) |
| `update_receipt` | ROOT | `gateway.last_update_*`, `gateway.runtime_code_skew*`, `gateway.update_*` (fleet, post-swap pid, owed manual serves, settle stamp, runtime outcomes, skips) | `logs/update_receipts/latest.json` | `shared_path` | `hermes_cli/update_receipt.py:229-256` | agrees for the shared update receipts | UNPINNED |
| `gateway_ledgers` | PROFILE | `gateway.gateway_incarnation_count`, `gateway.gateway_backend_groups*`, `gateway.gateway_restarts_24h`, `gateway.current_incarnation_uptime_seconds`, `gateway.pending_delivery_count`, `gateway.failed_delivery_count`, `gateway.pending_deliveries` | `state.db` (`gateway_heartbeats`, `delivery_obligations`) | `profile_path` | `persistence_assembly.py:102-116,182-183` | agrees | UNPINNED |
| `dead_targets` | PROFILE | `gateway.dead_target_count`, `gateway.dead_target_platforms`, `gateway.dead_targets` | `gateway/dead_targets.json` | `profile_path` | `get_hermes_home()/"gateway"/"dead_targets.json"` — `gateway/dead_targets.py:54` ("a per-profile JSON file", `:4-6`) | agrees | `test_dead_targets_are_read_from_the_selected_profile` |
| `restart_loop` | MIXED | `gateway.restart_loop_*` | profile: `gateway/restart_loop.json`; root: `config.yaml` (`gateway.restart_loop_guard` policy, same decision as `config`) | both | `get_hermes_home()/"gateway"/"restart_loop.json"` — `gateway/restart_loop_guard.py:37-38`; policy `gateway/run_shutdown.py:344-363` | agrees (`restart_loop.json`); diverges — **intentional** (`config.yaml`) | `test_restart_loop_is_read_from_the_selected_profile` |
| `restart_pending` | PROFILE | `gateway.restart_notice_*` | `.restart_pending.json` | `profile_path` | `_hermes_home/".restart_pending.json"`, `_hermes_home = get_hermes_home()` — `gateway/run.py:1585-1586,1602`; written `gateway/run_shutdown.py:2054-2064`, unlinked `gateway/run_notifications.py:936-972` | agrees | UNPINNED |
| `serve_restart_pending` | PROFILE | `gateway.serve_restart_*` | `serve_restart_pending/*.json` | `profile_path` | `get_hermes_home()/"serve_restart_pending"` — `hermes_cli/update_serve_obligations.py:40,91` | agrees | UNPINNED |
| `update_receipt_history` | ROOT | `gateway.update_history_*`, `gateway.update_failures` | `logs/update_receipts/update_*.json` | `shared_path` | `hermes_cli/update_receipt.py:229-236,239-256` (root receipt directory and mirror) | agrees for the shared update receipts | UNPINNED |
| `migration` | ROOT | `migration` | `gateway_migration.json`, `config.yaml` | `shared_path` | `<default home>/gateway_migration.json` — `hermes_cli/gateway_migrate.py:37` (`MANIFEST_NAME`) + `:741-742` (`_manifest_path`), where the home is `_default_home()` = `get_default_hermes_root()` at `:212-214`, never a secondary's; `_read_multiplex_flag` (`:335-340`) → `explicit_multiplex_flag` reads `default_home/"config.yaml"` — `hermes_cli/gateway_multiplex_mode.py:49-72` | agrees (`gateway_migration.json`); diverges — **intentional** (`config.yaml`, same decision as `config`) | `test_profiled_collector_reads_the_root_migration_manifest`, `test_profiled_collector_ignores_a_profile_local_migration_manifest` |
| `backend_migration` | PROFILE | `migration.backend_migration_*` | `backend_migration.json` (never reads `backend_migration/` secret backups) | `profile_path` | `get_hermes_home()/"backend_migration.json"` — `hermes_cli/backend_migration_marker.py:20-31` | agrees | `test_bdd_p1_3_gateway_oom_class_metrics_inflight_updates_and_backend_migration` |
| `tokens_today` | PROFILE (derived) | `tokens_today` | (session rows) | none | `persistence_assembly.py:102-116,182-183` | agrees | UNPINNED |
| `tokens_total` | PROFILE (derived) | `tokens_total` | (session rows) | none | `persistence_assembly.py:102-116,182-183` | agrees | UNPINNED |
| `token_analytics` | PROFILE (derived) | `token_analytics` | (session rows) | none | `persistence_assembly.py:102-116,182-183` | agrees | UNPINNED |
| `prompt_cache_routes` | PROFILE | `token_analytics.prompt_cache_routes` | `cache/prompt_cache_routes.json` | `profile_path` | `get_hermes_home()/"cache"/"prompt_cache_routes.json"` — `agent/prompt_cache_routes.py:58-61` | agrees | `test_bdd_p1_2_prompt_cache_lifecycle_routes_warming_and_pruned_spillover` |
| `usage_analytics` | PROFILE (derived) | `usage_analytics` | (session rows, incl. `git_repo_root` `persistence/sqlite/_schema_ddl.py:155-158`) | none | `persistence_assembly.py:102-116,182-183`; semantics mirror `agent/insights.py:378-421,441-453` (platforms, local-time activity, top sessions) and `hermes_cli/web_routers/analytics.py:79-97` (daily series) | agrees | UNPINNED |
| `tool_stats` | PROFILE (derived) | `tool_stats` | (session rows) | none | `persistence_assembly.py:102-116,182-183` | agrees | UNPINNED |
| `tool_call_total` | PROFILE (derived) | `total_tool_calls` | (session rows) | none | `persistence_assembly.py:102-116,182-183` | agrees | UNPINNED |
| `model_usage` | PROFILE (derived) | `token_analytics.usage_source`, `token_analytics.model_usage_*` | (session rows: `session_model_usage`) | none | `persistence_assembly.py:102-116,182-183` | agrees | UNPINNED |
| `background_processes` | ROOT | `background_processes` | `spawn-ledger.json`, `processes.json` | `shared_path` | `get_default_hermes_root()/LEDGER_FILENAME` — `hermes_cli/process_identity.py:29,128-133` ("Machine-root ledger path"); `get_hermes_home()/"processes.json"` — `tools/process_registry.py:42,46-51` | agrees (`spawn-ledger.json`); diverges (`processes.json`) | UNPINNED |
| `process_identity` | ROOT | `background_processes[].identity`, `background_processes[].spawner_pid`, `background_processes[].orphaned` | `spawn-ledger.json` (the cached read `background_processes` already made) plus a process start-time probe | `shared_path` | `get_default_hermes_root()/LEDGER_FILENAME` — `hermes_cli/process_identity.py:29,128-133`; `(pid, create_time)` identity `:174-191`; spawner recorded `:280-302`; orphan verdict `spawner_is_dead` `:325-332`, reaped `:335-360` | agrees | UNPINNED |
| `checkpoints` | PROFILE | `checkpoints` | `checkpoints/` | `profile_path` | `agent/checkpoints/manager.py:76-80` | agrees. The legacy ancestry cache tracks history boundaries as well as refs. | `test_profiled_collector_does_not_read_root_scoped_profile_sources` |
| `config` | ROOT | `config` | `config.yaml` | `shared_path` | `get_hermes_home()/"config.yaml"` — `hermes_constants.py:1430-1432` (`get_config_path()`) | diverges — **intentional, see register** | `test_profiled_collector_keeps_shared_root_config_and_auth` |
| `managed_config` | ROOT | `config.managed_config_present`, `config.managed_locked_key_count` | `/etc/hermes/config.yaml` or `$HERMES_MANAGED_DIR/config.yaml` (default Hermes home only) | `shared_path` gates the system-level read | `website/docs/user-guide/managed-scope.md` (managed config only, never `.env`) | diverges (default-home gate) | `test_managed_config_failure_keeps_last_good_while_local_config_refreshes` |
| `config_backups` | ROOT | `config.config_backups_present`, `config.config_backup_groups`, `config.config_backup_groups_truncated` | `backups/config/config.yaml.<reason>.<YYYYMMDD-HHMMSS>` | `shared_path` | `backups_dir(config_path)` = `config_path.parent/"backups"/"config"` — `hermes_cli/config_backups.py:22,31-32,45-69`, with `config_path` = `get_config_path()` — `hermes_constants.py:1430-1432` | diverges — **intentional, see register** | `test_profiled_collector_keeps_config_backups_on_the_shared_root` |
| `config_profile_posture` | PROFILE | `config.security_advisory_banner_seen`, `config.webapp_sign_in_registered`, `config.lsp_installed_servers` | `cache/advisory_banner_seen`, `webapp/sign-in-registration.json`, `lsp/bin/` (never reads `webapp/session-token`) | `profile_path` | `hermes_cli/webapp_access.py:33`; `agent/lsp/servers.py:242` | agrees | `test_bdd_p2_3_security_posture_managed_scope_shell_hooks_vault_yolo_webapp_and_paid_mcp` |
| `cron` | ROOT | `cron` | `cron/jobs.json`, `cron/.tick.lock`, `cron/output/`, `cron/ticker_heartbeat`, `cron/ticker_last_success`, `cron/ticker_last_error`, `cron/catch_up_occurrences`, `cron/suggestions.json`, `channel_directory.json`, `config.yaml` | `shared_path` | `cron/jobs.py:60-74,98` + `_current_cron_store()` `cron/jobs.py:150-167`; `cron/scheduler.py:1251-1255`; `cron/suggestions.py:31,45-46` — all `get_hermes_home()`, "Cron is per-profile by design (#4707) … Do NOT change this to the default root" | diverges | `test_profiled_collector_reads_root_scoped_cron_kanban_and_gateway` (behaviour pin), `test_cron_catch_up_markers_are_read_from_the_root_store_under_a_profile` (marker pin) |
| `cron_executions` | ROOT | `cron_executions` | `cron/executions.db`, root `config.yaml`, bounded root `.env` (literal values for the two Cron timeout keys only) | `shared_path` | `cron/executions.py:47,185-205`; `cron/env_settings.py`; `hermes_cli/env_loader.py` | Reads the default Cron store. Root `.env` takes precedence over the dashboard environment for these keys. Runtime and managed overrides in the Agent remain outside the observation. Unreadable settings leave claims age-only. | `test_cron_wedge_requires_current_owner_and_effective_progress_timeout` |
| `cron_usage_audit` | ROOT | `cron_usage` | `cron/usage_audit.jsonl` (capped tail) | `shared_path` | `_get_hermes_home()/"cron"/"usage_audit.jsonl"` — `cron/scheduler.py:1196-1197`; writer `_write_usage_audit` `:1206-1216`, record keys `_FireAudit.write` `:2415-2433` | diverges | UNPINNED |
| `cron_deliveries` | ROOT | `cron_deliveries` | `cron/deliveries.db` (`deliveries`) | `shared_path` | `queue_path()` = `get_hermes_home()/"cron"/"deliveries.db"` — `cron/delivery_queue.py:74-80`; schema `:108-128` | diverges | UNPINNED |
| `cron_admissions` | ROOT | `cron.admission_*` | `cron/admissions/*.json` (counts and file age) | `shared_path` | `cron/scheduler_authority.py:11-14,62-79,96-103` uses `get_hermes_home()` | Reads the default Cron store. Journal payloads are discarded after counting. | `test_cron_journal_failure_keeps_last_good_without_freezing_siblings` |
| `cron_cancels` | ROOT | `cron.cancel_pending_count` | `cron/cancels/*.cancel` (file metadata only) | `shared_path` | `cron/cancellation.py:30-53` uses `get_hermes_home()` | Reads the default Cron store. | `test_cron_journal_failure_keeps_last_good_without_freezing_siblings` |
| `cron_dispatch_hold` | ROOT | `cron.dispatch_held*` | `cron/dispatch_held.json` (hold timestamps only) | `shared_path` | `cron/dispatch_hold.py:35-74` uses the active Cron store | Reads the default Cron store. | `test_cron_journal_failure_keeps_last_good_without_freezing_siblings` |
| `cron_notepad` | ROOT | `cron.notepad_*` | `cron/notepad.db` | `shared_path` | `cron/notepad.py:24-34` uses `get_hermes_home()` | diverges | `test_notepad_retains_last_good_while_cron_jobs_refresh` |
| `cron_bot_chat_pending` | ROOT | `cron_bot_chat` | `cron/bot_chat_pending/<key>.json` (capped listing; `content` never kept) | `shared_path` | `get_hermes_home().resolve()/"cron"/"bot_chat_pending"` — `cron/bot_chat_legacy.py:24-33,104-117` | diverges | UNPINNED |
| `cron_recovery_ledgers` | ROOT | `cron_recovery` | `cron/persisted_error_recoveries.jsonl`, `cron/timezone_migration_catchups.jsonl`, `cron/inflight_forced_releases.jsonl` (capped tails) | `shared_path` | `_current_cron_store().cron_dir` — `_append_telemetry_record` `cron/jobs.py:1010-1022`, writers `:1025-1036`, `:1110-1126`; `_get_hermes_home()/"cron"/"inflight_forced_releases.jsonl"` — `cron/scheduler.py:868-884` | diverges | UNPINNED |
| `channels` | ROOT | `channels` | `channel_directory.json`, `channel_aliases.json` | `shared_path` | `gateway/channel_directory.py:40-45` | diverges | UNPINNED |
| `kanban` | ROOT | `kanban` | `kanban.db`, `kanban/boards/<slug>/{board.json,kanban.db}`, `kanban/current`, `config.yaml` | `shared_path` | `kanban_home()` = `get_default_hermes_root()` — `hermes_cli/kanban_db.py:399-407`, "Shared across profiles BY DESIGN: resolving through the active profile's HERMES_HOME would fork the board per profile and break the dispatcher/worker handoff" | agrees | `test_profiled_collector_reads_root_scoped_cron_kanban_and_gateway` |
| `kanban_artifacts` | ROOT | `kanban.task_log_count`, `kanban.task_log_bytes`, `kanban.dispatcher_lock_present` | `kanban/.dispatcher.lock`, `kanban/logs/*.log`, `kanban/boards/<slug>/board.json`, `kanban/boards/<slug>/logs/*.log` (stat only) | `shared_path` | `hermes_cli/kanban_db.py:586-589` (per-board worker logs); `gateway/kanban_watchers.py:243` (dispatcher lock) | agrees | `test_unreadable_worker_logs_keep_last_good_without_freezing_kanban` |
| `kanban_notify` | ROOT | `kanban` (`notify_sub_count`, `notify_platform_counts`, `notify_backlog_total`, `notify_max_backlog`, `notify_backlog_subs`, `notify_orphan_profile_count`, `notify_orphan_profiles`) | `kanban.db` (`kanban_notify_subs`, `task_events`), `profiles/` | `shared_path` | `kanban_home()` = `get_default_hermes_root()` — `hermes_cli/kanban_db.py:399-407` (same root store as `kanban`, "Shared across profiles BY DESIGN"); subs writer `hermes_cli/kanban_db_notify.py:67-141`; profile names `hermes_cli/profiles.py:358-366` | agrees | `test_profiled_collector_reads_root_scoped_cron_kanban_and_gateway` |
| `kanban_worker_identity` | ROOT (derived) | `kanban.active_tasks[].worker_identity`, `kanban.problem_tasks[].worker_identity`, `kanban.recent_tasks[].worker_identity`, `kanban.recent_runs[].worker_identity`, `kanban.worker_pid_reused_count` | (the `tasks`/`task_runs` rows the `kanban` source read: `worker_pid`, `worker_started_at`) plus a process start-time probe | none | `worker_started_at` fingerprint columns `hermes_cli/kanban_db.py:897-904,1011-1015`; written/compared at `hermes_cli/kanban_db_dispatch.py:361-413,1467-1471` (added upstream in 7abe9502ee) | agrees | UNPINNED |
| `operations` | MIXED | `operations` | profile: `projects.db`, `verification_evidence.db`, `response_store.db`, `state.db`, `checkpoints/.last_prune`, `logs/subagent-timeout-*.log` (stat only); root: `desktop-build-stamp.json`, `web-ui-build-stamp.json`, `cache/delegation/live/`, `spawn-ledger.json.corrupt`, `kanban.db`, `kanban/boards/*/kanban.db`, `config.yaml`, `models_dev_cache.json`, `provider_models_cache.json`, `ollama_cloud_models_cache.json`, `pr-monitor-*.json`, `pr_monitor_*.json`, `pr-monitor/*.json`, `pr_monitor/*.json`, `cron/state/pr_monitor*.json` | both | `hermes_cli/projects_db.py:23-25`; `agent/verification_evidence.py:119`; `gateway/platforms/api_server.py:714-715`; `persistence_assembly.py:102-116,182-183`; `hermes_cli/main_desktop.py:47-49`; `hermes_cli/main_web_build.py:187-190`; `tools/delegation_live_log.py:40-43`; `hermes_cli/kanban_db.py:399-407`; `agent/checkpoints/manager.py:76-91`; `agent/checkpoints/maintenance.py:381-406`; `hermes_cli/process_identity.py:128-137,160-171` | agrees (`projects.db`, `verification_evidence.db`, `response_store.db`, `state.db`, `kanban*`, `checkpoints/.last_prune`, `spawn-ledger.json.corrupt`); diverges (`cache/delegation/live/`, both build stamps) | `test_profiled_operations_readers_confine_to_selected_profile_home`, `test_root_mode_operations_confinement_is_unchanged`, `test_profiled_collector_rejects_cross_profile_symlinked_projects_db` |
| `moa_traces` | ROOT | `operations.moa_trace_*` | `moa-traces/*.jsonl` or the root-confined `moa.trace_dir` from `config.yaml` | `shared_path` | `agent/moa_trace.py:25-38` uses `get_hermes_home()` for the default and expands the configured override | diverges as described below. Trace health and the last-good trace readout are tracked independently from the other Operations fields. | `test_collect_moa_config_and_trace_inventory`, `test_collect_moa_and_operations_keep_independent_last_good_state` |
| `delegation_live` | ROOT | `operations.delegation_live_manifests`, `operations.delegation_live_manifest_count` | `cache/delegation/live/<id>/manifest.json`, `cache/delegation/live/<id>/task-*.log` (tail) | `shared_path` | `get_hermes_dir("cache/delegation", "delegation_cache")/"live"` — `tools/delegation_live_log.py:40-43` ("profile-safe, never ~/.hermes"); manifest written at `_write_manifest` `:255-267`, statuses amended at `:270-286` | diverges (same divergence as the `cache/delegation/live/` path the `operations` row already carries; kept on the root resolver so the whole delegation cluster reads one home) | `test_delegation_live_is_root_scoped_under_a_profile` (behaviour pin) |
| `process_receipts` | PROFILE | `operations.process_receipts` | `logs/process-results/proc_*.json` | `profile_path` | `get_hermes_home()/"logs"/"process-results"` — `tools/process_registry_results.py:30,58`; retention `:19-20,28-45` | agrees | `test_process_receipts_are_profile_scoped_under_a_profile` |
| `process_markers` | PROFILE | `operations.process_marker_*` | `telemetry/shared_metrics/process_markers/{*.json,*.json.<pid>.reporting}` | `profile_path` | `get_hermes_home()/"telemetry"/"shared_metrics"/"process_markers"` — `hermes_cli/observability/shared_metrics_process.py:39-40,133-141,164-191` | agrees | `test_process_markers_compare_owner_birth_and_include_claimed_exits` |
| `fleet_relay` | ROOT | `operations.fleet_relay` (relay roster and queue fields) | `bot_relay/{roster.json,outbox/,claimed/,replies/}` | `shared_path` | `tools/bot_relay.py:34-39,86-87` | agrees | `test_bdd_p1_4_fleet_connections_bot_relay_live_delivery_deep_rooms_and_response_keys` |
| `fleet_connections` | ROOT | `operations.fleet_relay` (connection counts and public summaries) | `gateway-connections.json`, `gateway-connections.json.corrupt-*` | `shared_path` | `hermes_cli/gateway_connections.py:4-10,89-110,128-134` | agrees. Malformed collections or members degrade health and keep the last good summary. A valid empty registry clears it. | `test_torn_gateway_connection_registry_keeps_last_good_without_freezing_relay` |
| `bot_live_delivery` | PROFILE | `operations.fleet_relay.live_delivery_*` | `runtime/bot_live_delivery/*.json` (status and age only) | `profile_path` | `tools/bot_live_delivery.py:236-269,341-353` | agrees | `test_torn_bot_receipt_keeps_last_good_and_siblings_keep_refreshing` |
| `local_runtime` | ROOT | `operations.local_runtime` (model inventory and presets) | `models/` (including `assets/`, with a fallback to `runtimes/llamacpp/models/`), `runtimes/llamacpp/{presets.ini,window_overrides.json}`, `config.yaml` (`local_runtime.*`) | `shared_path` | `hermes_cli/local_runtime/bootstrap.py:57-90`; `hermes_cli/local_runtime/presets.py:388-429` | agrees (runtime and model scopes); diverges — **intentional** (`config.yaml`, legacy models path when root inventory is absent) | `test_machine_models_without_router_share_one_cached_inventory` |
| `local_runtime_server` | ROOT | `operations.local_runtime.server_*` | `runtimes/llamacpp/server.json` (`.api_key` never read, `api_key` dropped) | `shared_path` | `hermes_cli/local_runtime/supervisor.py:276-293` | agrees | `test_bad_router_record_keeps_liveness_without_freezing_model_inventory`, `test_bdd_p2_1_managed_llamacpp_local_runtime_drops_api_key` |
| `package_manager` | MIXED | `operations.package_manager` (disk and scratch inventory) | root: `installs/*/environments/`, `cache/partials/`, `backups/*.incomplete.zip`; profile: `sandboxes/`, `pastes/` (stat-only), `cache/scratch/.prune_stuck.json`, explicit profile `backups/*.incomplete.zip` | both | `pm/environments.py`; `tools/tool_result_storage.py`; `hermes_constants.py:1102-1103`; `hermes_cli/backup.py:1069-1111` | agrees | `test_profile_shows_machine_backup_and_oldest_profile_scratch_record`, `test_bdd_p2_2_hermes_pm_disk_hygiene_known_dbs_and_cron_free_space` |
| `package_manager_facts` | ROOT | `operations.package_manager.tools_facts_*` | `tools/facts.json`, `tools/facts.corrupt` (counts and presence) | `shared_path` | `pm/lock.py:33-67`; `pm/workspace.py:81` | agrees | `test_pending_paste_and_tool_facts_fail_independently` |
| `pending_pastes` | PROFILE | `operations.package_manager.pastes_pending_count`, `operations.package_manager.pastes_expired_pending_count` | `pastes/pending.json` (pending count and expiry only) | `profile_path` | `hermes_cli/debug.py:42-59,182-191` | agrees | `test_pending_paste_and_tool_facts_fail_independently` |
| `state_snapshots` | ROOT | `operations.snapshot_count`, `operations.snapshot_total_bytes`, `operations.newest_snapshot_age_seconds`, `operations.snapshots`, `operations.snapshot_failed_count` | `state-snapshots/` (bounded recursive walk, loose `-wal`/`-shm`/`-journal` sidecars grouped with their db), `state-snapshots/<id>/manifest.json` | `shared_path` | `home/"state-snapshots"` where `home = get_hermes_home()` — `hermes_cli/backup.py:37,1142-1144`; "each lands under its OWN `<home>/state-snapshots/`" `hermes_cli/backup.py:1457`; manifest written `hermes_cli/backup.py:1271-1276` | diverges | UNPINNED |
| `blocked_scripts` | ROOT | `operations.blocked_script_count`, `operations.newest_blocked_script_age_seconds`, `operations.blocked_script_names` | `cache/blocked-scripts/` | `shared_path` | `tools/approval_floors.py:63-64` | diverges | UNPINNED |
| `disk_usage` | MIXED | `disk` | root: `logs/`, `models/`, `config.yaml`, `shared-state.db`, `kanban.db`, `kanban/boards/*/kanban.db`, default Cron databases; profile: `sessions/`, `checkpoints/` including `legacy-*`, `cache/*` including `pruned/` and `spillover/`, `state.db-wal`, and its `state.db`, Cron, Discord recovery, projects, response, API runs, shared metrics, memory, and verification databases. Reads the first 20 bytes of each database header. | both | `gateway/hosted_rooms.py:295-312`, `hermes_cli/kanban_db.py:401-415,563-566`, `cron/executions.py:52-59`, `cron/delivery_queue.py:77-82`, `cron/notepad.py:32-33`, `hermes_cli/doctor_platform.py:64-81` | Default Cron also appears under a named profile, alongside the selected profile's Cron databases labeled with their relative paths. Root logs/config retain hermesd's existing ownership. | `test_disk_inventory_keeps_shared_and_scoped_databases_distinct`, `test_machine_models_without_router_share_one_cached_inventory` |
| `pending_actions` | PROFILE | `operations.pending_actions`, `operations.pending_action_total` | `pending/<subsystem>/*.json` (parsed once per file signature for `created_at`; `payload` never retained) | `profile_path` | `get_hermes_home()/"pending"/subsystem/f"{id}.json"` — `tools/write_approval.py:64-65`; record shape `:71-86` | agrees | `test_profile_scoped_pending_dir` |
| `db_recovery` | PROFILE | `operations.db_recovery` | siblings of `state.db`: `state.db.repair-attempts.json`, `state.db.malformed-backup-*` (plus `-wal`/`-shm`/`-journal` sidecars), `state.db.backup-staging-*`, `state.db.retired-wal-*/` (incl. `manifest.json`), `state.db.repair.lock`, `state.db.auto-maintenance.lock`, `state.db.fts_rebuild.lock`, `state.db.pre-update-emergency-*.bak` and abandoned `.partial` / `.partial-journal` | `profile_path` | profile `state.db` in `persistence_assembly.py:102-116,182-183`, automatic repair in `persistence/sqlite/_holder.py:435-447`; ledger, forensic backups and locks in `persistence/sqlite/_state/repair.py:326-327,486-544,118-128,174-224`; retired-WAL generations in `persistence/sqlite/_state/dbfile.py:530-531,623-711` | agrees | `test_profiled_db_recovery_reads_the_selected_profile_home`, `test_profiled_db_recovery_refuses_a_cross_profile_symlink` |
| `hosted_rooms` | MIXED | `operations.hosted_rooms` | profile: `state.db`; root: `shared-state.db` (standalone rooms, handoff IDs, and bounded pending room labels), `state.db` (imported rooms and evidence that the target copy exists or retired) | both | `tui_gateway/methods_groups_forward.py:186-215`; `gateway/hosted_rooms_gateway_import.py:1-29` | Holds the last good metadata for a failed store and keeps refreshing readable stores. Reuses valid handoff evidence to avoid double counting. Pending handoffs stay separate from active rooms and leases until target copy or retirement is observed. | `test_hosted_rooms_is_root_scoped_under_a_profile`, `test_named_profile_keeps_shared_room_visible_after_wa19_handoff`, `test_healthy_room_stores_refresh_while_the_failed_component_stays_last_good` |
| `api_runs` | PROFILE | `operations.api_runs` | `runs_idempotency.db` (protected snapshot with its WAL when present, or immutable read for sidecar-free WAL mode). SQLite rebuilds the shared-memory index in the snapshot. | `profile_path` | `get_hermes_home()/"runs_idempotency.db"` — `gateway/platforms/api_server_run_idempotency.py:69`; permissions tightened to 0600 including sidecars at `:113-120` | agrees. Verifies recorded owner birth and keeps the raw fingerprint private. Last good rows keep advancing ages, deadlines, and liveness during a failed read. | `test_api_runs_is_profile_scoped_under_a_profile`, `test_failed_api_run_read_refreshes_last_good_deadlines_and_owners` |
| `skills` | MIXED | `skills_memory` | profile: `skills/`, `memories/`, `plugin-data/*/idle-tasks/*.json` (stat only); root: `auth.json`, `BOOT.md`, `hooks/`, `plugins/` (incl. installer-owned `plugins/.install-metadata.json`), `config.yaml` | both | `hermes_constants.py:1435-1437` (`get_skills_dir()`); `tools/memory_tool.py:40`; `hermes_cli/auth.py:481-482` (profile) + `hermes_cli/auth.py:494-503` (root read-only fallback); `gateway/hooks.py:25,29-37`; `plugins/plugin_loader.py:30-34`; `hermes_cli/plugins_cmd.py:471-472`; `hermes_cli/plugins_cmd_catalog.py:82-96,146-186`; `hermes_constants.py:1430-1432` | agrees (`skills/`, `memories/`); diverges (`hooks/`, `plugins/` and installer receipts); diverges — **intentional** (`auth.json`); ambiguous (`BOOT.md`) | `test_profiled_collector_reads_profile_scoped_skills`, `test_profiled_collector_keeps_shared_root_config_and_auth` |
| `plugin_catalog` | ROOT | `skills_memory.plugins[].catalog_update_available/catalog_removed/catalog_removed_reason`, `skills_memory.plugin_catalog_cache_*` | `cache/plugin-catalog.json` | `shared_path` | `get_hermes_home()/"cache"/"plugin-catalog.json"` — `hermes_cli/plugin_catalog.py:310` | diverges | `test_plugin_catalog_cache_is_read_from_the_shared_root_under_a_profile` |
| `skills_hub` | PROFILE | `skills_memory.hub_lock_present`, `skills_memory.hub_installed_count`, `skills_memory.hub_quarantine_count` | `skills/.hub/lock.json`, `skills/.hub/quarantine/` | `profile_path` | `get_hermes_home()/"skills"/".hub"` — `tools/skills_hub.py:59-62`; counted as `hermes_cli/doctor_state.py:452-464` does | agrees | UNPINNED |
| `plugin_updates` | PROFILE | `skills_memory.plugin_update_*` | `plugin-update-checks/{last-run,results.json}`, `plugins/.install-metadata.json`, `cache/plugin-update-locks/` | `profile_path` | `get_hermes_home()/"plugin-update-checks"` — `hermes_cli/plugins_cadence.py:20-81`; `hermes_cli/plugins_provenance.py:40-50` | agrees | `test_plugin_update_checks_match_current_profile_install` |
| `default_plugins` | ROOT | `skills_memory.default_plugins_*` | `cache/default-plugins.{settled,lock,rerun,result-*.json}` | `shared_path` | `hermes_cli/default_plugins_ensure.py:32-57` | agrees | `test_bdd_p1_5_plugin_auto_update_default_plugins_and_desktop_plugin_halves` |
| `pairing` | PROFILE | `integrations.pairing_platforms` | `platforms/pairing/<platform>-{pending,approved}.json`, or a populated legacy `pairing/` (counts and approval stamps only; codes, user ids and names are never surfaced) | `profile_path` | `get_hermes_dir("platforms/pairing", "pairing")` — `gateway/pairing.py:58-59,318-348`, `hermes_constants.py:376-388` | agrees | `test_pairing_is_profile_scoped` |
| `webhook_subscriptions` | PROFILE | `integrations.webhook_*` | `webhook_subscriptions.json` (route names and `enabled` only; per-route secrets are never surfaced) | `profile_path` | `get_hermes_home()/"webhook_subscriptions.json"` — `hermes_cli/webhook.py:18-35` | agrees | UNPINNED |
| `shared_metrics` | PROFILE | `integrations.shared_metrics_*` | `telemetry/shared_metrics/metrics.sqlite3` (`counter_aggregates`, `package_outbox` counts by `send_state`, rows with a `last_error`, `consent_marks`; payloads and error text are never read) | `profile_path` | `get_hermes_home()/"telemetry"/"shared_metrics"` — `hermes_cli/observability/shared_metrics.py:179` | agrees | UNPINNED |
| `rate_limits` | PROFILE | `integrations.rate_limit_holds` | `rate_limits/nous.json`, `rate_limits/nous-anonymous.json` | `profile_path` | `get_hermes_home()/"rate_limits"` — `agent/nous_rate_guard.py:37-46` | agrees | UNPINNED |
| `shell_hook_allowlist` | PROFILE | `integrations.shell_hook_*` | `shell-hooks-allowlist.json` (summaries only) | `profile_path` | `agent/shell_hooks.py:39,720-728` | agrees. Approved paths written with the startup alias are checked in the bound profile home. | `test_security_journal_failure_does_not_freeze_other_sources`, `test_cli_reads_approved_hook_drift_when_the_command_names_the_home_alias` |
| `vault` | PROFILE | `integrations.vault_*` | `vault/vault.keyref` (keychain pointer shape and mode); `vault/vault.key`, `vault/vault.json.enc` (stat only) | `profile_path` | `agent/vault_store.py:218-220`; `agent/vault_keychain.py:69-98` | agrees | `test_vault_keyref_validates_storage_and_mode_without_reading_vault_contents` |
| `mcp_event_subscriptions` | PROFILE | `integrations.mcp_event_subscription_*` | `mcp_event_subscriptions.json` (summaries only) | `profile_path` | `tools/mcp_tool_events.py:36,157-191` | agrees | `test_security_journal_failure_does_not_freeze_other_sources` |
| `telegram_flood_cooldowns` | PROFILE | `integrations.telegram_flood_*` | `telegram_flood_cooldown_*.json` (summaries only) | `profile_path` | `plugins/platforms/telegram/adapter.py:483`; `plugins/platforms/telegram/telegram_flood_cooldown.py:39-54,89-93` | agrees | `test_security_journal_failure_does_not_freeze_other_sources` |
| `desktop_plugins` | ROOT | `skills_memory.desktop_plugins`, `skills_memory.desktop_plugin_scan_truncated`, `skills_memory.desktop_installed_app_count` | `desktop-plugins/*/plugin.js` (presence only), package and origin JSON markers, and the app count from `desktop-installed-apps.json` | `shared_path` | app-level `<HERMES_HOME>/desktop-plugins`, explicitly never profile-scoped — `apps/desktop/electron/desktop-plugins-root.ts:1-38`; regular `plugin.js` entry — `apps/desktop/src/contrib/runtime-loader.ts:615-643` | agrees. Plugin discovery and the app registry keep refreshing independently. An invalid optional marker keeps the affected plugin's last good metadata when available. | `test_desktop_inventory_is_root_scoped_when_a_profile_is_selected`, `test_desktop_inventories_refresh_when_optional_metadata_is_unreadable` |
| `mcp_cache` | ROOT | `mcp_cache` | `cache/mcp_schema_cache.json`, `config.yaml` | `shared_path` | `tools/mcp_schema_cache.py:18,22-24` | diverges | UNPINNED |
| `skills_prompt` | ROOT | `skills_prompt` | `.skills_prompt_snapshot.json` | `shared_path` | `agent/prompt_builder.py:1122-1123` | diverges | UNPINNED |
| `memory` | MIXED | `memory` | profile: `memories/` including `*.bak.*`, `SOUL.md`, `skills/`, `skills/.usage.json`, `cache/left-core-<provider>.failed`; root: `config.yaml` | both | `tools/memory_tool.py:40`; `hermes_cli/config.py:581`; `hermes_constants.py:1435-1437`; `tools/skill_usage.py:50`; `hermes_constants.py:1430-1432` | agrees (profile paths); diverges — **intentional** (`config.yaml`) | `test_profiled_collector_does_not_read_root_scoped_profile_sources` |
| `profiles` | ROOT | `profiles` | Named profiles with identity markers (including `profile.yaml` for display metadata) under `profiles/*/` and regular tombstone files under `profiles/.deleted/` | `shared_path` | `hermes_constants.py:401-471`; `hermes_cli/profiles.py:486-520` | Shares the live profile roster with Kanban notifier checks. Retains an explicit incomplete marker even after its directory has disappeared. | `test_profiles_and_kanban_notifiers_share_identity_and_tombstones`, `test_collect_profiles_lists_profile_directories` |
| `profile_credentials` | ROOT | `profiles.duplicate_platform_credentials` | `.env` (the default profile's) and `profiles/*/.env` — platform credential key NAMES only; each value is checked for blankness and dropped, never stored, compared or rendered; a symlinked `.env` is skipped | `shared_path` | every profile home's `.env` — `hermes_constants.py:1440-1442` (`get_env_path()`), enumerated like `hermes doctor` (`hermes_cli/doctor_state.py:551-581`, `hermes_cli/gateway_migrate.py:403-443`) | agrees | UNPINNED |
| `logs` | MIXED | `logs` | profile: `logs/agent.log`, `logs/gateway.log`, `logs/errors.log`, `logs/dashboard-restart.log`, `logs/dashboard-auth.log`, `logs/managed-worker.log`, `logs/backend-migration.log`, `skills/.hub/audit.log`; root: `logs/desktop.log`, `logs/desktop-update-handoff.log`, `logs/dashboard.log`, `logs/dashboard.error.log`, `logs/gui.log`, `logs/update.log`, `logs/default-plugins.log`, `logs/llama-server.log`, `logs/gateway.stdout.log`, `logs/gateway.error.log`, `logs/tui_gateway_crash.log`, `logs/mcp-stderr.log`, `logs/workspace.log`, `logs/workspace.error.log`, `cron/output/`; verified gateway launch home: `logs/tool_calls.log` (root fallback) | both | `hermes_logging.py:219-220,241-244` (agent/errors/gateway/gui); `gateway/run_turn.py:58-75` (tool calls); `hermes_cli/gateway_launchd.py:333,345`; `tools/mcp_tool_config.py:31-35`; `tui_gateway/server.py:50,56`; `hermes_cli/update_cmd.py:468`; `apps/desktop/electron/main.ts:896,981` (desktop.log at the root); `cron/jobs.py:98`; `hermes_cli/main_dashboard.py:360-368` (dashboard-restart.log); `hermes_cli/dashboard_auth/audit.py:46-53` (dashboard-auth.log); `agent/managed_worker.py` (managed-worker.log); `hermes_cli/backend_migration_marker.py` (backend-migration.log); `hermes_cli/default_plugins_ensure.py` (default-plugins.log); `hermes_cli/local_runtime/supervisor.py` (llama-server.log); `tools/skills_hub.py:59-63,386-399` (skills hub audit.log) | agrees (`agent`, `gateway`, `errors`, `desktop`, `desktop.update`, `dashboard.restart`, `auth.audit`, `managed.worker`, `backend.migration`, `tool.calls`, `default.plugins`, `llama.server`, `skills.audit`); diverges (`gui`, `update`, `gateway.stdout`, `gateway.error`, `tui crash`, `mcp.stderr`, `cron/output`); ambiguous (`dashboard`, `dashboard.error`, `workspace`, `workspace.error` — no upstream writer found) | `test_profiled_collector_labels_log_stream_scope`, `test_root_collector_keeps_ownership_labels_on_log_streams` |
| `log_health` | ROOT | `logs.health` | `logs/mcp-stderr.log`, `logs/gateway.error.log`, `logs/workspace.log` (incremental: inode + byte offset remembered, only appended bytes read, a bounded tail backfill on first sight) | `shared_path` | MCP banners `get_hermes_home()/"logs"/"mcp-stderr.log"` — `tools/mcp_tool_config.py:31-35,62-67`; gateway stderr `hermes_cli/gateway_launchd.py:265-278` stamped by `hermes_cli/stderr_timestamp.py:19-30`; `workspace.log` has no upstream writer (see the ambiguous table) | diverges (`mcp-stderr`, `gateway.error` — same root copies the `logs` source tails); ambiguous (`workspace`) | UNPINNED |
| `version_check` | ROOT | `version_behind`, `update_available` | Installation identity in `hermes-agent/` and matching `source-checks/<install_id>.json`; legacy `.update_check` fallback | `shared_path` | `hermes_cli/source_check.py:455-479,581-606` | Reuses the gateway update status and preserves separate installed and target versions. A confined linked Git checkout can verify its own HEAD. Git source-check records require matching checkout evidence. | `test_stopped_gateway_keeps_installed_version_and_matching_update`, `test_linked_checkout_requires_local_head_before_accepting_source_check` |
| `skin` | ROOT | `skin` | `config.yaml` (`display.skin`) | `shared_path` | `hermes_constants.py:1430-1432`; skins themselves live at `get_hermes_home()/"skins"` — `hermes_cli/skin_engine.py:365` | diverges — **intentional** (same decision as `config`) | `test_profiled_collector_keeps_shared_root_config_and_auth` |
| `curator` | MIXED | `curator` | profile: `skills/.curator_state`, `skills/.usage.json`; root: `logs/curator/`, `config.yaml` | both | `agent/curator.py:39-40`; `tools/skill_usage.py:46-51`; `agent/curator.py:452-454` ("telemetry next to agent.log, not under skills/"); `hermes_cli/config.py:615-617,634` | agrees (`.curator_state`, `.usage.json`); diverges (`logs/curator/`) | UNPINNED |
| `curator_activity` | PROFILE | `curator.suppressed_count`, `curator.ledger_*`, `curator.run_claim_*` | `skills/.curator_suppressed`, `skills/.curator_ledger.jsonl` (64 KiB tail), `skills/.locks/curator-run` | `profile_path` | `get_hermes_home()/"skills"` — `tools/skill_usage.py:194-207`, `tools/skill_ledger.py:79-84`, `agent/curator.py:1121-1141` | agrees | UNPINNED |
| `active_sessions` | PROFILE | `active_surfaces`, `active_surface_count` | `runtime/active_sessions.json` | `profile_path` | `hermes_cli/active_sessions.py:175-176` | agrees | `test_profiled_collector_does_not_read_root_scoped_profile_sources` |
| `session_leases` | PROFILE | `session_coordination.leases`, `session_coordination.lease_total` | `state.db` (`session_turn_leases`, `compression_locks`) | `profile_path` | profile scope and `state.db` path — `persistence_assembly.py:102-116,182-183`; turn lease writer `persistence/sqlite/authority/coordination.py:257-276`; compression lock writer `persistence/sqlite/workers/_compression.py:40-62` | agrees | `test_profiled_collector_reads_session_coordination_from_the_profile_db` |
| `gateway_hygiene` | PROFILE | `session_coordination.hygiene` | `state.db` (`gateway_hygiene_state`) | `profile_path` | profile scope and `state.db` path — `persistence_assembly.py:102-116,182-183`; writer `persistence/sqlite/authority/coordination.py:320-342` | agrees | `test_profiled_collector_reads_session_coordination_from_the_profile_db` |
| `gateway_routes` | PROFILE | `session_coordination.routes`, `session_coordination.route_total` | `state.db` (`gateway_routing`) | `profile_path` | profile scope and `state.db` path — `persistence_assembly.py:102-116,182-183`; routing writer `persistence/sqlite/gateway/routing.py:98-111` | agrees | `test_profiled_collector_reads_session_coordination_from_the_profile_db` |
| `generation_churn` | PROFILE | `session_coordination.generations`, `session_coordination.generation_*` | `state.db` (`conversation_generations`) | `profile_path` | profile scope and `state.db` path — `persistence_assembly.py:102-116,182-183`; bump writer `_BUMP_GENERATION_SQL` `persistence/sqlite/conversation/_store/messages_sql.py:38-43`; table DDL `persistence/sqlite/_schema_ddl.py:346-351` | agrees | `test_profiled_collector_reads_session_coordination_from_the_profile_db` |
| `authority` | PROFILE | `session_coordination.authority` | `state.db` (`runtime_epoch`, `session_admissions`, `worker_executions`, `worker_receipts`, `resumable_subagents`), `worker-outboxes/` (stat-only count) | `profile_path` | `persistence/sqlite/_schema_ddl.py:252-304,418-429`; `agent/managed_worker.py:355` | agrees | `test_bdd_p1_1_unified_authority_workers_subagents_and_managed_worker_log` |
| `terminal_sessions` | PROFILE | `terminal_sessions` | `terminal-sessions/tty-*` (plus multiplexer-named breadcrumbs) | `profile_path` | `get_hermes_home()/"terminal-sessions"` — `hermes_cli/terminal_breadcrumbs.py:27-29`, write `:85-92`, 30-day prune `:20-22,64-73` | agrees | `test_profiled_collector_reads_session_coordination_from_the_profile_db` |
| `runtime` | MIXED | `runtime` | profile: `state.db`, `sessions/sessions.json`, `logs/agent.log`; root: `gateway_state.json` | both | `persistence_assembly.py:102-116,182-183`; `hermes_cli/status.py:295`; `hermes_logging.py:219-220,241-244`; `gateway/status.py:304-305` | agrees (profile paths); ambiguous (`gateway_state.json`) | UNPINNED |
| `estop` | MIXED | `runtime.estop_engaged`, `runtime.estop_reason`, `runtime.estop_age_seconds`, `runtime.estop_scope` | profile: `ESTOP`; root: `ESTOP` (checked in that order; one `lstat` each, JSON body read only from a non-symlinked file) | both | `sentinel_path()` = `get_hermes_home()/"ESTOP"` plus the fleet root when it differs — `agent/estop.py:24,33-50`; body `{"reason","engaged_at"}` written at `:64-73`; an empty/corrupt file still counts as engaged (`:1-8`) | agrees | `test_profile_process_honours_the_root_sentinel`, `test_profile_sentinel_is_checked_first`, `test_root_mode_ignores_a_profile_sentinel` |

## Scope notes

Consequences of a row's scope that are easy to misread in a panel. These are not
divergences — the resolver matches upstream — but the *reach* of the read differs
from the reach of upstream's own maintenance code.

**`active_sessions` (PROFILE) reports one registry, not the install.** hermesd
reads `profile_path("runtime", "active_sessions.json")`, exactly where upstream's
`_state_path` puts it (`hermes_cli/active_sessions.py:175-176`), so the row
agrees. But upstream's orphan reclamation sweeps the root home **and every profile
home** (`release_orphaned_leases`, `:687-710`), because a multiplexed gateway
leases across all of them. The occupancy the Sessions panel shows is therefore the
selected profile's registry only: with no `--profile` that is the root registry,
and leases held under any profile home are invisible. The `max_concurrent_sessions`
cap it is compared against is read from the root `config.yaml` (see the `config`
row), which is the file the root-registry acquirer resolves — but a profile-scoped
backend passes its own profile home as `registry_home` while still resolving the
cap through `get_hermes_home()`. Capacity and occupancy can therefore come from
different homes under `--profile`. The resolver is deliberately unchanged: reading
every profile's registry would make panel 2 an install-wide aggregate that no
single upstream enforcement point corresponds to.

**`hosted_rooms` (MIXED) and `api_runs` (PROFILE) share panel 12.** They read independent coordination stores.

- `shared-state.db` is ROOT even under `--profile`. Each gateway's own rooms are in its profile `state.db`. The default gateway imports rooms from the standalone store. In a named profile, hermesd includes the matching handed-off rooms from the default database and keeps other default-gateway rooms private. Room-specific records that were copied count once, and standalone records outside the import still contribute to totals.
- `runs_idempotency.db` is PROFILE, matching upstream's `get_hermes_home()`. With no `--profile` that resolves to the root copy, so reservations made by a profile-scoped API server are invisible in root mode — the same shape as every other PROFILE row here.

`hosted_room*` is empty on an install that has never hosted a room. `run_idempotency` covers the replay window. The upstream store prunes aged terminal rows during reserve or lookup, and long room runs extend `retention_until`. If the file cannot be opened, upstream falls back to an in-memory store. The `durable` capability is advertised over HTTP, so the dashboard's file read cannot verify that fallback. [Upstream store](https://github.com/NousResearch/hermes-agent/blob/a428f5344f777ccafe389c79d5b09384abef1437/gateway/platforms/api_server_run_idempotency.py) · [Upstream capability](https://github.com/NousResearch/hermes-agent/blob/a428f5344f777ccafe389c79d5b09384abef1437/gateway/platforms/api_server_runs.py)

**`db_recovery` (PROFILE) reports one database's artifacts.** Every recovery
artifact is a sibling of the `state.db` upstream repairs, and that database is
`get_hermes_home()/"state.db"`, so the scan is confined to `profile_home`. A root
ledger is not reported for a selected profile and vice versa; unlike
`active_sessions`, upstream has no cross-home sweep here to diverge from.

## Intentional-divergence register

Rows where hermesd **deliberately** reads a different home than upstream, each
pinned by a test that names the intent. This list is the only place a divergence
is a decision. Adding a row here requires a pinning test in
`tests/test_collector_profiles.py`.

| path | hermesd | upstream | why | pinned by |
| --- | --- | --- | --- | --- |
| `~/.hermes/config.yaml` | ROOT | PROFILE — `hermes_constants.py:1430-1432` | hermesd is one dashboard over the whole install. Following a profile's `config.yaml` would make the Config, Skin, Cron-config and MoA panels change meaning depending on a flag, and hermesd does not follow `active_profile`, so the root file is the only one whose provenance is stable. | `test_profiled_collector_keeps_shared_root_config_and_auth` |
| `~/.hermes/auth.json` | ROOT | PROFILE primary — `hermes_cli/auth.py:481-482`, with a documented **read-only root fallback** at `hermes_cli/auth.py:494-503` (also `hermes_cli/auth_oauth_grants.py:79`) | hermesd reads the same root copy upstream falls back to, so provider and credential-pool names stay comparable across profiles. Known cost: a profile-local `auth.json` that *overrides* the root store is invisible to hermesd. | `test_profiled_collector_keeps_shared_root_config_and_auth` |
| `~/.hermes/backups/config/` | ROOT | PROFILE — `hermes_constants.py:1430-1432` via `hermes_cli/config_backups.py:22,31-32,45-69` | Point-in-time copies of the same root `config.yaml` the `config` row reads; reporting a profile-local backups directory would date a config the dashboard never displays. Same decision and same cost as the `config.yaml` row above. | `test_profiled_collector_keeps_config_backups_on_the_shared_root` |

Nothing else belongs here yet. In particular `cron` is **not** an intentional
divergence: upstream comments it as per-profile by design in three separate
places and warns against exactly what hermesd does.

## Open divergences (not blessed)

hermesd reads these `ROOT` while upstream resolves them through
`get_hermes_home()`, i.e. `PROFILE`. With a profile selected, hermesd shows the
root copy and silently misses the selected profile's data.

Most rows are open questions: the tests named "behaviour pin" record what the
code does today so a change is deliberate, not so that the behaviour is
endorsed.

Gateway process files follow the launch home verified by the host rendezvous record. The root home is the fallback when no launch record can be verified. The restart-storm policy still comes from the shared root config.

| path | upstream | note |
| --- | --- | --- |
| `~/.hermes/cron/jobs.json` | PROFILE — `cron/jobs.py:60-74,150-167` | Upstream: "Cron is per-profile by design (#4707) … Do NOT change this to the default root: that re-breaks per-profile isolation." Strongest divergence in this list. Behaviour pin: `test_profiled_collector_reads_root_scoped_cron_kanban_and_gateway`. |
| `~/.hermes/cron/executions.db` | PROFILE — `cron/executions.py:47`, `cron/incidents.py:55` | Same `cron/` store as `jobs.json`; must move with it. |
| `~/.hermes/cron/usage_audit.jsonl` | PROFILE — `cron/scheduler.py:1196-1197` | Same `cron/` store as `jobs.json`; must move with it. Never pruned upstream, so only a capped tail is read. |
| `~/.hermes/cron/deliveries.db` | PROFILE — `cron/delivery_queue.py:74-80` ("Profile-local durable handoff") | Same `cron/` store as `jobs.json`; must move with it. |
| `~/.hermes/cron/notepad.db` | PROFILE — `cron/notepad.py:24-34` | `cron_notepad` follows the root Cron view. |
| `~/.hermes/cron/admissions/*.json` | PROFILE — `cron/scheduler_authority.py:62-103` | `cron_admissions` follows the root Cron view. |
| `~/.hermes/cron/cancels/*.cancel` | PROFILE — `cron/cancellation.py:30-53` | `cron_cancels` follows the root Cron view. |
| `~/.hermes/cron/dispatch_held.json` | PROFILE — `cron/dispatch_hold.py:35-74` | `cron_dispatch_hold` follows the root Cron view. |
| `~/.hermes/cron/bot_chat_pending/` | PROFILE — `cron/bot_chat_legacy.py:24-33` | Same `cron/` store as `jobs.json`; must move with it. Never pruned upstream, so the listing is capped. |
| `~/.hermes/cron/persisted_error_recoveries.jsonl`, `cron/timezone_migration_catchups.jsonl`, `cron/inflight_forced_releases.jsonl` | PROFILE — `cron/jobs.py:1010-1022` (`_current_cron_store()`), `cron/scheduler.py:868-884` | Same `cron/` store as `jobs.json`; must move with it. Never pruned upstream, so only capped tails are read. |
| `~/.hermes/cron/.tick.lock`, `cron/ticker_heartbeat`, `cron/ticker_last_success` | PROFILE — `cron/scheduler.py:1251-1255`, `cron/jobs.py:80-81` | Ticker health is currently reported for the root store only. |
| `~/.hermes/cron/ticker_last_error`, `cron/catch_up_occurrences` | PROFILE — `_current_cron_store()` `cron/jobs.py:150-167`; written by `_write_marker` `:1200-1207`, read by `get_ticker_last_error` `:1283-1292` and `get_catch_up_occurrence_count` `:1257-1263` | Kept on the root resolver deliberately, with the rest of `cron/`, so the `cron` row above stays accurate for every path it names. Consequence: under `--profile`, a selected profile's recorded tick failure and its missed-fire catch-up counter are invisible, exactly as its `jobs.json` and ticker stamps already are. Making only these two markers profile-scoped would make the row `MIXED` for no operator benefit while the jobs they describe still come from the root store. |
| `~/.hermes/cron/output/` | PROFILE — `cron/jobs.py:98` (`OUTPUT_DIR = CRON_DIR/"output"`) | Feeds both the `cron` excerpts and the `logs` "cron" stream. |
| `~/.hermes/cron/suggestions.json` | PROFILE — `cron/suggestions.py:31,45-46` | "Per-profile by design (issue #4707)". |
| `~/.hermes/.update_check` | PROFILE — `hermes_cli/banner.py:268,392` | Drives `version_check` and `gateway.updates_behind`. |
| `~/.hermes/context_length_cache.yaml` | PROFILE — `agent/model_metadata.py:1132-1135` | Feeds `SessionInfo.context_limit`. |
| `~/.hermes/cache/banner_snapshot.json` | PROFILE — `hermes_cli/banner.py:660-661` | Feeds `tools_index` and `toolset_availability`. |
| `~/.hermes/.skills_prompt_snapshot.json` | PROFILE — `agent/prompt_builder.py:1122-1123` | |
| `~/.hermes/state-snapshots/` | PROFILE — `hermes_cli/backup.py:37,1142-1144,1457` | |
| `~/.hermes/cache/blocked-scripts/` | PROFILE — `tools/approval_floors.py:63-64` | |
| `~/.hermes/cache/delegation/live/` | PROFILE — `tools/delegation_live_log.py:40-43` ("profile-safe, never ~/.hermes") | **Decided.** Feeds the live-log count inside `operations` and the whole `delegation_live` source (manifests + task-log tails); kept on the root resolver so both read the same home. |
| `~/.hermes/cache/mcp_schema_cache.json` | PROFILE — `tools/mcp_schema_cache.py:18,22-24` | |
| `~/.hermes/processes.json` | PROFILE — `tools/process_registry.py:42,46-51` | Contrast `spawn-ledger.json`, which upstream *does* anchor at the root — the two registries are not the same scope. |
| `~/.hermes/desktop-build-stamp.json` | PROFILE — `hermes_cli/main_desktop.py:47-49` | In practice the desktop backend runs with the root `HERMES_HOME`, so the root copy is usually the real one; that is an observation about one deployment, not an upstream guarantee. |
| `~/.hermes/web-ui-build-stamp.json` | PROFILE — `hermes_cli/main_web_build.py:187-190` | Same caveat as the desktop stamp. |
| `~/.hermes/channel_directory.json`, `channel_aliases.json` | PROFILE — `gateway/channel_directory.py:40-45` | |
| `~/.hermes/.drain_request.json` | PROFILE — `gateway/drain_control.py:29,61` | |
| `~/.hermes/logs/curator/` | PROFILE — `agent/curator.py:452-454`, `hermes_cli/config.py:615-617,634` | The Curator panel's run reports come from the root copy; `skills/.curator_state` next to it is already profile-scoped, so panel 13 mixes both. |
| `~/.hermes/hooks/` | PROFILE — `gateway/hooks.py:25,29-37` | Upstream is explicit: "under `gateway.multiplex_profiles` every served profile has its own `hooks/`". Created per home at `hermes_cli/config.py:615-617,634`. |
| `~/.hermes/plugins/` | PROFILE — `plugins/plugin_loader.py:30-34`, `hermes_cli/config_migrations.py:271` | `user_plugins_dir()` is `get_hermes_home()/"plugins"`. The installer receipt inherits the same divergence: `_install_metadata_path()` is `get_hermes_home()/"plugins"/".install-metadata.json"` (`hermes_cli/plugins_cmd.py:471-472`). Catalog identity is bound to a direct child by its directory name (`hermes_cli/plugins_cmd_catalog.py:82-96,146-186`). So under `--profile`, a selected profile's own plugins *and* their install provenance are invisible. |
| `~/.hermes/cache/plugin-catalog.json` | PROFILE — `hermes_cli/plugin_catalog.py:310` | **Decided.** The live-catalog cache hermesd compares the plugin sidecars against. Kept on the root resolver with the `plugins/` row above so both sides of the drift comparison describe one home: comparing a root-installed plugin's sidecar against a profile's cache would manufacture drift. Behaviour pin: `test_plugin_catalog_cache_is_read_from_the_shared_root_under_a_profile`. |
| `~/.hermes/moa-traces/` | PROFILE (default) — `agent/moa_trace.py:25-38` | Default is `get_hermes_home()/"moa-traces"`; `moa.trace_dir` overrides it. Upstream resolves a *relative* override against the process cwd (`expandvars`/`expanduser` only), hermesd resolves it against `root_home` — a second, separate difference. |
| `~/.hermes/logs/gui.log` | PROFILE — `hermes_logging.py:220,244` | |
| `~/.hermes/logs/update.log` | PROFILE — `hermes_cli/update_cmd.py:468` | |
| `~/.hermes/logs/gateway.error.log` | PROFILE — `hermes_cli/gateway_launchd.py:333,345` | Note `logs/gateway.log` is written by the same `log_dir` and hermesd already reads *that* one profile-scoped. |
| `~/.hermes/logs/tui_gateway_crash.log` | PROFILE — `tui_gateway/server.py:50,56` | Frozen at import time upstream, but still `get_hermes_home()`. |
| `~/.hermes/logs/mcp-stderr.log` | PROFILE — `tools/mcp_tool_config.py:31-35` | |

### Ambiguous upstream

Neither `_PROFILE_DIRS` (`hermes_cli/profiles.py:32`) nor an exclude set settles
these, or upstream has both anchors at once. Do not "fix" them without deciding
the question first.

| path | evidence |
| --- | --- |
| `~/.hermes/gateway_state.json`, `~/.hermes/gateway.pid` | The *writer* uses the process home (`gateway/status.py:33,296-297,304-305`), which is the profile home for a profile-launched gateway. But the root-anchored readers are deliberate (`hermes_cli/gateway_multiplex_served.py:30,42,59`), and `gateway/status.py:1265-1266` records that "a served profile owns no `gateway.pid`/`gateway_state.json` (#97120)" — so under the multiplexer the root copy is the only one that exists. Per-profile copies are nonetheless read at `hermes_cli/web_routers/status.py:283` and `hermes_cli/gateway.py:799,803`. hermesd's root-only read is correct for the multiplexed case and blind for a standalone profile gateway. |
| `~/.hermes/BOOT.md` | hermesd reads this optional file from the root in every profile via `shared_path("BOOT.md")`. [Reader](../../hermesd/collector.py#L6492) |
| `~/.hermes/logs/dashboard.log`, `logs/dashboard.error.log`, `logs/workspace.log`, `logs/workspace.error.log` | No writer for these four names anywhere in the upstream checkout (searched `.py`, `.ts`, `.mjs` and `.sh`), yet all four exist in the root `~/.hermes/logs/` on the maintainer's machine, so something outside this checkout produces them. hermesd discovers them opportunistically and shows a stream only when its file exists. They are `ROOT` by observation, not by decision. `logs/audit.log` had no writer either and is no longer read: the real audit trails are `skills/.hub/audit.log` (`tools/skills_hub.py:63`) and `logs/dashboard-auth.log` (`hermes_cli/dashboard_auth/audit.py:48`), both `get_hermes_home()` and read `PROFILE` as the `skills.audit` / `auth.audit` streams. |

## Mixed-model register

Models whose fields span more than one scope. A single panel rendering one of
these is showing more than one home at once; per-field labels would be a redesign,
so they are recorded here instead. `LogStream` is the exception: it now carries
`scope` per entry, and the Logs detail view renders it.

| model | what it mixes |
| --- | --- |
| `LogStream` | **Labelled.** `scope` per stream; panel 8's detail view renders `Scope: root` / `Scope: profile` for the selected stream, and `--snapshot-format json` carries it. The scope names the resolver that *owns* the stream, not the directory it resolved to — in root mode a profile-owned stream reads the root copy and is still labelled `profile`. |
| `RuntimeStatus` | The running verdict uses gateway state, active sessions, and evidence of recent activity. The age calculation compares profile `state.db`, `state.db-wal`, `sessions/sessions.json`, and `logs/agent.log` with root `gateway_state.json`. The `estop_*` fields (source `estop`) come from the first `ESTOP` sentinel found, profile then root. `estop_scope` names its scope. [Activity reader](../../hermesd/collect/system.py#L741) |
| `LogState` | The `logs` row lists the profile-owned and root-owned streams. `agent_lines`, `gateway_lines`, and `error_lines` inherit the selected profile; `cron_lines` follows the default Cron store. |
| `SkillsMemory` | Skills, memory files, plugin update checks, and integration journals use the selected profile. The root supplies provider authentication, hooks, the shared plugin inventory, default-plugin preflight, Desktop inventory, and `BOOT.md`. |
| `OperationsState` | Projects, verification, sessions and authority metadata, recovery, API runs, response-store counts, process receipts, pending actions, and model cache summaries are profile-owned. The root supplies snapshots, build stamps, local model inventory, and shared coordination files. Hosted Rooms and package-manager inventory combine both scopes. |
| `CuratorRun` | `skills/.curator_state` is profile-scoped; the `logs/curator/<stamp>/run.json` report tree is root-scoped. The two halves of one panel describe different homes. |
| `GatewayState` | Gateway state, lifecycle, heartbeat, loop witness, respawn ledger, web client attachment and crash artifacts follow the validated launch home. Update receipts and shared policy use the root. Gateway ledgers, dead targets, restart notices and serve obligations use the selected profile. |
| `ConfigSummary` | Shared YAML and config backups feed the main settings. Managed policy uses the system path for the default home, and profile posture uses the selected profile. Process environment supplies dashboard-side settings and the default-home remote-config indicator. |

### Process-environment values (`PROCESS-ENV`)

Dashboard environment values come from `self._env` and can be injected in tests.
For the two Cron timeout settings, a literal assignment in the root Hermes
`.env` takes precedence. Environment reads are checked by
`test_source_ownership_doc_covers_every_process_env_read`.

| env var | ConfigSummary field |
| --- | --- |
| `TOOL_GATEWAY_DOMAIN` | `tool_gateway_domain` |
| `TOOL_GATEWAY_SCHEME` | `tool_gateway_scheme` |
| `FIRECRAWL_GATEWAY_URL` | `firecrawl_gateway_url` (URL-redacted) |
| `TOOL_GATEWAY_USER_TOKEN` | `tool_gateway_routes[].token_present` (presence only) |
| `HERMES_DASHBOARD_AUTH_PROVIDER` | `dashboard_auth_provider` (fallback after `dashboard.auth_provider`) |
| `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` | `dashboard_basic_auth_configured` (presence only) |
| `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD` | `dashboard_basic_auth_configured` (presence only) |
| `HERMES_GATEWAY_LOCK_DIR` | host rendezvous directory override (default-home only) |
| `XDG_STATE_HOME` | host rendezvous state root for `host-gateway.json` (default-home only) |
| `HERMES_CONFIG_BACKEND` | `config_backend_remote` (flags `remote` backend where local `config.yaml` is inactive) |
| `HERMES_MANAGED_DIR` | IT-managed scope directory override for `config.yaml` (default-home only) |
| `HERMES_CRON_TIMEOUT` | Inactivity bound for the default Cron claim diagnostic. A literal root `.env` assignment takes precedence. |
| `HERMES_CRON_SCRIPT_TIMEOUT` | Script bound for the default Cron claim diagnostic. A literal root `.env` assignment takes precedence. |
| `PYTEST_CURRENT_TEST` | pytest guard preventing default `/etc/hermes/config.yaml` bleed in tests |

Two further environment variables are read at the CLI layer, not by the collector,
and select the home itself rather than a source inside it: `HERMES_HOME`
(`__main__.py:130`) and `HERMES_PROFILE` (`__main__.py:140`).

## Sources hermesd does not read

Recorded so the next reader does not have to re-derive the scope from scratch.

| path | upstream scope | note |
| --- | --- | --- |
| `~/.hermes/active_profile` | ROOT | `hermes_constants.py:88`. hermesd deliberately does **not** follow it — pinned by `test_default_collector_ignores_active_profile_file`. |
| `~/.hermes/skins/` | PROFILE | `hermes_cli/skin_engine.py:365`. hermesd reads the skin *name* from root `config.yaml` and resolves colours itself. |
