from __future__ import annotations

import json
import os
import shlex
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermesd.collect.desktop_plugins import read_desktop_plugins
from hermesd.collect.redaction import _redact_url_capped
from hermesd.collect.sessions import _parse_prompt_cache_clock, _parse_prompt_cache_routes
from hermesd.collector import Collector
from hermesd.file_cache import LastGoodFileCache


def test_managed_config_counts_each_aliased_mapping_path(hermes_home: Path) -> None:
    managed = hermes_home.parent / "managed.yaml"
    managed.write_text(
        "primary: &defaults\n  retries: 3\n"
        "secondary: *defaults\n"
        "third:\n  <<: *defaults\n  timeout: 30\n",
        encoding="utf-8",
    )

    with closing(Collector(hermes_home, managed_config_path=managed)) as collector:
        state = collector.collect()
        assert state.config.managed_config_present
        assert state.config.managed_locked_key_count == 4
        assert "managed_config" not in state.health.failed_sources


def test_url_display_omits_input_that_exceeds_redaction_budget() -> None:
    value = "https://example.test/" + "a" * 5000
    assert _redact_url_capped(value) == "[REDACTED]"


def test_desktop_origin_and_cache_route_export_only_redacted_display(hermes_home: Path) -> None:
    origin = "https://user:fixture-password@example.test/plugin"
    desktop_root = hermes_home / "desktop-plugins"
    plugin = desktop_root / "test-plugin"
    plugin.mkdir(parents=True)
    (plugin / "plugin.js").touch()
    (plugin / ".hermes-origin.json").write_text(json.dumps({"source": origin}), encoding="utf-8")

    (desktop,), _ = read_desktop_plugins(desktop_root, hermes_home)
    assert desktop.origin_source == "https://[REDACTED]@example.test/plugin"

    clock = _parse_prompt_cache_clock(json.dumps({"route": ["openai", origin, "fixture-model"]}))
    assert "fixture-password" not in clock["prompt_cache_route"]
    routes = _parse_prompt_cache_routes({origin: {"updated": 99}}).summarize(now=100)
    assert "fixture-password" not in routes.model_dump_json()


def test_sensitive_journals_reuse_safe_readouts_and_recalculate_age(hermes_home: Path) -> None:
    route_path = hermes_home / "cache" / "prompt_cache_routes.json"
    route_path.parent.mkdir(exist_ok=True)
    route_path.write_text(
        json.dumps({"openai|https://example.test/v1|model|implicit": {"updated": 90}}),
        encoding="utf-8",
    )
    migration_path = hermes_home / "backend_migration.json"
    migration_path.write_text(
        json.dumps({"state": "running", "new_address": "https://user:sample@example.test"}),
        encoding="utf-8",
    )
    now = 100.0
    cache = LastGoodFileCache()

    with closing(Collector(hermes_home, clock=lambda: now, file_cache=cache)) as collector:
        first = collector.collect()
        assert first.token_analytics.prompt_cache_routes.routes[0].age_seconds == 10
        assert first.migration.backend_migration_state == "running"
        assert str(route_path) not in cache._json_values
        assert str(migration_path) not in cache._json_values

        now = 105
        current = collector.collect()
        assert current.token_analytics.prompt_cache_routes.routes[0].age_seconds == 15

        migration_path.write_text("{", encoding="utf-8")
        stale = collector.collect()
        assert "backend_migration" in stale.health.failed_sources
        assert stale.migration.backend_migration_state == "running"


def test_desktop_inventory_reads_tagged_agent_sidecars(hermes_home: Path) -> None:
    plugin = hermes_home / "desktop-plugins" / "weather"
    plugin.mkdir(parents=True)
    (plugin / "plugin.js").touch()
    revision = "c" * 40
    (plugin / ".hermes-package.json").write_text(
        json.dumps({"package": "weather-agent", "catalogName": "weather", "sha": revision}),
        encoding="utf-8",
    )
    record = hermes_home / "desktop-installed-apps.json"
    record.write_text(json.dumps(["/Applications/Hermes.app"]), encoding="utf-8")
    cache = LastGoodFileCache()

    with closing(Collector(hermes_home, file_cache=cache)) as collector:
        state = collector.collect().skills_memory

    assert state.desktop_installed_app_count == 1
    assert not cache.last_read_failed(record)
    (half,) = state.desktop_plugins
    assert half.paired_agent_plugin == "weather-agent"
    assert half.origin_source == "weather"
    assert half.package_version == revision


