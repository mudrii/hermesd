from __future__ import annotations

import math

import rich.box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from hermesd.models import (
    API_RUN_RETENTION_SECONDS,
    HOSTED_ROOM_DISBANDED_RETENTION_SECONDS,
    MAX_ACTIVE_HOSTED_ROOMS,
    MAX_DISBANDED_HOSTED_ROOM_TOMBSTONES,
    MAX_EVENTS_PER_HOSTED_ROOM,
    MAX_PERSISTENT_REPAIR_ATTEMPTS,
    PROCESS_RECEIPT_MAX_FILES,
    PROCESS_RECEIPT_RETENTION_SECONDS,
    ApiRunReservation,
    ApiRunReservationsState,
    DashboardState,
    DatabaseJournal,
    DbRecoveryState,
    DelegationInfo,
    DelegationLiveManifest,
    DiskUsageState,
    HostedRoomState,
    HostedRoomSummary,
    OperationsState,
    ProcessReceiptsState,
    RuntimeStatus,
    StateSnapshotSummary,
    WorkerIdentity,
    checkpoint_prune_overdue_after,
)
from hermesd.panels.formatting import (
    CompactPanelBody,
    fmt_age_seconds,
    fmt_bytes,
    sanitize_single_line_text,
    sanitize_terminal_text,
    truncate_terminal_text,
)
from hermesd.panels.formatting import escape_terminal_text as escape
from hermesd.panels.logs import log_health_summary
from hermesd.theme import Theme

# Rendered under the Database Recovery section. Every line is a limit on what the
# numbers above can mean, so the section is never read as a health verdict.
_RECOVERY_NOTE_LINES = (
    "Presence and metadata only: hermesd never repairs, checkpoints, integrity-checks or",
    "hashes the database.",
    'A successful repair deletes the ledger, so "none" is not evidence the database is healthy.',
    '"budget exhausted" counts the ledger\'s recorded failures; hermesd does not recompute the',
    "fingerprint upstream matches them against, so it cannot tell whether the file changed since.",
)

# Rendered under Hosted Rooms. The first block is the content-free contract, the
# second is the ROOT scope (the one thing an operator is most likely to get
# wrong, because every other database in this panel is profile-scoped or root
# for a different reason), and the third is upstream's own ceilings.
_HOSTED_ROOM_NOTE_LINES = (
    "Content-free by construction: grants, link catalogs and target URLs, event payloads and",
    "actors, revoked-grant scope keys and the hosted_room_policy_transcript* tables are never",
    "selected. Only counts, ids, names, timestamps, epochs, revisions, event bytes and the",
    "closed event-kind vocabulary leave the file.",
    "Dual-store (WA-19): reads live gateway-hosted rooms from <profile>/state.db and",
    "standalone/RoomLink rooms from <root>/shared-state.db (excluding handed-off/fenced rows).",
    f"Upstream ceilings: {MAX_ACTIVE_HOSTED_ROOMS} active rooms, "
    f"{MAX_DISBANDED_HOSTED_ROOM_TOMBSTONES} disbanded tombstones retained "
    f"{HOSTED_ROOM_DISBANDED_RETENTION_SECONDS // 86400} days, "
    f"{MAX_EVENTS_PER_HOSTED_ROOM:,} events per room.",
)

# Rendered under Retained API Run Reservations. The first two blocks are the
# reason the section is not called "API Runs": an empty store is uninformative,
# and hermesd cannot see upstream's in-memory fallback at all.
_API_RUN_NOTE_LINES = (
    '"Retained", not "recent": upstream prunes an aged row only once its run status',
    f"is terminal, and long room runs extend the {API_RUN_RETENTION_SECONDS // 3600}h window — so",
    "an empty store is not evidence that the API was idle.",
    "The file may also be absent or stale while the gateway is actively reserving: when it",
    "cannot be opened upstream falls back to process memory, and that capability is served over",
    "HTTP only, never written to disk, so hermesd cannot detect the fallback.",
    "fingerprint, idempotency_key and scope are never read; the tenant scope appears only as a",
    "distinct count. An unrecognized run status is reported as unknown, never dropped or",
    "guessed.",
    "owner_started is platform-dependent units (/proc ticks on Linux, psutil centiseconds",
    "elsewhere), so it is reduced to 'identity recorded' and never compared to a timestamp.",
)

# Rendered under Process Receipts: the two lines an operator needs to not
# over-read an empty list — retention empties it legitimately, and the scope
# differs from every other registry in this panel.
_RECEIPT_NOTE_LINES = (
    f"Receipts are retained upstream for {PROCESS_RECEIPT_RETENTION_SECONDS // 86400} days / "
    f'{PROCESS_RECEIPT_MAX_FILES} files, so "no receipts yet" is normal on a quiet machine.',
    "PROFILE-scoped: <home>/logs/process-results/ — the ROOT spawn-ledger.json is a different",
    "registry. Command and output are redacted again before rendering; cwd and session keys",
    "are never read.",
)

# Rendered under Live Delegation Transcripts. The first block is the thing an
# operator will most expect and hermesd cannot have: the live roster (per-task
# tool counts, steer state, depth) exists only in gateway memory and over RPC.
# The second covers the writer's own best-effort status updates.
_LIVE_MANIFEST_NOTE_LINES = (
    "Manifests and task-log tails only: the live roster — per-task tool counts, steer",
    "state, depth — exists in gateway memory and over RPC, and hermesd cannot see it.",
    "Task statuses are the writer's best-effort post-join updates; a crashed join",
    "leaves tasks marked running. Tails are redacted again before rendering.",
)

# Rendered under the ESTOP banner: what a pause does and does not stop.
_ESTOP_NOTE_LINES = (
    "hermes pause: cron, the kanban dispatcher and new gateway turns skip new work;",
    "in-flight work is never killed. `hermes resume` removes the sentinel.",
)

# Rendered whenever a bounded list was cut short, so a display cap can never be
# mistaken for the size of the table it came from.
_TRUNCATION_LABEL = "showing {shown} of {total} — the counts above cover the whole table"


def estop_banner(runtime: RuntimeStatus) -> str:
    """One-line ESTOP banner, terminal-sanitized (plain text, never markup)."""
    label = "⏸ PAUSED (ESTOP)"
    if runtime.estop_reason:
        label = f"{label}: {sanitize_single_line_text(runtime.estop_reason)}"
    if runtime.estop_age_seconds is not None:
        label = f"{label}, since {fmt_age_seconds(runtime.estop_age_seconds)} ago"
    return label


def render_operations(state: DashboardState, theme: Theme, detail: bool = False) -> Panel:
    if detail:
        return _render_detail(state, theme)
    return _render_compact(state, theme)


