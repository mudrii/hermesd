from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from hermesd.collect.config import _duplicate_platform_credentials, _env_platform_credential_keys
from hermesd.collector import Collector
from hermesd.panels import render_panel
from hermesd.theme import Theme
from tests.conftest import render_to_str


def test_dangling_config_symlink_retains_root_yaml_until_target_returns(
    hermes_home: Path,
) -> None:
    target = hermes_home.parent / "dotfiles.yaml"
    target.write_text("model: {default: saved-model}\nlocal_runtime: {enabled: true}\n")
    (hermes_home / "config.yaml").symlink_to(target)

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().config.model == "saved-model"
        target.unlink()
        for _ in range(2):
            state = collector.collect()
            assert "config" in state.health.failed_sources
            assert state.config.model == "saved-model"
            assert state.operations.local_runtime.config_enabled

        target.write_text("model: {default: restored-model}\n")
        state = collector.collect()
        assert "config" not in state.health.failed_sources
        assert state.config.model == "restored-model"


def test_explicit_empty_config_yaml_clears_overrides_after_truncated_write(
    hermes_home: Path,
) -> None:
    config = hermes_home / "config.yaml"
    config.write_text("model: {default: saved-model}\nlocal_runtime: {enabled: true}\n")

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().config.model == "saved-model"
        config.write_text("")
        truncated = collector.collect()
        assert "config" in truncated.health.failed_sources
        assert truncated.config.model == "saved-model"
        assert truncated.operations.local_runtime.config_enabled

        config.write_text("{}\n")
        cleared = collector.collect()
        assert "config" not in cleared.health.failed_sources
        assert not cleared.config.model
        assert not cleared.operations.local_runtime.config_enabled


def test_config_missing_grace_preserves_the_mapping_through_a_blank_rewrite(
    hermes_home: Path,
) -> None:
    config = hermes_home / "config.yaml"
    config.write_text("model: {default: saved-model}\nlocal_runtime: {enabled: true}\n")

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().config.model == "saved-model"
        config.unlink()
        assert "config" in collector.collect().health.failed_sources

        config.touch()
        rewriting = collector.collect()
        assert "config" in rewriting.health.failed_sources
        assert rewriting.config.model == "saved-model"
        assert rewriting.operations.local_runtime.config_enabled

        config.write_text("{}\n")
        recovered = collector.collect()
        assert "config" not in recovered.health.failed_sources
        assert not recovered.config.model
        assert not recovered.operations.local_runtime.config_enabled


