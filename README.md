# hermesd

A real-time TUI monitoring dashboard for [Hermes Agent](https://github.com/NousResearch/hermes-agent).

![hermesd overview](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/overview.png)

This README describes the `2026.11.29` source tree. Screenshots use synthetic Hermes data and are pinned to the commit that generated them.

[Latest GitHub release](https://github.com/mudrii/hermesd/releases/latest) · [Published PyPI versions](https://pypi.org/project/hermesd/#history)

## What’s New in 2026.11.29

[**2026.11.29 release notes**](https://github.com/mudrii/hermesd/blob/main/docs/releases/2026.11.29.md) · [**Installation and upgrades**](#installation)

This release tracks Hermes Agent v0.23 operational data, from gateway authority to Hosted Rooms handoffs and prompt-cache evidence.

- **Gateway and sessions:** see worker authority, shutdown watchdog and migration signals, durable subagents, and the evidence behind a warm prompt cache.
- **Operations:** follow Hosted Rooms, API reservations, Response Store, recovery, and async delegation ownership.
- **Cron and Kanban:** inspect delivery and recovery journals, worker claims, and last-good evidence during temporary database failures.
- **Plugins and local runtime:** see Desktop and default-plugin status, managed llama.cpp, and model inventory.
- **Read-only operation:** directory visit limits, bounded configuration parsing, and atomic snapshot exports keep collection predictable.

Optional views depend on the records your Hermes Agent version produces; older schemas retain supported fallbacks. hermesd remains independently installed and read-only.

**JSON snapshot consumers** can review the [migration guide](https://github.com/mudrii/hermesd/blob/main/docs/releases/2026.11.29.md#json-snapshot-migration) for the additive fields and delegation ownership verdict.

## Why This Exists

When you run Hermes Agent seriously — gateway handling Telegram, Discord, Slack, and WhatsApp simultaneously, cron jobs firing reminders, multiple CLI sessions with sub-agents spawning sub-agents, dozens of skills loaded, 7+ LLM providers configured — the information gets scattered fast.

**The problem:** there was no single place to answer the obvious questions:
- Is my gateway actually running? Which platforms are connected?
- How many tokens have I burned today and what's the estimated cost?
- Which sessions are active and how much context are they consuming?
- What cron jobs are scheduled, and did the last one succeed or fail?
- Which skills are installed and what do they do?
- What's in my error log right now?

The only way to answer these was running `hermes status`, `hermes sessions list`, `hermes cron list`, tailing log files, and mentally stitching together a picture from 5+ different sources. That friction adds up.

**The solution:** `hermesd` — a single terminal command that reads `~/.hermes/` and presents everything in one live-updating dashboard. Gateway health, sessions, tokens, costs, tools, cron, skills, logs — all refreshed automatically, no API keys or external API calls, and zero writes to your agent state. Gateway responsiveness checks may make a bounded local connection to the Agent’s loop-tick witness.

It's not trying to replace the Hermes CLI or your Telegram interface. It's the at-a-glance overview layer that tells you whether everything is healthy and where your tokens are going — so you can make decisions without hunting for data.

## Features

### 13 Dashboard Panels

See the Hermes Agent v0.23.5 sync and follow-up fixes in the [2026.11.29 changelog](CHANGELOG.md#20261129---2026-11-29).

| # | Panel | What It Shows |
|---|-------|---------------|
| 1 | **Gateway & Platforms** | Live gateway PID (including `draining`/`starting`/`degraded` states and `host-gateway.json` rendezvous), Hermes version, update/in-flight/paused-gateway status, drain TTL & scale-to-zero state, served-profile & parked-profile records, `active_work` & `api_server.metrics`, shared-listener ingress URLs, loop-tick witness verdict, 6-tier OOM/watchdog exit forensics, respawn-storm counts, web-client attachment, multiplex & backend migration status, dead delivery targets, restart-loop breaker, restart/update backlog, backend heartbeats, channel aliases/staleness, and per-platform status |
| 2 | **Sessions** | Active/total count, effective surface (`created_source`), `/yolo` badges, live prompt-cache warm/cold countdowns, identity-verified live surfaces, unified gateway authority (`runtime_epoch`, `session_admissions` queue, `worker_executions`, `resumable_subagents`), compression-failure & overload warnings, turn leases/compression locks, hygiene cooldowns, decoded chat routes, reset churn, CLI terminals, message/tool/API call totals, cwd, archived/auto-archived state, handoff metadata, parent-session lineage, per-repository counts, and hour-of-day activity |
| 3 | **Tokens / Cost** | Today's and all-time token usage, per-model usage from `session_model_usage` (all-time/24h/7d) with actual vs estimated cost, separate `cache_warm` and auxiliary-work subtotals, learned prompt-cache route rules (`cache/prompt_cache_routes.json`), cost-status reconciliation, provider/endpoint breakdowns, 14-day daily usage, per-source 24h/7d usage, and costliest 7d sessions |
| 4 | **Tools** | Available tools count, toolset availability (enabled/unavailable/lazy/disabled), per-session call stats, background processes with dead/reused/orphaned markers, managed tool facts (`tools/facts.json` + `facts.corrupt`), installed LSP servers (`lsp/bin/`), v2 filesystem checkpoints (with GC-pending & legacy archive tracking), and full tool name grid |
| 5 | **Config** | Point-in-time `backups/config/` snapshots, model/provider/personality/MoA/Tool Search/dashboard/kanban/gateway/routing settings, IT-managed scope locks (`/etc/hermes/config.yaml`), `HERMES_CONFIG_BACKEND=remote` warning, security & approvals posture (advisories, outbound webhooks, Webapp public-bind & sign-in registration, paid MCP spend limits, LSP config), agent limits, integrations, and file-only `hermes doctor` checks (stale root keys, legacy custom providers, shadowed built-ins, retired `session_reset`, stale `update.installs`) |
| 6 | **Cron** | Scheduler tick/provider, ticker health (with heartbeat PID liveness & free-space warning), dispatch-hold status, notepad/admissions/cancels scheduler depth, missed-run catch-up policy & counter, open/resolved incidents, Chronos config, pending suggestions, job table (schedule, effective model, quota holds, `room:` targets, sticky failures, unreachable retries, unverified deliveries, 24h counters), recent failures, per-job token usage, delivery queue (incl. `suppressed` & `delivery_tombstones`), deferred Bot Chat receipts, and recovery ledgers |
| 7 | **Skills / Integrations** | Provider auth & Nous free-tier badge, credential pools & per-model cooldowns, provider throttling & Telegram 429 flood aggregates, integrations inventory (pairing, webhooks, profile routes, monitoring, shared metrics & consent windows, shell-hooks mtime drift, Vault key and ciphertext file metadata, validated Vault keychain reference, MCP event subscription expiry), Skills Hub counts, hooks, agent & paired Desktop plugin inventories (auto-update cadence, default-plugins preflight, idle tasks, catalog drift/kill list, provenance & `IN_BOTH_LISTS` checks), MCP schema-cache validity, prompted-skill snapshot, BOOT.md, and skills list |
| 8 | **Logs** | Tailed agent, gateway, errors, cron, desktop, desktop-update-handoff, dashboard, dashboard error/restart, GUI, update, gateway-stdout/error, crash, managed-worker, backend-migration, default-plugins, llama-server, tool-calls, skills-hub and dashboard-auth audit, MCP-stderr, and workspace logs with Tab switching, inline filtering, scope labels (`root` vs `profile`), and incremental health counters |
| 9 | **Profiles** | Read-only profile discovery (filtering `.deleted/` tombstones & markerless ghosts, flagging incomplete deletions) with session counts, log freshness, skill counts, DB size, `config.yaml`/`.env` presence, shared platform credential names, and SOUL excerpts |
| 10 | **Memory** | Memory provider (with plugin-disable & failure markers), MEMORY.md/USER.md word counts & character-budget progress, drift-backup warnings (`*.bak.*`), learning summary, SOUL.md size/excerpt, and memory file inventory |
| 11 | **Kanban** | Read-only kanban task/run/event/comment counts, validated multi-board summaries (with `block_kind` counts & archived boards), stale claims (900s default TTL), worker logs & `.dispatcher.lock`, `worker_lost`/`pr_acceptance` event counts, dispatch config, active workers with reused-pid checks, blocked/failing tasks, completion contracts & breaker state, notify-subscription backlog, and recent runs |
| 12 | **Operations** | Dashboard process count, Desktop & Web UI build stamps, Response Store (incl. unsettled `response_keys`), verification evidence, goals, async & live delegations, managed workers/outboxes/subagents, process receipts & crash markers, multi-host Fleet/Bot Relay/live Bot Chat delivery, managed `llama.cpp` local runtime (server, GPU spill/refusal presets, GGUF footprint), package manager & disk hygiene (`hermes pm` envs, partials, sandboxes, stat-only pastes, scratch prune-stuck, incomplete backups, pruned/spillover caches), `state.db` FTS health & recovery artifacts (incl. `fts_rebuild.lock` & pre-update emergency backups), subagent-timeout logs, state snapshots, ESTOP, disk & retention across shared and profile databases, log health, pending review, MoA traces, Projects, root & profile model caches, PR monitors, blocked scripts, dual-store Hosted Rooms, and API run reservations |
| 13 | **Curator** | Skill hygiene from `skills/.usage.json` (patch-reuse backlog, per-state counts, threshold windows) plus scheduler state and newest curation run: skill before/after counts, archived/pruned/added totals, model/provider, duration, tool-call breakdown, state-transition trail, LLM summary/error, suppressed built-ins, recent curator actions, and live run claim |

### Key Features

- **Read-only** — hermesd never writes to `~/.hermes/` or modifies Hermes Agent state
- **Live-updating** — polls every 5 seconds (configurable with `--refresh-rate`)
- **Snapshot mode** — `--snapshot` renders one overview frame to stdout and exits; `--snapshot-panel N` selects any registered detail panel for text snapshots and annotates JSON snapshots (`0` aliases panel 10); `--snapshot-file PATH` writes either form to disk outside the Hermes home; `--snapshot-format json` emits machine-readable full-state snapshots
- **Bounded log reads** — `--log-tail-bytes` caps displayed log tails and cron output excerpts per refresh; incremental log-health counters have a separate 256 KiB per-stream budget
- **Opt-in profiles** — root mode stays the default; use `--profile NAME` or `HERMES_PROFILE=NAME` to read profile-scoped runtime data
- **Adaptive layout** — full 13-panel grid on wide terminals, a tall-narrow single-column overview for vertical tmux splits, and a denser all-panel overview on 80x24
- **Detail views** — press `1`-`9` or `0` for panel 10 to expand directly, or use `[` / `]` to move through every panel including Kanban, Operations, and Curator
- **Focus toggle** — press `f` to jump between the overview and the last selected full-screen panel
- **Clipboard export** — press `c` to copy the current rendered view as plain text via OSC 52 in compatible terminals
- **Inline detail filters** — press `/` in Sessions or Logs detail view to live-filter the current table/log stream with field-aware queries, including message-content and severity-threshold filters
- **Session sorting** — press `s` in Sessions detail to cycle recent/cost/token ordering
- **Jump navigation** — press `g` / `G` in any detail view to jump to the top or bottom
- **Footer health indicator** — a green/yellow/red dot shows how many collector sources succeeded on the last refresh, with failed source names surfaced inline when degraded
- **Header status** — the top-left header shows the installed `hermesd` version, while the header/footer surface an `AGENT OFFLINE` warning when Hermes Agent appears inactive and a `⏸ PAUSED (ESTOP)` banner while `hermes pause` is engaged
- **Scrollable detail views** — `j`/`k` scroll every detail view; all panels except Logs scroll their complete rendered detail, while Logs scrolls the selected stream in a window sized to the terminal
- **Profile inspection** — press `p` inside the Profiles panel to cycle the viewed profile without changing the selected data source
- **Resilient** — keeps showing last known good data on transient SQLite and log-read failures
- **Theme-aware** — inherits your Hermes Agent skin and updates live when `config.yaml` changes
- **SSH/tmux compatible** — `tty.setcbreak` mode, escape sequence handling for remote terminals
- **Cost estimation** — computes ~USD from token counts when the provider doesn't report costs
- **Zero config** — no config file, no API keys, just `hermesd` and go

## Screenshots

### Overview — The Full Picture

The main dashboard shows all 13 panels at a glance. The header shows the installed `hermesd` version, profile mode, and time. Gateway status sits at the top and shows the PID and Hermes Agent version when available. This demo shows a stopped gateway and a red Discord status dot. Sessions and token costs sit side by side, and the footer shows keyboard shortcuts and refresh status.

![Overview](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/overview.png)

### [1] Gateway & Platforms — Is Everything Connected?

Press `1` to expand. Shows whether the gateway process is alive (with the replacement PID after a launchd restart, without treating the previous process's topology as current), Hermes version with update status, the served-profile record, busy/drainable state, external drain markers, scale-to-zero idle timeout and relay-only intent, channel-alias inventory/staleness, platform family labels, and a per-platform table with connection state, a **Profile** column, an **Owner** column, last-seen timestamps, and an **Error** column surfacing per-platform connection failures (e.g. discord "failed to reconnect"), plus the active-agent count and a restart-requested marker. Catches the "gateway says running but the PID is dead" case.

**Shared-listener routing and ingress.** In multiplex mode one default gateway serves every profile, and it keys each served profile's adapter as `<profile>:<platform>` in `gateway_state.json`. hermesd splits that key against the grammar upstream itself validates unconditionally, so the platform table shows the platform in **Platform** and the profile it belongs to in **Profile** (the compact strip renders `dev/telegram`) — and a key that fails the grammar is kept verbatim with no profile, because splitting an arbitrary string out of a process-local JSON file would invent a profile name. Each entry's recorded `ingress_url` — the shared-listener callback URL a vendor console needs — is surfaced in a **Shared-Listener Ingress** section, redacted at the data boundary like every other URL, and only where upstream would surface it: nothing is kept unless the process that wrote the state file is still live, and empty values or adapter states of `fatal`/`disconnected`/`stopped` are also suppressed. A live replacement PID still makes the gateway itself `running`, but cannot promote its predecessor's served-profile list or ingress URLs to current topology; once a writer has been observed dead, the unchanged record stays non-authoritative even if the same numeric PID reappears, and authority returns only after the replacement writes fresh state. The section states plainly that these are values the gateway *recorded* and that hermesd never requests them; a bare path (`/p/dev/telegram/webhook`) means the default profile had no live listener when the URL was recorded, and is flagged as such.

**Served profiles are a tri-state, not a list.** `served_profiles` absent, unparseable, and explicitly empty all used to render identically. An empty list from a *current state writer* is authoritative — it serves nobody else — and now says so; an absent key renders nothing; and a list left behind by a writer that is no longer current is labelled `(record, writer not current)` instead of being presented as the current topology. A served profile writes no `gateway_state.json` of its own, so under `--profile dev` the root file's `dev:<platform>` entries are the only evidence of its routing.

**Multiplex mode and migration.** `gateway.multiplex_profiles` is read the way upstream reads it: a top-level `multiplex_profiles` wins when present, string tokens are parsed, and an unset key means the default (on) that the gateway settles at boot. An explicit `false` is retired upstream and ignored, and the panel says so instead of presenting it as an opt-out. When the gateway recorded a `multiplex_standalone_reason` in `gateway_state.json`, the detail header shows it and the compact view warns `⚠ standalone (not multiplexing)`; the single-profile reason (nothing to multiplex) does not warn. `gateway_migration.json` is deleted by upstream once an apply confirms convergence, so a manifest on disk means the migration is **unfinished**: the **Multiplex Migration** section shows `⚠ migration unfinished`, names the missing evidence, and says to resume with `hermes gateway migrate --multiplex`. No manifest cannot tell "never migrated" from "converged" or "rolled back", and is rendered as `no migration manifest recorded (none pending)`. The section keeps three things apart: the *recorded intent* (`migrated_at`, always labelled `Started:` because it is when the attempt began, plus the recorded `flag_was`, homes and service managers), *intermediate progress* (default gateway live? a live served record? which recorded profiles does it cover?), and one *verified current topology* verdict. That verdict is `● multiplexed (verified)` only when the manifest has a valid supported version-1 schema, the default gateway source is fresh and live, and its current `served_profiles` covers `default` plus every secondary the manifest recorded; the verdict then notes that the manifest is still on disk. If the base gateway source fails, migration is marked degraded and keeps its own last-good verdict instead of checking a newly written manifest against cached topology. The panel never says "migrated". The manifest's recorded `home` values are display data only and are never used to build a path hermesd reads. Upstream verifies against every profile in its *plan*, which includes profiles that never had a standalone gateway and so are absent from the manifest: hermesd can only see the manifest, so its expected set is a subset of upstream's.

**Platform record ownership.** `gateway_state.json` re-stamps its top-level `pid`/`start_time` on every write, while each platform entry keeps the `writer_pid`/`writer_start_time` of the process that recorded it. hermesd compares the two by exact equality — the same rule upstream's `/api/status` uses to tell a live record from a preserved one — and renders `current`, `⚠ preserved` (the entry outlived the gateway life that wrote it, so its state may describe a process that is gone), or `—` when the record carries no usable writer identity (an older gateway, or a host that could not resolve a process start time). Ownership is evaluated separately from heartbeat freshness: a ticking event loop says nothing about who wrote a given platform row, and the compact view adds `⚠ N platform record(s) outlived their writer`. Because the comparison needs a start-time stamp on both sides, a matching PID alone is never treated as identity — the same PID reused by a later process reads as preserved, not current.

**Liveness, lifecycle and updates.** A live gateway in state `degraded` (a configured platform is parked or retrying) counts as serving, as upstream counts it, and renders as `Degraded` rather than stopped; a dead record whose exit reason is `loop_liveness_watchdog` or `shutdown_watchdog` is reported as a watchdog exit. The compact view adds a `loop:` indicator next to the running dot, using the loop-tick witness and heartbeat evidence described below. Legacy and unverifiable records remain distinguishable, and a fresh heartbeat alone does not establish responsiveness. One-line warnings, shown directly under the status line, cover configuration changes, unfinished updates, code skew, an unfinished migration, standalone mode, memory pressure, dead delivery targets, a tripped restart-loop breaker, owed restarts, and pending/failed deliveries. Platforms flagged `needs_attention` get a `!` marker.

The detail view adds a **Liveness** section (heartbeat age, incarnation count, restarts in the last 24 h, current incarnation uptime, running code version/short sha, config generation, session-store status), the gateway lifecycle (phase, last exit code/reason, and a warning when the previous life ended without recording an exit), an **Updates** section (outcome, finish age, from → to version, first failed step, the recorded post-restart fleet matrix as state counts, the post-swap pid, owed manual serve restarts, runtime outcomes and skips, the ten newest archived receipts with the runs that never finished cleanly, and the runtime code-skew verdict with the evidence behind it; fleet rows in state `external` serve a checkout the update did not touch, so they are listed by code root and never counted as skew), the **Shared-Listener Ingress** and **Multiplex Migration** sections described above, and a **Delivery Obligations** table with the five newest undelivered messages (platform, state, attempts, age, truncated last error — message content is never read). The platform table gains a **Retrying** age column and a `! needs attention` status marker.

**Memory, dead targets and restart backlog.** The heartbeat's memory sample (Linux gateways only: RSS, available and total memory, swap) is shown with upstream's pressure tier, which reads `unknown` once the sample is older than 150 s; the compact view warns at `elevated` or `critical`. `gateway/dead_targets.json` is reported as a count, per-platform counts and the newest three targets with a redacted reason — chats delivery stopped sending to until a send succeeds again; chat ids are never read. The restart-loop breaker (`gateway/restart_loop.json`) is evaluated against the `gateway.restart_loop_guard` policy of root `config.yaml`, and a tripped breaker, which makes the next restart-interrupted boot skip auto-resume, is a warning. A **Restart Backlog** section shows the back-online notice a planned restart still owes home channels (`.restart_pending.json`, with its age, service/detached flags and delivered count) and the manual serve restarts still owed after an update (`serve_restart_pending/*.json`; a record whose process is provably gone is counted as stale). **Backends** groups the `state.db` `gateway_heartbeats` rows by profile and host (up to eight groups), with each group's row count, whether its newest beat is live, and the beat age.

**The heartbeat is not the loop.** `state/gateway.heartbeat` is written off-loop (upstream #90502), so a fresh file no longer proves the event loop is dispatching. When the payload advertises a witness, hermesd probes it read-only — connect, read one byte, expect `"1"` — at `state/gateway.loop-tick.<pid>.sock`, or its `127.0.0.1` TCP port on Windows. An answer is `alive` however stale the file is; a fresh file with a silent witness stays ambiguous; and only *sustained* silence across three consecutive refreshes, with a stale file and an armed witness, becomes `wedged`. A payload predating the witness key renders as `legacy heartbeat`, where staleness alone is evidence because that writer was still on-loop. The detail view's `Witness:` line says which witness decided the verdict, and the probe never escalates from a single miss because a short synchronous stall can outlast one read timeout.

**Crash forensics, respawn storms and the web client.** Launch files follow the gateway profile verified by its host rendezvous record. The lifecycle sentinel's `prior_unclean_exit` / `prior_suspected_oom` flags and the previous exit code/reason are carried through, so a gateway that came back after OOM reads as such. The respawn-storm ledger (`gateway-starts.log`) is reported as starts-inside-the-window against the cap, with `⚠ respawn backoff` when upstream would be backing off; both the window and the cap are read from the root `config.yaml`'s `gateway.respawn_storm` policy (5 / 120 s by default), so a deliberately raised cap is not mistaken for a storm and a lowered one is not missed — the environment overrides upstream also honours belong to the gateway's own environment and are not visible here. An absent ledger is never rendered as zero restarts, and `HERMES_GATEWAY_MAX_STARTS<=0` disables the writer upstream, so a leftover ledger yields no verdict at all. Crash forensics come from the tail of `logs/gateway-exit-diag.log` (last tag and age, unclean exits in the last 24 h, size with a `⚠ oversized` warning past 2 MiB — upstream never prunes it), while `gateway-shutdown-diag.log`, `gateway_faulthandler.log` and `launchd-reload.log` are reported by size and age only: growth, not absence, is the signal, and tracebacks or argv are never parsed. `state/dashboard_clients.heartbeat` is stat'd for its mtime — a web client attached in the last minute renders a `⌁ web client` chip — and a missing marker means "never", not "idle". Finally, **Inbound callback URLs on the shared listener** are synthesized for each served secondary as `<listener_base>/p/<profile><mirror_path>` from the default profile's own `api_server`/`webhook` entries, redacted like every other URL and only for a binder upstream itself would mirror (a live writer in a serving state).

Sources: `state/gateway.heartbeat` (plus the witness node it advertises), `state/gateway.lifecycle.json`, `gateway-starts.log`, `logs/gateway-exit-diag.log` and its stat-only companions, `state/dashboard_clients.heartbeat`, the `gateway.respawn_storm` policy of root `config.yaml`, the `code_sha`/`code_version`/`config_generation`/`session_store`/`exit_reason`/`served_profiles`/`multiplex_standalone_reason` keys and the per-platform `ingress_url` of `gateway_state.json`, `logs/update_receipts/latest.json` and the archived `update_*.json` receipts beside it, `gateway_migration.json`, the `gateway.multiplex_profiles` and `gateway.restart_loop_guard` keys of `config.yaml`, the profile's `gateway/dead_targets.json`, `gateway/restart_loop.json`, `.restart_pending.json` and `serve_restart_pending/`, and the `gateway_heartbeats` / `delivery_obligations` tables of `state.db` (all optional; anything missing renders as `—`).

Gateway shows stale or unavailable update checks separately from current update evidence.

![Gateway Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-01-gateway.png)

### [2] Sessions — What’s Active and Where Did It Fork?

Press `2` to expand. An **Activity** section (hermes-agent 0.21 and newer) shows each session's display name (`display_name`, falling back to `title`), branch, profile, chat type, age from `last_activity_at` (falling back to `started_at`), and last-activity description, with a pin marker on pinned sessions; a **Live Surfaces** section lists the leases recorded in `runtime/active_sessions.json` with their PID, lease id, how long the lease has been held, and an identity-verified liveness state (`live`, `dead`, or `unverified`) — plus a `moved` marker when upstream transferred the lease to another session id and a `tracked` marker on desktop leases; a **Warnings** section shows truncated `compression_failure_error` text; a **Runtime** section surfaces API call counts, cwd, archived state, rewind count, and handoff metadata; and a **Billing & Context** section shows each session's end reason, billing endpoint, billing mode, and the model's context-window limit (joined from `context_length_cache.yaml`). Session costs prefer a positive provider-billed `actual_cost_usd` and also preserve an explicit zero when its cost status is authoritative (`reported`/`exact`/`included`); the compact header shows `N surface(s)` for the registry entries, identity-verified `M live` and `K unverified` counts, and `cap C` or `no cap` for the configured active-session lease cap, so a registry entry is never presented as a running turn.

**Capacity is three numbers, never one.** The **Live Surfaces** header line keeps them apart: the *configured* capacity (`max_concurrent_sessions`, rendered `cap C leases` or `no active-session cap configured`), the *observed registry occupancy* (`N registry entries`), and the *verified executing activity* (`M verified executing`, which counts only identity-verified leases — an unverifiable one is listed beside it and never folded in). A fourth figure, `distinct pids`, sits next to them because several leases can name one process, so occupancy is not a process count. `max_concurrent_sessions` is a cross-process **lease cap** checked when a surface attaches (`try_acquire_active_session`: "Capacity second, and only when an operator asked for one"), and a refusal under it names the holders per surface; it is resolved exactly as upstream resolves it — the top-level key, else `gateway.max_concurrent_sessions` — with `0`/`null`/invalid/absent all reading as *not configured* rather than as a limit of zero. Scope note: hermesd reads the **selected profile's** registry, while upstream's orphan reclamation sweeps the root home *and* every profile home, so the occupancy shown is one registry's and not the install's (see `.codex/rules/source-ownership.md`).

**Surface liveness verifies process identity, not just the PID.** PIDs are reused, so "a process with this PID exists" is not evidence that the recorded session is still running. hermesd compares the registry's `process_start_time` against the start time observed for that PID on this host and reports `live` (identity matched), `dead` (the PID is gone, *or* it now belongs to a different process), or `unverified` (the PID exists but the start time was never recorded or could not be observed here). The two sources use different units — this registry records **epoch seconds**, while `gateway_state.json` records **centiseconds** — and are never compared against each other. Start times are read from `/proc/<pid>/stat` field 22 on Linux and from the kernel via `sysctl` on macOS. PIDs whose start times remain unobservable fall back to one bounded `ps -o lstart=` call, since hermesd has no `psutil` dependency; `lstart` reports whole seconds against a fractional recorded stamp, so identity is matched within a 2-second tolerance rather than by exact equality. A PID that cannot be observed is reported as unverified, never as dead. Press `/` to filter the currently loaded sessions by ID, source, model, lineage, provider, title, cwd, archived state, handoff state, platform, or message content via `message:term`, and press `s` to cycle recent/cost/token sorting. Use `j`/`k` or `g`/`G` to reach the full detail content at smaller terminal heights. Databases without the 0.21 columns simply omit the new sections.

**Repositories and activity.** A **Repositories** table lists 7d and 30d session counts per git repository (`git_repo_root`), and **Activity by Hour (7d, local)** is a 24-slot sparkline of sessions started per local hour over the last 7 days, with the peak hour named. Both cover all visible sessions, not the current filter. A **Via** column shows the bot transport profile (`transport_profile`) when any shown session carries one. Databases without these columns omit them.

**Coordination state beside the session table.** Five core profile-scoped coordination tables and the newer gateway authority tables feed the `session_coordination` model, each with its own health source and last-good fallback. **Turn Leases & Locks** lists `session_turn_leases` and `compression_locks` with the holder pid, hold duration, remaining TTL and a verdict: an expired lease whose holder still matches is labelled benign (upstream revives it rather than stealing it), a provably dead holder reads `orphaned`, and a holder with no parseable pid stays unverifiable instead of being declared dead — kernel proof only, never a guess. **Hygiene Cooldowns** joins `gateway_hygiene_state` to the chat's recorded `compression_failure_error` and explains the effect: the ladder runs ×1/×3/×9 over the configured base, clamped at an hour, so streak 3 renders as `compaction suspended, cooldown up to 1h`. **Chat Routes** decodes `gateway_routing.entry_json` into platform, chat type, a redacted display name and the state flags — `suspended`, `resume-pending`, `was-auto-reset` — flags a route whose session id has no `sessions` row as `dangling`, and marks a durable turn token older than the five-minute unwind grace as `turn never unwound`; token counters and Slack watermarks in that payload are never carried into state. **Reset Churn** lists the top chats by `conversation_generations` plus the lifetime reset total, and because upstream never prunes that table a shrinking row count raises an explicit invariant-break warning rather than quietly reporting fewer chats. Counts are exact even when the row lists are capped (`hygiene_total`, `route_total`), and **CLI Terminals** reports the breadcrumbs under `terminal-sessions/` from the last 24 hours as an *upper bound* on open terminals, with the scan bound stated when the directory was cut.

**Durable subagents.** When authority data is available, Sessions detail shows owner liveness and a separate **Subagent States** row with counts by state. An unverified owner has insufficient process identity evidence.

**Prompt-cache countdowns.** Hermesd checks the clock against the saved session route and the current compaction generation. If a current generation is known and the clock lacks a matching generation, its warmth is unknown. Sessions checks the first 50 sessions in the current sort and filter and displays up to eight clocks. The section shows the scan limit even when those 50 have no clocks.

![Sessions Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-02-sessions.png)

### [3] Tokens / Cost — Where Are My Tokens Going?

Press `3` for the full per-session token breakdown plus recent `7d`/`30d` rollups and read-only model/provider/**endpoint** cost summaries, and a **Cost Status** reconciliation line (unknown vs subscription-included vs estimated). When hermes-agent 0.21's `session_model_usage` table is present, **By Model** is driven by it: per-model API calls, tokens and cost aggregated across sessions (top 50 by token volume), with provider-billed costs shown plainly and estimates marked `est.`, task-tagged auxiliary work collapsed into a single `aux` subtotal row, and a 24h/7d summary of distinct models and total input and output tokens across all groups. The compact view adds a top-3 model line. Older databases keep the per-session model breakdown unchanged. In both the compact and detail views, costs carry a `~$` prefix when estimated and a plain `$` prefix when the provider cost is authoritative (`reported`/`exact`/`included`); subscription-`included` sessions render an authoritative `$0.00`.

The detail view also has **Daily Usage (14d)** (sessions, tokens, API calls and cost per local day), **By Source** (sessions, tokens and cost per session source for 24h and 7d), and **Top Sessions (7d)** (the five costliest sessions). These are derived from the session rows hermesd already loads, following upstream's insights and `/api/analytics/usage` views. The compact view ends with a 14-day token sparkline, so a short panel crops it first.

The 24h and 7d model summaries use cumulative usage rows last seen within the window. A store without `last_seen` marks those windows unavailable and keeps its lifetime totals.

![Tokens Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-03-tokens.png)

### [4] Tools — What's Available and What's Being Used?

Press `4` for six sections: **Tool Calls** showing the current call leaders by name (tool names when the `messages` table provides them, otherwise fallback session labels), **Available Tools** listing the union of tools discovered across session files in a 3-column grid followed by a `Toolsets: N enabled · unavailable: … · N lazy · N disabled` line read from the `availability` block of `cache/banner_snapshot.json` (the compact view shows a `⚠ N toolsets unavailable` marker whenever any toolset failed to load), **Background Processes** showing the live registry (`spawn-ledger.json`, falling back to the legacy `processes.json`) with PID, purpose, port, profile, notify-on-complete, watch-pattern summary, start time, and command — a PID whose process is gone is marked with `✗`, a PID now held by a different process (checked against the ledger's `create_time`) is marked `✗ pid reused`, a live helper whose spawner is gone is marked `⚠ orphaned` (the case upstream's startup sweep reaps), and absent purpose/port/profile render as `—` — **Managed Tool Facts** and **LSP Servers** showing local tool and language-server inventory when present, and **Checkpoints** showing filesystem shadow repos with workdir name, commit depth, and latest checkpoint reason. The compact view shows the top callers plus the current background-process and checkpoint counts.

![Tools Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-04-tools.png)

### [5] Config — Current Agent Configuration

Press `5` for the full config key-value table: model, provider, personality (read from `display.personality` and shown only when it names a built-in, a root `personalities` entry or an `agent.personalities` entry), max turns, reasoning effort, compression threshold, secret redaction, approval mode, provider routing summary, smart routing, fallback model, dashboard theme/auth/public URL, session reset mode, memory provider, Tool Search, toolsets, code execution, kanban dispatch settings, gateway media trust, MoA preset/reference/aggregator/trace settings, and auxiliary slot count. Tool Gateway domain, scheme, Firecrawl endpoint, and route token presence are shown from config plus environment with secret-bearing values redacted.

A **Session Capacity** sub-section always lists both session caps, each named for the resource it actually governs, because conflating them would misreport capacity: **Active-Session Lease Cap** (`max_concurrent_sessions`) renders `4 (max_concurrent_sessions)` when configured and `not configured (unbounded)` when not, and **In-Memory Live-Session Cap** (`max_live_sessions`) renders `16 (max_live_sessions)` or `not configured (LRU eviction off)`. The first is a cross-process lease cap enforced when a surface attaches; the second is a soft LRU cap on the gateway's in-memory sessions that evicts only *detached* ones (`end_reason="lru_evict"`). Both are resolved the way upstream resolves them — the top-level key, else its `gateway.*` fallback — and the two fallbacks deliberately differ, because upstream's differ: the lease cap resolves on key *presence*, so a top-level `max_concurrent_sessions: null` shadows `gateway.*`, while the LRU cap falls back on a *null value*. An unset `max_live_sessions` reads as `0`/off rather than as the `16` in `config_defaults.py`, because the gateway's own reader uses a config load that skips the defaults merge.

Two further sub-sections summarise the hermes-agent 0.21 config sections when they are present: **Agent limits** (`delegation.max_concurrent_children`, `delegation.max_spawn_depth`, `delegation.orchestrator_enabled`; `goals.max_turns`; `tool_loop_guardrails.warnings_enabled` / `hard_stop_enabled`; `streaming.enabled`, `logging.level`) and **Integrations** (configured MCP server count and names, `plugins.enabled`/`plugins.disabled` counts, `updates.check` / `updates.pre_update_backup` / `updates.backup_keep`, and whether a network proxy is configured). Both sections list only non-default values and fall back to `—`. Values are never rendered for these keys — MCP server configs and proxy URLs can embed credentials, so hermesd reports names, counts, and flags only. The compact view adds one `mcp N · plugins N · goals N` line.

A **Doctor (file checks)** row reports the raw-file drift `hermes doctor` warns about: stale root `provider`/`base_url` keys that belong under `model:`, legacy `custom_providers` entries without a `providers:` twin, enabled overrides of built-in providers, retired timer-based session reset settings, and missing paths in local update-install records. The path check runs only for the default Hermes home. The compact view shows the finding count.

A **Config Backups** section dates the config itself from `backups/config/`: the newest `good` copy is rendered as "config last changed" with its age, corrupt snapshots are a hard alert, and `pre-setup`/migration stamps appear as an audit trail. Both caveats are stated on the panel: a good copy is written only when `config.yaml`'s bytes change, so an old stamp means an unchanged config rather than a stale reader, and the stamps are the writer's local time. Groups are ranked so the load-bearing `good`/`corrupt` rows survive the group cap, and truncation is flagged in both views. Under `--profile` these copies stay on the root config the panel displays (see `.codex/rules/source-ownership.md`).

![Config Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-05-config.png)

### [6] Cron — Scheduled Jobs

Press `6` to see cron scheduler state, provider, Chronos managed-cron config presence, persisted suggestion counts, max parallelism, response wrapping mode, all configured jobs, delivery targets, current state, last execution status, latest error, and latest saved output metadata from `~/.hermes/cron/output/`. `[SILENT]` runs are surfaced explicitly so “nothing to report” is distinguishable from missing output.

**Ticker health** is derived from `~/.hermes/cron/ticker_heartbeat` and `~/.hermes/cron/ticker_last_success` (one epoch float each, written by the 60 s ticker): `ok` when the heartbeat is under 120 s old and the last success under 600 s, `failing` when the heartbeat is fresh but the last success has fallen behind, `stale` when the heartbeat itself has stopped, and `unknown` when neither file exists. A recorded `cron/ticker_last_error` escalates an otherwise `ok` ticker to `failing`, because hermes-agent only unlinks that marker on a clean tick — so a marker that is still there means the last tick failed even inside the 600 s window. It never escalates `unknown` (no heartbeat means hermesd cannot claim the loop runs at all) and never downgrades `stale`. Both ages are shown in the detail view; the existing `cron/.tick.lock` age remains as the fallback tick indicator. Note a threshold divergence that is deliberately *not* papered over: `hermes cron status` calls the ticker STALLED after `TICKER_INTERVAL_SECONDS * 3 + 20` ≈ 200 s, while hermesd's last-success window is 600 s, so there is a range where `hermes cron status` already says STALLED and panel 6 still says `ok`/`failing`.

**Missed-run catch-up** is its own detail section, because two of hermes-agent's markers describe dropped work and neither can be read as a clean bill of health. `cron/catch_up_occurrences` is a monotonic lifetime counter that `_fast_forward_missed_recurring` increments when a recurring job's `next_run_at` was more than its grace window in the past; it carries no timestamp and is never reset, so it is rendered as a lifetime total and never as a rate or an age. Upstream's own reader returns `0` for a missing file and for a genuine zero alike, which is the one distinction an operator needs, so hermesd keeps them apart: `Catch-ups: no counter observed` versus `Catch-ups: 0 recorded`. The configured policy is shown beside it from `cron.catch_up_missed` in `config.yaml`, read with upstream's exact cast — an identity check, so only a literal YAML `false` disables catch-up while `null`, `0`, `'no'` and a missing key all leave it on. When it *is* off the panel flags it distinctly, because that is the silent-failure case: hermes-agent then re-anchors the schedule without recording anything, so missed runs are dropped and the counter stays flat while they are. Per job, a `last_dispatch.kind` of `catch_up` is labelled `catch-up after missed fire` rather than shown as `late`, matching upstream's CLI wording — the two mean different things.

Neither marker proves anything by its absence, and the detail view says so on every render: `ticker_last_error` is **deleted** on the next clean tick, so a ticker that failed for hours and then recovered leaves no trace, and `catch_up_occurrences` is written best effort and not at all while catch-up is off. Under `--profile` both are read from the root store, like the rest of `cron/`, so a selected profile's own tick failure and catch-up counter are invisible (see `.codex/rules/source-ownership.md`).

**Execution history** comes from `~/.hermes/cron/executions.db` (read-only). The recent-executions list is capped; SQL aggregates cover the whole retained table for the 24h window, and each job's latest run is selected across its history. Timestamps are compared chronologically, including UTC offsets and naive-as-UTC values. These queries may scan historical rows; a capped result does not guarantee bounded scan work. Each job shows its last-24-hour counters (`7✓ 2✗ 1▶ 1⊘ 1⏭ 1?` for completed / failed / running / cancelled / missed / unknown) alongside the last run's status, duration (`finished_at − started_at`), and first-line error excerpt. The `?` bucket is shown rather than absorbed: `unknown` is a real hermes-agent terminal status, and any status hermesd has not seen lands there too, because folding an unresolved outcome into `✗` would imply a retry is safe. The underlying `total_24h` denominator is exposed in the JSON snapshot so the buckets can be checked to reconcile. The detail view adds a **Recent Executions** table (the last 10 runs with job name, status, start age, duration, and error excerpt) and an **Open Incidents** table from `cron_incidents` (job, state, failure type, first/last seen age, error excerpt) with open and unacked counts and the age of each open incident's last alert, plus a count of automatically resolved incidents (total and 24h). A **Recent Failures** list keeps the newest failed runs and their redacted first-line errors visible after newer successes push them out of Recent Executions. These degrade to empty summaries — never an error — when the database or either table is missing, as on older agents.

**Delivery is reported separately from execution.** A run can complete successfully and still have its notification suppressed, so the two are never collapsed into one number. Where the schema has the newer `delivery_outcome` / `handoff_pending` / `scheduled_instant` columns, the Recent Executions table gains a **Delivery** column (`suppressed`, `delivered`, `queued`, `not_configured`, `suppressed_acked`, `failed`, or `unrecorded`, plus a `⤵ handoff` marker) and the detail view adds a **Delivery Outcomes (24h)** section counting each recorded outcome verbatim per job, with unrecorded rows and pending handoffs kept apart. Outcomes hermesd has not seen are preserved as written rather than bucketed, and the retained vocabulary is bounded per job. A schema without those columns reports `delivery_tracked: false` and renders no delivery column at all — an older agent recording nothing is not the same as a window where every delivery went unrecorded.

Each job shows the model its next fire resolves to and where it came from — `pinned` (the job's own `model`), `cron.model default`, or `follows main model` — using upstream's fire-time precedence; the retired `model_snapshot`/`provider_snapshot` keys are not read. A job parked by a provider quota hold shows `held until X (provider usage window)` and a compact `held` marker; an expired or unparseable hold is inert, as upstream treats it. The job rows also surface the newer `cron/jobs.json` keys: `failure_streak` (shown as `✗3` in the compact row), `paused_at`/`paused_reason` (`⏸` — either one alone is enough to mark a job paused), `last_delivery_error`, `last_dispatch` lateness and kind, `repeat` progress, and `no_agent` script-only jobs.

**Token usage, deliveries and recoveries.** Four more `cron/` stores each have their own health source and last-good fallback. **Token Usage** reads a 1 MiB tail of `cron/usage_audit.jsonl` (one line per fire, never pruned upstream) into per-job 24h/7d fires and tokens plus the last fire's tokens, model, duration and redacted error; when the tail ends inside the 7d window, the 7d figures are marked as a lower bound. **Delivery Queue** reads `cron/deliveries.db`, the sends a cron worker queued for a live gateway: retained status counts, the pending backlog with its oldest age, failed or unknown sends in the last 24h, and the newest failures with redacted errors; payload columns are never read. **Deferred Bot Chat** scans `cron/bot_chat_pending/`, cron outputs deferred behind a Bot Chat owner: counts by status, the unsettled backlog with its oldest age, and claimed or ambiguous receipts with redacted errors; receipt content is never kept. **Recovery Ledgers** reads capped tails of `persisted_error_recoveries.jsonl`, `timezone_migration_catchups.jsonl` and `inflight_forced_releases.jsonl` into 24h/7d counts and the newest entry's job and detail. The compact view adds one warning line each for waiting or failed deliveries, unsettled Bot Chat sends, and recoveries in the last 24h.

**Retention qualification.** hermes-agent prunes terminal execution history to `MAX_TERMINAL_EXECUTIONS` (1000) records, keeping the newest by `finished_at`; in-flight rows are never pruned. Every aggregate therefore describes *recorded attempts*, not every attempt that ever happened, and the detail view says so: a `Recorded attempts: N retained (M terminal) spanning Xs to Yh ago` line exposes the retained counts and the observed bounds. When the terminal count reaches the cap, a qualified warning notes that older terminal runs were pruned — and explicitly that a capped history does not by itself make any particular 24h window incomplete, since the retained span can cover far more than a day. `retention_cap` is `0` when the table could not be read at all, which is distinct from an empty one.

A wedged claim requires a verified live owner and a timeout computed from observed settings. Literal Cron timeout keys in the root `.env` take precedence over the dashboard environment. Other claims silent for more than two hours appear separately.

![Cron Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-06-cron.png)

### [7] Skills & Integrations — What's Installed?

Press `7` for provider and integration visibility in one place: **Providers** with active auth state and safely persisted credential freshness/expiry metadata, **Credential Pools** with redacted metadata and the remaining cooldown of an exhausted credential (until `last_error_reset_at`, else `last_status_at` plus the TTL for the recorded error, as upstream computes it), a **Model cooldowns** list of models a pooled credential is benched for, **Provider Throttling** from active `rate_limits/nous*.json` holds with time remaining, **Skills Hub** installed and quarantined counts from `skills/.hub/`, **Hooks** discovered from `~/.hermes/hooks/`, agent **Plugins** from `~/.hermes/plugins/`, app-level **Desktop Plugins** from `~/.hermes/desktop-plugins/`, **MCP Servers** from `config.yaml` with secret-bearing args and URL query params redacted, `BOOT.md` presence, and **Skills** grouped by category with descriptions loaded from each skill's `SKILL.md` frontmatter. Use `j`/`k` to scroll through the full detail view.

The agent **Plugins** table reports *configured activation*, not a yes/no "is it on" flag, because hermes-agent requires an explicit `plugins.enabled` opt-in — a plugin that is merely present on disk will not load. The **Activation** column reproduces upstream's gate order and shows one of `enabled`, `disabled` (in `plugins.disabled`, which wins over the allow-list), `not enabled` (discovered but absent from `plugins.enabled`), `category` (an `exclusive` memory provider, activated through `<category>.provider` config instead), `removed` (a legacy Relay plugin key that core now refuses), or `unknown` (a manifest that exists but did not parse). Both the path-derived manifest `key` and the bare `name` are matched against each list, so a plugin opted in under its legacy name is still recognised. Only a manifest with no `kind` key triggers the bounded `__init__.py` marker scan; an explicit null, blank, non-string or unknown kind falls back to `standalone`, matching upstream. The scan reads text and never imports or executes plugin code. Activation is what the configuration says hermes-agent *would* do; it is not proof the plugin loaded successfully.

Discovery covers both directory shapes and all three manifest filenames hermes-agent accepts. A flat `~/.hermes/plugins/<name>/` is keyed by its manifest `name`; a category `~/.hermes/plugins/<category>/<name>/` is keyed by its **path** (`observability/tracer`), which is the spelling `plugins.enabled`/`plugins.disabled` actually contain. A directory with no manifest is a *category*, not a plugin: it is never reported on its own account and is recursed into exactly one level, matching upstream's depth cap. Manifests are accepted in upstream's precedence order — `plugin.yaml`, then `plugin.yml`, then a portable Agent Plugin `plugin.json` — and a directory carrying more than one is resolved by that precedence **and reported**: the winning filename lands in `manifest_file`/`manifest_format`, the losers in `manifest_shadowed`, and the detail view lists the conflicts under the table rather than resolving them silently. A portable manifest is validated with every upstream load-blocking v1 check, including author, homepage/repository/license, keywords and extension-namespace shapes; only `name`/`version`/`description` are retained, because that is all upstream's own mapping keeps. A `plugin.json` that declares `kind`, `capabilities` or `requires_hermes` is therefore not read as declaring them. Any format that is present but unusable degrades to `unknown` with a reason instead of disappearing. Unlike upstream, hermesd refuses a *symlinked* manifest (including the symlinked `plugin.json` upstream accepts) and an oversized one; both are what stop a plugin tree from steering a read outside `~/.hermes`. The walk itself is budgeted — at most 200 entries per directory and 200 retained plugins — and hitting either bound sets `plugin_scan_truncated`, rendered as `⚠ plugin list truncated` in the detail view and a `+` after the count in the compact view, so a bounded sample never presents itself as an inventory.

The **Provenance** column reads the installer-owned `plugins/.install-metadata.json` receipt for the exact plugin directory. It shows the installed revision and the recorded catalog provenance when present. An installer-verified annotated tag or its checked-out commit satisfies a matching catalog pin. Legacy installer-owned catalog fields still work. Files inside the plugin tree supply no review evidence.

The **Declares** column shows what a manifest *claims* — its `requires_hermes` version gate and a `caps:N` count of declared capabilities — and the note under the table states on every pass that activation, provenance and declarations are all read from files and that hermesd never imports plugin code, so none of them proves a plugin loads. That wording is deliberate: upstream evaluates `requires_hermes` against the running version at load time and gates every declared capability behind an explicit grant under `plugins.entries.<id>.granted_capabilities`, neither of which is observable from outside. The capability count is the full declared one, not the length of the display-bounded list, so capping that list cannot change what the panel reports. Declared capability ids are preserved as written rather than filtered to the ids this build recognises — for a consent screen dropping an unknown id is the fail-closed choice, but for a dashboard an unrecognised declaration is exactly what an operator needs to see.

The **Desktop Plugins** section is a separate, root-scoped inventory of folders containing a regular `plugin.js`. It never follows the selected profile, never reads or executes JavaScript, and does not claim a plugin is enabled or loaded because that live Desktop runtime state is not safely observable on disk. The scan refuses symlinked roots, folders and entry files, retains at most 200 root entries, and marks a capped result with `+` in compact view and a truncation note in detail view. A listing failure preserves the last good plugin inventory. Unreadable optional metadata degrades `desktop_plugins` health while valid plugin entries and the independent installed-app total stay visible.

An **MCP** section summarises `~/.hermes/cache/mcp_schema_cache.json`: how many servers have a cached schema, their names, the cache age, and a **No cache entry** row listing servers configured in `config.yaml` with no entry in that cache. The row is deliberately worded as an observation, not a history — a missing entry does not prove a server never connected, since the cache may have been cleared, invalidated, or written under another profile; when the cache file itself is absent the section says `no cache file observed` instead. Membership is computed from the complete configured and cached name sets, so the 20-name display cap cannot make a cached server look uncached; when a list is capped the row shows `(+N more)` rather than silently looking complete. Cached payloads are treated as opaque and never rendered. A `Prompted skills: N (snapshot 2h ago)` line summarises `~/.hermes/.skills_prompt_snapshot.json`. The compact view adds `mcp N cached` when the cache is populated.

**Catalog drift, and the free tier.** Each installed plugin is compared against the live catalog cache (`cache/plugin-catalog.json`): `update available` when the catalog pins a different full commit than the reviewed sidecar, `removed` when the name or normalized repo is on the kill list (with the recorded reason), and `unmanaged` when neither provenance sidecar recorded anything. Both SHAs must be full 40-hex revisions first, so a malformed sidecar reads as corruption rather than as drift. An absent cache renders as "checks unavailable" and so does a cache that is present but not the `{"entries": [...]}` object upstream writes — a panel must never answer "plugins match the catalog" from a file it could not read. A **Nous free tier** badge marks `providers.nous` with `auth_method` set to `anonymous` — the single condition upstream's `is_guest_state` tests, since a sign-in rewrites that field in place; only key names are compared, and no credential value is read into state or rendered.

An **Integrations** section summarises profile-scoped integration stores as names and counts only: pairing codes pending (live within the 1 h TTL) and approvals per platform from `platforms/pairing/`, webhook subscription route names and enabled counts from `webhook_subscriptions.json`, `profile_routes` from `config.yaml` with the discriminator names they match on (never the ids), the monitoring health-export and OTLP flags, the webhook platform switch, the Langfuse plugin gate, and `telemetry/shared_metrics/metrics.sqlite3` counter rows, unpackaged periods, outbox counts by send state, error-row count and consent marks. Pairing codes, user ids, webhook secrets, telemetry payloads and error text are never read into state. The compact view adds pairing and throttling lines and a cooling count for credential pools.

![Skills Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-07-skills.png)

### [8] Logs — What Just Happened?

Press `8` for the full log viewer with discovered streams such as **agent**, **gateway**, **errors**, **cron**, **desktop**, **dashboard**, **dashboard.error**, **dashboard.restart**, **gui**, **update**, **desktop.update**, **gateway.stdout**, **managed.worker**, **backend.migration**, **default.plugins**, **llama.server**, **tool.calls**, **gateway.error**, **tui crash**, **skills.audit** (`skills/.hub/audit.log`), **auth.audit** (`logs/dashboard-auth.log`), **mcp.stderr**, **workspace**, and **workspace.error** (each shown only when its file exists). The tab bar wraps to the terminal width. Press `Tab` to switch between them, `/` to filter the current log stream by `level:`, `minlevel:`, `component:`, `session:`, or free text, `j`/`k` to move the viewport, and `g`/`G` to jump to the top or bottom.

The stream list is not one directory: **agent**, **gateway**, **errors**, **dashboard.restart**, **auth.audit**, **managed.worker**, and **backend.migration** come from the selected profile's `logs/` and **skills.audit** from its `skills/.hub/`, while the other streams come from `~/.hermes/logs/`. **Tool calls** uses the verified Gateway launch home's `logs/`, with a root fallback. **Cron** reads `~/.hermes/cron/output/`. Since a stream's file name alone cannot tell `profiles/coding/logs/agent.log` apart from `logs/agent.log`, the detail view prints a `Scope: profile` / `Scope: root` line under the tab bar for the stream you are reading, and `--snapshot-format json` carries the same value as `logs.streams[].scope`. The label names the resolver that *owns* the stream, not the directory it happened to resolve to — with no profile selected everything lives under `~/.hermes/`, but the profile-owned streams still read `profile`. Which scope owns every other source is recorded in [`.codex/rules/source-ownership.md`](.codex/rules/source-ownership.md).

**Log health.** `mcp-stderr.log`, `gateway.error.log` and `workspace.log` are also scanned incrementally for counters: MCP server start banners per server and supervisor argparse errors, repeated ERROR/CRITICAL and exception signatures (numbers collapsed, text redacted), and pnpm `ELIFECYCLE` crash lines. hermesd remembers each file's inode and byte offset and reads only appended bytes — at most 256 KiB per stream per refresh, with a 2 MiB tail backfill the first time it sees a file — and starts over when the file is truncated or replaced. When the selected stream is one of these, a `Health:` line under the scope label shows the counters with 1h/24h rates, and panel 12 summarises them.

![Logs Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-08-logs.png)

### [9] Profiles — Which Runtime State Am I Looking At?

Press `9` for a read-only profile table discovered from `~/.hermes/profiles/*/`. It shows per-profile session count, latest log mtime, skill count, DB size, a **Files** column for `config.yaml`/`.env` presence (the per-profile checks `hermes doctor` prints), and a short `SOUL.md` excerpt when present. **Shared platform credentials** lists built-in platform credential key names set in more than one profile's `.env` (the default profile included). Only the names are compared: each value is checked for blankness and dropped, never stored or rendered, so a match is a name match, not proof of a shared token. A symlinked `.env` is skipped. Press `p` in this panel to cycle the viewed profile highlight without changing the dashboard's selected data source.

![Profiles Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-09-profiles.png)

### [10] Memory — What Context Is Persisted?

Press `0` to expand. The Memory panel shows the configured memory provider, memory-file count, `MEMORY.md` and `USER.md` word counts, a lightweight learning summary from skill usage and learned skill metadata (skills with `created_by` of `agent` or `learn`), `SOUL.md` size, and a short `SOUL.md` excerpt with the discovered memory files listed below.

![Memory Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-10-memory.png)

### [11] Kanban — What Are Workers Doing?

Use `]` from panel 10 or `--snapshot-panel 11` to expand. The Kanban panel reads `~/.hermes/kanban.db` and `~/.hermes/kanban/boards/*/kanban.db` in read-only mode and shows board counts, the current board, stale claim counts, typed blocker counts, configured dispatch mode, status breakdowns, active worker claims, blocked/failing tasks, recent run outcomes, a parent→child **Decomposition Tree** (`task_links`), and a **Task Metadata** table (branch, workspace, goal mode, current step) when those columns are populated. Worker pids are checked against the recorded `worker_started_at` fingerprint; a pid now held by another process is marked `reused`, and the detail view counts them.

**Notify subscriptions and the breaker.** A `kanban_notify` source reads `kanban_notify_subs` from the same root-anchored board and reports, per subscription, the backlog of that task's own events newer than its cursor (`id > last_event_id`, as upstream's notifier claims them) — a growing backlog helps identify subscriptions whose delivery progress needs investigation; it does not establish watcher liveness. The panel shows subscriber counts rolled up per platform (case-insensitively, matching notifier routing), the total and worst backlog, a bounded worst-first table, and subscriptions whose `notifier_profile` names a profile that no longer exists; the default profile is excluded (upstream reports `"default"` for the root home) and orphan detection stays silent when `profiles/` itself cannot be read. The source fails independently of the board read. Review cards also carry their `completion_contract` (NULL = local-only, `OWNER/REPO` for PR publication, or an exact PR URL), and the Failures column doubles as a breaker read-out: `consecutive_failures` is upstream's trip counter (preserved across review reopens, not a retry budget) and the effective threshold follows upstream's order exactly — per-task `max_retries` (including an explicit `0`; a task with no failures is not shown as tripped) over the configured `kanban.failure_limit` over the default 2.

![Kanban Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-11-kanban.png)

### [12] Operations — What Runtime Artifacts Exist?

Use `]` from Kanban or `--snapshot-panel 12` to expand. The Operations panel summarizes dashboard background processes, Desktop build metadata, **Response Store** stats (conversation/response row counts + size from `response_store.db`), **Verification Evidence** from `verification_evidence.db`, active/waiting **Goals** from `state.db`, **MoA Traces** inventory and bounded latest-record metadata from `moa-traces/*.jsonl`, **Projects** from `projects.db` with missing primary paths, newest discovered repos, and verification/Kanban correlations, model-cache provider/model counts, cache ages, and PR monitor files across all of the agent's naming families (flat + subdirectory) with per-repo dedup. `cron/state/pr_monitor.json` is also read in its PR-keyed shape (a mapping of PR number to `{state, mergeable, title, updatedAt, …}`), which adds **Open** and **Conflict** columns to the PR table. A **Blocked scripts** row counts the shell scripts the agent refused to run under `cache/blocked-scripts/` with the newest age and the three newest file names — a bounded, symlink-safe, stat-only scan; the script contents are never read. It also reports **Delegations** from the `async_delegations` table in `state.db` — a compact `Delegations: N running · N failed · N undelivered` line whenever any counter is non-zero (running counts upstream's live states `running`/`stalling`/`finalizing`; failed also covers `timeout`, `stalled`, `unknown` and `interrupted`), and a detail table of the 10 newest delegations (id, state, delivery state and attempt count, the owner verdict from PID and recorded process birth, duration, the goal parsed out of `task_json`, and the status/error excerpt parsed out of `result_json`), alongside recent delegation manifests under `cache/delegation/live/<id>/`. Cards show task status, model/provider, exit reasons, and redacted tails from displayed task logs. Manifest counts do not establish that every recorded run is live; unreadable counted manifests are reported separately. Both JSON columns are size-capped before parsing and every excerpt is clipped to 80 characters. A **State DB** section reports the `schema_version`, database and WAL size, last auto-prune and auto-archive ages, `db_file_generation` and `fts_storage_version` from `state_meta`; all of it comes from the same mtime-cached `state.db` open as the goals, so a refresh never snapshots the (multi-hundred-megabyte) WAL database twice. **State Snapshots** summarizes `state-snapshots/` (count, total size, newest age) as its own `state_snapshots` health source: a loose `x.db` with its `-wal`/`-shm`/`-journal` files counts as one snapshot, snapshot directories are sized by a bounded, cached recursive walk, and each `manifest.json`'s label, file count, size, `failed_dbs` and `oversized_skipped` are shown, with snapshots that recorded failed databases flagged; and **Web UI Build** shows the short content hash and build age from `web-ui-build-stamp.json`. Delegation tables and build stamps are simply omitted when the agent version does not produce them. Legacy PID-only delegation rows are labelled accordingly. PR monitor scans signal incomplete results when they hit the visit limit or cannot read a file. An unreadable MoA directory or trace preserves its last-good values.

**Delegation forensics.** A **Delegations** row now also accounts for the async subagent handoff durably recorded in `result_json`: the `Procs` column sums handed-off, orphaned (with runtime) and unread-completion counts across every per-child entry, including `partial` mid-flight rows, while session ids, commands and output tails are never copied out of the payload. **Live Delegation Transcripts** parses `cache/delegation/live/<id>/manifest.json` into one card per newest delegation — model, provider, task count, per-task status and exit reason, and a redacted tail of `task-<index>.log` derived from the task index rather than the manifest's stored path — with the run directory's mtime rendered as *dispatch* age (it does not advance while a task runs) and an explicit note that the live roster (per-task tool counts, steer state, depth) exists only in gateway memory and over RPC. The scan is bounded at every level: at most 200 run directories, a 64 KiB manifest cap, five cards, and task logs tailed only for the tasks a card actually displays. **Process Receipts** lists the newest `logs/process-results/proc_*.json` receipts with exit code, completion reason, ages and a doubly-redacted output tail (upstream redacts at write time, hermesd again at its own boundary); an absent directory renders as "no receipts yet", which the 7-day / 64-file retention makes the normal quiet-machine case. Two markers close the section: `Checkpoint Prune` compares the profile's `checkpoints/.last_prune` against **twice the configured** `checkpoints.min_interval_hours` (24 h by default) with the caveat inline that a fresh marker proves the wrapper ran, not that pruning succeeded; and a ROOT `spawn-ledger.json.corrupt` raises a red flag with its age — upstream's parking bay for an unparseable ledger, whose contents are never parsed.

**Pause, disk and review.** While `hermes pause` is engaged, an **ESTOP** row (and the header banner) shows the recorded reason and how long ago it was engaged; the profile's `ESTOP` sentinel is checked first, then the root one, and an empty or unparseable sentinel still counts as engaged. **Disk & Retention** reports root `logs/` size with per-file growth and flags unrotated logs over 10 MiB, with known rotation policy shown per file, `sessions/`, `checkpoints/` against `checkpoints.max_total_size_mb`, `cache/scratch`, any `cache/*` directory of 1 GiB or more, the `state.db` WAL against the doctor's 10 MB / 50 MB thresholds, and each known database's journal mode from its header bytes; directory walks are bounded, cached for up to 10 minutes and limited to three per refresh. **Log Health** summarises the Logs panel's counters, and **Pending Review** counts staged writes under `pending/<subsystem>/` awaiting operator approval, with the oldest age per subsystem; the staged payload is never kept.

**Compact alerts.** The dashboard header shows an active ESTOP. When Operations has space, it shows the highest-priority warning, additional-alert count, and completed emergency backups. A short row combines those signals, and a narrow row summarizes the counts. `Pre-update staging` flags abandoned files. A short Gateway row keeps the serving state and fits priority warnings alongside a count of any omitted warnings. Open Gateway detail for individual warnings and version information. Operations detail shows the underlying status and recovery fields.

The **GGUF Inventory** row counts complete models and files on disk, including uppercase `.GGUF` names. The Agent's lowercase discovery pattern can exclude those names from its staged-model list.

![Operations Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-12-operations.png)

A **Database Recovery** section reports what hermes-agent's own repair code left beside `state.db`, as its own `db_recovery` health source: the repair-attempt ledger (`state.db.repair-attempts.json`) with its `failed_attempts`, its `last_attempt` as an age, and whether the recorded budget of 3 is exhausted; the settled forensic backups (`state.db.malformed-backup-*`) with count, total bytes including their `-wal`/`-shm`/`-journal` sidecars, and newest age; the retired-WAL generations (`state.db.retired-wal-*/`) with the newest one's `captured_at`, `trigger`, `wal.bytes` and `main.mode` read from its `manifest.json`; and the `state.db.repair.lock` / `state.db.auto-maintenance.lock` files as presence booleans. Mid-write artifacts — `.backup-staging-*`, `*.incomplete*` and `.partial` generations — get their own **In Progress** row and are never counted as completed captures. **This is presence and metadata only:** hermesd never runs a repair, a checkpoint or an integrity check, and never hashes the database (the live `state.db` is ~480 MB, and hashing it is exactly the expensive work excluded here) — the reader stats a bounded, symlink-safe directory listing and parses two small JSON documents, and it never opens `state.db` at all. Three wording rules follow from upstream's behaviour: a *successful* repair deletes the ledger, so `none — no failed repair recorded` is not evidence the database is healthy; `budget exhausted` counts the ledger's recorded failures and does not recompute the fingerprint upstream also matches them against, so it cannot tell whether the file changed since; and a lock *file* on disk is not a held lock, since upstream opens both with `a+b` and never deletes them. Note also that `~/.hermes/recovery/` is an operator-made remediation bundle directory that no upstream repair code writes, so it is deliberately not read as recovery evidence.

Two more sections cover gateway coordination stores hermesd did not previously open at all, each registered as its own health source so a corrupt or vanished database degrades only itself.

A **Hosted Rooms** section combines the selected profile's `state.db`, standalone rooms from the root `shared-state.db`, and matching handed-off rooms from the default gateway. A named profile sees its own rooms and the default gateway's imported shared rooms. Copied room data counts once. **Pending Handoffs** shows a count and a bounded list of fenced shared rooms awaiting a target copy or retirement. Pending rooms stay outside the active totals. Driver leases with a recorded authority must match the current room authority, and unresolved revocations remain visible. The section reports active versus disbanded room counts, a bounded per-room table (id, name, member count, authority epoch, revision, `latest_seq` derived as `next_seq - 1`, accounted event bytes, age, and active/disbanded state), the event count with a histogram over the closed event-`kind` vocabulary plus an `unknown` complement, accounted `event_bytes`, retired-id and revoked-grant counts, link and remote-run counts, and peer reservations split live / expired / revoked. **It is content-free by construction:** `hosted_room_links.grant`, `catalog_json` and `target_url` (a target URL may embed a credential), `hosted_room_events.payload_json` and `actor_json`, `hosted_room_revoked_grants.scope_key` and everything in the `hosted_room_policy_transcript*` conversation tables are never selected — `member_count` is the *length* of `members_json` parsed under a 128 KiB cap, never its contents, and a `kind` outside the closed enum is counted as unknown rather than carried as a string. The counts are whole-table aggregates, so the eight-row display cap sets `rooms_truncated` and renders `showing 8 of 12` without changing any number above it.

A **Retained API Run Reservations** section reads `runs_idempotency.db` as its own `api_runs` source. This one is **PROFILE-scoped** (`get_hermes_home()/"runs_idempotency.db"`, `api_server_run_idempotency.py:67`). The room inventory beside it also includes shared standalone and imported rooms. The label says *retained* rather than *recent* on purpose: `_prune_stale_terminal_locked` (`:168-186`) runs inside every `reserve`/`lookup` and deletes an aged row **only once its stored run status is terminal**, and long room runs push `retention_until` out, so **an empty store is not evidence that the API was idle**. Nor can hermesd detect the alternative: when the file cannot be opened, upstream logs and falls back to `":memory:"` (`:63-84`), and the resulting `durable` capability is advertised only over HTTP (`api_server.py:2276`), never written to disk — so the file may be absent or stale while the gateway is actively reserving in process memory. The section reports the store size, reservation count, a distinct-scope count, newest and oldest ages, acknowledged and pid-recorded counts, how many rows are already past `retention_until`, and a bounded per-row table of run id, status, created/updated ages, retention remaining (or overdue), and ownership. Statuses are allowlisted against the vocabulary upstream actually sets (`queued`, `running`, `waiting_for_approval`, `stopping`, `completed`, `failed`, `cancelled`, `interrupted`) and anything else is reported as `unknown` rather than dropped or guessed. `fingerprint`, `idempotency_key` and `scope` are never surfaced. For a recorded owner birth, Operations reports `owner verified` when the observed start agrees and `owner unverified` otherwise. The raw fingerprint stays private. Legacy rows without a birth fingerprint report PID presence and label identity as unverified.

During an API run store read failure, retained rows still advance their ages and deadlines and refresh owner liveness. When the bounded readout cannot recompute the aggregate expiry count, Operations marks that count **at last read** and JSON sets `retention_expired_count_stale`.

### [13] Curator — What Did the Last Memory Curation Do?

Use `]` from Operations or `--snapshot-panel 13` to expand. The Curator panel reads `skills/.curator_state` for scheduler pause/run/report state and the newest usable non-symlinked `~/.hermes/logs/curator/<stamp>/run.json` for skill before/after/delta counts, archived/added/pruned/consolidated totals, the model and provider used, run duration, total tool calls plus a per-tool call breakdown, the state-transition trail, and the LLM summary (or error).

A **Skill Hygiene** section reads `skills/.usage.json`: how many skills were patched but never re-used (the patch-reuse loop), state counts (`active`/`stale`/`archived`) with pinned skills kept separate, and each skill's distance to the curator's stale/archive thresholds, honouring `curator.stale_after_days` / `curator.archive_after_days` overrides (14/30 days by default, with values below one day falling back to those defaults). Windows run from the last use/view/patch; `created_at` stays excluded, as upstream excludes it.

The scheduler table adds the last run's duration from `.curator_state`. The **Activity** section shows pruned built-ins from `skills/.curator_suppressed`, recent actions from a 64 KiB tail of `skills/.curator_ledger.jsonl`, and whether `skills/.locks/curator-run` blocks takeover. Hermesd checks the recorded boot identity and process start time for modern claims. A verified local owner can hold a claim beyond one hour. Foreign, unverifiable, and legacy PID-only claims use the one-hour aging rule. When a native process start is available, Hermesd compares it at the recorded fingerprint precision. Whole-second fallback observations use a small tolerance.

![Curator Detail](https://raw.githubusercontent.com/mudrii/hermesd/3231a0bbe8cc90dca0f3346a7880bee4cb869fb5/images/panel-13-curator.png)

## Installation

Use Python **3.11–3.14** on **Linux or macOS** for the CI-tested installation path. Hermesd requires an existing Hermes home from [Hermes Agent](https://github.com/NousResearch/hermes-agent). The default is `~/.hermes/`. Use `--hermes-home PATH` for another location and install hermesd independently of the Agent’s environment.

On Python 3.15, the dependency pins can require source builds. An isolated macOS install passed smoke tests with C and Rust build tools. Use a CI-tested Python version if you want to install from wheels.

The pip and uv tool commands install the version available on [PyPI](https://pypi.org/project/hermesd/#history). To try this source version before it is published, [build from source](#from-source).

### Via pip

Use a separate virtual environment with Python 3.11 or later:

```bash
python3.11 -m venv ~/.venvs/hermesd
source ~/.venvs/hermesd/bin/activate
python -m pip install hermesd
hermesd
hermesd --snapshot
```

### Via uv

uv installs the CLI in its own isolated tool environment:

```bash
uv tool install --python 3.14 hermesd
hermesd
```

### Upgrading

```bash
# Existing uv tool installation
uv tool upgrade hermesd

# Existing pip installation: activate its virtual environment first
python -m pip install --upgrade hermesd

hermesd --version
```

### From Source

The checkout follows `main` and may include changes after the latest release. To build a published version, choose its tag from [GitHub Releases](https://github.com/mudrii/hermesd/releases) and switch to that tag after cloning.

```bash
git clone https://github.com/mudrii/hermesd.git
cd hermesd
uv venv .venv --python 3.11
source .venv/bin/activate
uv pip install -e .
hermesd
```

### Docker

Build locally from your checkout; hermesd does not currently publish maintained container images. The Hermes home is mounted read-only:

```bash
docker build -t hermesd .
docker run -it -v ~/.hermes:/home/hermesd/.hermes:ro hermesd
```

### Nix Flake

CI builds and tests the flake on Linux (x86_64 and ARM64) and Apple silicon macOS. Intel Macs are not a flake target; install from PyPI there. The commands below follow `main`; the [release policy](docs/ci-release-policy.md#dependency-policy-ci-06070813) explains the independently validated Nix dependency set.

```bash
# Run directly
nix run github:mudrii/hermesd

# Dev shell
nix develop github:mudrii/hermesd
```

## Usage

```bash
# Launch the dashboard (reads ~/.hermes by default)
hermesd

# Custom hermes home directory
hermesd --hermes-home ~/.hermes-work

# Read profile-scoped runtime data from ~/.hermes/profiles/coding
hermesd --profile coding

# Faster polling (every 2 seconds)
hermesd --refresh-rate 2

# Run the interactive dashboard without colors
hermesd --no-color

# Show version
hermesd --version

# Write a one-shot overview snapshot outside the Hermes home
hermesd --snapshot-file "$HOME/.cache/hermesd/overview.txt"

# Export a single panel detail snapshot
hermesd --snapshot-panel 10

# Panel 10 also accepts the interactive shortcut alias
hermesd --snapshot-panel 0

# Emit a machine-readable JSON snapshot of the full dashboard state
hermesd --snapshot-format json

# Annotate a JSON snapshot with a selected panel number
hermesd --snapshot-panel 8 --snapshot-format json

# Export new higher-numbered panels
hermesd --snapshot-panel 11
hermesd --snapshot-panel 12 --snapshot-format json
hermesd --snapshot-panel 13

# Reduce log-read overhead for large log files and cron output excerpts
hermesd --log-tail-bytes 8192
```

`--refresh-rate` accepts integer seconds from **1 to 86400** (default: 5). `--log-tail-bytes` accepts a positive integer (default: 32768). Empty `--hermes-home` and `--snapshot-file` paths are rejected. Panel numbers are 1–13, with `0` and `00` both selecting Memory (10).

Use `--no-color` to keep the live display, navigation, and refresh controls in a real terminal with colors disabled. Use `--snapshot` when you want a single text report.

JSON snapshots contain `panel_num`, `panel_name`, and a `state` object. Dashboard fields live under `state` (for example, `state.usage_analytics`); selecting a panel annotates the full state rather than filtering it. See the [JSON migration guide](https://github.com/mudrii/hermesd/blob/main/docs/releases/2026.11.29.md#json-snapshot-migration) for the additive fields and their semantics.

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `HERMES_HOME` | `~/.hermes` | Override the Hermes home directory |
| `HERMES_PROFILE` | unset | Read profile-scoped runtime data from `profiles/<name>`; root mode remains the default when unset |

Explicit `--hermes-home` and nonempty `--profile` arguments take precedence over their environment variables. Without a selected profile, hermesd reads root mode and does not follow the Agent’s `active_profile`.

With a named profile selected, profile-scoped sources such as sessions and pending pastes come from that profile. Shared sources such as package tool facts stay rooted at the Hermes home. The Cron panel reports the root scheduler and its stores in either mode. When the supplied Hermes home is a symlink, all readers use the resolved home for that run. If a refresh detects a redirect of the resolved path, the live dashboard keeps the last coherent view and marks it stale. Restart hermesd to monitor a replacement home. [Source ownership](.codex/rules/source-ownership.md)

## Keyboard Shortcuts

| Key | Action |
|-----|--------|
| `1`-`9`, `0` | Expand panels 1-10 to full-screen detail view (`0` opens panel 10) |
| `[` / `]` | Move to the previous/next registered panel, including panels 11-13 |
| `Esc` | Close help first; otherwise stop filter editing; otherwise return from detail to overview |
| `Enter` | Finish filter editing in Sessions or Logs detail |
| `Backspace` | Delete the last character while editing a filter |
| `f` | Toggle focus mode for the last selected panel |
| `c` | Copy the current rendered view as plain text via OSC 52 |
| `j` / `k` | Scroll down/up in detail views |
| `Tab` | Cycle log sub-view for the discovered log streams (panel 8) |
| `/` | Edit the inline filter for Sessions or Logs detail |
| `s` | Cycle session sort in Sessions detail |
| `g` / `G` | Jump to top/bottom in detail views |
| `p` | Cycle the viewed profile in Profiles detail |
| `r` | Force immediate refresh |
| `q` | Quit |
| `?` | Toggle help overlay |

## Troubleshooting / FAQ

**Running hermesd without a TTY (cron, CI, pipes)**
The interactive TUI expects a terminal: the input thread only starts when stdin is a TTY (`tty.setcbreak` mode), and the Rich `Live` display forces terminal output. Run non-interactively with `--snapshot` (overview), `--snapshot-panel N` (one panel), or `--snapshot-format json` (machine-readable full state) — these render one frame to stdout and exit, so they work from cron:

```cron
*/5 * * * * mkdir -p "$HOME/.cache/hermesd" && hermesd --snapshot-format json --snapshot-file "$HOME/.cache/hermesd/state.json"
```

Write snapshot files into a user-private directory (such as `$XDG_RUNTIME_DIR` or `~/.cache/hermesd/`) rather than shared `/tmp`; `--snapshot-file` also refuses symlink targets.

**What does `AGENT OFFLINE` mean?**
The header/footer show `AGENT OFFLINE` when Hermes Agent appears inactive: the gateway process is not running, no sessions are active, and the most recent activity is older than 5 minutes. Start the gateway or a session and the banner clears on the next refresh.

**What does `PAUSED (ESTOP)` mean?**
`hermes pause` wrote an `ESTOP` sentinel: cron, the kanban dispatcher and new gateway turns skip new work, while in-flight work keeps running. The header shows the recorded reason and age until `hermes resume` removes the sentinel.

**What does the footer health dot mean?**
The green/yellow/red dot next to the polling spinner shows how many collector sources succeeded on the last refresh (`ok/total`). Green means every source read cleanly, yellow means some failed, and red means none did. A transient error can leave the affected source showing its last successful values while other sources continue updating. The footer lists failed source names. JSON snapshots expose the full list in `state.health.failed_sources`. A `(stale)` marker after the refresh interval means the last refresh failed outright and hermesd is showing cached data.

**Does hermesd fight Hermes Agent for the SQLite database?**
No. Rollback-journal databases are copied to a private temporary directory outside your Hermes home and opened read-only. An active rollback journal or a change during the copy triggers a retry while the dashboard keeps the last good data. WAL-mode databases with no WAL sidecar use immutable, read-only connections to avoid creating sidecars. Databases with a WAL sidecar are copied with their `-wal` sidecar to a private temporary directory outside your Hermes home and opened read-only there; the copy is checked for a concurrent checkpoint and retried once rather than served torn, and SQLite rebuilds `-shm` inside the copy. Any SQLite shared-memory coordination is confined to that copy, including when another connection in the same process is writing to the source. The shared `state.db` snapshot is reused until the source changes. The snapshot and summary caches use the same database and sidecar fingerprint, including change time, so an update that preserves modification time can still refresh the dashboard. Copying an updated database adds I/O for large stores. If a read fails transiently (e.g. during a WAL checkpoint), hermesd keeps the last good data on screen and retries on the next poll instead of blanking panels.

**hermesd is slow with very large log files**
Displayed log tails and cron output excerpts read at most `--log-tail-bytes` bytes per file per refresh (default: 32768). Lower it to reduce this tail-reading I/O on multi-GB logs:

```bash
hermesd --log-tail-bytes 8192
```

The separate log-health scanner for `mcp-stderr.log`, `gateway.error.log`, and `workspace.log` reads up to **256 KiB per stream per refresh**, independent of `--log-tail-bytes`. On first discovery it works through at most a 2 MiB tail under that per-refresh cap; later refreshes consume appended bytes. Lowering the display-tail budget does not lower this health-scan budget.

## Architecture

hermesd is a **read-only companion** — it reads files from `~/.hermes/` and never writes to Hermes Agent state. Explicit `--snapshot-file PATH` exports are rejected when the target is under the Hermes home. Private temporary SQLite copies and atomic-export staging files are created outside protected Agent state.

```
~/.hermes/                        hermesd
  state.db (SQLite WAL) ───────> db.py      Read-only (mode=ro), data_version cache
  gateway_state.json ──────────> collector.py  JSON/YAML mtime-cached readers
  gateway.pid ─────────────────>
  config.yaml ─────────────────>
  cron/jobs.json ──────────────>
  cron/executions.db ──────────>
  cron/ticker_* ───────────────>
  kanban.db ───────────────────>
  channel_directory.json ──────>
  model cache JSON ────────────>
  pr-monitor*.json ────────────>
  auth.json ───────────────────>
  skills/*/SKILL.md ───────────>
  sessions/*.json ─────────────>
  logs/*.log ──────────────────>
                                     |
                                     v
                                 models.py   Pydantic DashboardState
                                     |
                                     v
                                 app.py      Rich TUI (Live + Layout + threads)
                                     |
                                     v
                                 panels/*.py  13 panel renderers (compact + detail)
```

### Design Decisions

| Decision | Why |
|----------|-----|
| SQLite `mode=ro` + `check_same_thread=False` | Guarantees no writes; safe for cross-thread polling/render |
| `PRAGMA data_version` caching | Skips re-reads when agent hasn't written, minimizing I/O |
| Cache preservation on error | Transient SQLite lock contention keeps last good data visible |
| Auto-reconnect after 3 errors | Recovers from WAL checkpoint invalidation |
| `gateway.pid` fallback | Detects correct PID after launchd/systemd restarts |
| `tty.setcbreak` (not `setraw`) | Preserves signal handling over SSH/tmux |
| `os.read(fd, 64)` bulk read | Captures escape sequences as single chunks |
| Cost estimation from tokens | Shows ~USD when provider doesn't report costs |
| Adaptive layout threshold | Width < 100 with height >= 50 gets the tall single-column layout; width >= 100 with height >= 34 gets the wide grid; otherwise height >= 26 gets the compact mixed grid and shorter terminals get a reduced two-panels-per-row grid |

## Themes

hermesd inherits the active skin from Hermes Agent's `config.yaml`:

| Skin | Style |
|------|-------|
| `default` | Gold/bronze on dark — the classic Hermes look |
| `ares` | Deep red with gold accents |
| `mono` | Grayscale minimalist |
| `slate` | Cool blue tones |
| `poseidon` | Ocean blue |
| `sisyphus` | Silver/stone gray |
| `charizard` | Warm orange/amber |

## Development

CI/CD and release policy — branch protection, release eligibility, dependency
pinning, and update cadence — is documented canonically in
[`docs/ci-release-policy.md`](docs/ci-release-policy.md).

```bash
git clone https://github.com/mudrii/hermesd.git
cd hermesd
uv venv .venv --python 3.11
source .venv/bin/activate
uv sync --locked --all-extras --dev

# Run the full local gate set for the active interpreter.
# CI runs the tests across Python 3.11, 3.12, 3.13, and 3.14 and measures
# coverage (96% floor) on Python 3.11.
uv run ruff check .
uv run ruff format --check .
uv run mypy hermesd scripts
uv run python -m compileall hermesd
uv run pytest tests/ -n auto -q -ra --tb=short -W error::ResourceWarning --cov=hermesd --cov-report=term-missing
uv run python scripts/pip_audit_gate.py
uvx --from actionlint-py==1.7.12.25 --with shellcheck-py==0.11.0.1 actionlint
uvx zizmor==1.33.1 --offline --config .github/zizmor.yml .
uv lock --check
uv build
uv run python scripts/check_wheel_pins.py
WHEEL_SMOKE=$(mktemp -d)
python -m venv "$WHEEL_SMOKE"
"$WHEEL_SMOKE/bin/python" -m pip install dist/hermesd-*.whl
"$WHEEL_SMOKE/bin/hermesd" --version
"$WHEEL_SMOKE/bin/python" -I -m hermesd --version
"$WHEEL_SMOKE/bin/python" scripts/installed_smoke.py
rm -rf "$WHEEL_SMOKE"
SDIST_SMOKE=$(mktemp -d)
python -m venv "$SDIST_SMOKE"
"$SDIST_SMOKE/bin/python" -m pip install dist/hermesd-*.tar.gz
"$SDIST_SMOKE/bin/hermesd" --version
"$SDIST_SMOKE/bin/python" -I -m hermesd --version
"$SDIST_SMOKE/bin/python" scripts/installed_smoke.py
rm -rf "$SDIST_SMOKE"
uv run twine check dist/*

# Run the dashboard
hermesd
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the full TDD-first contributor workflow.

### Releases

The [2026.11.29 release notes](https://github.com/mudrii/hermesd/blob/main/docs/releases/2026.11.29.md) describe this source version, and [`CHANGELOG.md`](CHANGELOG.md) keeps the development history. Check [GitHub Releases](https://github.com/mudrii/hermesd/releases) and [PyPI](https://pypi.org/project/hermesd/#history) for published versions.

Follow the canonical [release policy](docs/ci-release-policy.md#release-eligibility-ci-04) before publishing. Update `pyproject.toml`, refresh `uv.lock`, and prepare the matching changelog/release notes; Nix derives the version from the package manifest. The exact release commit must pass the required CI gate on protected `main`. GitHub Release publication then checks eligibility, reruns the Python matrix and fresh security audits, builds and smoke-tests the distributions, publishes to PyPI through the restricted environment using OIDC, and then verifies that PyPI serves exactly the built files and digests. Release tags are protected against updates and deletion.

### Project Structure

```
hermesd/
  __init__.py          Version derived from package metadata
  __main__.py          CLI entry point (argparse)
  app.py               Rich TUI: Live context, input thread, adaptive layout
  collector.py         Collector orchestration + public facade over collect/
  collect/        Per-domain readers behind the collector facade
    api_runs.py   Retained API run reservations from runs_idempotency.db
                  (profile-scoped; status allowlisted, keys never read)
    common.py     Coercion, path-safety and file-stat primitives
    config.py     config.yaml and auth.json summaries, credential cooldowns,
                  profile routes, doctor file checks
    cron.py       Cron output discovery, excerpts, suggestions,
                  executions.db history/incidents, ticker health, usage audit,
                  delivery queue, Bot Chat receipts, recovery ledgers
    curator.py    Curator run reports, scheduler state, thresholds, skill hygiene
    desktop_plugins.py
                  Content-free app-level Desktop plugin inventory
    fleet.py      Gateway connections, Bot Relay receipts, and plugin-update records
    gateway.py    Gateway heartbeat, lifecycle, updates, ledgers, memory,
                  dead targets, restart loop and restart backlog
    hosted_rooms.py
                  Hosted-room summaries from profile state.db, shared-state.db,
                  and default-gateway imports, with independent last-good reads
    integrations.py
                  Pairing, webhook subscriptions, shared metrics and rate-limit
                  holds (names, counts and timestamps only)
    kanban.py     Kanban board SQL readers and board discovery
    logs.py       Log line parsing and incremental log-health counters
    local_runtime.py
                  Bounded llama.cpp, model, package, and disk inventory readers
    migration.py  gateway_migration.json: recorded intent, progress,
                  and the verified-topology predicate
    operations.py Verification, goals, projects, MoA, delegations, receipts,
                  state snapshots, disk usage, pending actions
    plugins.py    Agent-plugin discovery (3 manifest formats, 2 directory shapes),
                  the configured-activation gate, and install/catalog provenance
    recovery.py   state.db recovery evidence: repair ledger, forensic
                  backups, retired-WAL generations, lock files (stat only)
    redaction.py  Secret redaction for URLs, argv, config, log text
    security.py   Managed config, approvals, vault posture, and integration journals
    sessions.py   Session, token and cost analytics, daily/source/repo usage
    skills.py     Skill, memory and SOUL filesystem readers
    sqlite_util.py Read-only SQLite helpers
    system.py     Process liveness and identity, git checkpoints, activity age,
                  ESTOP sentinel
  defaults.py          Shared refresh-rate and log-tail-bytes defaults
  db.py                Read-only SQLite with data_version caching
  file_cache.py        (mtime, size, inode, mode, ctime)-keyed JSON/YAML cache
  models.py            Pydantic models for dashboard state
  paths.py             HermesPaths root/profile path resolution (source
                       ownership: .codex/rules/source-ownership.md)
  py.typed             PEP 561 typed-package marker
  theme.py             Skin/color system matching Hermes Agent
  panels/
    __init__.py        Panel dispatch and registry
    formatting.py      Shared rendering helpers
    gateway.py         [1] Gateway & Platforms
    sessions.py        [2] Sessions
    tokens.py          [3] Tokens / Cost
    tools.py           [4] Tools
    config_panel.py    [5] Config
    cron.py            [6] Cron
    overview.py        [7] Skills / Integrations
    logs.py            [8] Logs
    profiles.py        [9] Profiles
    memory_panel.py    [10] Memory
    kanban.py          [11] Kanban
    operations.py      [12] Operations
    curator_panel.py   [13] Curator
tests/                 Test suite: panels, data, resilience, edge cases
```

### Adding a Panel

hermesd uses **TDD-first** contribution (see [`CONTRIBUTING.md`](CONTRIBUTING.md)). Write the failing test first, then implement:

1. Write the failing test in `tests/test_your_panel.py` — acceptance-level (full `Collector → DashboardState → render` flow) + unit tests for edge cases
2. Add data model to `hermesd/models.py`
3. Collect data in the matching `hermesd/collect/*.py` reader, wired in via `hermesd/collector.py`
4. Create `hermesd/panels/your_panel.py` with `render_*(state, theme, detail)` function
5. Register in `hermesd/panels/__init__.py` (`PANEL_NAMES` and `_RENDERERS`)
6. Add the panel number to the overview layout specs in `hermesd/app.py` (`_WIDE_LAYOUT_SPEC`, `_COMPACT_LAYOUT_SPEC`, `_REDUCED_LAYOUT_SPEC`, `_TALL_NARROW_LAYOUT_SPEC`) as needed
7. Update `CHANGELOG.md` under `[Unreleased]`

## Requirements

- **Python** >= 3.11. CI tests 3.11–3.14.
- **Hermes Agent** installed with `~/.hermes/` directory present
- **Terminal** with 256-color or truecolor support

### Dependencies

This source tree declares three exact direct runtime dependencies:

| Package | Version | Purpose |
|---------|---------|---------|
| `rich` | `==14.3.3` | TUI rendering (Live, Layout, Panel, Table, Text) |
| `pyyaml` | `==6.0.3` | Reading config.yaml |
| `pydantic` | `==2.13.4` | Data models and validation |

These direct pins do not freeze every transitive dependency in a fresh PyPI installation. Development and Docker use `uv.lock`; Nix uses its separately validated pinned package set. See the [dependency and release policy](docs/ci-release-policy.md#dependency-policy-ci-06070813) for update and validation requirements. hermesd does not depend on or import the Hermes Agent package.

## License

[MIT License](LICENSE)

## Credits

Built for [Hermes Agent](https://github.com/NousResearch/hermes-agent) by [Nous Research](https://nousresearch.com).