def _render_compact(state: DashboardState, theme: Theme) -> Panel:
    ops = state.operations
    model_count = sum(cache.model_count for cache in ops.model_caches)
    lines = Text(no_wrap=True, overflow="ellipsis")
    if state.runtime.estop_engaged:
        lines.append(f"  {estop_banner(state.runtime)}\n", style=f"bold {theme.ui_error}")
    if alerts := _compact_alerts(state):
        lines.append(f"  ⚠ {alerts[0]}\n", style=theme.ui_warn)
        if len(alerts) > 1:
            lines.append(f"  +{len(alerts) - 1} more alerts\n", style=theme.ui_warn)
    if backups := ops.db_recovery.pre_update_emergency_backup_count:
        lines.append(f"  Pre-update backups: {backups}\n", style=theme.ui_warn)
    lines.append("  Dashboard: ", style=theme.ui_label)
    lines.append(f"{ops.dashboard_process_count} proc\n", style=theme.banner_text)
    lines.append("  Model Caches: ", style=theme.ui_label)
    lines.append(f"{len(ops.model_caches)} files  {model_count} models\n", style=theme.banner_text)
    lines.append("  PR Monitors: ", style=theme.ui_label)
    lines.append(str(len(ops.pr_monitors)), style=theme.banner_text)
    if ops.pr_monitor_scan_incomplete:
        lines.append(" (incomplete)", style=theme.ui_warn)
    lines.append("\n")
    lines.append("  Projects: ", style=theme.ui_label)
    lines.append(f"{ops.project_count}\n", style=theme.banner_text)
    lines.append("  MoA Traces: ", style=theme.ui_label)
    lines.append(str(ops.moa_trace_count), style=theme.banner_text)
    if ops.moa_trace_scan_status != "complete":
        lines.append(f" ({ops.moa_trace_scan_status})", style=theme.ui_warn)
    lines.append("\n")
    delegation_line = _delegation_summary_line(ops)
    if delegation_line:
        lines.append("  Delegations: ", style=theme.ui_label)
        lines.append(f"{delegation_line}\n", style=theme.banner_text)
    if ops.delegation_live_manifest_count:
        running = sum(m.running_task_count for m in ops.delegation_live_manifests)
        lines.append("  Live delegations: ", style=theme.ui_label)
        lines.append(
            # The count covers every run directory — finished delegations
            # included, since only the parsed cards carry `completed` — so it is
            # labelled "manifests". "running" is the parsed slice, marked as
            # such. A count with no cards (an unreadable manifest) still shows.
            f"{ops.delegation_live_manifest_count} manifests · {running} running (shown)\n",
            style=theme.banner_text,
        )
    # Counts only, like every other compact row here: room names and run ids are
    # untrusted free text and belong to the detail view.
    if ops.hosted_rooms.db_present:
        lines.append("  Hosted Rooms: ", style=theme.ui_label)
        lines.append(
            f"{ops.hosted_rooms.room_count} rooms · "
            f"{ops.hosted_rooms.active_room_count} active · "
            f"{ops.hosted_rooms.disbanded_room_count} disbanded\n",
            style=theme.banner_text,
        )
    if ops.api_runs.db_present:
        lines.append("  API Runs: ", style=theme.ui_label)
        lines.append(f"{ops.api_runs.reservation_count} retained\n", style=theme.banner_text)
    if ops.process_receipts.receipt_count:
        lines.append("  Finished procs: ", style=theme.ui_label)
        lines.append(f"{ops.process_receipts.receipt_count} receipts\n", style=theme.banner_text)
    if ops.blocked_script_count:
        lines.append("  Blocked scripts: ", style=theme.ui_label)
        lines.append(f"{ops.blocked_script_count}\n", style=theme.ui_warn)
    if ops.pending_action_total:
        oldest = max(
            (
                entry.oldest_age_seconds
                for entry in ops.pending_actions
                if entry.oldest_age_seconds is not None
            ),
            default=None,
        )
        lines.append("  Pending review: ", style=theme.ui_label)
        lines.append(
            f"{ops.pending_action_total} (oldest {fmt_age_seconds(oldest)})\n",
            style=theme.ui_warn,
        )
    health_line = _log_health_compact(state)
    if health_line:
        lines.append("  Log health: ", style=theme.ui_label)
        lines.append(f"{health_line}\n", style=theme.banner_text)
    disk_warnings = _disk_warnings(state.disk)
    if disk_warnings:
        lines.append("  ⚠ Disk: ", style=theme.ui_warn)
        lines.append(" · ".join(disk_warnings) + "\n", style=theme.ui_warn)
    if ops.snapshot_failed_count:
        lines.append("  ⚠ Snapshots: ", style=theme.ui_warn)
        lines.append(f"{ops.snapshot_failed_count} with failed DBs\n", style=theme.ui_warn)
    if ops.checkpoint_prune_overdue:
        age = ops.checkpoint_prune_marker_age_seconds
        lines.append("  ⚠ Checkpoint prune overdue ", style=theme.ui_warn)
        lines.append(
            f"({fmt_age_seconds(age)} since last pass)\n",
            style=theme.ui_warn,
        )
    if ops.spawn_ledger_corrupt_present:
        lines.append("  ⚠ spawn-ledger corrupt ", style=theme.ui_warn)
        lines.append(
            f"(parked {fmt_age_seconds(ops.spawn_ledger_corrupt_age_seconds)} ago)\n",
            style=theme.ui_warn,
        )
    lines.append("  Verify: ", style=theme.ui_label)
    if ops.verification_db_present:
        lines.append(
            f"{ops.verification_event_count} events  {ops.verification_failed_count} failed",
            style=theme.banner_text,
        )
    else:
        lines.append("no ledger", style=theme.banner_dim)
    short = []
    summary = []
    if alerts:
        staging = ops.db_recovery.pre_update_emergency_abandoned_staging_count
        short.append(f"Staging {staging}" if staging else alerts[0])
        if len(alerts) > 1:
            short.append(f"+{len(alerts) - 1} alerts")
        summary.append(f"⚠{len(alerts)}")
    if backups:
        short.append(f"Backups {backups}")
        summary.append(f"{backups} {'backup' if backups == 1 else 'backups'}")
    return Panel(
        CompactPanelBody(
            lines,
            Text(" · ".join(short), style=theme.ui_warn, no_wrap=True, overflow="ellipsis"),
            Text(" · ".join(summary), style=theme.ui_warn, no_wrap=True, overflow="ellipsis"),
            full_height=4,
        ),
        title=f"[{theme.panel_title_style}]\\[12] Operations[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(0, 1),
    )


def _compact_alerts(state: DashboardState) -> list[str]:
    ops = state.operations
    abandoned = ops.db_recovery.pre_update_emergency_abandoned_staging_count
    files = "file" if abandoned == 1 else "files"
    return [
        label
        for condition, label in (
            (abandoned, f"Pre-update staging: {abandoned} abandoned {files}"),
            (ops.state_db_fts_stale, "stale State DB search index"),
            (ops.package_manager.scratch_prune_stuck, "scratch prune stuck"),
            (ops.package_manager.tools_facts_corrupt, "tool facts corrupt"),
            (ops.fleet_relay.corrupt_connections_backup_count, "corrupt connection backups"),
            (ops.fleet_relay.live_delivery_failed_count, "Bot delivery failures"),
            (ops.local_runtime.refused_model_count, "local runtime refusals"),
            (ops.process_marker_crash or ops.process_marker_watchdog, "process exits"),
            (ops.subagent_timeout_log_count, "subagent timeouts"),
            (
                ops.response_unsettled_key_count,
                f"Response keys: {ops.response_unsettled_key_count} unsettled",
            ),
            (ops.pr_monitor_scan_incomplete, "PR monitor scan incomplete"),
            (
                ops.moa_trace_scan_status != "complete",
                f"MoA trace scan {ops.moa_trace_scan_status}",
            ),
        )
        if condition
    ]


