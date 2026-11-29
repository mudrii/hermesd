from __future__ import annotations

import io

import pytest
from rich.console import Console

from hermesd.models import (
    ActiveSurface,
    ApiRunReservation,
    ApiRunReservationsState,
    BackgroundProcessInfo,
    CacheDirUsage,
    ChannelDirectoryState,
    ChannelPlatformInfo,
    CheckpointInfo,
    ConfigBackupGroup,
    ConfigBackupKind,
    ConfigSourceStamp,
    ConfigSummary,
    ConversationGeneration,
    CredentialPoolEntry,
    CronBotChatReceipt,
    CronBotChatState,
    CronDeliveryFailure,
    CronDeliveryQueueState,
    CronExecution,
    CronExecutionsState,
    CronIncident,
    CronJob,
    CronJobExecutionStats,
    CronJobUsage,
    CronModelSource,
    CronRecoveryLedger,
    CronRecoveryState,
    CronState,
    CronUsageState,
    CuratorLedgerAction,
    CuratorRun,
    DailyUsage,
    DashboardState,
    DatabaseJournal,
    DbRecoveryState,
    DeadTargetSummary,
    DelegationInfo,
    DelegationLiveManifest,
    DelegationLiveTask,
    DeliveryObligationSummary,
    DesktopPluginInfo,
    DiscoveredRepoSummary,
    DiskUsageState,
    DuplicatePlatformCredential,
    FleetRelayState,
    ForensicFile,
    GatewayBackendGroup,
    GatewayConnectionSummary,
    GatewayHygieneState,
    GatewayRouteState,
    GatewayState,
    GoalSummary,
    HealthSummary,
    HookInfo,
    HostedRoomState,
    HostedRoomSummary,
    IntegrationsState,
    KanbanBoardSummary,
    KanbanNotifySubSummary,
    KanbanRunSummary,
    KanbanState,
    KanbanTaskLink,
    KanbanTaskSummary,
    LocalRuntimePresetDecision,
    LocalRuntimeState,
    LogFileUsage,
    LogHealthCounter,
    LogLine,
    LogSignatureCount,
    LogState,
    LogStream,
    LogStreamHealth,
    MCPCacheEntry,
    MCPCacheEntryState,
    MCPSchemaCache,
    MCPServerInfo,
    MemoryOverview,
    MigrationProfileRecord,
    MigrationState,
    ModelCacheSummary,
    ModelCooldown,
    ModelUsage,
    OperationsState,
    PairingPlatformSummary,
    PendingActionSubsystem,
    PlatformStatus,
    PluginInfo,
    PRMonitorSummary,
    ProcessReceipt,
    ProcessReceiptsState,
    ProfileRouteSummary,
    ProfilesState,
    ProfileSummary,
    ProjectSummary,
    PromptCacheRouteEntry,
    PromptCacheRoutesState,
    ProviderInfo,
    RateLimitHold,
    RepoActivity,
    RetiredWalGeneration,
    RuntimeStatus,
    ServeRestartObligation,
    SessionCoordinationState,
    SessionInfo,
    SessionLease,
    SkillCurationWindow,
    SkillInfo,
    SkillsMemory,
    SkillsPromptSnapshot,
    StateSnapshotSummary,
    TerminalBreadcrumb,
    TerminalSessionReadout,
    TokenAnalytics,
    TokenBreakdown,
    TokenWindowSummary,
    ToolGatewayRoute,
    ToolsetAvailability,
    ToolStats,
    TopSession,
    UpdateReceiptSummary,
    UsageAnalytics,
    VerificationEventSummary,
    VerificationRootSummary,
)
from hermesd.panels import PANEL_NAMES, render_panel
from hermesd.theme import Theme
from tests.conftest import render_to_str

# A bare closing tag (raises rich.markup.MarkupError at render time, which
# crashes the TUI render loop) plus an unbalanced bracket pair (silently
# stripped by Rich's markup parser). The closer is placed first so it has
# nothing to close — the genuine crash trigger. Untrusted ~/.hermes free-text
# must survive both: render without raising and keep the literal text.
PAIR = "[xy]"
CLOSER = "[/]"
INJECT = f"{CLOSER} desc {PAIR} tag"


