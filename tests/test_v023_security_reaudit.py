"""Acceptance checks for confined and bounded security posture reads."""

from __future__ import annotations

import json
import os
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from hermesd.collect import common, security
from hermesd.collect.skills import _skill_frontmatter
from hermesd.collector import Collector
from hermesd.file_cache import LastGoodFileCache
from hermesd.theme import load_theme


def test_yaml_readers_reject_plain_documents_past_the_item_limit(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(common, "_MAX_YAML_ITEMS", 12, raising=False)
    config = hermes_home / "config.yaml"
    original = "display: {skin: ares}\nmodel: original\n"
    config.write_text(original)
    cache = LastGoodFileCache()
    assert cache.read_yaml_mapping(config)["model"] == "original"
    assert load_theme(hermes_home).skin_name == "ares"

    config.write_text("display: {skin: default}\nmodel: changed\n" + "notes: [a, b, c, d, e, f]\n")
    card = hermes_home / "SKILL.md"
    card.write_text("---\n" + config.read_text() + "---\n")
    assert cache.read_yaml_mapping(config)["model"] == "original"
    assert cache.last_read_failed(config)
    assert load_theme(hermes_home).skin_name == "ares"
    assert _skill_frontmatter(card, hermes_home) == {}


@pytest.mark.parametrize("command_uses_alias", [False, True])
def test_approved_hook_reports_changes_and_deletion_under_a_symlinked_home(
    tmp_path: Path, command_uses_alias: bool
) -> None:
    root = tmp_path / "real"
    hooks = root / "hooks"
    hooks.mkdir(parents=True)
    script = hooks / "sample.sh"
    script.touch()
    os.utime(script, (100, 100))
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    command = alias / "hooks" / script.name if command_uses_alias else script.resolve()
    (root / "shell-hooks-allowlist.json").write_text(
        json.dumps({"approvals": [{"command": str(command), "script_mtime_at_approval": 100}]})
    )

    with closing(Collector(alias)) as collector:
        assert collector.collect().integrations.shell_hook_mtime_drift_count == 0
        os.utime(script, (110, 110))
        assert collector.collect().integrations.shell_hook_mtime_drift_count == 1
        script.unlink()
        assert collector.collect().integrations.shell_hook_mtime_drift_count == 1


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory"])
def test_non_regular_shell_hook_journal_keeps_last_good_posture(
    hermes_home: Path, kind: str
) -> None:
    approval = hermes_home / "shell-hooks-allowlist.json"
    approval.write_text('{"approvals": [{"command": "demo"}]}')
    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().integrations.shell_hook_allowlist_count == 1
        approval.unlink()
        if kind == "fifo":
            os.mkfifo(approval)
        elif kind == "symlink":
            approval.symlink_to(hermes_home / "another.json")
        else:
            approval.mkdir()

        state = collector.collect()
        assert "shell_hook_allowlist" in state.health.failed_sources
        assert state.integrations.shell_hook_allowlist_count == 1


@pytest.mark.parametrize("failure", ["sign-in", "lsp"])
def test_unreadable_profile_posture_keeps_last_good(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    sign_in = hermes_home / "webapp" / "sign-in-registration.json"
    sign_in.parent.mkdir()
    sign_in.write_text(
        '{"own_client": true, "client_id": "agent:example", "portal": "https://example.test"}'
    )
    lsp = hermes_home / "lsp" / "bin"
    lsp.mkdir(parents=True)
    (lsp / "fixture-lsp").touch()

    with closing(Collector(hermes_home)) as collector:
        first = collector.collect()
        assert first.config.webapp_sign_in_registered
        assert first.config.lsp_installed_servers == ["fixture-lsp"]

        if failure == "sign-in":
            sign_in.write_text("{")
        else:
            scandir = os.scandir

            def fail_lsp_scan(path: Path):
                if path == lsp:
                    raise PermissionError("fixture LSP directory denied")
                return scandir(path)

            monkeypatch.setattr(security.os, "scandir", fail_lsp_scan)

        state = collector.collect()
        assert "config_profile_posture" in state.health.failed_sources
        assert state.config.webapp_sign_in_registered
        assert state.config.lsp_installed_servers == ["fixture-lsp"]


def test_telegram_matches_have_their_own_scan_budget(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(3):
        (hermes_home / f"other-{index}.json").touch()
    for name in ("123", "456"):
        (hermes_home / f"telegram_flood_cooldown_{name}.json").write_text(
            '{"until": {"fixture-chat": 200}}'
        )
    scandir = os.scandir

    @contextmanager
    def in_name_order(path: Path):
        with scandir(path) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name))

    monkeypatch.setattr(security.os, "scandir", in_name_order)
    monkeypatch.setattr(security, "_MAX_SCAN_ENTRIES", 1)
    assert security._read_telegram_flood_cooldowns(hermes_home, now=100) == (1, 100)


def test_vault_keeps_key_posture_when_its_directory_is_replaced(
    hermes_home: Path, tmp_path: Path
) -> None:
    vault = hermes_home / "vault"
    vault.mkdir()
    key = vault / "vault.key"
    key.touch(mode=0o600)

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().integrations.vault_key_storage == "file"
        moved = tmp_path / "outside-vault"
        vault.rename(moved)
        vault.symlink_to(moved, target_is_directory=True)

        state = collector.collect()
        assert "vault" in state.health.failed_sources
        assert state.integrations.vault_key_storage == "file"