def _render_detail(state: DashboardState, theme: Theme) -> Panel:
    ops = state.operations
    no_artifacts = _has_no_artifacts(ops, state)
    sections: list[RenderableType] = []
    if state.runtime.estop_engaged:
        sections.append(Text(f"  {estop_banner(state.runtime)}", style=f"bold {theme.ui_error}"))
        sections.append(_note(_ESTOP_NOTE_LINES, theme))
    sections.append(_summary_table(ops, theme))

    if ops.model_caches:
        sections.append(_heading("Model Caches", theme))
        sections.append(_model_caches_table(ops, theme, now=state.collected_at))

    if ops.pr_monitors or ops.pr_monitor_scan_incomplete:
        sections.append(_heading("PR Monitors", theme))
        if ops.pr_monitor_scan_incomplete:
            sections.append(_note(("PR monitor scan incomplete",), theme))
        if ops.pr_monitors:
            sections.append(_pr_monitors_table(ops, theme))

    if ops.verification_db_present:
        sections.extend(_verification_sections(ops, theme))

    if ops.goals:
        sections.append(_heading("Goals", theme))
        sections.append(_goals_table(ops, theme))

    if ops.delegation_count:
        sections.append(
            _heading(
                f"Delegations ({ops.delegation_count} total · "
                f"{ops.delegation_live_log_count} live logs)",
                theme,
            )
        )
        sections.append(_delegations_table(ops, theme))

    if ops.delegation_live_manifests or ops.delegation_live_unparsed_count:
        # The heading also appears when every counted manifest was unreadable:
        # otherwise an oversized-only home rendered nothing at all.
        sections.append(_heading("Live Delegation Transcripts", theme))
        sections.extend(_live_manifest_sections(ops, theme))
        sections.append(_note(_LIVE_MANIFEST_NOTE_LINES, theme))

    auth = state.session_coordination.authority
    if auth.present and (
        auth.workers_active
        or auth.workers_unknown
        or auth.worker_outbox_count
        or auth.subagent_total
    ):
        sections.append(_heading("Managed Workers & Outboxes", theme))
        wtable = Table(box=None, show_header=False, padding=(0, 2))
        wtable.add_column("Key", style=theme.ui_label)
        wtable.add_column("Value", style=theme.banner_text)
        wtable.add_row(
            "Workers",
            f"{auth.workers_active} active · {auth.workers_unknown} unknown · "
            f"{auth.worker_receipt_count} receipts",
        )
        if auth.worker_outbox_count:
            wtable.add_row("Outboxes", f"{auth.worker_outbox_count} pending file(s)")
        if auth.subagent_total:
            wtable.add_row(
                "Resumable Subagents",
                f"{auth.subagent_total} total · {auth.subagent_pinned_count} pinned · "
                f"{auth.subagent_expired_count} expired",
            )
        sections.append(wtable)

    # Stated whenever the panel has anything else to show: an absent receipt
    # store is the normal case on a quiet machine, not a failure. On a machine
    # with no artifacts at all this section is replaced by the single
    # "No operations artifacts found" line below instead of saying both.
    if not no_artifacts:
        sections.extend(_receipt_sections(ops.process_receipts, theme))

    if ops.snapshots:
        sections.append(_heading("State Snapshots", theme))
        sections.append(_snapshots_table(ops, theme))
        if ops.snapshot_count > len(ops.snapshots):
            sections.append(
                Text(
                    f"  {_truncation_label(len(ops.snapshots), ops.snapshot_count)}",
                    style=theme.banner_dim,
                )
            )

    if state.logs.health:
        sections.append(_heading("Log Health", theme))
        sections.append(_log_health_table(state, theme))

    if _disk_has_readout(state.disk):
        sections.append(_heading("Disk & Retention", theme))
        sections.append(_disk_table(ops, state.disk, theme))
        if state.disk.log_files:
            sections.append(_log_files_table(state.disk, theme))

    if ops.state_db_size_bytes or ops.state_db_schema_version:
        sections.append(_heading("State DB", theme))
        sections.append(_state_db_table(ops, theme))

    # Recovery evidence sits beside the State DB section because it describes
    # artifacts of that same file. Rendered whenever there is a database to have
    # left them, so "no ledger" is stated rather than silently omitted.
    if (
        ops.db_recovery.artifacts_present
        or ops.db_recovery.pre_update_emergency_backup_count
        or ops.state_db_size_bytes
    ):
        sections.extend(_recovery_section(ops.db_recovery, theme))

    if ops.moa_trace_count:
        sections.append(_heading("MoA Traces", theme))
        sections.append(_moa_table(ops, theme, now=state.collected_at))

    if ops.projects_db_present:
        sections.extend(_projects_sections(ops, theme))

    # Both coordination stores render whether or not they hold rows: presence is
    # the fact worth showing, and an empty one carries a caveat that must not be
    # silently omitted.
    if ops.hosted_rooms.db_present:
        sections.extend(_hosted_room_sections(ops.hosted_rooms, theme))

    if ops.api_runs.db_present:
        sections.extend(_api_run_sections(ops.api_runs, theme))

    if (
        ops.process_marker_running
        or ops.process_marker_killed
        or ops.process_marker_crash
        or ops.process_marker_watchdog
    ):
        sections.append(_heading("Process Exit Markers", theme))
        mtable = Table(box=None, show_header=False, padding=(0, 2))
        mtable.add_column("Key", style=theme.ui_label)
        mtable.add_column("Value", style=theme.banner_text)
        mtable.add_row(
            "Markers",
            f"{ops.process_marker_running} running · {ops.process_marker_killed} killed · "
            f"{ops.process_marker_crash} crash · {ops.process_marker_watchdog} watchdog",
        )
        sections.append(mtable)

    fleet = ops.fleet_relay
    if fleet.connections_present or fleet.relay_present or fleet.live_delivery_present:
        sections.append(_heading("Fleet & Bot Relay", theme))
        ftable = Table(box=None, show_header=False, padding=(0, 2))
        ftable.add_column("Key", style=theme.ui_label)
        ftable.add_column("Value", style=theme.banner_text)
        if fleet.connections_present:
            ftable.add_row(
                "Connections",
                f"{fleet.connection_count} saved ({fleet.remote_connection_count} remote · "
                f"{fleet.quarantined_connection_count} quarantined · "
                f"{fleet.corrupt_connections_backup_count} corrupt backups)",
            )
            if fleet.launch_mode:
                ftable.add_row("Launch Mode", escape(sanitize_terminal_text(fleet.launch_mode)))
            for conn in fleet.connections[:8]:
                token_label = "token available" if conn.token_set else "no Agent token"
                headers = ", ".join(sanitize_terminal_text(name) for name in conn.header_names)
                endpoint = sanitize_terminal_text(
                    f"{conn.kind} {conn.auth_mode} {conn.url}"
                ).strip()
                ftable.add_row(
                    f"  {escape(conn.label or conn.id)}",
                    escape(
                        f"{endpoint} · {token_label}" + (f" · headers {headers}" if headers else "")
                    ),
                )
            if fleet.connection_count > 8:
                ftable.add_row("Connection List", _truncation_label(8, fleet.connection_count))
        if fleet.relay_present:
            ftable.add_row(
                "Bot Relay",
                f"roster {fleet.roster_online}/{fleet.roster_total} online · "
                f"outbox {fleet.outbox_count} · claimed {fleet.claimed_count} · "
                f"replies {fleet.replies_count}",
            )
            ages = [
                f"{label} {fmt_age_seconds(age)}"
                for label, age in (
                    ("roster", fleet.roster_age_seconds),
                    ("oldest outbox", fleet.oldest_outbox_age_seconds),
                    ("oldest claim", fleet.oldest_claimed_age_seconds),
                )
                if age is not None
            ]
            if ages:
                ftable.add_row("Relay Ages", " · ".join(ages))
        if fleet.live_delivery_present:
            ftable.add_row(
                "Bot Live Delivery",
                f"{fleet.live_delivery_pending_count} pending · "
                f"{fleet.live_delivery_failed_count} failed",
            )
            if fleet.live_delivery_oldest_pending_age_seconds is not None:
                ftable.add_row(
                    "Oldest Pending",
                    fmt_age_seconds(fleet.live_delivery_oldest_pending_age_seconds),
                )
            if fleet.live_delivery_status_counts:
                states = " · ".join(
                    f"{count} {sanitize_terminal_text(status)}"
                    for status, count in sorted(fleet.live_delivery_status_counts.items())
                )
                ftable.add_row("Delivery States", escape(states))
        sections.append(ftable)

    lr = ops.local_runtime
    if lr.present:
        sections.append(_heading("Managed Local Runtime (llama.cpp)", theme))
        ltable = Table(box=None, show_header=False, padding=(0, 2))
        ltable.add_column("Key", style=theme.ui_label)
        ltable.add_column("Value", style=theme.banner_text)
        if lr.server_running:
            status_str = f"running (pid {lr.server_pid}, port {lr.server_port})"
        elif lr.server_identity is WorkerIdentity.UNVERIFIED:
            status_str = f"unverified (pid {lr.server_pid})"
        else:
            status_str = "stopped" if lr.server_pid or lr.server_port else "inactive"
        ltable.add_row("Server", status_str)
        if lr.server_base_url:
            ltable.add_row("Endpoint", escape(sanitize_terminal_text(lr.server_base_url)))
        if lr.config_enabled or lr.config_models_max:
            enabled = "enabled" if lr.config_enabled else "disabled"
            limit = f" · {lr.config_models_max} models max" if lr.config_models_max else ""
            ltable.add_row("Config", f"{enabled}{limit}")
        if lr.presets:
            ltable.add_row(
                "Presets",
                f"{len(lr.presets)} model(s) · {lr.spilled_model_count} spilled · "
                f"{lr.refused_model_count} refused · {lr.window_override_count} override(s)",
            )
            decisions = [item for item in lr.presets if item.refusal or item.spilled]
            for item in decisions[:8]:
                status = sanitize_terminal_text(item.refusal) if item.refusal else "spilled"
                window = f"{item.window:,} tokens · " if item.window else ""
                ltable.add_row(
                    escape(sanitize_terminal_text(item.model_id)), escape(window + status)
                )
            if len(decisions) > 8:
                ltable.add_row("Preset Decisions", _truncation_label(8, len(decisions)))
        if lr.gguf_file_count or lr.gguf_total_bytes or lr.gguf_truncated:
            prefix = "≥" if lr.gguf_truncated else ""
            ltable.add_row(
                "GGUF Inventory",
                f"{prefix}{lr.gguf_model_count} complete model(s) · "
                f"{prefix}{lr.gguf_file_count} file(s) · "
                f"{_approx_size(lr.gguf_total_bytes, lr.gguf_truncated)}",
            )
        sections.append(ltable)

    pm = ops.package_manager
    if pm.present:
        sections.append(_heading("Package Manager & Hygiene", theme))
        ptable = Table(box=None, show_header=False, padding=(0, 2))
        ptable.add_column("Key", style=theme.ui_label)
        ptable.add_column("Value", style=theme.banner_text)
        if pm.tools_facts_present or pm.tools_facts_corrupt:
            corrupt = " · ⚠ facts.corrupt present" if pm.tools_facts_corrupt else ""
            ptable.add_row("Tool Facts", f"{pm.tools_facts_count} tool(s){corrupt}")
        if pm.install_count or pm.env_count:
            ptable.add_row(
                "Installs & Envs",
                f"{pm.install_count} install(s) · {pm.env_count} env(s) · "
                f"{_approx_size(pm.env_total_bytes, pm.env_bytes_truncated)}",
            )
        if pm.partials_files or pm.sandboxes_backend_count:
            ptable.add_row(
                "Partials & Sandboxes",
                f"{pm.partials_files} partial(s) ({_size_label(pm.partials_bytes)}) · "
                f"{pm.sandboxes_backend_count} sandbox backend(s) ({_size_label(pm.sandboxes_bytes)})",
            )
        if pm.pastes_count or pm.pastes_pending_count:
            ptable.add_row(
                "Pastes",
                f"{pm.pastes_count} file(s) ({_size_label(pm.pastes_bytes)}) · "
                f"{pm.pastes_pending_count} pending ({pm.pastes_expired_pending_count} expired)",
            )
        if pm.scratch_prune_stuck:
            age = pm.scratch_prune_stuck_age_seconds
            scratch_detail = "⚠ stuck record"
            if age is not None:
                scratch_detail += f" ({fmt_age_seconds(age)} ago)"
            ptable.add_row(
                "Scratch Prune",
                scratch_detail,
            )
        if pm.incomplete_backup_count:
            ptable.add_row(
                "Incomplete Backups",
                f"{pm.incomplete_backup_count} file(s) ({_size_label(pm.incomplete_backup_bytes)})",
            )
        if pm.inventory_truncated:
            ptable.add_row("Inventory", "partial scan")
        sections.append(ptable)

    if no_artifacts:
        sections.append(Text("\n  No operations artifacts found\n", style=theme.banner_dim))

    return Panel(
        Group(*sections),
        title=f"[{theme.panel_title_style}]\\[12] Operations[/]",
        title_align="left",
        border_style=theme.panel_border_style,
        box=rich.box.HORIZONTALS,
        padding=(1, 2),
    )


def _heading(label: str, theme: Theme) -> Text:
    return Text(f"\n{label}\n", style=f"bold {theme.ui_label}")


def _has_no_artifacts(ops: OperationsState, state: DashboardState | None = None) -> bool:
    """True when the detail view has nothing to read out but its own empty text.

    Mirrors the section gates in ``_render_detail``: every marker and summary
    readout that would render a row counts as an artifact, so the panel never
    claims to be empty while showing one.
    """
    return (
        not ops.model_caches
        and not ops.pr_monitors
        and not ops.pr_monitor_scan_incomplete
        and ops.dashboard_process_count == 0
        and not ops.response_store_present
        and not ops.verification_db_present
        and not ops.moa_trace_count
        and ops.moa_trace_scan_status == "complete"
        and not ops.projects_db_present
        and not ops.goal_count
        and not ops.delegation_count
        and not ops.delegation_live_manifests
        and not ops.delegation_live_unparsed_count
        and not ops.process_receipts.receipt_count
        and not ops.snapshot_count
        and not ops.state_db_size_bytes
        and not ops.state_db_schema_version
        and not ops.web_ui_build_hash
        and ops.web_ui_built_age_seconds is None
        and not ops.desktop_build_stamp
        and not ops.blocked_script_count
        and not ops.pending_action_total
        and not ops.checkpoint_prune_marker_present
        and not ops.spawn_ledger_corrupt_present
        and not ops.db_recovery.artifacts_present
        and not ops.db_recovery.pre_update_emergency_backup_count
        and not ops.hosted_rooms.db_present
        and not ops.api_runs.db_present
        and not ops.process_marker_running
        and not ops.process_marker_killed
        and not ops.process_marker_crash
        and not ops.process_marker_watchdog
        and not ops.fleet_relay.connections_present
        and not ops.fleet_relay.relay_present
        and not ops.fleet_relay.live_delivery_present
        and not ops.local_runtime.present
        and not ops.package_manager.present
        and not ops.state_db_fts_stale
        and ops.state_db_fts_rebuild_progress is None
        and not ops.state_db_fts_rebuild_deferral
        and not ops.state_db_fts_trash_count
        and not ops.subagent_timeout_log_count
        and (
            state is None
            or (
                not state.logs.health
                and not _disk_has_readout(state.disk)
                and not (
                    state.session_coordination.authority.present
                    and (
                        state.session_coordination.authority.workers_active
                        or state.session_coordination.authority.workers_unknown
                        or state.session_coordination.authority.worker_outbox_count
                        or state.session_coordination.authority.subagent_total
                    )
                )
            )
        )
    )


