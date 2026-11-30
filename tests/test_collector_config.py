"""Collection of config.yaml settings, provider routing, MCP servers,
credential pools, skins, and version metadata."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml

from hermesd.collect.config import _MAX_LISTED_NAMES
from hermesd.collector import (
    Collector,
    _mcp_tool_filter_summary,
)


def test_collect_config_empty(hermes_home: Path):
    c = Collector(hermes_home)
    state = c.collect()
    assert state.config.model == ""
    assert state.config.provider == ""
    c.close()


def test_collect_config_partial(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"model": {"default": "claude-4"}}))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.config.model == "claude-4"
    assert state.config.provider == ""
    c.close()


def test_collect_config_ignores_non_mapping_yaml(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump(["not", "a", "mapping"]))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.config.model == ""
    assert state.config.provider == ""
    assert state.active_skin == "default"
    c.close()


def test_collect_config_preserves_last_good_mapping_on_non_mapping_yaml(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"model": {"default": "claude-4"}}))
    c = Collector(hermes_home)
    first = c.collect()
    assert first.config.model == "claude-4"

    cfg.write_text(yaml.dump(["not", "a", "mapping"]))
    second = c.collect()
    assert second.config.model == "claude-4"
    c.close()


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        # display.personality is the only selection upstream persists
        # (hermes_cli/personality.py:1-7,127-131); a built-in name resolves.
        ({"display": {"personality": "technical"}}, "technical"),
        # Names are normalized (strip + lower) before the lookup.
        ({"display": {"personality": "  Technical "}}, "technical"),
        # User-defined personalities under agent.personalities and the root
        # personalities block both count (available_personalities, :86-96).
        (
            {"display": {"personality": "mine"}, "agent": {"personalities": {"mine": "x"}}},
            "mine",
        ),
        ({"display": {"personality": "rootp"}, "personalities": {"rootp": "x"}}, "rootp"),
        # An unknown name is no overlay at all (active_personality_name, :112-115).
        ({"display": {"personality": "ghost"}}, ""),
        # Neutral spellings mean "none".
        ({"display": {"personality": "default"}}, ""),
        # agent.active_personality is never written upstream, and the first
        # agent.personalities key is not a selection.
        (
            {
                "agent": {
                    "active_personality": "pirate",
                    "personalities": {"surfer": "dude"},
                }
            },
            "",
        ),
    ],
)
def test_collect_config_personality_follows_display_personality(
    hermes_home: Path, cfg: dict, expected: str
):
    (hermes_home / "config.yaml").write_text(yaml.dump(cfg))
    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()
    assert state.config.personality == expected


def test_collect_config_tool_gateway_routes(hermes_home: Path, monkeypatch):
    import yaml

    cfg = hermes_home / "config.yaml"
    cfg.write_text(
        yaml.dump(
            {
                "model": {"default": "gpt-5.4", "provider": "openai-codex"},
                "web": {"use_gateway": True},
                "image_gen": {"use_gateway": False},
                "tts": {"use_gateway": True},
                "browser": {"use_gateway": False},
            }
        )
    )
    monkeypatch.setenv("TOOL_GATEWAY_DOMAIN", "gateway.example.com")
    monkeypatch.setenv("TOOL_GATEWAY_SCHEME", "https")
    monkeypatch.setenv("TOOL_GATEWAY_USER_TOKEN", "secret-token")
    monkeypatch.setenv("FIRECRAWL_GATEWAY_URL", "https://firecrawl.example.com")

    c = Collector(hermes_home)
    state = c.collect()

    routes = {route.tool: route for route in state.config.tool_gateway_routes}
    assert routes["web"].mode == "gateway"
    assert routes["image_gen"].mode == "direct"
    assert routes["tts"].mode == "gateway"
    assert routes["browser"].mode == "direct"
    assert all(route.token_present for route in routes.values())
    assert state.config.tool_gateway_domain == "gateway.example.com"
    assert state.config.tool_gateway_scheme == "https"
    assert state.config.firecrawl_gateway_url == "https://firecrawl.example.com"
    c.close()


def test_collect_config_redacts_secret_bearing_tool_gateway_urls(hermes_home: Path, monkeypatch):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"web": {"use_gateway": True}}))
    monkeypatch.setenv("FIRECRAWL_GATEWAY_URL", "https://firecrawl.example.com?token=secret")

    c = Collector(hermes_home)
    state = c.collect()

    assert state.config.firecrawl_gateway_url == "https://firecrawl.example.com?token=[REDACTED]"
    c.close()


def test_collect_hermes_version_ignores_non_version_keys(hermes_home: Path):
    pyproject = hermes_home / "hermes-agent" / "pyproject.toml"
    pyproject.parent.mkdir(parents=True, exist_ok=True)
    pyproject.write_text(
        """
