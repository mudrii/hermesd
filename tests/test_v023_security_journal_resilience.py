"""Security readers preserve last-good summaries independently."""

import json
from pathlib import Path
from typing import BinaryIO

import pytest

from hermesd.collect import security
from hermesd.collector import Collector

_SECURITY_SOURCES = {
    "shell_hook_allowlist",
    "vault",
    "mcp_event_subscriptions",
    "telegram_flood_cooldowns",
}


@pytest.mark.parametrize(
    ("broken_file", "failed_source", "affected_field"),
    [
        ("shell-hooks-allowlist.json", "shell_hook_allowlist", "shell_hook_allowlist_count"),
        ("mcp_event_subscriptions.json", "mcp_event_subscriptions", "mcp_event_subscription_count"),
        (
            "telegram_flood_cooldown_123.json",
            "telegram_flood_cooldowns",
            "telegram_flood_active_count",
        ),
    ],
)
def test_security_journal_failure_does_not_freeze_other_sources(
    tmp_path: Path, broken_file: str, failed_source: str, affected_field: str
) -> None:
    now = 1_790_000_000.0
    hook = tmp_path / "shell-hooks-allowlist.json"
    mcp = tmp_path / "mcp_event_subscriptions.json"
    telegram = tmp_path / "telegram_flood_cooldown_123.json"

    def write_journals(count: int) -> None:
        hook.write_text(json.dumps({"approvals": [{"command": "echo ready"}] * count}))
        mcp.write_text(
            json.dumps({f"route-{n}": {"secret": "private-mcp-value"} for n in range(count)})
        )
        telegram.write_text(json.dumps({"until": {str(n): now + 120 for n in range(count)}}))

    write_journals(1)
    collector = Collector(tmp_path, clock=lambda: now)
    try:
        first = collector.collect()
        assert getattr(first.integrations, affected_field) == 1
        assert failed_source not in first.health.failed_sources

        write_journals(2)
        (tmp_path / broken_file).write_text('{"private-value":')
        stale = collector.collect()
        assert _SECURITY_SOURCES.intersection(stale.health.failed_sources) == {failed_source}
        for field in (
            "shell_hook_allowlist_count",
            "mcp_event_subscription_count",
            "telegram_flood_active_count",
        ):
            assert getattr(stale.integrations, field) == (1 if field == affected_field else 2)
        assert "private-value" not in stale.model_dump_json()
        assert "private-mcp-value" not in stale.model_dump_json()

        (tmp_path / broken_file).write_bytes(b" " * (security._MAX_TEXT_READ_BYTES + 1))
        oversized = collector.collect()
        assert _SECURITY_SOURCES.intersection(oversized.health.failed_sources) == {failed_source}
        assert getattr(oversized.integrations, affected_field) == 1

        (tmp_path / broken_file).unlink()
        absent = collector.collect()
        assert failed_source not in absent.health.failed_sources
        assert getattr(absent.integrations, affected_field) == 0
    finally:
        collector.close()


def test_vault_keyref_validates_storage_and_mode_without_reading_vault_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    keyref = vault / "vault.keyref"
    keyref.write_text(
        json.dumps({"storage": "keychain", "account": "private-pointer", "vault_dir": str(vault)})
    )
    keyref.chmod(0o644)
    ciphertext = vault / "vault.json.enc"
    ciphertext.write_text("private-ciphertext")
    original_open = security._open_regular_file
    failures: set[Path] = set()

    def open_metadata(path: Path) -> BinaryIO:
        assert path.name not in {"vault.key", "vault.json.enc"}
        if path in failures:
            raise PermissionError("private-denied-value")
        return original_open(path)

    monkeypatch.setattr(security, "_open_regular_file", open_metadata)
    collector = Collector(tmp_path)
    try:
        loose = collector.collect()
        assert loose.integrations.vault_present
        assert loose.integrations.vault_key_storage == "keychain"
        assert loose.integrations.vault_key_mode_safe is False
        assert "private-pointer" not in loose.model_dump_json()

        keyref.chmod(0o600)
        assert collector.collect().integrations.vault_key_mode_safe is True

        failures.add(keyref)
        unreadable = collector.collect()
        assert _SECURITY_SOURCES.intersection(unreadable.health.failed_sources) == {"vault"}
        assert unreadable.integrations.vault_key_storage == "keychain"
        assert "private-denied-value" not in unreadable.model_dump_json()
        failures.clear()

        key = vault / "vault.key"
        key.write_text("private-master-key")
        key.chmod(0o600)
        keyref.write_text('{"storage": "keychain", "account": ""}')
        assert collector.collect().integrations.vault_key_storage == "file"

        key.unlink()
        invalid = collector.collect()
        assert _SECURITY_SOURCES.intersection(invalid.health.failed_sources) == {"vault"}
        assert "private-master-key" not in invalid.model_dump_json()
    finally:
        collector.close()