def _note(lines: tuple[str, ...], theme: Theme) -> Text:
    """A dimmed block of caveats. Literal text, never markup-parsed."""
    return Text("\n".join(f"  {line}" for line in lines), style=theme.banner_dim)


def _truncation_label(shown: int, total: int) -> str:
    return _TRUNCATION_LABEL.format(shown=shown, total=total)


def _hosted_room_sections(hosted: HostedRoomState, theme: Theme) -> list[RenderableType]:
    sections: list[RenderableType] = [
        _heading("Hosted Rooms", theme),
        _hosted_room_summary_table(hosted, theme),
    ]
    if hosted.rooms:
        sections.append(_hosted_rooms_table(hosted, theme))
    sections.append(_note(_HOSTED_ROOM_NOTE_LINES, theme))
    return sections


def _hosted_room_summary_table(hosted: HostedRoomState, theme: Theme) -> Table:
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Key", style=theme.ui_label)
    table.add_column("Value", style=theme.banner_text)
    table.add_row(
        "Rooms",
        f"{hosted.active_room_count} active · {hosted.disbanded_room_count} disbanded",
    )
    if hosted.pending_handoff_count:
        labels = [str(hosted.pending_handoff_count)]
        for room in hosted.pending_handoff_rooms:
            name = sanitize_terminal_text(room.name)
            room_id = sanitize_terminal_text(room.room_id)
            labels.append(f"{name} ({room_id})" if name else room_id)
        more = hosted.pending_handoff_count - len(hosted.pending_handoff_rooms)
        if more > 0:
            labels.append(f"(+{more} more)")
        table.add_row("Pending Handoffs", Text(" · ".join(labels), style=theme.ui_warn))
    table.add_row(
        "Events",
        f"{hosted.event_count} · {_size_label(hosted.accounted_event_bytes)} accounted · "
        f"newest {fmt_age_seconds(hosted.newest_event_age_seconds)} ago",
    )
    kinds = _hosted_event_kind_label(hosted)
    if kinds:
        table.add_row("Event Kinds", kinds)
    if hosted.retired_id_count:
        table.add_row(
            "Retired IDs",
            f"{hosted.retired_id_count} · newest "
            f"{fmt_age_seconds(hosted.newest_retired_id_age_seconds)} ago",
        )
    if hosted.link_count:
        # A count only: every other column of that table is a credential-bearing
        # URL, a grant or a tool catalog.
        table.add_row("Links", f"{hosted.link_count} (targets never read)")
    if hosted.remote_run_count:
        table.add_row(
            "Remote Runs",
            f"{hosted.remote_run_count} · newest "
            f"{fmt_age_seconds(hosted.newest_remote_run_age_seconds)} ago",
        )
    if hosted.revoked_grant_count:
        table.add_row("Revoked Grants", f"{hosted.revoked_grant_count} (scope keys never read)")
    if hosted.peer_reservation_count:
        table.add_row(
            "Peer Reservations",
            f"{hosted.live_peer_reservation_count} live · "
            f"{hosted.expired_peer_reservation_count} expired · "
            f"{hosted.revoked_peer_reservation_count} revoked",
        )
    if hosted.driver_task_status_counts or hosted.driver_active_lease_count:
        leases = hosted.driver_active_lease_count
        unit = "lease" if leases == 1 else "leases"
        tasks = [
            f"{count} {sanitize_terminal_text(status)}"
            for status, count in sorted(hosted.driver_task_status_counts.items())
        ]
        table.add_row("Driver Work", escape(" · ".join([*tasks, f"{leases} active {unit}"])))
    if hosted.owed_revoke_count or hosted.owed_revoke_held_count:
        table.add_row(
            "Owed Revokes",
            f"{hosted.owed_revoke_count} recorded · {hosted.owed_revoke_held_count} held",
        )
    if hosted.attachment_count or hosted.attachment_blob_bytes:
        table.add_row(
            "Attachments",
            f"{hosted.attachment_count} attachments · {_size_label(hosted.attachment_blob_bytes)}",
        )
    if hosted.replica_count or hosted.replica_lag_events:
        table.add_row(
            "Replicas",
            f"{hosted.replica_count} replicas · {hosted.replica_lag_events} events behind",
        )
    if hosted.work_record_counts:
        kinds = " · ".join(
            f"{count} {sanitize_terminal_text(kind)}"
            for kind, count in sorted(hosted.work_record_counts.items())
        )
        table.add_row("Work Records", escape(kinds))
    if hosted.rooms_truncated:
        table.add_row("Room List", _truncation_label(len(hosted.rooms), hosted.room_count))
    return table


def _hosted_event_kind_label(hosted: HostedRoomState) -> str:
    """The closed-vocabulary histogram; keys are escaped even though the reader
    allowlists them, because a panel never trusts what a model can hold."""
    parts = [f"{kind} {count}" for kind, count in sorted(hosted.event_kind_counts.items())]
    if hosted.unknown_event_kind_count:
        parts.append(f"unknown {hosted.unknown_event_kind_count}")
    return escape(" · ".join(parts))


def _hosted_rooms_table(hosted: HostedRoomState, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 1))
    table.add_column("Room", style=theme.ui_accent)
    table.add_column("Name", style=theme.banner_text)
    table.add_column("Members", justify="right", style=theme.banner_text)
    table.add_column("Epoch", justify="right", style=theme.banner_dim)
    table.add_column("Rev", justify="right", style=theme.banner_dim)
    table.add_column("Latest Seq", justify="right", style=theme.banner_text)
    table.add_column("Event Bytes", justify="right", style=theme.banner_dim)
    table.add_column("Updated", style=theme.banner_dim)
    table.add_column("State", style=theme.banner_text)
    for room in hosted.rooms:
        table.add_row(
            escape(room.room_id) or "—",
            escape(room.name) or "—",
            str(room.member_count),
            str(room.authority_epoch),
            str(room.revision),
            str(room.latest_seq),
            _size_label(room.event_bytes),
            fmt_age_seconds(room.updated_at_age_seconds),
            _hosted_room_state_label(room),
        )
    return table


def _hosted_room_state_label(room: HostedRoomSummary) -> str:
    if not room.disbanded:
        return "active"
    return f"disbanded {fmt_age_seconds(room.disbanded_at_age_seconds)} ago"


def _api_run_sections(api_runs: ApiRunReservationsState, theme: Theme) -> list[RenderableType]:
    sections: list[RenderableType] = [
        _heading("Retained API Run Reservations", theme),
        _api_run_summary_table(api_runs, theme),
    ]
    if api_runs.reservations:
        sections.append(_api_runs_table(api_runs, theme))
    else:
        # Stated in words rather than left as an empty table: the whole point of
        # this section is that zero rows is not a verdict.
        sections.append(
            Text(
                "  no reservations retained — not evidence that the API was idle\n",
                style=theme.ui_warn,
            )
        )
    sections.append(_note(_API_RUN_NOTE_LINES, theme))
    return sections


def _api_run_summary_table(api_runs: ApiRunReservationsState, theme: Theme) -> Table:
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Key", style=theme.ui_label)
    table.add_column("Value", style=theme.banner_text)
    table.add_row(
        "Store",
        f"{_size_label(api_runs.db_size_bytes)} · {api_runs.reservation_count} reservations · "
        f"{api_runs.scope_count} scopes",
    )
    table.add_row(
        "Ages",
        f"newest {fmt_age_seconds(api_runs.newest_age_seconds)} · "
        f"oldest {fmt_age_seconds(api_runs.oldest_age_seconds)}",
    )
    if api_runs.acknowledged_count:
        table.add_row("Acknowledged", str(api_runs.acknowledged_count))
    if api_runs.closed_tombstone_count:
        table.add_row("Closed Tombstones", str(api_runs.closed_tombstone_count))
    if api_runs.owner_recorded_count:
        table.add_row("Owners", f"{api_runs.owner_recorded_count} with a pid recorded")
    if api_runs.retention_expired_count or api_runs.retention_expired_count_stale:
        as_of = " at last read" if api_runs.retention_expired_count_stale else ""
        table.add_row(
            "Past Retention",
            f"{api_runs.retention_expired_count} past retention deadline{as_of}",
        )
    if api_runs.reservations_truncated:
        table.add_row(
            "Reservation List",
            _truncation_label(len(api_runs.reservations), api_runs.reservation_count),
        )
    return table