def _state_for(panel_num: int) -> DashboardState:
    """Build a DashboardState whose free-text fields for the panel carry INJECT."""
    if panel_num == 1:  # Gateway & Platforms
        return DashboardState(
            gateway=GatewayState(
                pid=1,
                running=True,
                hermes_version=INJECT,
                drain_active=True,
                drain_principal=INJECT,
                drain_requested_at=INJECT,
                code_sha=INJECT,
                code_version=INJECT,
                config_fingerprint=INJECT,
                config_generation_short=INJECT,
                config_sources=[ConfigSourceStamp(name=INJECT, path=INJECT, exists=True)],
                session_store_status=INJECT,
                exit_reason=INJECT,
                lifecycle_phase=INJECT,
                last_exit_reason=INJECT,
                last_update_outcome=INJECT,
                last_update_from_version=INJECT,
                last_update_to_version=INJECT,
                last_update_failed_step=INJECT,
                exit_diag_last_tag=INJECT,
                forensic_files=[ForensicFile(name=INJECT, size_bytes=1, age_seconds=1.0)],
                served_profiles=[INJECT],
                dead_target_count=1,
                dead_targets=[DeadTargetSummary(platform=INJECT, reason=INJECT)],
                serve_restart_pending_count=1,
                serve_restart_pending=[ServeRestartObligation(kind=INJECT, profile=INJECT)],
                update_failures=[UpdateReceiptSummary(outcome=INJECT, failed_step=INJECT)],
                gateway_backend_groups=[GatewayBackendGroup(profile=INJECT, host=INJECT)],
                pending_deliveries=[
                    DeliveryObligationSummary(platform=INJECT, state=INJECT, last_error=INJECT)
                ],
                platforms=[
                    PlatformStatus(
                        name=INJECT,
                        state="connected",
                        updated_at=INJECT,
                        error_code=INJECT,
                        error_message=INJECT,
                    )
                ],
            ),
            migration=MigrationState(
                manifest_present=True,
                manifest_parsed=True,
                manifest_schema_valid=True,
                migrated_at=INJECT,
                secondaries=[
                    MigrationProfileRecord(profile=INJECT, home=INJECT, service_kind=INJECT)
                ],
            ),
            channels=ChannelDirectoryState(
                platform_count=1,
                platforms=[
                    ChannelPlatformInfo(
                        name=INJECT,
                        entry_count=1,
                        states=[INJECT],
                        connected=True,
                        capabilities=[INJECT],
                        family_label=INJECT,
                        missing_from_directory=True,
                    )
                ],
                alias_count=1,
                stale_alias_count=1,
            ),
        )
    if panel_num == 2:  # Sessions
        return DashboardState(
            sessions=[
                SessionInfo(
                    session_id="sess_injection_001",
                    source=INJECT,
                    model=INJECT,
                    parent_session_id="parent_injection_001",
                    billing_provider=INJECT,
                    cost_status=INJECT,
                    pricing_version=INJECT,
                    cwd=INJECT,
                    handoff_state=INJECT,
                    handoff_platform=INJECT,
                    handoff_error=INJECT,
                    title=INJECT,
                    api_call_count=3,
                    archived=True,
                    rewind_count=1,
                    message_count=5,
                    is_active=True,
                    profile_name=INJECT,
                    chat_type=INJECT,
                    display_name=INJECT,
                    title_source=INJECT,
                    git_branch=INJECT,
                    last_activity_description=INJECT,
                    compression_failure_error=INJECT,
                    cost_source=INJECT,
                    end_reason=INJECT,
                    billing_base_url=INJECT,
                    billing_mode=INJECT,
                    pinned=True,
                )
            ],
            active_surface_count=1,
            active_surfaces=[
                ActiveSurface(
                    session_id="sess_injection_001",
                    surface=INJECT,
                    pid=42,
                    alive=True,
                    lease_id=INJECT,
                    started_at_age_seconds=60.0,
                    updated_at_age_seconds=10.0,
                    track_liveness=True,
                )
            ],
            session_coordination=SessionCoordinationState(
                leases=[
                    SessionLease(
                        key=INJECT,
                        holder=INJECT,
                        pid=42,
                        held_seconds=60.0,
                        expires_in_seconds=60.0,
                    )
                ],
                hygiene=[
                    GatewayHygieneState(
                        session_key=INJECT,
                        failure_streak=4,
                        suspended=True,
                        compression_failure_error=INJECT,
                    )
                ],
                routes=[
                    GatewayRouteState(
                        session_key=INJECT,
                        session_id=INJECT,
                        platform=INJECT,
                        chat_type=INJECT,
                        display_name=INJECT,
                        resume_reason=INJECT,
                        auto_reset_reason=INJECT,
                        suspended=True,
                        resume_pending=True,
                        was_auto_reset=True,
                    )
                ],
                generations=[
                    ConversationGeneration(conversation_id=INJECT, generation=2, age_seconds=10.0)
                ],
                generation_total=1,
            ),
            terminal_sessions=TerminalSessionReadout(
                sessions=[
                    TerminalBreadcrumb(
                        terminal=INJECT, session_id=INJECT, cwd=INJECT, age_seconds=60.0
                    )
                ],
                count=1,
            ),
        )
    if panel_num == 3:  # Tokens / Cost
        return DashboardState(
            sessions=[SessionInfo(session_id="sess_injection_tok", source=INJECT, model=INJECT)],
            token_analytics=TokenAnalytics(
                windows=[TokenWindowSummary(label=INJECT, session_count=1, input_tokens=100)],
                by_model=[TokenBreakdown(label=INJECT, session_count=1)],
                by_provider=[TokenBreakdown(label=INJECT, session_count=1)],
                usage_source="session_model_usage",
                model_usage_all=[
                    ModelUsage(model=INJECT, provider=INJECT, task=INJECT, api_calls=2),
                    ModelUsage(model=INJECT, provider=INJECT, api_calls=3),
                ],
                cost_status_counts={INJECT: 1},
                model_usage_24h=[
                    ModelUsage(model=INJECT, provider=INJECT, task=INJECT, api_calls=1)
                ],
                model_usage_7d=[
                    ModelUsage(model=INJECT, provider=INJECT, task=INJECT, api_calls=2)
                ],
            ),
            usage_analytics=UsageAnalytics(
                top_sessions_7d=[
                    TopSession(
                        session_id=INJECT,
                        title=INJECT,
                        source=INJECT,
                        model=INJECT,
                        input_tokens=100,
                    )
                ],
                repos=[RepoActivity(repo_root=INJECT, sessions_7d=1, sessions_30d=1)],
                daily=[DailyUsage(day=INJECT, sessions=1, input_tokens=100)],
            ),
        )
    if panel_num == 4:  # Tools
        return DashboardState(
            tool_stats=[ToolStats(name=INJECT, call_count=2)],
            total_tool_calls=2,
            available_tools=1,
            available_tool_names=[INJECT],
            toolset_availability=ToolsetAvailability(
                enabled_toolsets=[INJECT],
                unavailable_toolsets=[INJECT],
                lazy_tool_count=1,
                disabled_tool_count=1,
            ),
            background_processes=[BackgroundProcessInfo(session_id=INJECT, command=INJECT, pid=42)],
            checkpoints=[
                CheckpointInfo(
                    repo_id=INJECT,
                    workdir_name=INJECT,
                    commit_count=1,
                    last_reason=INJECT,
                )
            ],
        )
    if panel_num == 5:  # Config
        return DashboardState(
            config=ConfigSummary(
                model=INJECT,
                provider=INJECT,
                personality=INJECT,
                provider_routing_summary=INJECT,
                smart_model_routing_cheap_model=INJECT,
                fallback_model_label=INJECT,
                memory_provider=INJECT,
                toolsets=[INJECT],
                tool_gateway_domain=INJECT,
                tool_gateway_scheme=INJECT,
                firecrawl_gateway_url=INJECT,
                tool_gateway_routes=[ToolGatewayRoute(tool=INJECT, mode="gateway")],
                code_execution_mode=INJECT,
                moa_active_preset=INJECT,
                moa_preset_count=1,
                moa_aggregator_label=INJECT,
                mcp_server_count=1,
                mcp_server_names=[INJECT],
                updates_pre_update_backup=INJECT,
                updates_check=True,
                updates_backup_keep=5,
                logging_level=INJECT,
                plugin_enabled_count=1,
                plugin_disabled_count=1,
                goals_max_turns=3,
                delegation_max_concurrent_children=2,
                delegation_max_spawn_depth=2,
                delegation_orchestrator_enabled=True,
                tool_loop_warnings_enabled=True,
                tool_loop_hard_stop_enabled=True,
                max_live_sessions=4,
                streaming_enabled=True,
                network_proxy_configured=True,
                config_backups_present=True,
                config_backup_groups=[
                    ConfigBackupGroup(
                        kind=ConfigBackupKind.GOOD,
                        reason=INJECT,
                        count=1,
                        newest_stamp=INJECT,
                    )
                ],
                auxiliary_slots=[INJECT],
            ),
        )
    if panel_num == 6:  # Cron
        return DashboardState(
            cron=CronState(
                job_count=1,
                provider=INJECT,
                jobs=[
                    CronJob(
                        job_id="job_injection",
                        name=INJECT,
                        schedule_display=INJECT,
                        state="scheduled",
                        deliver=INJECT,
                        delivery_target_label=INJECT,
                        latest_output_excerpt=INJECT,
                        latest_output_path=INJECT,
                        last_status="error",
                        last_error=INJECT,
                        next_run_at="2026-06-14T00:00:00Z",
                        paused=True,
                        paused_reason=INJECT,
                        last_delivery_error=INJECT,
                        dispatch_kind=INJECT,
                        pending_slot_scheduled_at=INJECT,
                        last_fire_error=INJECT,
                        provider=INJECT,
                        effective_model=INJECT,
                        model_source=CronModelSource.PINNED,
                    )
                ],
            ),
            cron_executions=CronExecutionsState(
                db_present=True,
                job_stats=[
                    CronJobExecutionStats(
                        job_id="job_injection",
                        completed_24h=1,
                        failed_24h=1,
                        last_status=INJECT,
                        last_error_excerpt=INJECT,
                    )
                ],
                recent=[
                    CronExecution(
                        execution_id=INJECT,
                        job_id="job_injection",
                        job_name=INJECT,
                        status=INJECT,
                        error_excerpt=INJECT,
                    )
                ],
                open_incident_count=1,
                unacked_incident_count=1,
                open_incidents=[
                    CronIncident(
                        incident_id=INJECT,
                        job_id="job_injection",
                        job_name=INJECT,
                        state=INJECT,
                        failure_type=INJECT,
                        error_excerpt=INJECT,
                    )
                ],
                recent_failures=[
                    CronExecution(job_name=INJECT, status="failed", error_excerpt=INJECT)
                ],
            ),
            cron_usage=CronUsageState(
                present=True,
                jobs=[
                    CronJobUsage(
                        job_id=INJECT,
                        job_name=INJECT,
                        fires_7d=1,
                        last_fire_age_seconds=1.0,
                        last_model=INJECT,
                        last_error_excerpt=INJECT,
                    )
                ],
            ),
            cron_deliveries=CronDeliveryQueueState(
                db_present=True,
                status_counts={INJECT: 1},
                recent_failures=[
                    CronDeliveryFailure(execution_id=INJECT, status=INJECT, error_excerpt=INJECT)
                ],
            ),
            cron_bot_chat=CronBotChatState(
                present=True,
                status_counts={INJECT: 1},
                attention=[
                    CronBotChatReceipt(
                        receipt_id=INJECT, job_name=INJECT, status=INJECT, error_excerpt=INJECT
                    )
                ],
            ),
            cron_recovery=CronRecoveryState(
                ledgers=[
                    CronRecoveryLedger(
                        label="stale-error re-arm",
                        count_24h=1,
                        newest_age_seconds=1.0,
                        newest_job_name=INJECT,
                        newest_detail=INJECT,
                    )
                ]
            ),
        )
    if panel_num == 7:  # Skills / Integrations
        return DashboardState(
            skills_memory=SkillsMemory(
                skill_count=1,
                skill_categories=1,
                providers=[ProviderInfo(name=INJECT, is_active=True)],
                credential_pools=[
                    CredentialPoolEntry(
                        name=INJECT,
                        label=INJECT,
                        auth_type=INJECT,
                        source=INJECT,
                        last_status=INJECT,
                        model_cooldowns=[ModelCooldown(model=INJECT, remaining_seconds=60)],
                        expires_at=INJECT,
                        last_refresh=INJECT,
                    )
                ],
                hooks=[HookInfo(name=INJECT, description=INJECT, events=[INJECT])],
                plugins=[
                    PluginInfo(
                        name=INJECT,
                        version=INJECT,
                        description=INJECT,
                        activation_reason=INJECT,
                        kind=INJECT,
                        manifest_key=INJECT,
                        manifest_file=INJECT,
                        manifest_shadowed=[INJECT],
                        requires_hermes=INJECT,
                        declared_capabilities=[INJECT],
                        declared_capability_count=1,
                        installed_revision=INJECT,
                        pinned_revision=INJECT,
                        install_source=INJECT,
                        catalog_name=INJECT,
                        catalog_repo=INJECT,
                        catalog_sha=INJECT,
                        catalog_tier=INJECT,
                        catalog_installed_at=INJECT,
                    )
                ],
                mcp_servers=[
                    MCPServerInfo(name=INJECT, transport=INJECT, target=INJECT, tool_filter=INJECT)
                ],
                desktop_plugins=[DesktopPluginInfo(name=INJECT)],
                skills=[SkillInfo(name=INJECT, category="dev", description=INJECT)],
            ),
            config=ConfigSummary(
                mcp_server_count=2,
                mcp_server_names=[INJECT, "cached-server"],
                profile_routes=[
                    ProfileRouteSummary(
                        name=INJECT, platform=INJECT, profile=INJECT, bot_profile=INJECT
                    )
                ],
            ),
            mcp_cache=MCPSchemaCache(
                mcp_cache_present=True,
                mcp_cached_server_count=1,
                mcp_cached_server_names=["cached-server"],
                mcp_schema_cache_age_seconds=60.0,
                mcp_unassessable_entry_count=1,
                mcp_entries=[
                    MCPCacheEntry(
                        name=INJECT,
                        state=MCPCacheEntryState.UNASSESSABLE,
                        reason=INJECT,
                        fingerprint=INJECT,
                    )
                ],
            ),
            skills_prompt=SkillsPromptSnapshot(
                prompted_skill_count=1,
                prompt_snapshot_age_seconds=120.0,
            ),
            integrations=IntegrationsState(
                pairing_platforms=[PairingPlatformSummary(platform=INJECT, pending_count=1)],
                webhook_subscriptions_present=True,
                webhook_route_names=[INJECT],
                shared_metrics_present=True,
                shared_metrics_outbox_by_state={INJECT: 1},
                shared_metrics_consent_marks={INJECT: INJECT},
                rate_limit_holds=[RateLimitHold(name=INJECT, remaining_seconds=60)],
            ),
        )
    if panel_num == 8:  # Logs
        line = LogLine(
            timestamp="2026-06-14 00:00:00",
            component=INJECT,
            level="ERROR",
            session_id=INJECT,
            message=INJECT,
        )
        return DashboardState(
            logs=LogState(
                agent_lines=[line],
                streams=[
                    LogStream(name="agent", path=INJECT, lines=[line]),
                    LogStream(name=INJECT, path=INJECT, lines=[line]),
                ],
                health=[
                    LogStreamHealth(
                        stream="agent",
                        path=INJECT,
                        counters=[LogHealthCounter(key="err", label=INJECT, last_1h=1, last_24h=1)],
                        top=[LogSignatureCount(signature=INJECT, last_24h=1)],
                    )
                ],
            )
        )
    if panel_num == 9:  # Profiles
        return DashboardState(
            profile_mode_label=INJECT,
            profiles=ProfilesState(
                profile_count=1,
                profiles=[ProfileSummary(name=INJECT, session_count=1, soul_excerpt=INJECT)],
                duplicate_platform_credentials=[
                    DuplicatePlatformCredential(key=INJECT, platform=INJECT, profiles=[INJECT])
                ],
            ),
        )
    if panel_num == 10:  # Memory
        return DashboardState(
            memory=MemoryOverview(
                provider=INJECT,
                memory_file_count=1,
                soul_size_bytes=128,
                soul_excerpt=INJECT,
                memory_files=[INJECT],
            ),
        )
    if panel_num == 11:  # Kanban
        task = KanbanTaskSummary(
            task_id=INJECT,
            title=INJECT,
            assignee=INJECT,
            status="in_progress",
            worker_pid=42,
            consecutive_failures=2,
            last_failure_error=INJECT,
            branch_name=INJECT,
            workspace_path=INJECT,
            goal_mode=INJECT,
            current_step_key=INJECT,
            completion_contract=INJECT,
        )
        return DashboardState(
            kanban=KanbanState(
                db_present=True,
                task_count=1,
                run_count=1,
                current_board=INJECT,
                boards=[
                    KanbanBoardSummary(
                        slug=INJECT,
                        current=True,
                        task_count=1,
                        block_kind_counts={INJECT: 1},
                    )
                ],
                status_counts={INJECT: 1},
                notify_sub_count=1,
                notify_platform_counts={INJECT: 1},
                notify_backlog_total=1,
                notify_max_backlog=1,
                notify_backlog_subs=[
                    KanbanNotifySubSummary(
                        task_id=INJECT,
                        platform=INJECT,
                        notifier_profile=INJECT,
                        delivery_mode=INJECT,
                        last_event_id=1,
                        max_event_id=2,
                        backlog=1,
                    )
                ],
                notify_orphan_profile_count=1,
                notify_orphan_profiles=[INJECT],
                active_tasks=[task],
                problem_tasks=[task],
                task_links=[KanbanTaskLink(parent_id=INJECT, child_id=INJECT)],
                recent_runs=[
                    KanbanRunSummary(
                        run_id=1,
                        task_id=INJECT,
                        profile=INJECT,
                        status=INJECT,
                        outcome=INJECT,
                        error=INJECT,
                    )
                ],
            ),
        )
    if panel_num == 12:  # Operations
        return DashboardState(
            operations=OperationsState(
                dashboard_process_count=1,
                desktop_build_stamp=INJECT,
                model_caches=[ModelCacheSummary(name=INJECT, provider_count=1, model_count=1)],
                pr_monitors=[
                    PRMonitorSummary(
                        filename=INJECT,
                        repo=INJECT,
                        checked_at=INJECT,
                        monitored_count=1,
                        tracked_count=1,
                        author_pr_count=1,
                        open_count=1,
                        conflicting_count=1,
                    )
                ],
                delegation_count=1,
                delegation_running_count=1,
                delegations=[
                    DelegationInfo(
                        delegation_id=INJECT,
                        origin_session=INJECT,
                        state=INJECT,
                        delivery_state=INJECT,
                        goal=INJECT,
                        result_status=INJECT,
                        error_excerpt=INJECT,
                    )
                ],
                state_db_schema_version=6,
                state_db_file_generation=INJECT,
                state_db_fts_storage_version=INJECT,
                web_ui_build_hash=INJECT,
                blocked_script_count=1,
                blocked_script_names=[INJECT],
                verification_db_present=True,
                verification_latest_events=[
                    VerificationEventSummary(
                        command=INJECT,
                        canonical_command=INJECT,
                        kind=INJECT,
                        scope=INJECT,
                        status=INJECT,
                        output_summary=INJECT,
                    )
                ],
                verification_roots=[
                    VerificationRootSummary(
                        session_id=INJECT,
                        root=INJECT,
                        last_edit_at=INJECT,
                    )
                ],
                moa_trace_count=1,
                moa_trace_newest_session_id=INJECT,
                moa_trace_latest_record_summary=INJECT,
                moa_trace_latest_record_keys=[INJECT],
                projects_db_present=True,
                projects=[
                    ProjectSummary(
                        slug=INJECT,
                        name=INJECT,
                        board_slug=INJECT,
                        primary_path=INJECT,
                    )
                ],
                discovered_repos=[
                    DiscoveredRepoSummary(root=INJECT, label=INJECT, last_seen=INJECT)
                ],
                goal_count=1,
                goals=[
                    GoalSummary(
                        session_id=INJECT,
                        goal=INJECT,
                        status=INJECT,
                        waiting_reason=INJECT,
                    )
                ],
                db_recovery=DbRecoveryState(
                    repair_ledger_present=True,
                    failed_attempts=1,
                    last_attempt=INJECT,
                    last_attempt_age_seconds=60.0,
                    malformed_backup_count=1,
                    retired_wal_count=1,
                    newest_retired_wal=RetiredWalGeneration(
                        manifest_present=True,
                        captured_at=INJECT,
                        captured_at_age_seconds=60.0,
                        trigger=INJECT,
                        wal_bytes=4096,
                        main_mode=INJECT,
                    ),
                    auto_maintenance_lock_file_present=True,
                ),
                hosted_rooms=HostedRoomState(
                    db_present=True,
                    active_room_count=1,
                    # The reader allowlists event kinds against a closed enum, so
                    # an injected key here is panel defence-in-depth rather than
                    # a value a collector could produce.
                    event_kind_counts={INJECT: 1},
                    rooms=[HostedRoomSummary(room_id=INJECT, name=INJECT)],
                ),
                api_runs=ApiRunReservationsState(
                    db_present=True,
                    reservation_count=1,
                    scope_count=1,
                    reservations=[ApiRunReservation(run_id=INJECT)],
                ),
                process_receipts=ProcessReceiptsState(
                    dir_present=True,
                    receipt_count=1,
                    receipts=[
                        ProcessReceipt(
                            process_id=INJECT,
                            command=INJECT,
                            exit_code=0,
                            completion_reason=INJECT,
                            termination_source=INJECT,
                            started_age_seconds=60.0,
                            finished_age_seconds=10.0,
                            output_tail=INJECT,
                        )
                    ],
                ),
                delegation_live_manifest_count=1,
                delegation_live_manifests=[
                    DelegationLiveManifest(
                        delegation_id=INJECT,
                        model=INJECT,
                        provider=INJECT,
                        started=INJECT,
                        completed=INJECT,
                        tasks=[
                            DelegationLiveTask(
                                index=0,
                                goal=INJECT,
                                status=INJECT,
                                exit_reason=INJECT,
                                log_name=INJECT,
                                log_tail=[INJECT],
                            )
                        ],
                    )
                ],
                pending_action_total=1,
                pending_actions=[PendingActionSubsystem(subsystem=INJECT, count=1)],
                snapshot_count=1,
                snapshots=[
                    StateSnapshotSummary(
                        name=INJECT,
                        label=INJECT,
                        manifest_present=True,
                        failed_dbs=[INJECT],
                        oversized_skipped=[INJECT],
                    )
                ],
            ),
            disk=DiskUsageState(
                state_db_wal_verdict=INJECT,
                log_files=[LogFileUsage(name=INJECT, size_bytes=1024)],
                cache_hogs=[CacheDirUsage(name=INJECT, size_bytes=1024)],
                databases=[DatabaseJournal(name=INJECT, journal_mode=INJECT, error=INJECT)],
            ),
            runtime=RuntimeStatus(
                banner=INJECT,
                estop_engaged=True,
                estop_reason=INJECT,
                estop_scope=INJECT,
            ),
        )
    if panel_num == 13:  # Curator
        return DashboardState(
            curator=CuratorRun(
                run_present=True,
                stamp=INJECT,
                started_at=INJECT,
                model=INJECT,
                provider=INJECT,
                state_transitions=[INJECT],
                llm_summary=INJECT,
                llm_error=INJECT,
                scheduler_state_present=True,
                scheduler_last_run_at=INJECT,
                scheduler_last_report_path=INJECT,
                skill_windows=[SkillCurationWindow(name=INJECT, state=INJECT)],
                ledger_recent=[
                    CuratorLedgerAction(ts=INJECT, actor=INJECT, action=INJECT, skill=INJECT)
                ],
            ),
        )
    raise AssertionError(f"no state builder for panel {panel_num}")