@pytest.mark.parametrize("failure", ["oversized", "entry_limit", "alias_paths", "invalid_yaml"])
def test_managed_config_failure_keeps_last_good_while_local_config_refreshes(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    managed = hermes_home.parent / "managed.yaml"
    managed.write_text("model:\n  provider: fixture\n", encoding="utf-8")
    local = hermes_home / "config.yaml"
    local.write_text("model:\n  default: first\n", encoding="utf-8")
    monkeypatch.setattr("hermesd.collect.security._MAX_TEXT_READ_BYTES", 128)
    monkeypatch.setattr(
        "hermesd.collect.security._MANAGED_CONFIG_MAX_ITEMS", 20 if failure == "alias_paths" else 10
    )

    with closing(Collector(hermes_home, managed_config_path=managed)) as collector:
        first = collector.collect()
        assert first.config.managed_locked_key_count == 1

        changed = {
            "oversized": "model: second\n# " + " " * 150,
            "entry_limit": "".join(f"a{i}: 1\n" for i in range(6)),
            "alias_paths": "defaults: &d {a: 1, b: 2, c: 3}\n"
            + "".join(f"group{i}: *d\n" for i in range(5)),
            "invalid_yaml": "policy: [PRIVATE_FIXTURE_VALUE\n",
        }
        managed.write_text(changed[failure], encoding="utf-8")
        local.write_text("model:\n  default: second\n", encoding="utf-8")
        stale = collector.collect()
        assert "managed_config" in stale.health.failed_sources
        if failure == "alias_paths":
            assert "traversal limit" in stale.health.errors["managed_config"]
        assert "config" not in stale.health.failed_sources
        assert stale.config.model == "second"
        assert stale.config.managed_config_present
        assert stale.config.managed_locked_key_count == 1
        assert "PRIVATE_FIXTURE_VALUE" not in stale.model_dump_json()

        managed.write_text("retries: 3\ntimeout: 30\n", encoding="utf-8")
        refreshed = collector.collect()
        assert "managed_config" not in refreshed.health.failed_sources
        assert refreshed.config.managed_locked_key_count == 2


def test_shell_hook_approvals_check_only_confined_script_mtime(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(hermes_home.parent))
    hooks = hermes_home / "hooks"
    hooks.mkdir()
    changed = hooks / "edited hook.py"
    unchanged = hooks / "unchanged.sh"
    outside = hermes_home.parent / "outside"
    outside.mkdir()
    external = outside / "external.sh"
    linked = hooks / "linked"
    linked.symlink_to(outside, target_is_directory=True)
    now = 1_800_000_000.0
    for path in (changed, unchanged, external):
        path.touch()
        os.utime(path, (now, now))

    commands = [
        (shlex.join(["python3", str(changed), "PRIVATE_HOOK_ARGUMENT"]), now - 60),
        ("~/.hermes/hooks/unchanged.sh", now - 60),
        (str(unchanged), now),
        (str(external), now - 60),
        (str(linked / external.name), now - 60),
        ("hooks/unchanged.sh", now - 60),
        ("echo PRIVATE_HOOK_ARGUMENT", None),
    ]
    (hermes_home / "shell-hooks-allowlist.json").write_text(
        json.dumps(
            {
                "approvals": [
                    {
                        "event": "pre_llm_call",
                        "command": command,
                        "approved_at": datetime.fromtimestamp(now - 60, UTC).isoformat(),
                        "script_mtime_at_approval": (
                            datetime.fromtimestamp(mtime, UTC).isoformat().replace("+00:00", "Z")
                            if mtime is not None
                            else None
                        ),
                    }
                    for command, mtime in commands
                ]
            }
        ),
        encoding="utf-8",
    )

    unavailable_managed = hermes_home.parent / "unconfigured-managed.yaml"
    with closing(Collector(hermes_home, managed_config_path=unavailable_managed)) as collector:
        state = collector.collect()

    assert state.integrations.shell_hook_allowlist_present
    assert state.integrations.shell_hook_allowlist_count == len(commands)
    assert state.integrations.shell_hook_mtime_drift_count == 2
    assert "PRIVATE_HOOK_ARGUMENT" not in state.model_dump_json()