def _api_runs_table(api_runs: ApiRunReservationsState, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 1))
    table.add_column("Run ID", style=theme.ui_accent)
    table.add_column("Status", style=theme.banner_text)
    table.add_column("Created", style=theme.banner_dim)
    table.add_column("Updated", style=theme.banner_dim)
    table.add_column("Retention", style=theme.banner_dim)
    table.add_column("Owner", style=theme.banner_text)
    for item in api_runs.reservations:
        table.add_row(
            escape(item.run_id) or "—",
            escape(item.status.value),
            fmt_age_seconds(item.created_at_age_seconds),
            fmt_age_seconds(item.updated_at_age_seconds),
            _retention_label(item.retention_remaining_seconds),
            _run_owner_label(item),
        )
    return table


def _retention_label(seconds: float | None) -> str:
    """Time until upstream may prune the row; None means no explicit deadline."""
    if seconds is None or not math.isfinite(seconds):
        return "—"
    if seconds < 0:
        return f"{fmt_age_seconds(-seconds)} overdue"
    return f"{fmt_age_seconds(seconds)} left"


def _run_owner_label(item: ApiRunReservation) -> str:
    if not item.owner_pid_present:
        return "no pid"
    if item.owner_started_recorded:
        status = "verified" if item.owner_alive else "unverified"
        return f"pid {item.owner_pid} · owner {status}"
    liveness = "alive" if item.owner_alive else "gone"
    return f"pid {item.owner_pid} {liveness} · identity unverified"


def _summary_table(ops: OperationsState, theme: Theme) -> Table:
    summary = Table(box=None, show_header=False, padding=(0, 2))
    summary.add_column("Key", style=theme.ui_label)
    summary.add_column("Value", style=theme.banner_text)
    summary.add_row("Dashboard Processes", str(ops.dashboard_process_count))
    summary.add_row(
        "Desktop Build", escape(ops.desktop_build_stamp) if ops.desktop_build_stamp else "—"
    )
    if ops.response_store_present:
        summary.add_row(
            "Response Store",
            f"{ops.conversation_count} conversations  {ops.response_count} responses  "
            f"{_size_label(ops.response_store_size_bytes)}",
        )
        if ops.response_idem_count or ops.response_unsettled_key_count:
            summary.add_row(
                "Response Idempotency",
                f"{ops.response_idem_count} keys · {ops.response_unsettled_key_count} unsettled",
            )
    if ops.verification_db_present:
        summary.add_row(
            "Verification",
            f"{ops.verification_event_count} events  {ops.verification_failed_count} failed  "
            f"{ops.verification_state_count} roots",
        )
    if ops.moa_trace_count or ops.moa_trace_scan_status != "complete":
        summary.add_row(
            "MoA Traces",
            f"{ops.moa_trace_count} files  {_size_label(ops.moa_trace_size_bytes)}  "
            f"newest={escape(ops.moa_trace_newest_session_id) or '—'}"
            + (
                f" · MoA trace scan {ops.moa_trace_scan_status}"
                if ops.moa_trace_scan_status != "complete"
                else ""
            ),
        )
    if ops.projects_db_present:
        summary.add_row(
            "Projects",
            f"{ops.project_count} projects  {ops.project_archived_count} archived  "
            f"{ops.project_folder_count} folders  {ops.discovered_repo_count} discovered  "
            f"{ops.project_missing_primary_path_count} missing paths",
        )
    if ops.goal_count:
        summary.add_row(
            "Goals",
            f"{ops.goal_count} goals  {ops.active_goal_count} active  "
            f"{ops.waiting_goal_count} waiting",
        )
    if ops.web_ui_build_hash or ops.web_ui_built_age_seconds is not None:
        summary.add_row(
            "Web UI Build",
            f"{escape(ops.web_ui_build_hash) or '—'}  "
            f"built {fmt_age_seconds(ops.web_ui_built_age_seconds)} ago",
        )
    if ops.snapshot_count:
        summary.add_row(
            "Snapshots",
            f"{ops.snapshot_count} · {_size_label(ops.snapshot_total_bytes)} · "
            f"newest {fmt_age_seconds(ops.newest_snapshot_age_seconds)} ago"
            + (
                f" · ⚠ {ops.snapshot_failed_count} with failed DBs"
                if ops.snapshot_failed_count
                else ""
            ),
        )
    if ops.blocked_script_count:
        summary.add_row("Blocked scripts", _blocked_scripts_label(ops))
    if ops.pending_action_total:
        summary.add_row("Pending Review", _pending_actions_label(ops))
    if ops.checkpoint_prune_marker_present:
        summary.add_row("Checkpoint Prune", _checkpoint_prune_label(ops))
    if ops.spawn_ledger_corrupt_present:
        summary.add_row("Spawn Ledger", _spawn_ledger_corrupt_label(ops))
    if (
        ops.state_db_fts_stale
        or ops.state_db_fts_rebuild_progress is not None
        or ops.state_db_fts_rebuild_deferral
        or ops.state_db_fts_trash_count
    ):
        fts_parts = []
        if ops.state_db_fts_stale:
            fts_parts.append("⚠ stale")
        if ops.state_db_fts_rebuild_progress is not None:
            hw = (
                f"/{ops.state_db_fts_rebuild_high_water}"
                if ops.state_db_fts_rebuild_high_water is not None
                else ""
            )
            fts_parts.append(f"rebuild {ops.state_db_fts_rebuild_progress}{hw}")
        if ops.state_db_fts_rebuild_deferral:
            fts_parts.append(f"deferred={ops.state_db_fts_rebuild_deferral}")
        if ops.state_db_fts_trash_count:
            fts_parts.append(f"{ops.state_db_fts_trash_count} trash table(s)")
        summary.add_row("State DB FTS", escape(" · ".join(fts_parts)))
    if ops.subagent_timeout_log_count:
        summary.add_row("Subagent Timeouts", f"{ops.subagent_timeout_log_count} log file(s)")
    return summary


def _checkpoint_prune_label(ops: OperationsState) -> str:
    """Marker age against the effective prune cadence, with the overdue verdict.

    The cadence is upstream's default 24h or ``checkpoints.min_interval_hours``
    when set, so the bound follows config rather than a fixed number. The caveat
    is part of the row: a fresh marker proves the wrapper ran, not that pruning
    succeeded.
    """
    age = fmt_age_seconds(ops.checkpoint_prune_marker_age_seconds)
    interval = ops.checkpoint_prune_interval_seconds
    verdict = (
        f"OVERDUE (> {fmt_age_seconds(checkpoint_prune_overdue_after(interval))})"
        if ops.checkpoint_prune_overdue
        else f"interval {fmt_age_seconds(interval)}"
    )
    return f"last pass {age} ago · {verdict} · a fresh marker proves the wrapper ran, not that pruning succeeded"


def _spawn_ledger_corrupt_label(ops: OperationsState) -> str:
    """The parked corrupt ledger: presence and age, contents never read."""
    return (
        f"⚠ corrupt ledger parked {fmt_age_seconds(ops.spawn_ledger_corrupt_age_seconds)} ago "
        "(read-only viewer; contents never parsed)"
    )


def _pending_actions_label(ops: OperationsState) -> str:
    """Staged writes per subsystem: counts and oldest age, never the payload."""
    parts = []
    for entry in ops.pending_actions:
        label = (
            f"{entry.subsystem}: {entry.count} · oldest {fmt_age_seconds(entry.oldest_age_seconds)}"
        )
        if entry.unreadable_count:
            label += f" ({entry.unreadable_count} unreadable)"
        parts.append(label)
    return escape("  ".join(parts) + "  — /<subsystem> approve|reject <id>")


def _blocked_scripts_label(ops: OperationsState) -> str:
    """Refused-shell-script count, newest age and names — never their contents."""
    names = ", ".join(ops.blocked_script_names)
    label = (
        f"{ops.blocked_script_count} "
        f"(newest {fmt_age_seconds(ops.newest_blocked_script_age_seconds)} ago)"
    )
    return escape(f"{label}: {names}") if names else label


def _recovery_section(recovery: DbRecoveryState, theme: Theme) -> list[RenderableType]:
    """What hermes-agent's repair code left beside ``state.db``.

    The ledger row is always present, including when no ledger exists: absence is
    the ambiguous case (a successful repair deletes the file), so it is stated in
    words rather than left for the operator to infer from a missing row.
    """
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Key", style=theme.ui_label)
    table.add_column("Value", style=theme.banner_text)
    table.add_row("Repair Ledger", _repair_ledger_label(recovery))
    if recovery.malformed_backup_count:
        table.add_row("Malformed Backups", _malformed_backup_label(recovery))
    if recovery.retired_wal_count:
        table.add_row("Retired WAL", _retired_wal_label(recovery))
    backups = recovery.pre_update_emergency_backup_count
    if backups:
        name = "backup" if backups == 1 else "backups"
        table.add_row(
            "Pre-Update Backups",
            f"{backups} retained emergency {name}",
        )
    abandoned = recovery.pre_update_emergency_abandoned_staging_count
    if abandoned:
        files = "file" if abandoned == 1 else "files"
        table.add_row(
            "Abandoned Pre-Update Staging",
            Text(f"{abandoned} {files} older than 2h", theme.ui_warn),
        )
    table.add_row("Lock Files", _lock_files_label(recovery))
    if recovery.malformed_backup_staging_count or recovery.retired_wal_staging_count:
        table.add_row("In Progress", _staging_label(recovery))
    if recovery.scan_truncated:
        table.add_row(
            "Scan",
            "truncated — counts above are a floor, not an inventory",
        )
    return [_heading("Database Recovery", theme), table, _note(_RECOVERY_NOTE_LINES, theme)]