# Panels 3 (Tokens / Cost) and 12 (Operations) render only numeric aggregates in
# their compact views — no untrusted free-text field reaches the screen there, so
# the literal-bracket assertion cannot apply to them.
_NO_FREE_TEXT_COMPACT_PANELS = {3, 12}


@pytest.mark.parametrize("panel_num", sorted(PANEL_NAMES))
@pytest.mark.parametrize("detail", [False, True])
def test_panel_does_not_crash_on_markup_injection(panel_num: int, detail: bool) -> None:
    state = _state_for(panel_num)
    # Must not raise rich.markup.MarkupError (which would crash the TUI loop).
    panel = render_panel(panel_num, state, Theme(), detail=detail)
    rendered = render_to_str(panel)
    # Rendering must produce the actual panel (titled), not an empty fallback.
    assert PANEL_NAMES[panel_num] in rendered
    # The injected markup literal must survive in the detail view, where every
    # field is rendered (compact views show only a subset of fields).
    if detail:
        assert "desc" in rendered


@pytest.mark.parametrize("panel_num", sorted(PANEL_NAMES))
@pytest.mark.parametrize("detail", [False, True])
def test_panel_preserves_literal_brackets(panel_num: int, detail: bool) -> None:
    state = _state_for(panel_num)
    rendered = render_to_str(render_panel(panel_num, state, Theme(), detail=detail))
    if not detail and panel_num in _NO_FREE_TEXT_COMPACT_PANELS:
        return
    # The bracket pair must survive as literal text, not be parsed away as a
    # Rich style tag.
    view = "detail" if detail else "compact"
    assert PAIR in rendered, f"panel {panel_num} {view} stripped literal {PAIR!r}"
    assert CLOSER in rendered, f"panel {panel_num} {view} dropped literal {CLOSER!r}"
    # "\\[xy]" also contains PAIR: escape() applied to text that never goes
    # through the markup parser (Text/Text.append) shows a literal backslash.
    assert "\\[" not in rendered, f"panel {panel_num} {view} shows an escaped bracket"