[tool.example]
versioning_scheme = "calendar"

[project]
name = "hermes-agent"
version = "2026.4.10"
"""
    )
    (hermes_home / "gateway_state.json").write_text(
        json.dumps({"pid": 0, "gateway_state": "stopped", "platforms": {}})
    )

    c = Collector(hermes_home)
    state = c.collect()
    assert state.gateway.hermes_version == "2026.4.10"
    c.close()


def test_collect_hermes_version_tolerates_malformed_pyproject(hermes_home: Path):
    pyproject = hermes_home / "hermes-agent" / "pyproject.toml"
    pyproject.parent.mkdir(parents=True, exist_ok=True)
    pyproject.write_text("[project\nversion = broken")
    (hermes_home / "gateway_state.json").write_text(
        json.dumps({"pid": 0, "gateway_state": "stopped", "platforms": {}})
    )

    c = Collector(hermes_home)
    state = c.collect()
    assert "gateway" not in state.health.failed_sources
    assert state.gateway.hermes_version == ""
    c.close()


def test_collect_config_richer_agent_settings(populated_hermes_home: Path):
    c = Collector(populated_hermes_home)
    state = c.collect()
    assert state.config.provider_routing_summary == "throughput only:2"
    assert state.config.smart_model_routing_enabled is True
    assert state.config.smart_model_routing_cheap_model == "openrouter/google/gemini-2.5-flash"
    assert state.config.fallback_model_label == "anthropic/claude-sonnet-4-20250514"
    assert state.config.dashboard_theme == "midnight"
    assert state.config.session_reset_mode == "both"
    assert state.config.memory_provider == "supermemory"
    c.close()


def test_collect_mcp_servers_redacts_secret_targets(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(
        yaml.dump(
            {
                "mcp_servers": {
                    "local-demo": {
                        "command": "python --token command-secret",
                        "args": ["server.py", "--api-key", "sk-test-secret"],
                        "env": {"AUTHORIZATION": "Bearer env-secret"},
                    },
                    "remote-demo": {
                        "url": "https://example.com/mcp?token=secret123&mode=full",
                    },
                }
            }
        )
    )

    c = Collector(hermes_home)
    state = c.collect()

    servers = {server.name: server for server in state.skills_memory.mcp_servers}
    assert "command-secret" not in servers["local-demo"].target
    assert "sk-test-secret" not in servers["local-demo"].target
    assert "env-secret" not in servers["local-demo"].target
    assert servers["local-demo"].target == (
        "env:[REDACTED] python --token [REDACTED] server.py --api-key [REDACTED]"
    )
    assert servers["remote-demo"].target == "https://example.com/mcp?token=[REDACTED]&mode=full"
    c.close()


def test_collect_provider_auth_freshness(hermes_home: Path):
    (hermes_home / "auth.json").write_text(
        json.dumps(
            {
                "credential_pool": {
                    "vertex": [
                        {
                            "label": "Vertex",
                            "auth_type": "oauth",
                            "source": "adc",
                            "last_status": "ok",
                            "access_expires_at": "2026-07-11T12:00:00Z",
                            "last_refresh": "2026-07-11T11:00:00Z",
                        }
                    ]
                }
            }
        )
    )

    c = Collector(hermes_home)
    state = c.collect()

    assert state.skills_memory.credential_pools[0].expires_at == "2026-07-11T12:00:00Z"
    assert state.skills_memory.credential_pools[0].last_refresh == "2026-07-11T11:00:00Z"
    c.close()


def test_collect_version_behind(hermes_home: Path):
    (hermes_home / ".update_check").write_text(json.dumps({"behind": 7, "ts": time.time()}))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.version_behind == 7
    c.close()


def test_collect_version_behind_missing(hermes_home: Path):
    c = Collector(hermes_home)
    state = c.collect()
    assert state.version_behind == 0
    c.close()


def test_collect_skin(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"display": {"skin": "ares"}}))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.active_skin == "ares"
    c.close()


def test_collect_skin_default(hermes_home: Path):
    c = Collector(hermes_home)
    state = c.collect()
    assert state.active_skin == "default"
    c.close()


def test_collect_skin_empty_value_falls_back_to_default(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"display": {"skin": ""}}))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.active_skin == "default"
    c.close()


@pytest.mark.parametrize(
    ("provider_routing", "expected"),
    [
        ({"sort": "price", "ignore": ["a", "b", "c"]}, "price ignore:3"),
        ({"order": ["a", "b"]}, "order:2"),
    ],
)
def test_collect_config_provider_routing_ignore_and_order(
    hermes_home: Path,
    provider_routing: dict[str, object],
    expected: str,
):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"provider_routing": provider_routing}))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.config.provider_routing_summary == expected
    c.close()


def test_collect_mcp_servers_exclude_tool_filter_and_non_dict_entries(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(
        yaml.dump(
            {
                "mcp_servers": {
                    "filtered": {
                        "url": "https://example.com/mcp",
                        "tools": {"exclude": ["a", "b"]},
                    },
                    "broken": "not-a-mapping",
                }
            }
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    servers = {server.name: server for server in state.skills_memory.mcp_servers}
    assert list(servers) == ["filtered"]
    assert servers["filtered"].tool_filter == "exclude:2"
    c.close()


def test_collect_skin_unknown_falls_back_to_default(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"display": {"skin": "nonexistent"}}))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.active_skin == "default"
    c.close()


def test_collect_credential_pool_infers_oauth_auth_type_from_token_fields(hermes_home: Path):
    """A pool entry without auth_type infers 'oauth' from OAuth token fields."""
    (hermes_home / "auth.json").write_text(
        json.dumps(
            {
                "active_provider": "codex",
                "providers": {"codex": {"id_token": "REDACTED"}},
                "credential_pool": {"codex": {"label": "Codex"}},
            }
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    pools = {pool.name: pool for pool in state.skills_memory.credential_pools}
    assert pools["codex"].auth_type == "oauth"
    c.close()


def test_collect_credential_pool_accepts_list_shaped_entries(hermes_home: Path):
    """Live auth.json stores credential_pool as provider -> [entries]; surface the entry fields.

    hermesd used to feed the list to _as_dict (-> {}), blanking every credential
    field. The lowest-priority entry (next credential to be used) represents the
    provider.
    """
    (hermes_home / "auth.json").write_text(
        json.dumps(
            {
                "active_provider": "openai-codex",
                "providers": {"openai-codex": {"id_token": "REDACTED"}},
                "credential_pool": {
                    "openai-codex": [
                        {
                            "label": "Secondary Codex",
                            "auth_type": "oauth",
                            "source": "codex",
                            "last_status": "rate_limited",
                            "request_count": 42,
                            "priority": 2,
                            "id": "cred-b",
                        },
                        {
                            "label": "Primary Codex",
                            "auth_type": "oauth",
                            "source": "codex",
                            "last_status": "ok",
                            "request_count": 7,
                            "priority": 1,
                            "id": "cred-a",
                        },
                    ]
                },
            }
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    pools = {pool.name: pool for pool in state.skills_memory.credential_pools}
    assert "openai-codex" in pools
    entry = pools["openai-codex"]
    assert entry.label == "Primary Codex"
    assert entry.last_status == "ok"
    assert entry.request_count == 7
    assert entry.priority == 1
    assert entry.auth_type == "oauth"
    assert entry.source == "codex"
    c.close()


def test_collect_credential_pool_empty_and_non_dict_list_degrade_gracefully(hermes_home: Path):
    """An empty list or a list of non-dicts yields a name-only entry, no crash."""
    (hermes_home / "auth.json").write_text(
        json.dumps(
            {
                "active_provider": "p_empty",
                "credential_pool": {
                    "p_empty": [],
                    "p_scalar": ["not-a-dict", 7],
                },
            }
        )
    )
    c = Collector(hermes_home)
    state = c.collect()
    pools = {p.name: p for p in state.skills_memory.credential_pools}
    assert pools["p_empty"].name == "p_empty"
    assert pools["p_empty"].label == "p_empty"  # falls back to provider name
    assert pools["p_empty"].source == ""
    assert pools["p_scalar"].source == ""
    c.close()


def test_collect_providers_ignores_non_mapping_auth_json(hermes_home: Path):
    auth = hermes_home / "auth.json"
    auth.write_text(json.dumps(["not", "a", "mapping"]))
    c = Collector(hermes_home)
    state = c.collect()
    assert state.skills_memory.providers == []
    c.close()


def test_mcp_tool_filter_summary_empty_returns_blank():
    # Empty cfg and present-but-empty include/exclude both render as blank.
    assert _mcp_tool_filter_summary({}) == ""
    assert _mcp_tool_filter_summary({"include": [], "exclude": []}) == ""


def test_config_source_survives_null_and_wrong_typed_values(hermes_home: Path):
    (hermes_home / "config.yaml").write_text(
        yaml.dump(
            {
                "model": {"default": None, "provider": None},
                "agent": {
                    "max_turns": "unlimited",
                    "reasoning_effort": None,
                    "active_personality": None,
                },
                "compression": {"threshold": None},
                "security": {"redact_secrets": None},
                "approvals": {"mode": None},
            }
        )
    )

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert "config" not in state.health.failed_sources
    assert state.config.model == ""
    assert state.config.provider == ""
    assert state.config.max_turns == 0
    assert state.config.compression_threshold == 0.0
    assert state.config.reasoning_effort == ""
    assert state.config.security_redact is False
    assert state.config.approvals_mode == ""
    assert state.config.personality == ""


def test_config_max_turns_null_falls_back_to_default(hermes_home: Path):
    (hermes_home / "config.yaml").write_text(
        yaml.dump({"model": {"default": "gpt-5.4"}, "agent": {"max_turns": None}})
    )

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert "config" not in state.health.failed_sources
    assert state.config.model == "gpt-5.4"
    assert state.config.max_turns == 0


def _agent_limits_config(home: Path, payload: object):
    (home / "config.yaml").write_text(yaml.dump(payload))
    collector = Collector(home)
    try:
        return collector.collect().config
    finally:
        collector.close()


def test_config_new_sections_present(hermes_home: Path):
    config = _agent_limits_config(
        hermes_home,
        {
            "delegation": {
                "max_concurrent_children": 10,
                "max_spawn_depth": 2,
                "orchestrator_enabled": True,
            },
            "goals": {"max_turns": 20},
            "updates": {"check": True, "pre_update_backup": "quick", "backup_keep": 5},
            "mcp_servers": {"sheets": {"url": "https://mcp.example.com"}, "fs": {"command": "npx"}},
            "plugins": {"enabled": ["a", "b"], "disabled": ["c"]},
            "tool_loop_guardrails": {
                "warnings_enabled": True,
                "hard_stop_enabled": True,
                "warn_after": {"exact_failure": 2},
                "hard_stop_after": {"exact_failure": 5},
            },
            "max_live_sessions": 8,
            "streaming": {"enabled": True},
            "logging": {"level": "INFO"},
            "network": {"proxy": "http://proxy.example.com:8080"},
        },
    )

    assert config.delegation_max_concurrent_children == 10
    assert config.delegation_max_spawn_depth == 2
    assert config.delegation_orchestrator_enabled is True
    assert config.goals_max_turns == 20
    assert config.updates_check is True
    assert config.updates_pre_update_backup == "quick"
    assert config.updates_backup_keep == 5
    assert config.mcp_server_count == 2
    assert config.mcp_server_names == ["fs", "sheets"]
    assert config.plugin_enabled_count == 2
    assert config.plugin_disabled_count == 1
    assert config.tool_loop_warnings_enabled is True
    assert config.tool_loop_hard_stop_enabled is True
    assert config.max_live_sessions == 8
    assert config.streaming_enabled is True
    assert config.logging_level == "INFO"
    assert config.network_proxy_configured is True


def test_config_new_sections_absent_use_defaults(hermes_home: Path):
    config = _agent_limits_config(hermes_home, {"model": {"default": "gpt-5.4"}})

    assert config.delegation_max_concurrent_children == 0
    assert config.delegation_max_spawn_depth == 0
    assert config.delegation_orchestrator_enabled is False
    assert config.goals_max_turns == 0
    assert config.updates_check is False
    assert config.updates_pre_update_backup == ""
    assert config.updates_backup_keep == 0
    assert config.mcp_server_count == 0
    assert config.mcp_server_names == []
    assert config.plugin_enabled_count == 0
    assert config.plugin_disabled_count == 0
    assert config.tool_loop_warnings_enabled is False
    assert config.tool_loop_hard_stop_enabled is False
    assert config.max_live_sessions == 0
    assert config.streaming_enabled is False
    assert config.logging_level == ""
    assert config.network_proxy_configured is False


def test_config_new_sections_wrong_types_fall_back_to_defaults(hermes_home: Path):
    config = _agent_limits_config(
        hermes_home,
        {
            "model": {"default": "gpt-5.4"},
            "delegation": ["not", "a", "mapping"],
            "goals": "on",
            "updates": 7,
            "mcp_servers": ["sheets"],
            "plugins": "all",
            "tool_loop_guardrails": [],
            "max_live_sessions": "not-a-number",
            "streaming": None,
            "logging": {"level": {"nested": "bad"}},
            "network": 12,
        },
    )

    assert config.delegation_max_concurrent_children == 0
    assert config.delegation_orchestrator_enabled is False
    assert config.goals_max_turns == 0
    assert config.updates_pre_update_backup == ""
    assert config.mcp_server_count == 0
    assert config.mcp_server_names == []
    assert config.plugin_enabled_count == 0
    assert config.plugin_disabled_count == 0
    assert config.tool_loop_hard_stop_enabled is False
    assert config.max_live_sessions == 0
    assert config.streaming_enabled is False
    assert config.logging_level == ""
    assert config.network_proxy_configured is False


def test_config_plugin_lists_ignore_non_list_shapes(hermes_home: Path):
    config = _agent_limits_config(
        hermes_home, {"plugins": {"enabled": "everything", "disabled": {"a": 1}}}
    )

    assert config.plugin_enabled_count == 0
    assert config.plugin_disabled_count == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(True, "full"), (False, "off"), ("quick", "quick"), ("full", "full"), ("off", "off")],
)
def test_config_pre_update_backup_accepts_legacy_booleans(
    hermes_home: Path, raw: object, expected: str
):
    config = _agent_limits_config(hermes_home, {"updates": {"pre_update_backup": raw}})

    assert config.updates_pre_update_backup == expected


def test_config_mcp_server_names_capped_and_sorted(hermes_home: Path):
    config = _agent_limits_config(
        hermes_home,
        {"mcp_servers": {f"srv-{index:02d}": {"command": "npx"} for index in range(30)}},
    )

    assert config.mcp_server_count == 30
    assert len(config.mcp_server_names) == _MAX_LISTED_NAMES
    assert config.mcp_server_names == sorted(config.mcp_server_names)
    assert config.mcp_server_names[0] == "srv-00"
    assert config.mcp_server_names[-1] == f"srv-{_MAX_LISTED_NAMES - 1:02d}"


def test_moa_default_preset_falls_back_to_the_first_configured_preset(hermes_home: Path):
    """With no explicit default_preset, the first preset is the default and is summarized."""
    (hermes_home / "config.yaml").write_text(
        yaml.dump(
            {
                "moa": {
                    "presets": {
                        "council": {
                            "reference_models": [
                                {"provider": "openrouter", "model": "gpt-5.4"},
                                {"provider": "openrouter", "model": "deepseek-v4"},
                            ],
                            "aggregator": {"provider": "openrouter", "model": "claude-opus"},
                        },
                        "duo": {"reference_models": [{"provider": "openrouter", "model": "x"}]},
                    }
                }
            }
        )
    )

    c = Collector(hermes_home)
    try:
        config = c.collect().config
    finally:
        c.close()

    assert config.moa_default_preset == "council"
    assert config.moa_active_preset == ""
    assert config.moa_preset_count == 2
    # The fallback preset, not the raw config mapping, supplies the summary.
    assert config.moa_reference_model_count == 2
    assert config.moa_aggregator_label == "openrouter/claude-opus"


def test_symlinked_config_yaml_is_still_read(hermes_home: Path, tmp_path: Path):
    """Dotfiles setups symlink config.yaml out of ~/.hermes; that must keep working.

    config.yaml is the one shared file hermesd follows through a symlink; the
    runtime/state files under the home are confined instead.
    """
    outside = tmp_path / "dotfiles" / "config.yaml"
    outside.parent.mkdir()
    outside.write_text(
        yaml.dump({"model": {"default": "dotfile-model", "provider": "dotfile-provider"}})
    )
    (hermes_home / "config.yaml").symlink_to(outside)

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.config.model == "dotfile-model"
    assert state.config.provider == "dotfile-provider"
    assert "config" not in state.health.failed_sources


def test_mcp_tool_filter_summary_truncates_long_include_lists(hermes_home: Path):
    """A 40-entry include list must not render 40 tool names into one cell."""
    includes = [f"tool_{index:02d}" for index in range(40)]
    cfg = hermes_home / "config.yaml"
    cfg.write_text(
        yaml.dump({"mcp_servers": {"wide": {"command": "npx", "tools": {"include": includes}}}})
    )
    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    tool_filter = state.skills_memory.mcp_servers[0].tool_filter
    assert tool_filter == "tool_00,tool_01,tool_02"
    assert "tool_03" not in tool_filter
    assert _mcp_tool_filter_summary({"include": includes}) == tool_filter


def test_config_new_sections_never_surface_secret_values(hermes_home: Path):
    config = _agent_limits_config(
        hermes_home,
        {
            "network": {"proxy": "https://admin:hunter2@proxy.example.com:8080"},
            "mcp_servers": {
                "sheets": {
                    "url": "https://mcp.example.com/sheets?api_key=sk-live-secret",
                    "api_key": "sk-live-secret",
                }
            },
            "logging": {"level": "DEBUG", "token": "sk-live-secret"},
            "delegation": {"max_concurrent_children": 4, "api_key": "sk-live-secret"},
        },
    )
    payload = json.dumps(config.model_dump(mode="json"))

    assert "hunter2" not in payload
    assert "sk-live-secret" not in payload
    assert config.network_proxy_configured is True
    assert config.mcp_server_names == ["sheets"]


@pytest.mark.parametrize("key", ["http_proxy", "https_proxy"])
def test_config_network_proxy_alternate_keys(hermes_home: Path, key: str):
    config = _agent_limits_config(hermes_home, {"network": {key: "http://proxy.example.com"}})

    assert config.network_proxy_configured is True


def test_config_fixture_home_surfaces_new_sections(populated_hermes_home: Path):
    collector = Collector(populated_hermes_home)
    try:
        config = collector.collect().config
    finally:
        collector.close()

    assert config.goals_max_turns == 20
    assert config.delegation_max_concurrent_children == 10
    assert config.delegation_max_spawn_depth == 2
    assert config.delegation_orchestrator_enabled is True
    assert config.updates_check is True
    assert config.updates_pre_update_backup == "quick"
    assert config.updates_backup_keep == 5
    assert config.tool_loop_warnings_enabled is True
    assert config.tool_loop_hard_stop_enabled is True
    assert config.plugin_enabled_count == 2
    assert config.plugin_disabled_count == 1
    assert config.streaming_enabled is True
    assert config.logging_level == "INFO"
    assert config.mcp_server_names == ["playwright", "sheets"]
    assert config.network_proxy_configured is True
    assert "hunter2" not in json.dumps(config.model_dump(mode="json"))


def test_malformed_config_yaml_marks_source_failed_while_showing_last_good(
    hermes_home: Path,
):
    """A config.yaml that goes bad after a good read degrades health visibly.

    The file cache keeps serving the last-good mapping (panels stay populated),
    but the config source must report degraded — the same contract JSON sources
    already have via _read_json_reporting_stale.
    """
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"model": {"default": "claude-4"}}))
    c = Collector(hermes_home)
    try:
        first = c.collect()
        assert first.config.model == "claude-4"
        assert "config" not in first.health.failed_sources

        cfg.write_text("just a string\n")
        second = c.collect()
        assert second.config.model == "claude-4"
        assert "config" in second.health.failed_sources
        assert "unreadable" in second.health.errors["config"]

        cfg.write_text("key: [unclosed\n")
        third = c.collect()
        assert third.config.model == "claude-4"
        assert "config" in third.health.failed_sources
    finally:
        c.close()


def test_repaired_config_yaml_clears_degradation(hermes_home: Path):
    cfg = hermes_home / "config.yaml"
    cfg.write_text(yaml.dump({"model": {"default": "claude-4"}}))
    c = Collector(hermes_home)
    try:
        c.collect()
        cfg.write_text("key: [unclosed\n")
        assert "config" in c.collect().health.failed_sources

        cfg.write_text(yaml.dump({"model": {"default": "gpt-6"}}))
        recovered = c.collect()
        assert recovered.config.model == "gpt-6"
        assert "config" not in recovered.health.failed_sources
    finally:
        c.close()


def test_absent_config_yaml_does_not_fail_config_source(hermes_home: Path):
    """An intentionally absent optional config is not a read failure."""
    c = Collector(hermes_home)
    try:
        state = c.collect()
        assert state.config.model == ""
        assert "config" not in state.health.failed_sources
        # A still-absent file on the next pass stays healthy too.
        assert "config" not in c.collect().health.failed_sources
    finally:
        c.close()


_CONFIG_BACKUP_IMPORT = "hermesd.collect.config"


class TestConfigBackupGroupReader:
    def test_parses_reason_groups_and_newest_stamp(self):
        from hermesd.collect.config import _config_backup_groups

        groups, truncated = _config_backup_groups(
            [
                "config.yaml.good.20260907-143000",
                "config.yaml.good.20260907-120000",
                "config.yaml.corrupt.20260906-090000",
            ],
            now=1_783_000_000.0,
        )

        assert truncated is False
        by_reason = {group.reason: group for group in groups}
        assert set(by_reason) == {"good", "corrupt"}
        good = by_reason["good"]
        assert good.kind == "good"
        assert good.count == 2
        assert good.newest_stamp == "20260907-143000"
        corrupt = by_reason["corrupt"]
        assert corrupt.kind == "corrupt"
        assert corrupt.count == 1
        assert corrupt.newest_stamp == "20260906-090000"
        assert corrupt.newest_age_seconds == max(
            0.0, 1_783_000_000.0 - corrupt_stamp_epoch("20260906-090000")
        )

    def test_stamp_age_uses_the_writers_local_time(self):
        from datetime import datetime

        from hermesd.collect.config import _config_backup_groups

        stamp = "20260907-143000"
        local_epoch = datetime.strptime(stamp, "%Y%m%d-%H%M%S").timestamp()
        groups, _ = _config_backup_groups([f"config.yaml.good.{stamp}"], now=local_epoch + 60)

        assert groups[0].newest_age_seconds == 60.0

    def test_setup_and_migration_reasons_are_typed_for_the_audit_trail(self):
        from hermesd.collect.config import _config_backup_groups

        groups, _ = _config_backup_groups(
            [
                "config.yaml.pre-setup.20260901-101010",
                "config.yaml.pre-migrate-xai.20260902-111111",
                "config.yaml.pre-docker-migrate.20260903-121212",
                "config.yaml.weekly-snapshot.20260904-131313",
            ],
            now=1_783_000_000.0,
        )

        kinds = {group.reason: group.kind for group in groups}
        assert kinds["pre-setup"] == "setup"
        assert kinds["pre-migrate-xai"] == "migration"
        assert kinds["pre-docker-migrate"] == "migration"
        assert kinds["weekly-snapshot"] == "other"

    def test_names_that_are_not_config_backups_are_ignored(self):
        from hermesd.collect.config import _config_backup_groups

        groups, _ = _config_backup_groups(
            [
                "config.yaml",
                "config.yaml.good",
                "config.yaml.bak-my-note",
                "config.yaml.good.20260907-143000.bak",
                "other.yaml.good.20260907-143000",
                "config.yaml..20260907-143000",
                "config.yaml.good.not-a-stamp",
                ".hidden",
            ],
            now=1_783_000_000.0,
        )

        # Only the writer's own "<reason>.<stamp>" scheme carries evidence;
        # hand-named copies (config.yaml.bak-my-note) are the user's and are
        # not backups this writer made.
        assert groups == []

    def test_groups_are_capped_and_mark_truncation(self):
        from hermesd.collect.config import (
            _CONFIG_BACKUP_GROUP_LIMIT,
            _config_backup_groups,
        )

        # "aaa-*" sorts before "corrupt" and "good", so a plain
        # reason-ordered cap would evict the two load-bearing groups.
        names = [
            f"config.yaml.aaa-{index:03d}.20260907-1430{index % 60:02d}"
            for index in range(_CONFIG_BACKUP_GROUP_LIMIT + 3)
        ]
        names += [
            "config.yaml.good.20260907-143000",
            "config.yaml.corrupt.20260906-090000",
        ]
        groups, truncated = _config_backup_groups(names, now=1_783_000_000.0)

        assert len(groups) == _CONFIG_BACKUP_GROUP_LIMIT
        assert truncated is True
        # The cap must never silently evict the corrupt alert or the
        # "last changed" evidence.
        assert {group.kind for group in groups} >= {"good", "corrupt"}

    def test_empty_input_is_empty(self):
        from hermesd.collect.config import _config_backup_groups

        assert _config_backup_groups([], now=0.0) == ([], False)


def corrupt_stamp_epoch(stamp: str) -> float:
    from datetime import datetime

    return datetime.strptime(stamp, "%Y%m%d-%H%M%S").timestamp()


def _write_config_backup(home: Path, name: str) -> Path:
    backups = home / "backups" / "config"
    backups.mkdir(parents=True, exist_ok=True)
    path = backups / name
    path.write_text("# backup\n")
    return path


def test_collect_config_backups_groups_by_reason(hermes_home: Path):
    _write_config_backup(hermes_home, "config.yaml.good.20260907-143000")
    _write_config_backup(hermes_home, "config.yaml.good.20260907-120000")
    _write_config_backup(hermes_home, "config.yaml.corrupt.20260906-090000")
    _write_config_backup(hermes_home, "config.yaml.pre-setup.20260901-101010")
    _write_config_backup(hermes_home, "config.yaml.pre-migrate-xai.20260902-111111")

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    config = state.config
    assert config.config_backups_present is True
    assert config.config_backup_groups_truncated is False
    by_reason = {group.reason: group for group in config.config_backup_groups}
    assert by_reason["good"].count == 2
    assert by_reason["good"].newest_stamp == "20260907-143000"
    assert by_reason["corrupt"].count == 1
    assert by_reason["pre-setup"].kind == "setup"
    assert by_reason["pre-migrate-xai"].kind == "migration"
    assert "config_backups" not in state.health.failed_sources


def test_collect_config_backups_keep_good_and_corrupt_past_the_group_cap(hermes_home: Path):
    from hermesd.collect.config import _CONFIG_BACKUP_GROUP_LIMIT

    # A hostile/chatty backups dir: the cap is hit by reasons that all sort
    # before "good"/"corrupt", which must still come back so the panel can
    # render the "last changed" and corrupt-alert rows.
    for index in range(_CONFIG_BACKUP_GROUP_LIMIT):
        _write_config_backup(hermes_home, f"config.yaml.aaa-{index:03d}.20260907-1430{index:02d}")
    _write_config_backup(hermes_home, "config.yaml.good.20260907-143000")
    _write_config_backup(hermes_home, "config.yaml.corrupt.20260906-090000")

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    config = state.config
    assert config.config_backups_present is True
    assert config.config_backup_groups_truncated is True
    assert len(config.config_backup_groups) == _CONFIG_BACKUP_GROUP_LIMIT
    assert {group.kind for group in config.config_backup_groups} >= {"good", "corrupt"}


def test_collect_config_backups_absent_dir_is_an_healthy_empty(hermes_home: Path):
    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.config.config_backups_present is False
    assert state.config.config_backup_groups == []
    assert state.config.config_backup_groups_truncated is False
    assert "config_backups" not in state.health.failed_sources


def test_collect_config_backups_symlinked_dir_is_not_present(hermes_home: Path, tmp_path: Path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _write_config_backup(outside, "config.yaml.good.20260907-143000")
    real = hermes_home / "backups" / "config"
    real.mkdir(parents=True)
    real.rmdir()
    real.symlink_to(outside / "backups" / "config", target_is_directory=True)

    c = Collector(hermes_home)
    try:
        state = c.collect()
    finally:
        c.close()

    assert state.config.config_backups_present is False
    assert "config_backups" in state.health.failed_sources


def test_collect_config_backups_failure_keeps_last_good_fields(hermes_home: Path):
    """A failure AFTER a good scan keeps the last-good fields, not zeroes.

    The failure is a real one — the backups directory becomes unreadable — so
    the pin exercises the reader instead of a patched helper.
    """
    _write_config_backup(hermes_home, "config.yaml.good.20260907-143000")
    backups = hermes_home / "backups" / "config"
    c = Collector(hermes_home)
    try:
        first = c.collect()
        assert first.config.config_backups_present is True

        backups.chmod(0o000)
        second = c.collect()
    finally:
        backups.chmod(0o700)
        c.close()

    assert "config_backups" in second.health.failed_sources
    assert second.config.config_backups_present is True
    assert second.config.model == first.config.model