def _repair_ledger_label(recovery: DbRecoveryState) -> str:
    """The attempt ledger, or the honest reading of its absence."""
    if not recovery.repair_ledger_present:
        return "none — no failed repair recorded"
    if recovery.repair_budget_exhausted:
        budget = f"budget exhausted (max {MAX_PERSISTENT_REPAIR_ATTEMPTS})"
    else:
        budget = f"budget {recovery.failed_attempts}/{MAX_PERSISTENT_REPAIR_ATTEMPTS}"
    last = fmt_age_seconds(recovery.last_attempt_age_seconds)
    return f"{recovery.failed_attempts} failed · {budget} · last {last} ago"


def _malformed_backup_label(recovery: DbRecoveryState) -> str:
    """Settled forensic copies only; staging is its own row."""
    return (
        f"{recovery.malformed_backup_count} · {_size_label(recovery.malformed_backup_bytes)} · "
        f"newest {fmt_age_seconds(recovery.newest_malformed_backup_age_seconds)} ago"
    )


def _retired_wal_label(recovery: DbRecoveryState) -> str:
    """Generation count plus the newest capture's own manifest metadata."""
    parts = [f"{recovery.retired_wal_count} generation(s)"]
    newest = recovery.newest_retired_wal
    if not newest.manifest_present:
        parts.append("newest has no readable manifest.json")
        return " · ".join(parts)
    age = fmt_age_seconds(newest.captured_at_age_seconds)
    parts.append(f"newest {newest.captured_at or '—'} ({age} ago)")
    parts.append(f"trigger={newest.trigger or '—'}")
    parts.append(f"wal {_size_label(newest.wal_bytes)}")
    parts.append(f"main {newest.main_mode or '—'}")
    return escape(" · ".join(parts))


def _lock_files_label(recovery: DbRecoveryState) -> str:
    """File presence, which is not the same as a held lock."""
    repair = "✓" if recovery.repair_lock_file_present else "✗"
    maintenance = "✓" if recovery.auto_maintenance_lock_file_present else "✗"
    fts = " · fts_rebuild ✓" if recovery.fts_rebuild_lock_present else ""
    return f"repair {repair} · auto-maintenance {maintenance}{fts} (file present, not held)"


def _staging_label(recovery: DbRecoveryState) -> str:
    """Mid-write artifacts, kept out of every settled count above."""
    return (
        f"{recovery.malformed_backup_staging_count} backup staging · "
        f"{recovery.retired_wal_staging_count} retired-wal partial"
    )


def _delegation_summary_line(ops: OperationsState) -> str:
    if not (
        ops.delegation_running_count
        or ops.delegation_failed_count
        or ops.delegation_undelivered_count
    ):
        return ""
    return (
        f"{ops.delegation_running_count} running · "
        f"{ops.delegation_failed_count} failed · "
        f"{ops.delegation_undelivered_count} undelivered"
    )


def _delegations_table(ops: OperationsState, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 1))
    table.add_column("ID", style=theme.ui_accent)
    table.add_column("State", style=theme.banner_text)
    table.add_column("Delivery", style=theme.banner_text)
    table.add_column("Owner", style=theme.banner_dim)
    table.add_column("Took", justify="right", style=theme.banner_dim)
    table.add_column("Goal", style=theme.banner_text)
    table.add_column("Result", style=theme.banner_dim)
    table.add_column("Procs", style=theme.banner_dim)
    for delegation in ops.delegations:
        delivery = escape(delegation.delivery_state) or "—"
        if delegation.delivery_attempts:
            delivery = f"{delivery} x{delegation.delivery_attempts}"
        table.add_row(
            escape(delegation.delegation_id) or "—",
            escape(delegation.state) or "—",
            delivery,
            _delegation_owner_label(delegation),
            fmt_age_seconds(delegation.duration_seconds),
            escape(delegation.goal) or "—",
            escape(delegation.error_excerpt) or escape(delegation.result_status) or "—",
            _delegation_procs_label(delegation),
        )
    if not ops.delegations:
        table.add_row("—", "—", "—", "—", "—", "—", "—", "—")
    return table


def _delegation_owner_label(delegation: DelegationInfo) -> str:
    identity = delegation.owner_identity
    if identity == WorkerIdentity.LEGACY:
        return "PID only"
    if identity == WorkerIdentity.LIVE or (
        identity == WorkerIdentity.NONE and delegation.owner_alive
    ):
        return "alive"
    if identity == WorkerIdentity.DEAD:
        return "gone"
    return identity.value or "—"


def _live_manifest_sections(ops: OperationsState, theme: Theme) -> list[RenderableType]:
    """One card per parsed manifest, newest first, capped by the collector."""
    parts: list[RenderableType] = []
    for manifest in ops.delegation_live_manifests:
        table = Table(box=None, show_header=False, padding=(0, 2))
        table.add_column("Key", style=theme.ui_label)
        table.add_column("Value", style=theme.banner_text)
        table.add_row("Delegation", escape(manifest.delegation_id) or "—")
        label = " / ".join(part for part in (manifest.provider, manifest.model) if part)
        table.add_row("Model", escape(label) or "—")
        table.add_row(
            "Tasks", f"{manifest.task_count} total · {manifest.running_task_count} running"
        )
        if manifest.started:
            table.add_row("Started", escape(manifest.started))
        if manifest.completed:
            table.add_row("Completed", escape(manifest.completed))
        table.add_row("Dispatched", fmt_age_seconds(manifest.dir_age_seconds))
        if manifest.tasks_truncated:
            table.add_row("Task List", _truncation_label(len(manifest.tasks), manifest.task_count))
        parts.append(table)
        parts.append(_live_tasks_text(manifest, theme))
    shown = len(ops.delegation_live_manifests)
    if shown < ops.delegation_live_manifest_count:
        parts.append(
            Text(
                "  "
                + _truncation_label(shown, ops.delegation_live_manifest_count)
                + " — newest first\n",
                style=theme.banner_dim,
            )
        )
    if ops.delegation_live_unparsed_count:
        # The count is presence-based while the cards need a readable manifest,
        # so the gap is named instead of left to look like silent truncation.
        noun = "manifest" if ops.delegation_live_unparsed_count == 1 else "manifests"
        parts.append(
            Text(
                f"  {ops.delegation_live_unparsed_count} {noun} counted but not shown: "
                "too large to read or unreadable\n",
                style=theme.ui_warn,
            )
        )
    return parts


def _live_tasks_text(manifest: DelegationLiveManifest, theme: Theme) -> Text:
    """Per-task status lines with the optional redacted log tail.

    Rich ``Text`` is literal — it never parses markup — so the strings are
    *sanitized* (ANSI and control codes stripped) rather than escaped:
    escaping here would render literal backslashes.
    """
    lines = Text()
    if not manifest.tasks:
        lines.append("  no task entries parsed\n", style=theme.banner_dim)
        return lines
    for task in manifest.tasks:
        # Text() never parses markup, so sanitize (strip ANSI/control codes)
        # rather than escape(): escaping here would show literal backslashes.
        status = sanitize_terminal_text(task.status) or "unknown"
        label = f"  task {task.index} · {status}"
        if task.exit_reason:
            label += f" · exit {sanitize_terminal_text(task.exit_reason)}"
        if task.goal:
            label += f" · {truncate_terminal_text(task.goal, 80, ellipsis='…')}"
        lines.append(label + "\n", style=theme.banner_text)
        for tail_line in task.log_tail:
            lines.append(f"    {sanitize_terminal_text(tail_line)}\n", style=theme.banner_dim)
    return lines


def _receipt_sections(receipts: ProcessReceiptsState, theme: Theme) -> list[RenderableType]:
    parts: list[RenderableType] = [_heading("Process Receipts", theme)]
    if receipts.receipts:
        parts.append(_receipts_table(receipts, theme))
        if receipts.receipts_truncated:
            parts.append(
                Text(
                    "  "
                    + _truncation_label(len(receipts.receipts), receipts.receipt_count)
                    + " — newest first\n",
                    style=theme.banner_dim,
                )
            )
    else:
        parts.append(
            Text(
                "  no receipts yet — background processes that finish while unwatched land here\n",
                style=theme.banner_dim,
            )
        )
    parts.append(_note(_RECEIPT_NOTE_LINES, theme))
    return parts


def _receipts_table(receipts: ProcessReceiptsState, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 1))
    table.add_column("Process", style=theme.ui_accent)
    table.add_column("Exit", justify="right", style=theme.banner_text)
    table.add_column("Reason", style=theme.banner_dim)
    table.add_column("Finished", style=theme.banner_dim)
    table.add_column("Command", style=theme.banner_text)
    table.add_column("Output Tail", style=theme.banner_dim)
    for receipt in receipts.receipts:
        table.add_row(
            escape(receipt.process_id) or "—",
            "—" if receipt.exit_code is None else str(receipt.exit_code),
            escape(receipt.completion_reason) or escape(receipt.termination_source) or "—",
            fmt_age_seconds(receipt.finished_age_seconds),
            escape(receipt.command) or "—",
            escape(_single_line(receipt.output_tail)) or "—",
        )
    return table


def _single_line(value: str) -> str:
    """Collapse a multi-line tail to one table cell, sanitizing before slicing."""
    cleaned = sanitize_terminal_text(value)
    collapsed = " ⏎ ".join(part for part in cleaned.splitlines() if part.strip())
    return collapsed[-120:] if len(collapsed) > 120 else collapsed


def _delegation_procs_label(delegation: DelegationInfo) -> str:
    """Background-process accounting for one delegation; only non-zero buckets
    render, so an old payload without the keys stays visually quiet."""
    parts = []
    if delegation.handed_off_count:
        parts.append(f"{delegation.handed_off_count} handed")
    if delegation.orphaned_count:
        parts.append(f"{delegation.orphaned_count} orphaned")
    if delegation.unread_completion_count:
        parts.append(f"{delegation.unread_completion_count} unread")
    return " · ".join(parts) if parts else "—"


