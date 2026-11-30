# Hermes Agent (`v0.21.6`–`v0.23.5`) Upstream Feature Analysis & `hermesd` Monitoring Proposals

**Analysis Date:** 2026-11-29  
**`hermesd` Baseline:** Last upstream feature sync at `77b21df` (2026-09-23), pinned to `hermes-agent` commit `38c289c014` (`v0.21.5` / `v2026.9.24`).  
**Upstream `NousResearch/hermes-agent` Target:** `HEAD` (`v0.23.5+`, 2026-11-28) — **15 stable releases** (`v0.21.6`, `v0.21.7`, **`v0.22.0 The Threshold Release`**, `v0.22.1`–`v0.22.7`, **`v0.23.0 The Hearth Release`**, `v0.23.1`–`v0.23.5`), **37,104 commits**, **1,611 new non-test Python modules**, plus full-scale persistence, gateway, packaging, plugin, and runtime architecture rewrites.

> [!IMPORTANT]
> **Key Finding:** `hermesd` is not merely missing new monitoring widgets — **at least 7 existing `hermesd` monitors are already silently broken or blind on modern `v0.22`–`v0.23.5` Hermes installs** (verified live against `~/.hermes`), including Checkpoints, Cron Ticker Health, Update Checks, Archived Update Receipts, Curator Run Claims, Hosted Rooms, and Unified-Gateway Session Sources. Fixing this drift is **Phase 0 (P0)** before expanding into net-new features.

---

## Executive Summary

Between late September and late November 2026, Hermes Agent underwent its largest architectural shift since launch:

1. **One Gateway Owns Every Local Session (`v0.22.0`–`v0.23.5`):** CLI, TUI, Desktop, Webapp, ACP editors, messaging bots, and cron now attach to one host-singleton gateway backed by a refactored `persistence/sqlite/*` authority layer (`runtime_epoch`, `session_admissions`, `worker_executions`, `resumable_subagents`), host rendezvous records (`host-gateway.json`), and a control socket (`gateway.sock`).
2. **Gateway-Served Webapp, Multi-Host Connections & Autonomous Group Chats (`v0.23.0`):** The full Desktop workspace is served over `webapp.*`, Desktop/Webapp share `gateway-connections.json` across local/SSH/remote/Cloud hosts, Group Chats moved into `<profile>/state.db` with auto-routing/driver tasks/attachments/replicas, and cross-host bot DMs route via `bot_relay/` + `runtime/bot_live_delivery/`.
3. **Managed `llama.cpp` Local Runtime & Unified Package Manager (`hermes pm`, `v0.22.0`):** Local open models run via a managed `llama-server` under `<root>/runtimes/llamacpp/` and `<root>/models/*.gguf`, while `hermes pm` owns hash-checked Python 3.14 / Node / Chromium / uv / ffmpeg / ripgrep under `<root>/tools/` and `<root>/installs/<sha16>/`.
4. **Prompt-Cache Lifecycle Controller & Compaction Hardening (`v0.23.2`–`v0.23.3`):** Per-session `prompt_cache_clock`, learned `cache/prompt_cache_routes.json`, keep-alive `task="cache_warm"` warming spend, opt-in `compression.prepare_ahead`, and `cache/{pruned,spillover}/` tool-result archives.
5. **1,050+ Plugin Catalog, Auto-Update, Core Slimming & Security Posture (`v0.22.0`–`v0.23.5`):** Live `plugin-catalog.json` cap grew 2 MiB → 16 MiB; messaging adapters, memory providers, Langfuse, Camofox, Singularity, and `mcp-serve` moved to plugins; `plugins.auto_apply`, `plugin-update-checks/`, `default-plugins` preflight, paid MCP `tool_costs`/`spend_limit`, `mcp_event_subscriptions.json`, `hermes curator lock`, `shell-hooks-allowlist.json`, managed `/etc/hermes/config.yaml`, and OS-keychain `vault/` landed.

```mermaid
flowchart LR
    subgraph Old["hermesd v2026.9.26 Assumptions (v0.21.5)"]
        O1["checkpoints/&lt;hash&gt;/HEAD + HERMES_WORKDIR"]
        O2[".update_check + update_&lt;ts&gt;_&lt;pid&gt;.json"]
        O3["cron/ticker_heartbeat (&lt;float&gt;)"]
        O4["skills/.locks/curator-run (&lt;pid&gt;)"]
        O5["shared-state.db ONLY (hosted rooms)"]
        O6["sessions.source = cli|tui|desktop"]
        O7["cache/plugin-catalog.json (<=8 MiB) + .hermes-catalog.json"]
    end

    subgraph New["Upstream hermes-agent v0.23.5 Reality"]
        N1["checkpoints/store/ (refs/hermes/&lt;hash16&gt; + projects/*.json)"]
        N2["source-checks/&lt;install_id&gt;.json + update_*_&lt;id&gt;.json + pm_*.json"]
        N3["cron/ticker_heartbeat (&lt;float&gt; &lt;pid&gt;)"]
        N4["skills/.locks/curator-run (JSON pid/start/machine)"]
        N5["&lt;profile&gt;/state.db (live rooms) + shared-state.db (standalone/peers)"]
        N6["sessions.source = 'local' + sessions.created_source"]
        N7["cache/plugin-catalog.json (<=16 MiB, 24h TTL) + .install-metadata.json"]
    end

    O1 -. "100% blind" .-> N1
    O2 -. "100% blind / overwritten" .-> N2
    O3 -. "always UNKNOWN" .-> N3
    O4 -. "always None" .-> N4
    O5 -. "blind + frozen ghosts" .-> N5
    O6 -. "all collapse to 'local'" .-> N6
    O7 -. "size/spoof/keying drift" .-> N7
```

---

## Part 1 — Verified Breaking Changes & Silent Drift in Existing `hermesd` Readers

Every row below was empirically verified against `/Users/mudrii/.hermes/hermes-agent` (`v0.23.5+`) and `/Users/mudrii/src/hermes/hermesd` (`e960007`), using `hermesd`'s canonical 13-panel registry ([__init__.py](../hermesd/panels/__init__.py#L132-L146)).

### P0 — Critical Breakages (Silent Blindness / Data Corruption Today)