def test_v023_runtime_fleet_and_prompt_cache_fields_keep_literal_markup() -> None:
    def tagged(value: str) -> str:
        return f"{PAIR}{value}{CLOSER}"

    state = DashboardState(
        operations=OperationsState(
            local_runtime=LocalRuntimeState(
                present=True,
                server_base_url=tagged("local"),
                presets=[LocalRuntimePresetDecision(model_id=tagged("id"), refusal=tagged("why"))],
            ),
            fleet_relay=FleetRelayState(
                connections_present=True,
                connection_count=1,
                launch_mode=tagged("launch"),
                connections=[
                    GatewayConnectionSummary(
                        label=tagged("label"),
                        kind=tagged("kind"),
                        auth_mode=tagged("auth"),
                        url=tagged("target"),
                        header_names=[tagged("header")],
                    )
                ],
                live_delivery_present=True,
                live_delivery_status_counts={tagged("delivery"): 1},
            ),
        ),
        token_analytics=TokenAnalytics(
            prompt_cache_routes=PromptCacheRoutesState(
                present=True,
                active_route_count=1,
                rule_counts={tagged("count"): 1},
                routes=[
                    PromptCacheRouteEntry(
                        provider=tagged("provider"),
                        endpoint=tagged("endpoint"),
                        model=tagged("model"),
                        mode=tagged("mode"),
                        rule=tagged("rule"),
                    )
                ],
            ),
        ),
        config=ConfigSummary(
            approvals_smart_policy=tagged("policy"),
            webapp_enabled=True,
            webapp_host=tagged("bind"),
            lsp_installed_servers=[tagged("binary")],
        ),
        integrations=IntegrationsState(vault_present=True, vault_key_storage=tagged("vault")),
    )
    panels = {
        3: ("count", "provider", "endpoint", "model", "mode", "rule"),
        5: ("policy", "bind", "binary"),
        7: ("vault",),
        12: (
            "local",
            "id",
            "why",
            "launch",
            "label",
            "kind",
            "auth",
            "target",
            "header",
            "delivery",
        ),
    }

    for panel_id, labels in panels.items():
        panel = render_panel(panel_id, state, Theme(), detail=True)
        rendered = render_to_str(panel, width=200, no_color=True)
        for label in labels:
            assert tagged(label) in rendered, (panel_id, label)
        assert "\\[" not in rendered