# Compact labels for the counters worth a glance on the overview.
_LOG_HEALTH_COMPACT_LABELS = {
    "mcp_server_starts": "MCP starts",
    "gateway_errors": "gateway errors",
    "workspace_crashes": "workspace crashes",
}


def _log_health_compact(state: DashboardState) -> str:
    """One line of last-hour rates, only for counters with events in 24h."""
    parts = [
        f"{_LOG_HEALTH_COMPACT_LABELS[counter.key]} {counter.last_1h}/1h"
        for health in state.logs.health
        for counter in health.counters
        if counter.key in _LOG_HEALTH_COMPACT_LABELS and counter.last_24h
    ]
    return " · ".join(parts)


def _log_health_table(state: DashboardState, theme: Theme) -> Table:
    """Per-stream counters with the top repeated signatures (escaped)."""
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Key", style=theme.ui_label)
    table.add_column("Value", style=theme.banner_text)
    for health in state.logs.health:
        table.add_row(escape(health.path), escape(log_health_summary(health)))
        for top in health.top:
            count = f"{top.last_24h}/24h" + (f" (+{top.undated} undated)" if top.undated else "")
            row_text = Text()
            row_text.append(count, style=theme.banner_dim)
            row_text.append(f"  {sanitize_terminal_text(top.signature)}")
            table.add_row("", row_text)
    return table


def _disk_warnings(disk: DiskUsageState) -> list[str]:
    """Compact one-liners for the disk checks that ``hermes doctor`` warns on."""
    warnings: list[str] = []
    if disk.unrotated_oversize_count:
        plural = "s" if disk.unrotated_oversize_count != 1 else ""
        warnings.append(f"{disk.unrotated_oversize_count} unrotated log{plural} > 10 MiB")
    if disk.state_db_wal_verdict == "warn":
        warnings.append(f"WAL {_size_label(disk.state_db_wal_bytes)} (> 50 MB)")
    if disk.checkpoints_over_cap:
        warnings.append(f"checkpoints over {disk.checkpoints_cap_mb} MB cap")
    if disk.cache_hogs:
        warnings.append(f"{len(disk.cache_hogs)} cache dir(s) ≥ 1 GiB")
    return warnings


def _disk_has_readout(disk: DiskUsageState) -> bool:
    return bool(
        disk.log_files
        or disk.sessions_bytes
        or disk.checkpoints_bytes
        or disk.scratch_bytes
        or disk.pruned_cache_files
        or disk.pruned_cache_bytes
        or disk.spillover_cache_files
        or disk.spillover_cache_bytes
        or disk.plugin_data_bytes
        or disk.gguf_models_bytes
        or disk.gguf_models_truncated
        or disk.cache_hogs
        or disk.state_db_wal_bytes
        or disk.databases
    )


def _approx_size(size_bytes: int, truncated: bool) -> str:
    return f"≥{_size_label(size_bytes)}" if truncated else _size_label(size_bytes)


def _disk_table(ops: OperationsState, disk: DiskUsageState, theme: Theme) -> Table:
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Key", style=theme.ui_label)
    table.add_column("Value", style=theme.banner_text)
    logs = f"{_size_label(disk.logs_dir_bytes)} in {disk.log_file_count} files"
    if disk.unrotated_oversize_count:
        logs += f" · [{theme.ui_warn}]{disk.unrotated_oversize_count} unrotated > 10 MiB[/]"
    table.add_row("Logs (root)", logs)
    table.add_row("Sessions", _approx_size(disk.sessions_bytes, disk.sessions_truncated))
    checkpoints = (
        f"{_approx_size(disk.checkpoints_bytes, disk.checkpoints_truncated)} · "
        f"cap {disk.checkpoints_cap_mb} MB · "
        + ("enabled" if disk.checkpoints_enabled else "disabled")
    )
    if disk.checkpoints_over_cap:
        checkpoints += f" · [{theme.ui_warn}]⚠ at or above the cap[/]"
    table.add_row("Checkpoints", checkpoints)
    if ops.snapshot_count:
        table.add_row("State Snapshots", _size_label(ops.snapshot_total_bytes))
    table.add_row(
        "Scratch",
        f"{_approx_size(disk.scratch_bytes, disk.scratch_truncated)} (pruned after idle)",
    )
    if disk.pruned_cache_files or disk.pruned_cache_bytes:
        table.add_row(
            "Pruned Cache",
            f"{_approx_size(disk.pruned_cache_bytes, disk.pruned_cache_truncated)} "
            f"({disk.pruned_cache_files} file(s))",
        )
    if disk.spillover_cache_files or disk.spillover_cache_bytes:
        table.add_row(
            "Spillover Cache",
            f"{_approx_size(disk.spillover_cache_bytes, disk.spillover_cache_truncated)} "
            f"({disk.spillover_cache_files} file(s))",
        )
    if disk.plugin_data_bytes:
        table.add_row(
            "Plugin Data",
            _approx_size(disk.plugin_data_bytes, disk.plugin_data_truncated),
        )
    if disk.gguf_models_bytes or disk.gguf_models_truncated:
        table.add_row(
            "GGUF Models", _approx_size(disk.gguf_models_bytes, disk.gguf_models_truncated)
        )
    for hog in disk.cache_hogs:
        table.add_row(
            escape(f"cache/{hog.name}"),
            f"[{theme.ui_warn}]⚠ {_approx_size(hog.size_bytes, hog.size_truncated)} "
            "outside every pruner[/]",
        )
    wal = _size_label(disk.state_db_wal_bytes)
    if disk.state_db_wal_verdict == "warn":
        wal = f"[{theme.ui_warn}]⚠ {wal} (> 50 MB: missed checkpoints, or a live writer)[/]"
    elif disk.state_db_wal_verdict == "note":
        wal = f"{wal} (> 10 MB, normal for active sessions)"
    table.add_row("state.db WAL", wal)
    if disk.databases:
        table.add_row("Journal Modes", _journal_modes_label(disk.databases))
    if disk.pending_walks:
        table.add_row("", f"[{theme.banner_dim}]{disk.pending_walks} dir(s) still being sized[/]")
    return table


def _journal_modes_label(databases: list[DatabaseJournal]) -> str:
    parts = []
    for db in databases:
        mode = db.journal_mode or f"? ({db.error})"
        parts.append(f"{db.name}: {mode}")
    return escape(" · ".join(parts))


def _log_files_table(disk: DiskUsageState, theme: Theme) -> Table:
    table = Table(box=None, show_header=True, padding=(0, 1))
    table.add_column("Log", style=theme.ui_accent)
    table.add_column("Size", justify="right", style=theme.banner_text)
    table.add_column("Growth/h", justify="right", style=theme.banner_text)
    table.add_column("Rotation", style=theme.banner_dim)
    for entry in disk.log_files:
        growth = (
            "—"
            if entry.growth_bytes_per_hour is None or not math.isfinite(entry.growth_bytes_per_hour)
            else _size_label(max(0, int(entry.growth_bytes_per_hour)))
        )
        if entry.rotated_upstream:
            rotation = "rotated"
        elif entry.unrotated_oversize:
            rotation = f"[{theme.ui_warn}]⚠ unrotated[/]"
        else:
            rotation = "unrotated"
        table.add_row(escape(entry.name), _size_label(entry.size_bytes), growth, rotation)
    if disk.log_file_count > len(disk.log_files):
        table.caption = _truncation_label(len(disk.log_files), disk.log_file_count)
    return table


def _snapshots_table(ops: OperationsState, theme: Theme) -> Table:
    """Newest snapshots with the manifest's verdict; names and labels escaped."""
    table = Table(box=None, show_header=True, padding=(0, 1))
    table.add_column("Snapshot", style=theme.ui_accent)
    table.add_column("Kind", style=theme.banner_dim)
    table.add_column("Size", justify="right", style=theme.banner_text)
    table.add_column("Age", justify="right", style=theme.banner_dim)
    table.add_column("Label", style=theme.banner_text)
    table.add_column("Manifest", style=theme.banner_text)
    for snap in ops.snapshots:
        size = _size_label(snap.size_bytes) + ("+" if snap.size_truncated else "")
        table.add_row(
            escape(snap.name),
            snap.kind,
            size,
            fmt_age_seconds(snap.age_seconds),
            escape(snap.label) or "—",
            _snapshot_manifest_label(snap, theme),
        )
    return table


def _snapshot_manifest_label(snap: StateSnapshotSummary, theme: Theme) -> Text:
    if snap.kind == "file":
        return Text("loose db (no manifest)")
    if not snap.manifest_present:
        return Text("no manifest", style=theme.banner_dim)
    label = Text(f"{snap.file_count} files")
    if snap.failed_dbs:
        names = ", ".join(sanitize_terminal_text(name) for name in snap.failed_dbs)
        label.append(" · ")
        label.append(f"⚠ failed DBs: {names}", style=theme.ui_warn)
    if snap.oversized_skipped:
        names = ", ".join(sanitize_terminal_text(name) for name in snap.oversized_skipped)
        label.append(" · ")
        label.append(f"oversized skipped: {names}", style=theme.ui_warn)
    return label


def _state_db_table(ops: OperationsState, theme: Theme) -> Table:
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column("Key", style=theme.ui_label)
    table.add_column("Value", style=theme.banner_text)
    table.add_row("Schema Version", str(ops.state_db_schema_version))
    table.add_row(
        "Size",
        f"{_size_label(ops.state_db_size_bytes)} db · "
        f"{_size_label(ops.state_db_wal_size_bytes)} wal",
    )
    table.add_row("Last Auto Prune", fmt_age_seconds(ops.last_auto_prune_age_seconds))
    table.add_row("Last Auto Archive", fmt_age_seconds(ops.last_auto_archive_age_seconds))
    table.add_row("File Generation", escape(ops.state_db_file_generation) or "—")
    table.add_row("FTS Storage", escape(ops.state_db_fts_storage_version) or "—")
    return table