| ID | Subsystem & Panel | Upstream Reality (`hermes-agent`) | Current `hermesd` Behavior | Live Impact Today |
|---|---|---|---|---|
| **DRIFT-01** | **Checkpoints v2 Store** (`[4] Tools`, `[12] Operations`) | `tools/checkpoint_manager.py` deleted; replaced by `agent/checkpoints/{manager,maintenance,pruning,refs}.py`. Single shared bare store at `<profile>/checkpoints/store/` with `refs/hermes/<hash16>`, `store/projects/<hash16>.json`, `store/ledgers/<hash16>.json`, `store/.gc-pending`, and `checkpoints/legacy-<ts>/`. | [collector.py](../hermesd/collector.py#L5332-L5389) & [system.py](../hermesd/collect/system.py#L292-L341) scan direct child dirs for `HERMES_WORKDIR` and run `git rev-list --count HEAD`. | **100% blind** on v0.23+ homes (verified live: `~/.hermes/checkpoints/store/` exists). Reports 1 bogus `store` row with 0 commits. |
| **DRIFT-02** | **Cron Ticker Heartbeat** (`[6] Cron`) | `cron/jobs.py:1291` writes `f"{time.time()} {os.getpid()}"` to `cron/ticker_heartbeat`. | [cron.py](../hermesd/collect/cron.py#L733-L747) parses via `float(raw.strip())`. | **Always `UNKNOWN`** (verified live: `~/.hermes/cron/ticker_heartbeat` is `'1795895581.651273 98025'`, triggering `ValueError` → `None`). |
| **DRIFT-03** | **Update Checks** (`[1] Gateway`, Header) | `.update_check` retired (zero writers). Replaced by `source-checks/<install_id>.json` (`hermes_cli/source_check.py:304-310,606`) + `source-checks/release-runtime.json`. On release channels, `behind == -1` (`UPDATE_AVAILABLE_NO_COUNT`) signals an available update. | [collector.py](../hermesd/collector.py#L2545-L2571) & [collector.py](../hermesd/collector.py#L5859-L5867) read only `shared_path(".update_check")`. | **100% blind** (verified live: `.update_check` does not exist; `source-checks/` has 3 JSON files). |
| **DRIFT-04** | **Update Receipts Archive & `pm.receipt` Collision** (`[1] Gateway`) | `hermes_cli/update_receipt.py:259-262` renamed archive files to `update_<YYYYMMDD>_<HHMMSS>_<pid>_<update_id>.json` and added outcomes `"interrupted"`, `"refused"`, plus `carried_manual_serves`. Meanwhile `pm/receipt.py:124-155,311` **overwrites `logs/update_receipts/latest.json`** on every PM venv sync/plugin-check (`kind: "sync"|"update"|"plugin-check"`). | [gateway.py](../hermesd/collect/gateway.py#L99) `_ARCHIVED_RECEIPT_RE` (`update_\d{8}_\d{6}_\d+\.json`) rejects all new archive filenames; [gateway.py](../hermesd/collect/gateway.py#L816-L928) assumes `latest.json` is always an `UpdateReceipt`. | **100% of archived receipts ignored** (verified live: all 8 files in `~/.hermes/logs/update_receipts/` carry `_<update_id>`). PM syncs wipe `latest.json` update skew/version fields. |
| **DRIFT-05** | **Curator Run Claim Lock** (`[13] Curator`) | `agent/curator.py:1189-1197` → `agent/idle_schedule.py:72-76,134-161` writes JSON `{"pid", "start", "machine", "image"}` to `skills/.locks/curator-run`. | [curator.py](../hermesd/collect/curator.py#L97-L103) checks `stripped.isdigit()`. | **`run_claim_pid` always `None`, `run_claim_live` always `False`** even while a curator run holds the lock. |
| **DRIFT-06** | **Hosted Rooms Moved to Profile `state.db`** (`[12] Operations`) | Gateway-hosted Group Chats now write to `<profile>/state.db` (`persistence/sqlite/gateway/_hosted_store.py:3,116-127`) and fence handed-off `shared-state.db` rows via `hosted_room_gateway_handoffs` + `authority_gateway_id='*:gateway-store'` without deleting old rows (`gateway/hosted_rooms_gateway_import.py:89-149`). Standalone rooms & RoomLink grants remain in `shared-state.db`. Also 4 new event kinds (`room.context_set`, `room.assignment`, `room.routed`, `room.continued`). | [collector.py](../hermesd/collector.py#L4317-L4357) & [hosted_rooms.py](../hermesd/collect/hosted_rooms.py#L104-L177) read ONLY `shared-state.db`; [models.py](../hermesd/models.py#L2612-L2647) lacks the 4 event kinds. | **Blind to all live gateway Group Chats**, shows frozen pre-handoff ghosts as active, and flags healthy room routing/settings events as `unknown_event_kind_count`. |
| **DRIFT-07** | **Plugin Catalog 16 MiB Cap, 24h TTL, Provenance & Repo Normalization** (`[7] Skills / Integrations`) | `hermes_cli/plugin_catalog.py:43,49,277-297` raised `_MAX_LIVE_BYTES` to **16 MiB**, expires `entries` after **24h** (keeping `removed`), and normalizes `git@host:owner/repo` ↔ `https://host/owner/repo`. Authoritative provenance moved from spoofable `<plugin>/.hermes-catalog.json` to `plugins/.install-metadata.json["<dir_name>"]["catalog"]` (`plugins_cmd_catalog.py:67-105`). | [file_cache.py](../hermesd/file_cache.py#L26) caps at **8 MiB**; [collector.py](../hermesd/collector.py#L5008-L5083) has no 24h TTL; [plugins.py](../hermesd/collect/plugins.py#L348-L354) misses SSH/HTTPS normalization and [collector.py](../hermesd/collector.py#L5219-L5287) reads untrusted `.hermes-catalog.json` and keys metadata by manifest `name` instead of dir name. | Catalog files >8 MiB blank update/removal checks; SSH vs HTTPS kill-list matches fail; directory-renamed plugins lose provenance; untrusted in-tree JSON can spoof catalog pins. |

### P1 — High Severity Drift (Wrong Metrics, False Alerts, or Misclassification)

| ID | Subsystem & Panel | Upstream Reality (`hermes-agent`) | Current `hermesd` Behavior | Impact |
|---|---|---|---|---|
| **DRIFT-08** | **Unified Gateway Session Source Collapse** (`[2] Sessions`, `[3] Tokens`) | `gateway/session_policy.py:87-116` & `persistence/sqlite/_schema_ddl.py:131` store local interactive chats (`cli`, `tui`, `desktop`, `acp`) with `sessions.source = 'local'` and originating surface in **`sessions.created_source`**. | [db.py](../hermesd/db.py#L338-L395) does not select `created_source`; Panels `[2]`/`[3]` group and filter strictly by `source`. | All post-v0.23 interactive sessions collapse into `"local"`; `source:cli`/`tui`/`desktop` filters miss them. |
| **DRIFT-09** | **Host-Singleton Gateway Launched From Named Profile** (`[1] Gateway`) | `gateway/host_rendezvous.py:114-128,597-640` publishes `host-gateway.json` in `$XDG_STATE_HOME/hermes/gateway-locks/` naming the actual launching `home`. `gateway_state.json`, `gateway.pid`, `gateway.heartbeat`, `gateway.lifecycle.json`, and `gateway.sock` live in `record.home`. | [collector.py](../hermesd/collector.py#L2028-L2522) hardcodes `shared_path(...)`. | If the host gateway was started from a named profile, `hermesd` reports a live gateway as **Stopped**. |
| **DRIFT-10** | **Live `draining`/`starting` Gateway Reported Stopped + Stale `.drain_request.json`** (`[1] Gateway`) | `gateway/status.py:1439` treats `draining` and `starting` as live; `gateway/drain_control.py:97,138-207` expires `.drain_request.json` after 1h or across boot `epoch`. | [gateway.py](../hermesd/collect/gateway.py#L203) allows only `{"running", "degraded"}`; [collector.py](../hermesd/collector.py#L2112-L2134) treats any `.drain_request.json` as active forever. | Gateway flaps to "Stopped" during update drains/boot; orphaned pre-reboot drain files stick permanently. |
| **DRIFT-11** | **Cron `executions.db` `'cancelled'`/`'missed'` & `suggestions.json` Inflation** (`[6] Cron`) | `cron/executions.py:39-40,101,240` widened statuses with `'cancelled'` and `'missed'` (both terminal) and added `progress_at`. `cron/suggestions.py:39-42,193-202` retains `"dismissed"` records permanently on disk. | [cron.py](../hermesd/collect/cron.py#L421-L436) buckets `cancelled`/`missed` into `unknown_24h` (`N?` anomaly) and omits them from retention cap; [cron.py](../hermesd/collect/cron.py#L262-L271) returns raw `len(value)`. | False `N?` anomaly alerts on cancelled/missed jobs; `suggestion_count` inflates permanently and never returns to 0. |
| **DRIFT-12** | **Kanban Claim TTL (300s → 900s), `board.json` & Archived Tombstones** (`[11] Kanban`) | `hermes_cli/kanban_db.py:280,289` raised `DEFAULT_CLAIM_TTL_SECONDS` to **900s** (and heartbeat max-stale **3600s**). `kanban_db_boards.py:19-25,136-192` uses `board.json` as board identity marker, archives boards to `boards/_archived/<slug>-<ts>/` with `archived: true` tombstones. | [kanban.py](../hermesd/collect/kanban.py#L39) hardcodes `300s`; [collector.py](../hermesd/collector.py#L3763-L3805) discovers boards solely by `kanban.db`. | False-positive stale-claim alerts on healthy 5–15 min LLM turns; uncreated DB stubs counted as boards; archived tombstones mishandled. |
| **DRIFT-13** | **Profiles Tombstones & Ghost Directories** (`[9] Profiles`) | `hermes_constants.py:332,401-480` & `hermes_cli/profiles.py:458,489,1105` mark deleted/mid-delete profiles via `profiles/.deleted/<name>` (`deleted\n`/`incomplete\n`) and require `PROFILE_ID_RE` + identity markers. | [collector.py](../hermesd/collector.py#L5591-L5606) lists every subdir under `profiles/`. | `.deleted/`, staging dirs, deleted profiles, and empty ghost dirs show as live profiles. |
| **DRIFT-14** | **Gateway Lifecycle OOM Fields, Forensic Watchdog Log & `scale_to_zero`/`relay` Mirror** (`[1] Gateway`) | `gateway/lifecycle_ledger.py:407-563` added `prior_oom_kill_seen`/`scope`, `prior_exit_reason`, `prior_host_memory_pressure`, `pidns`, and `gateway.previous_watchdog_exit` / `gateway.state_db_integrity` exit-diag tags + `logs/gateway-shutdown-watchdog.log`. `scale_to_zero.py:37` checks `"relay"` only; `status_served.py:50-79` mirrors `"relay"` in all states. | [gateway.py](../hermesd/collect/gateway.py#L125-L136,L641-L670,L1166) misses all OOM/watchdog fields & `relay` mirror; [config.py](../hermesd/collect/config.py#L593-L605) checks `{"raft","photon","imessage"}` instead of `"relay"`. | Kernel OOM & watchdog kills missed; `scale_to_zero_relay_only` always wrong for real relay gateways; served profiles miss `relay` status. |

### P2 — Medium Drift (Incomplete Coverage, Mislabeling, or False Warnings)

| ID | Subsystem & Panel | Drift Summary (`hermes-agent` → `hermesd`) |
|---|---|---|
| **DRIFT-15** | **`response_store.db` Scope & `runs_idempotency.db` Tombstones** (`[12] Operations`) | `response_store.db` is now per-profile (`api_server.py:1099,1693-1704`) and mixes `idem:` envelopes into `responses` (hermesd reads ROOT only at [collector.py](../hermesd/collector.py#L3989-L4011)). `runs_idempotency.db` `find_or_close` inserts synthetic `fingerprint='closed'` tombstones that [api_runs.py](../hermesd/collect/api_runs.py#L91-L180) counts as real `cancelled` runs. |
| **DRIFT-16** | **Bot Chat Delivery Moved Out of `cron/bot_chat_pending/`** (`[6] Cron`, `[12] Operations`) | `cron/bot_chat_delivery.py` was deleted; live Bot Chat delivery now writes `<profile>/runtime/bot_live_delivery/<id>.json` (`tools/bot_live_delivery.py:26-28,137-138`), leaving `cron/bot_chat_pending/` as a legacy/defer lane only (`cron/bot_chat_legacy.py`). |
| **DRIFT-17** | **Memory Drift `.bak.<ts>` Files & Migrated Memory Providers** (`[10] Memory`) | `tools/memory_tool_store.py:51-62` creates `memories/MEMORY.md.bak.<ts>` drift backups that [collector.py](../hermesd/collector.py#L823-L836) counts as active memory docs. Six providers (`hindsight`, `holographic`, `honcho`, `mem0`, `openviking`, `supermemory`) moved to catalog plugins; hermesd ignores `plugins.disabled` / `cache/left-core-<plugin>.failed` and shows word counts instead of upstream's char budgets (`2200` / `1375`). |
| **DRIFT-18** | **Platform Extraction to `plugins/platforms/*` (26 Bundled Plugins)** (`[5] Config`, `[7] Skills`, `[9] Profiles`) | `_PLATFORM_CREDENTIAL_KEYS` ([config.py](../hermesd/collect/config.py#L283-L308)) misses 14 new bundled-platform credential env keys (`TEAMS_*`, `PHOTON_*`, `A2A_*`, `BUZZ_PRIVATE_KEY`, `IRC_*`, `NTFY_TOKEN`, `LINE_*`, `GOOGLE_CHAT_*`) while retaining left-core `HASS_TOKEN` and bundled `observability/langfuse`. Plugin discovery ([plugins.py](../hermesd/collect/plugins.py#L154-L213)) misses `IN_BOTH_LISTS`, `disabled_by_update`, `register_cron_scheduler`/`ComputerUseProvider` exclusive kinds, and `.claude-plugin`/`.codex-plugin`/`.cursor-plugin` foreign harness dir skips. |
| **DRIFT-19** | **Dead MCP Supervisor Log Regex & Stale Rotated-Log Allowlist** (`[8] Logs`, `[12] Operations`) | `tools/mcp_death_supervisor.py` deleted (replaced by `hermes_cli/process_identity.py:881-986`), making `_MCP_SUPERVISOR_ERROR` ([logs.py](../hermesd/collect/logs.py#L87-L89)) dead. `_UPSTREAM_ROTATED_LOGS` ([operations.py](../hermesd/collect/operations.py#L1361)) has only 4 logs, falsely flagging newly rotated logs (`dashboard-auth.log`, `tool_calls.log`, `gateway.stdout.log`, `gateway.error.log`, `desktop.log`, `container-boot.log`, `managed-worker.log`) as unrotated oversize. |
| **DRIFT-20** | **Config/Migration Retirements & Serve Obligations** (`[1] Gateway`, `[5] Config`, `[12] Operations`) | `gateway.multiplex_profiles: false` retired in favor of `gateway.standalone` / `auto_multiplex_migration` (`s6`/`windows` service labels missing in [models.py](../hermesd/models.py#L451-L457)); `serve_restart_pending/` now carries systemd unit `"restart"` entries ([gateway.py](../hermesd/collect/gateway.py#L1539-L1552) mislabels them manual); timed `session_reset` retired unless `hermes-session-reset-policy` plugin is installed; `_is_dashboard_process` ([operations.py](../hermesd/collect/operations.py#L1261-L1273)) misses `hermes serve`. |
| **DRIFT-21** | **Curator Floor, Locked Skills & Prompt Snapshot v5** (`[7] Skills`, `[13] Curator`) | `agent/curator.py:133-155` floors thresholds at `>= 1` (contradicting [curator.py](../hermesd/collect/curator.py#L117-L130) keeping `0`); `skills/.usage.json` gained `"locked": true` (`tools/skill_lock.py`); `.skills_prompt_snapshot.json` bumped to v5 with `desc_limit`. |
| **DRIFT-22** | **Session/Delegation/Disk Incremental Drift** (`[2] Sessions`, `[3] Tokens`, `[12] Operations`) | Missing `sessions.compression_overload_streak` & `auto_archived`; `task="cache_warm"` folded into generic `aux` in `[3] Tokens`; `async_delegations` checks bare `owner_pid` without `owner_started_at`; `delegation_live` omits `model`; `spawn-ledger.json` `boot_start`/`boot_id`/`isolated` unread; `_KNOWN_DATABASES` ([operations.py](../hermesd/collect/operations.py#L1383-L1392)) omits 5 core DBs (`cron/deliveries.db`, `cron/notepad.db`, `runs_idempotency.db`, `shared-state.db`, `metrics.sqlite3`), and `disk_usage` omits `models/` and `runtimes/llamacpp/`. Plus 25+ stale `hermes_state_*.py` & `tools/checkpoint_manager.py` citations across docstrings & [source-ownership.md](../.codex/rules/source-ownership.md). |

---

## Part 2 — Prioritized Monitoring Proposals for Next Release

### Layout Recommendation: Keep 13 Panels (Enrich Compact Badges + Detail Sections)

`hermesd`'s layout grid (`_WIDE_LAYOUT_SPEC`, `_COMPACT_LAYOUT_SPEC`, `_REDUCED_LAYOUT_SPEC`, `_TALL_NARROW_LAYOUT_SPEC` in [app.py](../hermesd/app.py#L82-L93)) and keyboard shortcuts (`1`–`9`, `0`, `k`, `o`, `c`) are tightly packed for 13 panels. Every net-new upstream feature maps cleanly onto an existing panel without adding a 14th keybinding or squeezing terminal heights:
- **Compact view:** 1–2 concise status pills / warning counters (only shown when non-zero or active, preserving visual calm).
- **Detail view:** Dedicated section tables with capped row limits and full JSON snapshot parity (`--snapshot-format json`).
- *(Future option if multi-host fleet & local runtimes expand further in v0.24+: evaluate promoting `[14] Runtime & Fleet` or adding tabbed sub-views inside `[12] Operations` like `[8] Logs` already uses.)*

---

### Phase 0 (P0 — Must Ship First): Upstream Compatibility & Drift Repair

Before adding new features, restore 100% accuracy on existing monitored surfaces:

1. **Checkpoints v2 Reader (`[4] Tools`, `[12] Operations`):**
   - Detect `checkpoints/store/` (v2) vs legacy `checkpoints/<hash>/` (v1 fallback for older installs).
   - Read `checkpoints/store/projects/<hash16>.json` (`workdir`, `created_at`, `last_touch`), inspect `refs/hermes/<hash16>` via a single batched `git --git-dir store for-each-ref` + per-ref `rev-list --count` (signature-cached on `packed-refs` + `refs/hermes/` mtimes!), surface `store/.gc-pending` badge and `checkpoints/legacy-<ts>/` reclaimable archive size in `disk_usage`.
   - **Scope:** `PROFILE` (`agent/checkpoints/manager.py:16-25,76-92`).
2. **Cron Heartbeat, Execution Statuses & Pending Suggestions (`[6] Cron`):**
   - Parse `cron/ticker_heartbeat` with `.split()[0]` for epoch + optional `.split()[1]` PID liveness check (`cron/jobs.py:1291-1319`).
   - Add `'cancelled'` and `'missed'` to `_EXECUTIONS_KNOWN_STATUSES` & `_EXECUTIONS_TERMINAL_STATUSES`, add `"cancelled"` styling, read `progress_at` to flag wedged live-owner claims (>2h without progress).
   - Filter `cron/suggestions.json` to `status == "pending"` (optionally expose `dismissed_count`/`accepted_count` in detail).
3. **Update Checks (`source-checks/`) & Receipts (`update_*_<id>.json` + `pm.receipt`) (`[1] Gateway`, Header):**
   - Read `source-checks/<install_id>.json` (resolving `<install_id>` or picking newest matching checkout) with fallback to legacy `.update_check`; support `behind == -1` (`update_available: bool`) plus `channel`, `sourceVersion`, `aheadOfRelease`, `rollback`, `held`, `dirty`.
   - Update `_ARCHIVED_RECEIPT_RE` to `r"update_\d{8}_\d{6}_\d+(?:_[0-9a-fA-F-]+)?\.json"`.
   - Discriminate `pm.receipt` (`kind in {"sync", "update", "plugin-check"}` with `schema == 1`) from `UpdateReceipt` in `logs/update_receipts/latest.json` (falling back to newest `update_*.json` archive when `latest.json` was overwritten by a PM sync, while also exposing PM receipt status!). Add `"interrupted"` and `"refused"` to `_UNFINISHED_OUTCOMES` and read `carried_manual_serves`.
4. **Curator Lock v2, Locked Skills & Prompt Snapshot v5 (`[13] Curator`, `[7] Skills`):**
   - Parse JSON `{"pid", "start", "machine", "image"}` (with legacy bare-PID fallback) in `skills/.locks/curator-run` and verify PID start time.
   - Surface `"locked": true` count & per-skill `[locked]` badge from `skills/.usage.json`; align `_bounded_count >= 1` threshold floor; surface `.skills_prompt_snapshot.json` v5 `desc_limit`.
5. **Hosted Rooms Dual-Store + New Event Kinds + API Runs Filter (`[12] Operations`):**
   - Read live gateway rooms from `<profile>/state.db` AND standalone/RoomLink rows from `<root>/shared-state.db`, excluding handed-off rows recorded in `hosted_room_gateway_handoffs` or fenced to `*:gateway-store` (update [source-ownership.md](../.codex/rules/source-ownership.md#L152)).
   - Add `room.context_set`, `room.assignment`, `room.routed`, `room.continued` to `HostedRoomEventKind`.
   - Exclude synthetic `fingerprint='closed'` tombstones from `runs_idempotency.db` cancelled run counts, and read `response_store.db` profile-scoped (`profile_path`).
6. **Plugin Catalog 16 MiB Cap, 24h TTL & Authoritative Provenance (`[7] Skills / Integrations`):**
   - Raise per-call size cap for `cache/plugin-catalog.json` to **16 MiB** (keeping general `_MAX_PARSED_FILE_BYTES = 8 MiB` for other files), enforce 24h TTL on `entries` while keeping `removed` kill list active indefinitely, and upgrade `normalize_repo` to strip scheme/userinfo/`www.`/SSH SCP syntax.
   - Read authoritative catalog provenance from `plugins/.install-metadata.json["<dir_name>"]["catalog"]` (keyed by directory name!), handle `IN_BOTH_LISTS`, `plugins.disabled_by_update`, exclusive cron/computer-use kinds, and foreign harness dir skips.
7. **Gateway Liveness, Rendezvous, Drain & Migration Parity (`[1] Gateway`, `[2] Sessions`, `[9] Profiles`, `[10] Memory`, `[11] Kanban`):**
   - Treat `draining`/`starting` as live gateway states; enforce `.drain_request.json` boot-epoch & 1h TTL; discover host singleton launch home from `host-gateway.json`; fix `scale_to_zero_relay_only` (`"relay"`) & mirror `"relay"` onto served profiles; support systemd unit `"restart"` in `serve_restart_pending/`; support `gateway.standalone`, `auto_multiplex_migration`, and `s6`/`windows` service labels; match `hermes serve` in `_is_dashboard_process`.
   - Select `sessions.created_source`, `compression_overload_streak`, and `auto_archived` in `db.py` (showing effective surface `created_source or source` in `[2] Sessions` and `[3] Tokens`).
   - Filter `profiles/.deleted/<name>` tombstones & markerless ghosts in `_collect_profiles` (alert on `incomplete` deletions!).
   - Raise Kanban default claim TTL to `900s`, validate boards with `board.json`, surface `scheduled`/`triage`/`block_kind`/`block_recurrences`.
   - Exclude `memories/*.bak.<ts>` from active doc count (surface as drift-backup warning!), check `plugins.disabled` / `cache/left-core-*.failed` for `memory.provider`, and display char-budget progress (`len / 2200`, `len / 1375`).
   - Update dead MCP supervisor regex to `process_identity.py` / `process_supervisor.sh` and expand `_UPSTREAM_ROTATED_LOGS`.

---

### Phase 1 (P1 — High-Value Net-New Operational Monitoring)

| # | Proposal | Upstream Artifacts & Scope | Model & Panel Placement | Operational Value |
|---|---|---|---|---|
| **P1-1** | **Unified Gateway Authority, Managed Workers & Durable Subagents** | `state.db` (`PROFILE`): `runtime_epoch`, `session_admissions` (counts by `status`/`intent`/`outcome` — **no `payload_json`**), `worker_executions` (`kind`/`status`/`last_sequence`), `resumable_subagents` (`state`/`pinned`/`stop_cause`/`owner_pid`/`expires_at` — **no `record_json`**); `worker-outboxes/` count; `logs/managed-worker.log` (`PROFILE`). | Extend `SessionCoordinationState` (`[2] Sessions`), `OperationsState` (`[12] Operations`), `LogState` (`[8] Logs`). | Direct visibility into v0.23's single-gateway turn queue, stuck `unknown` workers after crashes, survivable subagent pool occupancy vs `max_resumable`, and pinned worktrees holding disk. |
| **P1-2** | **Prompt Cache Lifecycle & Warming Economics** | `state.db` (`PROFILE`): `sessions.prompt_cache_clock` JSON (redacted route, warm/cold TTL countdown, confidence tier) + `session_model_usage` where `task='cache_warm'`; `cache/prompt_cache_routes.json` (`PROFILE`, active rules `no-cache`/`write-on-hit`/`short-lived`/`lifetime:<s>`, redacted endpoint keys); `cache/{pruned,spillover}/` (`PROFILE`, count & bytes only). | Extend `SessionInfo` (`[2] Sessions`), `TokenAnalytics` (`[3] Tokens`: separate `cache_warm` line from `aux` + learned cache health), `DiskUsageState` (`[12] Operations`). | Shows live prompt-cache hit readiness, which providers silently burn cache writes (`write-on-hit`), how much warming keep-alives actually cost, and pruned-output disk growth. |
| **P1-3** | **Gateway OOM Forensics, Live Metrics, Crash Markers & In-Flight Updates** | `state/gateway.lifecycle.json` 6-tier `previous_exit_class` (`oom_kill_cgroup`, `watchdog_memory_starved`, etc.) + heartbeat `oom` counters; `logs/gateway-shutdown-watchdog.log` + `previous_watchdog_exit` / `state_db_integrity` exit-diag tags; `gateway_state.json` (`parked_profiles`, `active_work` counts, `platforms.api_server.metrics`); `telemetry/shared_metrics/process_markers/<kind>-<pid>.json` (`PROFILE`); `.hermes-update-in-progress` v2 & `.hermes-update-paused-gateways.*.json` (`ROOT`); `installs/<sha16>/bootstrap/<profile>.json` (`ROOT`); `backend_migration.json` & `logs/backend-migration.log` (`PROFILE`, redacted URLs). | Extend `GatewayState` & `MigrationState` (`[1] Gateway`), `OperationsState` (`[12] Operations`), `LogState` (`[8] Logs`). | Immediately distinguishes true cgroup OOM kills and watchdog kills from normal restarts; shows live API p95 latency/requests, what blocks a draining gateway, in-flight updates, crashed-updater paused gateways, and storage-backend migrations. |
| **P1-4** | **Multi-Host Fleet, Bot Relay, Live Bot Chat & Deep Hosted Rooms** | `gateway-connections.json` + `.corrupt-*` (`ROOT` — **public metadata only, zero tokens/headers**); `bot_relay/` (`ROOT`: `roster.json` online/total + `outbox`/`claimed`/`replies` counts & ages — **zero message bodies**); `runtime/bot_live_delivery/` (`PROFILE`: status counts & oldest pending age — **zero message bodies**); Hosted Rooms tables (`hosted_room_driver_tasks`/`leases`, `hosted_room_owed_revokes` counts only, `hosted_room_attachments`/`blobs` bytes, `hosted_room_replicas` lag, `hosted_room_work_records_*` dispositions); `response_store.db` unsettled `response_keys` (`PROFILE`). | New `FleetRelayState` / extended `HostedRoomsState` in `[12] Operations`, fleet summary in `[1] Gateway`, live Bot Chat health in `[6] Cron`. | End-to-end observability across multi-machine Desktop/Webapp fleets, cross-host bot DMs, live Bot Chat delivery failures, stuck Group Chat driver tasks, pending RoomLink revokes, and unsettled Responses API keys. |
| **P1-5** | **Plugin Auto-Update, Default-Plugins Preflight & Desktop Plugin Halves** | `plugin-update-checks/{last-run,results.json}` & `cache/plugin-update-locks/` (`PROFILE`); `cache/default-plugins.{settled,lock,rerun,result-*.json}` + `logs/default-plugins.log` (`ROOT`); `desktop-plugins/<name>/.hermes-{package,origin}.json` & `desktop-installed-apps.json` (`ROOT`); `plugin-data/<name>/` disk bytes (`PROFILE`); `plugins.{auto_apply,auto_update_check_hours,isolation,disabled_by_update}` + `verified` catalog tier. | Extend `SkillsMemory` (`[7] Skills / Integrations`), `DiskUsageState` (`[12] Operations`), `LogState` (`[8] Logs`). | Shows pending plugin updates, auto-apply outcomes, update-evicted plugins, stuck default-plugin bootstrap, and pairs Desktop plugin halves with their agent counterparts. |

---

### Phase 2 (P2 — Infrastructure, Security Posture & Runtime Hygiene)

| # | Proposal | Upstream Artifacts & Scope | Model & Panel Placement | Operational Value |
|---|---|---|---|---|
| **P2-1** | **Managed `llama.cpp` Local Runtime** | `runtimes/llamacpp/server.json` (`ROOT` — PID+birth-time verified, **strictly drop `api_key`, never read `.api_key`**), `presets.ini` (`# hermes-decision:` JSON comments for window/spill/refusal/speculative decode), `window_overrides.json`, `models/*.gguf` & `models/assets/` sizes, `logs/llama-server.log` (`ROOT`), `config.yaml` `local_runtime.*`. | New `LocalRuntimeState` in `[12] Operations` (plus `[5] Config` summary, `[8] Logs` stream, and `DiskUsageState` multi-GB GGUF accounting). | Shows live managed `llama-server` health, GPU spill/refusal verdicts, staged local GGUF disk usage (often 10–100 GB), and server logs. |
| **P2-2** | **Unified Package Manager (`hermes pm`) & Disk Hygiene** | `tools/facts.json` + `tools/facts.corrupt` canary (`ROOT`), `installs/<sha16>/{facts.json,inputs/.project-root,environments/}` (`ROOT`), `cache/partials/` (`ROOT`), `sandboxes/<backend>/` (`PROFILE`), `pastes/` + `pastes/pending.json` (count/expiry only, `PROFILE`), `cache/scratch/.prune_stuck.json` (`PROFILE`), `backups/pre-{update,migration}-*.incomplete.zip` (`PROFILE`), `_KNOWN_DATABASES` (+5 DBs), `os.statvfs` free-space warning on `cron/`. | Extend `DiskUsageState` & `OperationsState` (`[12] Operations`), runtime inventory in `[4] Tools`, disk-full warning in `[6] Cron`. | Catches multi-GB orphan PM environment bloat (upstream reported up to 80 GB!), `facts.corrupt`, stuck Docker root-owned scratch files, un-deleted public debug shares, and cron disk-full silent skips. |
| **P2-3** | **Security Posture, Managed Scope, Shell Hooks, Vault & Webapp** | `/etc/hermes/config.yaml` / `$HERMES_MANAGED_DIR/config.yaml` (count locked keys, warn on `HERMES_CONFIG_BACKEND=remote`; **never read managed `.env` values**); `shell-hooks-allowlist.json` (`PROFILE`, flag script mtime drift!) + `hooks.outbound[]` (redacted URLs, boolean `secret_configured`); `security.acked_advisories` + `cache/advisory_banner_seen` (`PROFILE`); `vault/` (`PROFILE`: `lstat` presence/mode only + `vault.keyref` `storage` flag + `vault.*` config booleans); `approvals.{mode,deny,smart_policy}` + `sessions.model_config.yolo_mode`; `webapp.*` bind posture + `webapp/sign-in-registration.json`; paid MCP `tool_costs`/`spend_limit` + `mcp_event_subscriptions.json` (`PROFILE`, expiry health). | Extend `ConfigSummary` (`[5] Config`), `IntegrationsState` (`[7] Skills / Integrations`), `SessionInfo` (`[2] Sessions`), `GatewayState` (`[1] Gateway`). | Single-pane security & exposure overview: IT-managed locks, unacked compromise advisories, modified shell hooks needing re-approval, active `/yolo` sessions, OS-keychain vault status, Webapp network exposure, and paid MCP spend caps. |
| **P2-4** | **Cron Depth, Kanban Depth & Telegram Rate Limits** | Cron (`PROFILE`): `cron/notepad.db` (job/key counts & bytes vs 64 KB cap — **zero values**), `cron/admissions/` (count/oldest/paused/refused — **zero prompts**), `cron/cancels/`, `cron/dispatch_held.json`, `jobs.json` sticky `last_failure` + `unreachable_retry` + `last_delivery_unverified` + `deliver: room:`, `deliveries.db` `suppressed`/`delivery_tombstones`. Kanban (`ROOT`): `kanban/logs/<task>.log` recency/size, `kanban/.dispatcher.lock`, `boards/_archived/`, `task_events` worker-lost/PR-acceptance counts. Telegram (`PROFILE`): `telegram_flood_cooldown_<bot_id>.json` (active 429 count + max remaining seconds — **zero chat IDs**). | Extend `CronState` (`[6] Cron`), `KanbanState` (`[11] Kanban`), `IntegrationsState` (`[7]` Rate Limits) / `[1] Gateway`. | Exposes why cron is paused/held/retrying, notepad cap pressure, Kanban worker churn, and live Telegram 429 flood bans. |
| **P2-5** | **LSP, `state.db` FTS Health, Model Caches, Idle Tasks, Logs & Doctor Parity** | `lsp/bin/` installed servers + `lsp.*` config + `agent.log` `lsp[...]` warnings (`PROFILE`); `state.db` `state_meta` (`fts_stale`, `fts_rebuild_progress/high_water`, `fts_rebuild_deferral`, `fts_v22_trash_*`) + `state.db.fts_rebuild.lock` + `state.db.pre-update-emergency-*` (`PROFILE`); `cache/{model_catalog,endpoint_model_metadata,image_token_costs,nous_recommended_cache}.json` (`PROFILE`); `plugin-data/<id>/idle-tasks/` (`PROFILE`); `telemetry/shared_metrics/metrics.sqlite3` `send_consent_windows` (`PROFILE`); `profile.yaml` display names (`PROFILE`); new logs (`desktop-update-handoff.log`, `gateway.stdout.log`, `tool_calls.log`, `subagent-timeout-*.log`); `doctor_config` checks (shadowed `providers.<builtin>.base_url`, retired `session_reset`, stale `update.installs`, WAL on NFS/SMB). | Panels `[4] Tools`, `[5] Config`, `[8] Logs`, `[9] Profiles`, `[12] Operations`. | Closes remaining visibility gaps across developer tooling (LSP), FTS backfill stalls, model catalog staleness, plugin background schedules, and `hermes doctor` config warnings. |

---

## Part 3 — Privacy, Redaction & Read-Only Safety Blocklist

To uphold `hermesd`'s read-only and secret-hygiene invariants across all new v0.22–v0.23 surfaces:

### 1. Files `hermesd` MUST NEVER Open or Read (Exist/Stat Only at Most)

| Path | Upstream Source | Reason |
|---|---|---|
| `<home>/webapp/session-token`, `webapp/native-sign-in-tokens.json`, `webapp/workspace-api-token` | `gateway/webapp_listener.py:36`, `hermes_cli/webapp_sign_in.py:52` | Live browser & native Webapp auth credentials. |
| `<root>/gateway-connection-tokens.json` | `hermes_cli/gateway_connections.py` | Saved remote gateway OAuth `NativeTokenSet`s. |
| `$XDG_STATE_HOME/hermes/gateway-locks/host-*.token` | `gateway/host_rendezvous.py` | Local gateway control/IPC bearer tokens. |
| `<root>/.room-link-grant-secret` | `gateway/hosted_room_peer.py:45-96` | 32-byte HMAC signing secret for RoomLink grants. |
| `<root>/runtimes/llamacpp/.api_key` | `hermes_cli/local_runtime/supervisor.py:78-80` | Managed `llama-server` bearer API key. |
| `<profile>/vault/vault.key`, `vault/vault.json.enc`, `browser-profile/*` | `agent/vault_store.py:73-80,208-220` | Master vault key, encrypted credential store, Chrome cookie/login DBs. |
| `<profile>/backend_migration/{env.bak,launcher-env.json,launcher-argv.json}` | `hermes_cli/gateway_migrate_backends_apply.py` | Full `.env` and process environment snapshots. |
| `<profile>/desktop-ssh/*` | `hermes_cli/gateway_connections_ssh_remote.py:10` | SSH remote session token files. |
| `<profile>/{bws_cache.json,bws_cache.enc.json,op_cache.json,photon-sidecar.json,.op.env}` | `hermes_cli/home_data_layout.py:29-42` | External Bitwarden/1Password secret caches. |
| `/etc/hermes/.env` (managed scope) | `hermes_cli/managed_scope.py` | IT-managed secret env values. |
| `<profile>/pastes/paste_*.txt`, `composer-pastes/*`, `cache/{pruned,spillover}/*`, `sessions/saved/*.json`, `backups/transfer-upload-*.zip` | `tools/tool_result_storage.py`, `tui_gateway/methods_session.py`, `web_routers/transfer.py` | Arbitrary user pastes, raw command stdout, exported transcripts, and backup zips (**stat count & bytes ONLY**). |

### 2. Columns & JSON Fields `hermesd` MUST Drop or Never Select

- **`runtimes/llamacpp/server.json`:** Drop `api_key` immediately.
- **`gateway-connections.json`:** Mirror `public_registry()` — drop `token`, `headers`, `quarantined[].entry`; redact URL userinfo.
- **`state.db`:** Never select `session_admissions.{payload_json,lineage_json}`, `worker_executions.adoption_digest`, `worker_receipts.result_json`, or `resumable_subagents.record_json`.
- **Hosted Rooms (`state.db` / `shared-state.db`):** Never select `hosted_room_owed_revokes.{grant,target_url}`, `hosted_room_driver_tasks.{payload_json,result_json}`, `hosted_room_work_records_*.record_json`, `hosted_room_replica_events.{payload_json,actor_json}`, `hosted_room_policy_events.event_json`, or `hosted_room_attachments.{name,catalog_name}`.
- **`response_store.db`:** Never select `response_keys.{request_key,fingerprint}`, `responses.data`, or `conversations.name`.
- **`cron/notepad.db` & `cron/admissions/*.json`:** Count/bytes/status only — never select `cron_notepad.value` or `params.job`/`extra_prompt`.
- **`bot_relay/{outbox,claimed,replies}/*.json` & `runtime/bot_live_delivery/*.json`:** Counts/ages/statuses/`reason` codes only — never retain `message` or `reply`.
- **`state/rich_sent_index.json`:** Never read `t` (2000-char message text) or `m` (media paths).
- **`telegram_flood_cooldown_*.json`:** Aggregate counts & max remaining seconds only — never surface raw `chat_id`s.
- **Redaction required:** Pass `backend_migration.json` `old_address`/`new_address`/`message`, `shell-hooks-allowlist.json` `command`, `hooks.outbound[].url`, `mcp_event_subscriptions.json` `url`, `prompt_cache_clock` `route`/`destination`, `prompt_cache_routes.json` keys, `cron` `last_failure.detail`, and `gateway_state.json` `parked_profiles` / `multiplex_standalone_reason` through `_redact_secret_url` / `_redact_secret_text` / `_redact_command_string`.

---

## Part 4 — Explicitly Non-Monitorable / Out-of-Scope Features

Documented to avoid building broken, speculative, or side-effecting readers:

### Purely In-Memory / Live-HTTP / Stdio / UI Features (Zero On-Disk State)
- **Account Usage Allowances & Subscription Gauges** (`agent/account_usage_cache.py`, `agent/account_usage_nous.py`, `agent/plan_limits.py`): Process-memory dicts populated via live HTTP calls; never persisted to disk.
- **Codex & Bedrock Service Tier Catalogs** (`agent/codex_service_tiers.py`, `agent/bedrock_service_tiers.py`): In-memory OAuth JWT TTL cache / static constants (only `config.yaml` toggles `agent.service_tier` and `agent.daybreak` persist).
- **Prompt-Cache Warmer Active Timers & Prepared-Compaction Buffers** (`agent/prompt_cache_lifecycle/warmer.py`, `agent/prepared_compaction.py`, `agent/compaction_events.py`, `agent/fallback_notice.py`): In-memory only (outcomes persist via `sessions.prompt_cache_clock`, `cache/prompt_cache_routes.json`, `task='cache_warm'`, `logs/agent.log` telemetry lines, and opt-in `shared_metrics`).
- **Paid MCP Live Per-Chat Spend Tallies & OAuth Flows** (`tools/mcp_tool_costs.py:_spent`, `web_routers/mcp.py:_mcp_oauth_flows`): In-memory only (only declared `tool_costs`/`spend_limit` config persists).
- **Local `llama-server` Download Jobs, Prompt Progress & Resident KV Slots** (`web_routers/local_models.py`, `agent/local_prompt_progress.py`): In-memory router dicts or require authenticated HTTP GETs using `.api_key`.
- **Approval Runtime Queues, Denial Breaker Tallies & Vault Unlock Sessions** (`tools/approval.py`, `tools/approval_provenance.py`, `agent/vault_backends/unlock.py`): In-memory per process/session.
- **LSP Live Client Pool & Deferred Diagnostics** (`agent/lsp/manager.py`, `agent/lsp/deferred.py`): In-memory thread state.
- **Cron `store_health` Probe** (`cron/store_health.py`): Requires writing `.probe_*` files — strictly forbidden for read-only `hermesd` (use read-only `os.statvfs` free-space checks instead).
- **ACP Adapter / ACP Client, Team Gateway Relay WS & Cloud Peer Proxy** (`acp_adapter/*`, `agent/acp_client.py`, `gateway/relay/*`, `web_routers/peer.py`): Pure stdio/WS/HTTP transports; sessions land in `state.db` and auth logs in `logs/dashboard-auth.log`.
- **Remote Config Backend Effective Values (`HERMES_CONFIG_BACKEND=remote`)**: Held strictly in memory; `hermesd` can only surface a warning banner that local `config.yaml` is inactive.
- **Live `hermes doctor` Network/Venv Probes** (`doctor_connectivity.py`, `doctor_live.py`, `importlib.metadata` checks): Require network calls or importing Hermes's venv.
- **Retired `interrupt_debug.log`:** Upstream removed all writers because it logged raw user messages; do not tail it.

### Host-Local Files Outside Upstream `hermes-agent` (Do Not Add Core Readers)
Empirical grep across the entire `NousResearch/hermes-agent` repository confirmed **zero upstream writers** for these files observed in `~/.hermes/`:
- `okf-memory/`, `sessions.db` (LoreConvo plugin), `tasks.json`, `workspace-sessions.json`, `workspace/mcp-hub-sources.json`, `workspace/mcp-presets.json`, `trash/`, `logs/archives/`, `logs/workspace.launchd.log`.

---

## Part 5 — `source-ownership.md` & Architectural Maintenance

When implementing Phases 0–2, update [.codex/rules/source-ownership.md](../.codex/rules/source-ownership.md):
1. **Refresh stale upstream module citations** after upstream's 34% codebase refactor (`hermes_state_*.py` → `persistence/sqlite/*`, `tools/checkpoint_manager.py` → `agent/checkpoints/*`, `cron/bot_chat_delivery.py` → `cron/bot_chat_legacy.py` + `tools/bot_live_delivery.py`, `tools/mcp_death_supervisor.py` → `hermes_cli/process_identity.py`).
2. **Close accidental scope divergences where easy:**
   - `update_receipt` & `update_receipt_history` now **agree** (`ROOT`) after upstream moved `hermes update` receipts to `get_default_hermes_root()`.
   - Move `response_store.db` from `ROOT` to `PROFILE` (matching upstream `#84253`), and split `hosted_rooms` to read `PROFILE` (`state.db`) + `ROOT` (`shared-state.db`) cleanly.
   - Re-evaluate the biggest open divergence (`cron/*` still read `ROOT` in `hermesd` despite upstream's per-profile design `#4707`, especially as new `cron/notepad.db`, `cron/admissions/`, `cron/cancels/`, and `runtime/bot_live_delivery/` are all `PROFILE`-scoped).
3. **Document OS-user global / system paths cleanly:** `host-gateway.json` (`$XDG_STATE_HOME/hermes/gateway-locks/`) and managed scope (`/etc/hermes/config.yaml`) live outside `~/.hermes` — note how they interact with `--hermes-home` isolation (only consult them when monitoring the default install or when explicitly opted in, so custom `--hermes-home /tmp/test` never leaks host machine state!).