@pytest.mark.parametrize(
    "payload",
    [
        "before\x1b[2Jafter",
        "before\x1b]52;c;SGVsbG8=\x1b\\after",
    ],
    ids=["csi", "osc"],
)
@pytest.mark.parametrize("panel_num", sorted(PANEL_NAMES))
@pytest.mark.parametrize("detail", [False, True])
def test_panel_strips_terminal_control_sequences(
    panel_num: int,
    detail: bool,
    payload: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(globals(), "INJECT", payload)
    output = io.StringIO()
    console = Console(file=output, force_terminal=True, color_system=None, width=160)

    console.print(render_panel(panel_num, _state_for(panel_num), Theme(), detail=detail))

    rendered = output.getvalue()
    assert "\x1b" not in rendered
    assert "\x9b" not in rendered
    # Stripping the escape must not eat the surrounding text: wherever a free-text
    # field reaches the screen, the literal payload has to still be readable.
    if detail or panel_num not in _NO_FREE_TEXT_COMPACT_PANELS:
        assert "beforeafter" in rendered


def test_memory_detail_sanitizes_drift_backup_filename() -> None:
    state = DashboardState(
        memory=MemoryOverview(drift_backup_count=1, drift_backup_files=["MEMORY.md\x7f.backup"])
    )

    rendered = render_to_str(render_panel(10, state, Theme(), detail=True), no_color=True)

    assert "MEMORY.md.backup" in rendered
    assert "\x7f" not in rendered


@pytest.mark.parametrize("count, suffix", [(1, ""), (3, "(+1 more)")])
def test_hosted_room_detail_sanitizes_pending_labels_and_counts_overflow(
    count: int, suffix: str
) -> None:
    state = DashboardState(
        operations=OperationsState(
            hosted_rooms=HostedRoomState(
                db_present=True,
                pending_handoff_count=count,
                pending_handoff_rooms=[
                    HostedRoomSummary(room_id="room\x7f-1", name="Plan\x7fning"),
                    HostedRoomSummary(room_id="room\x7f-2"),
                ],
            )
        )
    )

    rendered = render_to_str(
        render_panel(12, state, Theme(), detail=True), width=160, no_color=True
    )
    row = next(line for line in rendered.splitlines() if "Pending Handoffs" in line)
    expected = f"{count} · Planning (room-1) · room-2"
    if suffix:
        expected += f" · {suffix}"

    assert row.strip(" │").endswith(expected)
    assert "\x7f" not in row


def test_split_field_markup_recombination_is_inert() -> None:
    """Adjacent untrusted fields carrying unmatched '[' and ']' never form live Rich markup."""
    theme = Theme()
    states = [
        (
            1,
            DashboardState(
                gateway=GatewayState(
                    running=True,
                    platforms=[
                        PlatformStatus(
                            name="tg",
                            state="error",
                            error_code="ERR[/bold",
                            error_message="bad]",
                        )
                    ],
                )
            ),
        ),
        (
            11,
            DashboardState(
                kanban=KanbanState(
                    db_present=True,
                    boards=[
                        KanbanBoardSummary(
                            slug="main",
                            task_count=3,
                            block_kind_counts={
                                "a[link=https://evil.test/?x=": 1,
                                "bold]CLICK": 2,
                            },
                        )
                    ],
                )
            ),
        ),
        (
            12,
            DashboardState(
                operations=OperationsState(
                    blocked_script_count=2,
                    blocked_script_names=["a[link=https://evil.test/?x=", "bold]CLICK"],
                    pending_action_total=2,
                    pending_actions=[
                        PendingActionSubsystem(subsystem="a[link=https://evil.test/?x=", count=1),
                        PendingActionSubsystem(subsystem="bold]CLICK", count=1),
                    ],
                    snapshots=[
                        StateSnapshotSummary(
                            name="snap",
                            manifest_present=True,
                            failed_dbs=["a[link=https://evil.test/?x=", "bold]CLICK"],
                        )
                    ],
                ),
                disk=DiskUsageState(
                    databases=[
                        DatabaseJournal(
                            name="a[/bold",
                            journal_mode="",
                            error="bad]",
                        )
                    ]
                ),
            ),
        ),
    ]
    for panel_num, state in states:
        out = io.StringIO()
        console = Console(file=out, force_terminal=True, color_system="truecolor", width=160)
        console.print(render_panel(panel_num, state, theme, detail=True))
        rendered = out.getvalue()
        assert "\x1b]8;" not in rendered


def test_app_header_and_footer_sanitize_control_sequences(hermes_home) -> None:
    """Header and footer strip ANSI/OSC control sequences and collapse newlines."""
    from hermesd.app import DashboardApp, ViewState, _view_snapshot

    app = DashboardApp(hermes_home, no_color=True)
    try:
        state = DashboardState(
            profile_mode_label="profile:x\x1b[2J\x1b]52;c;QUFB\x07\nline2",
            active_skin="ares\x1b[31m\nfoo",
            health=HealthSummary(
                total_sources=2,
                ok_sources=1,
                failed_sources=["src\x1b[2J\nboom"],
                errors={"src": "err\x1b[31m\nline"},
            ),
            runtime=RuntimeStatus(
                banner="AGENT OFFLINE\x1b[2J\nboom",
                estop_engaged=True,
                estop_reason="halt\x1b[31m\nnow",
            ),
        )
        theme = Theme()
        header = app._build_header(state, theme)
        footer = app._build_footer(
            state, theme, _view_snapshot(ViewState()), "input error: \x1b[2J\nfail"
        )
        for widget in (header, footer):
            assert "\x1b" not in widget.plain
            assert "\n" not in widget.plain
            assert "\r" not in widget.plain
    finally:
        app.close()