def test_install_path_evidence_is_scoped_to_local_default_home(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alternate = hermes_home.parent / "mounted-home"
    alternate.mkdir()
    missing = hermes_home.parent / "missing-install"
    linked = hermes_home.parent / "linked-install"
    linked.symlink_to(missing)
    payload = {"update": {"installs": {"a": {"path": str(missing)}, "b": {"path": str(linked)}}}}
    for root in (hermes_home, alternate):
        (root / "config.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setattr("hermesd.collector.default_hermes_home", lambda: hermes_home)

    with closing(Collector(hermes_home)) as local, closing(Collector(alternate)) as mounted:
        assert local.collect().config.stale_update_installs_count == 1
        assert mounted.collect().config.stale_update_installs_count == 0


def test_shared_metrics_distinguishes_open_and_retained_consent_windows(hermes_home: Path) -> None:
    db = hermes_home / "telemetry" / "shared_metrics" / "metrics.sqlite3"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(
            "CREATE TABLE send_consent_windows (id INTEGER, opened_at TEXT, closed_at TEXT);"
            "INSERT INTO send_consent_windows VALUES (1, '2026-01-01', '2026-02-01');"
            "INSERT INTO send_consent_windows VALUES (2, '2026-03-01', NULL);"
        )

    with closing(Collector(hermes_home)) as collector:
        metrics = collector.collect().integrations

    assert metrics.shared_metrics_consent_windows == 2
    assert metrics.shared_metrics_open_consent_windows == 1


def test_mcp_event_renewal_horizon_is_separate_from_grant_expiry(hermes_home: Path) -> None:
    now = 1_800_000_000.0

    def grant(issued_seconds_ago: float, refresh_in_seconds: float) -> dict[str, object]:
        return {
            "granted_at": now - issued_seconds_ago,
            "refresh_before": datetime.fromtimestamp(now + refresh_in_seconds, UTC).isoformat(),
            "subscription_id": "PRIVATE_SUBSCRIPTION_IDENTIFIER",
            "url": "https://example.test/PRIVATE_CALLBACK_PATH",
        }

    (hermes_home / "mcp_event_subscriptions.json").write_text(
        json.dumps(
            {
                "elapsed_lifetime": grant(600, 120),
                "one_minute_headroom": grant(5, 45),
                "past_renewal_horizon": grant(600, -1),
                "not_due": grant(30, 600),
                "no_expiry": {"granted_at": now, "refresh_before": None},
                "explicitly_expired": {**grant(600, -1), "expires_at": now - 1},
                "cursor_only": {"cursor": "fixture-cursor"},
                "old_grant": {"refresh_before": grant(30, 600)["refresh_before"]},
                "invalid_expiry": {"granted_at": now, "refresh_before": "unreadable date"},
            }
        ),
        encoding="utf-8",
    )

    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        state = collector.collect()

    assert state.integrations.mcp_event_subscription_count == 9
    assert state.integrations.mcp_event_subscription_expired_count == 2
    assert state.integrations.mcp_event_subscription_renewal_due_count == 5
    detail = render_to_str(render_panel(7, state, Theme(), detail=True), width=160, no_color=True)
    assert "5 renewal due" in detail
    assert "2 expired" in detail
    snapshot = state.model_dump_json()
    assert "PRIVATE_SUBSCRIPTION_IDENTIFIER" not in snapshot
    assert "PRIVATE_CALLBACK_PATH" not in snapshot


def test_outbound_webhook_signing_references_are_separate_from_inline_secrets(
    hermes_home: Path,
) -> None:
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "hooks": {
                    "outbound": [
                        {"url": "https://hooks.example.test/inline", "secret": "INLINE_TEST_VALUE"},
                        {
                            "url": "https://hooks.example.test/ambient",
                            "secret_env": "PRIVATE_TEST_VARIABLE_NAME",
                            "secret": "IGNORED_INLINE_TEST_VALUE",
                        },
                        {"url": "https://hooks.example.test/plain"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()

    assert state.config.outbound_webhook_count == 3
    assert state.config.outbound_webhook_signed_count == 1
    assert state.config.outbound_webhook_signing_ref_count == 1
    assert "PRIVATE_TEST_VARIABLE_NAME" not in state.model_dump_json()
    assert "INLINE_TEST_VALUE" not in state.model_dump_json()
    detail = render_to_str(render_panel(5, state, Theme(), detail=True), width=160, no_color=True)
    assert "1 with inline signing" in detail
    assert "1 with a secret reference" in detail


@pytest.mark.parametrize(
    ("host", "url", "enabled", "public_bind", "public_url"),
    [
        ("[::1]", "", True, False, False),
        ("0:0:0:0:0:0:0:1", "https://gateway.example.test/webapp/", True, False, True),
        ("[::]", "", True, True, False),
        ("localhost", "https://gateway.example.test:wrong/webapp", False, False, False),
    ],
)
def test_webapp_distinguishes_public_binds_and_valid_proxy_urls(
    hermes_home: Path, host: str, url: str, enabled: bool, public_bind: bool, public_url: bool
) -> None:
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump({"webapp": {"enabled": True, "host": host, "public_url": url}}),
        encoding="utf-8",
    )

    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()

    assert state.config.webapp_enabled is enabled
    assert state.config.webapp_public_bind is public_bind
    assert state.config.webapp_public_url_configured is public_url


@pytest.mark.parametrize(
    ("own_client", "client_id", "portal", "registered"),
    [
        (True, "agent:owned", "https://portal.example.test", True),
        (False, "agent:old", "https://portal.example.test", False),
        (True, "dashboard:shared", "https://portal.example.test", False),
        ("true", "agent:typed", "https://portal.example.test", False),
        (True, "agent:missing-portal", "", False),
    ],
)
def test_webapp_registration_requires_own_portal_client(
    hermes_home: Path, own_client: object, client_id: str, portal: str, registered: bool
) -> None:
    webapp = hermes_home / "webapp"
    webapp.mkdir()
    (webapp / "sign-in-registration.json").write_text(
        json.dumps({"own_client": own_client, "client_id": client_id, "portal": portal}),
        encoding="utf-8",
    )

    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()

    assert state.config.webapp_sign_in_registered is registered
    assert client_id not in state.model_dump_json()


@pytest.mark.parametrize("lsp", [{}, {"enabled": False}])
def test_lsp_defaults_on_for_local_config(hermes_home: Path, lsp: dict[str, bool]) -> None:
    (hermes_home / "config.yaml").write_text(yaml.safe_dump({"lsp": lsp}), encoding="utf-8")

    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()

    assert state.config.lsp_enabled is lsp.get("enabled", True)


@pytest.mark.parametrize("spend_limit", [0, 1.25])
def test_paid_mcp_requires_positive_cost_and_positive_limit_for_budget(
    hermes_home: Path, spend_limit: float
) -> None:
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "mcp_servers": {
                    "paid": {
                        "tool_costs": {"tool": {"credits": [0, 1]}},
                        "spend_limit": spend_limit,
                    },
                    "free": {"tool_costs": {"tool": 0}, "spend_limit": 0},
                    "limit_only": {"spend_limit": 5},
                }
            }
        ),
        encoding="utf-8",
    )

    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()

    assert state.config.mcp_paid_server_count == 1
    assert state.config.mcp_spend_limit_configured is (spend_limit > 0)


def test_builtin_platform_credential_detection_emits_only_supported_key_names() -> None:
    mapping = {
        "IRC_SERVER_PASSWORD": "irc",
        "IRC_NICKSERV_PASSWORD": "irc",
        "A2A_BEARER_TOKEN": "a2a",
        "A2A_PEER_TOKENS": "a2a",
        "A2A_PUSH_SECRET": "a2a",
        "PHOTON_SIDECAR_TOKEN": "photon",
        "TEAMS_GRAPH_ACCESS_TOKEN": "teams",
        "BUZZ_CREDENTIALS_FILE": "buzz",
    }
    keys = _env_platform_credential_keys(
        "\n".join(f"{key}=PRIVATE_TEST_CREDENTIAL" for key in mapping)
        + "\nIRC_SASL_PASSWORD=unused\nA2A_AUTH_TOKEN=unused\n"
    )
    assert keys == mapping.keys()
    duplicates = _duplicate_platform_credentials([("one", keys), ("two", keys)])
    assert {result.key: result.platform for result in duplicates} == mapping
    assert all("PRIVATE_TEST_CREDENTIAL" not in result.model_dump_json() for result in duplicates)


def test_disabled_provider_endpoints_do_not_shadow_builtin_providers(hermes_home: Path) -> None:
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "openai": {"base_url": "https://disabled.example.test", "enabled": False},
                    "anthropic": {"base_url": "https://disabled.example.test", "enabled": "off"},
                    "mistral": {"base_url": "https://active.example.test"},
                }
            }
        ),
        encoding="utf-8",
    )

    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()

    assert state.config.shadowed_builtin_providers == ["mistral"]


def test_retired_nested_reset_is_acknowledged_only_with_installed_enabled_plugin(
    hermes_home: Path,
) -> None:
    name = "hermes-session-reset-policy"
    cfg = {
        "session_reset": {"mode": "none"},
        "gateway": {"session_reset": {"mode": "daily"}},
        "plugins": {"enabled": [name], "disabled": []},
    }
    config_path = hermes_home / "config.yaml"
    config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    with closing(Collector(hermes_home)) as collector:
        missing = collector.collect().config.retired_session_reset_warning
        assert "gateway.session_reset.mode=daily" in missing

        manifest = hermes_home / "plugins" / name / "plugin.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(f"name: {name}\n", encoding="utf-8")
        assert collector.collect().config.retired_session_reset_warning == ""

        cfg["plugins"]["disabled"] = [name]
        config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        assert (
            "gateway.session_reset.mode=daily"
            in collector.collect().config.retired_session_reset_warning
        )