def _model_caches_table(ops: OperationsState, theme: Theme, *, now: float) -> Table:
    cache_table = Table(box=None, show_header=True, padding=(0, 1))
    cache_table.add_column("File", style=theme.ui_accent)
    cache_table.add_column("Providers", justify="right", style=theme.banner_text)
    cache_table.add_column("Models", justify="right", style=theme.banner_text)
    cache_table.add_column("Size", justify="right", style=theme.banner_dim)
    cache_table.add_column("Age", style=theme.banner_dim)
    for cache in ops.model_caches:
        cache_table.add_row(
            escape(cache.name),
            str(cache.provider_count),
            str(cache.model_count),
            _size_label(cache.size_bytes),
            _age_label(cache.mtime, now),
        )
    return cache_table


def _pr_monitors_table(ops: OperationsState, theme: Theme) -> Table:
    pr_table = Table(box=None, show_header=True, padding=(0, 1))
    pr_table.add_column("File", style=theme.ui_accent)
    pr_table.add_column("Repo", style=theme.banner_text)
    pr_table.add_column("Checked", style=theme.banner_dim)
    pr_table.add_column("Monitored", justify="right", style=theme.banner_text)
    pr_table.add_column("Tracked", justify="right", style=theme.banner_text)
    pr_table.add_column("Author", justify="right", style=theme.banner_text)
    # The PR-keyed cron/state shape is the only one carrying per-PR review
    # state, so the two columns only widen the table when it is in play.
    show_review = any(m.open_count or m.conflicting_count for m in ops.pr_monitors)
    if show_review:
        pr_table.add_column("Open", justify="right", style=theme.ui_accent)
        pr_table.add_column("Conflict", justify="right", style=theme.ui_warn)
    for monitor in ops.pr_monitors:
        review = [str(monitor.open_count), str(monitor.conflicting_count)] if show_review else []
        pr_table.add_row(
            escape(monitor.filename),
            escape(monitor.repo) if monitor.repo else "—",
            escape(monitor.checked_at) if monitor.checked_at else "—",
            str(monitor.monitored_count),
            str(monitor.tracked_count),
            str(monitor.author_pr_count),
            *review,
        )
    return pr_table


def _verification_sections(ops: OperationsState, theme: Theme) -> list[RenderableType]:
    sections: list[RenderableType] = [_heading("Verification Evidence", theme)]
    if ops.verification_latest_events:
        sections.append(_verification_events_table(ops, theme))
    else:
        sections.append(Text("  No verification events recorded\n", style=theme.banner_dim))
    if ops.verification_roots:
        sections.append(_verification_roots_table(ops, theme))
    return sections


def _verification_events_table(ops: OperationsState, theme: Theme) -> Table:
    event_table = Table(box=None, show_header=True, padding=(0, 1))
    event_table.add_column("Status", style=theme.banner_text)
    event_table.add_column("Kind", style=theme.ui_accent)
    event_table.add_column("Scope", style=theme.banner_dim)
    event_table.add_column("Command", style=theme.banner_text)
    event_table.add_column("Exit", justify="right", style=theme.banner_dim)
    event_table.add_column("Summary", style=theme.banner_dim)
    for event in ops.verification_latest_events:
        command = event.canonical_command or event.command
        event_table.add_row(
            escape(event.status or "unknown"),
            escape(event.kind or "—"),
            escape(event.scope or "—"),
            escape(command) if command else "—",
            str(event.exit_code),
            escape(_first_line(event.output_summary)) if event.output_summary.strip() else "—",
        )
    return event_table


# A verification summary is the tool's captured output; the table shows its
# first non-empty line, capped, so one noisy run cannot fill the detail view.
_SUMMARY_CELL_CHARS = 120


def _first_line(text: str) -> str:
    cleaned = sanitize_terminal_text(text)
    line = next((part.strip() for part in cleaned.splitlines() if part.strip()), "")
    if len(line) > _SUMMARY_CELL_CHARS:
        return line[: _SUMMARY_CELL_CHARS - 1] + "…"
    return line


def _verification_roots_table(ops: OperationsState, theme: Theme) -> Table:
    root_table = Table(box=None, show_header=True, padding=(0, 1))
    root_table.add_column("Root", style=theme.ui_accent)
    root_table.add_column("Session", style=theme.banner_text)
    root_table.add_column("Last Edit", style=theme.banner_dim)
    root_table.add_column("Pending", justify="right", style=theme.banner_text)
    for root in ops.verification_roots:
        root_table.add_row(
            escape(root.root) if root.root else "—",
            escape(root.session_id) if root.session_id else "—",
            escape(root.last_edit_at) if root.last_edit_at else "—",
            f"{root.changed_path_count} changed",
        )
    return root_table


def _goals_table(ops: OperationsState, theme: Theme) -> Table:
    goal_table = Table(box=None, show_header=True, padding=(0, 1))
    goal_table.add_column("Session", style=theme.ui_accent)
    goal_table.add_column("Status", style=theme.banner_text)
    goal_table.add_column("Turns", style=theme.banner_dim)
    goal_table.add_column("Contract", style=theme.banner_text)
    goal_table.add_column("Waiting", style=theme.banner_dim)
    goal_table.add_column("Goal", style=theme.banner_text)
    for goal in ops.goals:
        waiting = _goal_waiting_label(goal.waiting_on_pid, goal.waiting_on_session)
        if goal.waiting_reason:
            waiting = f"{waiting} {goal.waiting_reason}".strip()
        goal_label = goal.goal
        if goal.subgoal_count:
            goal_label = (
                f"{goal_label} ({goal.subgoal_count} subgoals)"
                if goal_label
                else f"{goal.subgoal_count} subgoals"
            )
        goal_table.add_row(
            escape(goal.session_id),
            escape(goal.status),
            f"{goal.turns_used}/{goal.max_turns}" if goal.max_turns else str(goal.turns_used),
            "contract" if goal.has_contract else "—",
            escape(waiting) if waiting else "—",
            escape(goal_label),
        )
    return goal_table


def _moa_table(ops: OperationsState, theme: Theme, *, now: float) -> Table:
    moa_table = Table(box=None, show_header=False, padding=(0, 2))
    moa_table.add_column("Key", style=theme.ui_label)
    moa_table.add_column("Value", style=theme.banner_text)
    moa_table.add_row("Files", str(ops.moa_trace_count))
    moa_table.add_row("Size", _size_label(ops.moa_trace_size_bytes))
    moa_table.add_row(
        "Newest Session",
        escape(ops.moa_trace_newest_session_id) if ops.moa_trace_newest_session_id else "—",
    )
    moa_table.add_row("Newest Age", _age_label(ops.moa_trace_newest_mtime, now))
    if ops.moa_trace_latest_record_summary:
        moa_table.add_row("Latest Record", escape(ops.moa_trace_latest_record_summary))
    if ops.moa_trace_latest_record_keys:
        moa_table.add_row("Latest Keys", escape(", ".join(ops.moa_trace_latest_record_keys)))
    return moa_table


def _projects_sections(ops: OperationsState, theme: Theme) -> list[RenderableType]:
    sections: list[RenderableType] = [
        _heading("Projects", theme),
        _projects_table(ops, theme),
    ]
    if ops.discovered_repos:
        sections.append(_heading("Newest Discovered Repos", theme))
        sections.append(_discovered_repos_table(ops, theme))
    return sections


def _projects_table(ops: OperationsState, theme: Theme) -> Table:
    project_table = Table(box=None, show_header=True, padding=(0, 1))
    project_table.add_column("Slug", style=theme.ui_accent)
    project_table.add_column("Name", style=theme.banner_text)
    project_table.add_column("Board", style=theme.ui_label)
    project_table.add_column("Path", style=theme.banner_dim)
    project_table.add_column("Verify", style=theme.banner_text)
    project_table.add_column("Kanban", style=theme.banner_text)
    project_table.add_column("State", style=theme.banner_text)
    for project in ops.projects:
        project_table.add_row(
            escape(project.slug) if project.slug else "—",
            escape(project.name) if project.name else "—",
            escape(project.board_slug) if project.board_slug else "—",
            escape(project.primary_path) if project.primary_path else "—",
            f"{project.verification_root_count} verified roots"
            if project.verification_root_count
            else "—",
            "board present" if project.kanban_board_present else "—",
            "archived" if project.archived else "active",
        )
    if not ops.projects:
        project_table.add_row("—", "—", "—", "—", "—", "—", "—")
    return project_table


def _discovered_repos_table(ops: OperationsState, theme: Theme) -> Table:
    repo_table = Table(box=None, show_header=True, padding=(0, 1))
    repo_table.add_column("Root", style=theme.ui_accent)
    repo_table.add_column("Label", style=theme.banner_text)
    repo_table.add_column("Last Seen", style=theme.banner_dim)
    for repo in ops.discovered_repos:
        repo_table.add_row(
            escape(repo.root) if repo.root else "—",
            escape(repo.label) if repo.label else "—",
            escape(repo.last_seen) if repo.last_seen else "—",
        )
    return repo_table


def _size_label(size_bytes: int) -> str:
    """Binary-unit size label matching the collector's binary MiB/GiB thresholds."""
    return fmt_bytes(size_bytes)


def _age_label(timestamp: float | None, now: float) -> str:
    if timestamp is None or not math.isfinite(timestamp) or timestamp <= 0:
        return "—"
    return fmt_age_seconds(now - timestamp)


def _goal_waiting_label(waiting_on_pid: int, waiting_on_session: str) -> str:
    if waiting_on_pid:
        return f"pid {waiting_on_pid}"
    if waiting_on_session:
        return f"session {waiting_on_session}"
    return ""
