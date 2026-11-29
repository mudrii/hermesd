"""Acceptance checks for confined and bounded security posture reads."""

from __future__ import annotations

import errno
import json
import os
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermesd.__main__ import main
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
        if command_uses_alias:
            replacement = tmp_path / "replacement"
            replacement_script = replacement / "hooks" / script.name
            replacement_script.parent.mkdir(parents=True)
            replacement_script.touch()
            os.utime(replacement_script, (100, 100))
            alias.unlink()
            alias.symlink_to(replacement, target_is_directory=True)
            assert collector.collect().integrations.shell_hook_mtime_drift_count == 1
        script.unlink()
        assert collector.collect().integrations.shell_hook_mtime_drift_count == 1


@pytest.mark.parametrize("profile_name", [None, "coding"])
def test_cli_reads_approved_hook_drift_when_the_command_names_the_home_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], profile_name: str | None
) -> None:
    root = tmp_path / "real"
    alias = tmp_path / "alias"
    profile_parts = ("profiles", profile_name) if profile_name is not None else ()
    profile_home = root.joinpath(*profile_parts)
    script = profile_home / "hooks" / "sample.sh"
    script.parent.mkdir(parents=True)
    script.touch()
    os.utime(script, (110, 110))
    alias.symlink_to(root, target_is_directory=True)
    command = alias.joinpath(*profile_parts) / "hooks" / script.name
    (profile_home / "shell-hooks-allowlist.json").write_text(
        json.dumps({"approvals": [{"command": str(command), "script_mtime_at_approval": 100}]})
    )

    profile_args = ["--profile", profile_name] if profile_name is not None else []
    main(["--hermes-home", str(alias), "--snapshot-format", "json", *profile_args])

    integrations = json.loads(capsys.readouterr().out)["state"]["integrations"]
    assert integrations["shell_hook_mtime_drift_count"] == 1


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


def test_telegram_counts_all_deadlines_in_a_bounded_journal(hermes_home: Path) -> None:
    now = 1_800_000_000.0
    deadlines = {str(chat): now + 10 for chat in range(200)}
    deadlines["200"] = now + 299
    (hermes_home / "telegram_flood_cooldown_123.json").write_text(json.dumps({"until": deadlines}))

    with closing(Collector(hermes_home, clock=lambda: now)) as collector:
        state = collector.collect()

    assert "telegram_flood_cooldowns" not in state.health.failed_sources
    assert state.integrations.telegram_flood_active_count == 201
    assert state.integrations.telegram_flood_max_remaining_seconds == 299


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


def test_managed_config_permission_failure_preserves_lock_count(
    hermes_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = tmp_path / "managed.yaml"
    managed.write_text("model: fixture\n")
    opener = security._open_regular_file

    def restricted(path: Path):
        if path == managed:
            raise PermissionError("private-confined-fixture")
        return opener(path)

    with closing(Collector(hermes_home, managed_config_path=managed)) as collector:
        assert collector.collect().config.managed_locked_key_count == 1
        with monkeypatch.context() as patch:
            patch.setattr(security, "_open_regular_file", restricted)
            stale = collector.collect()
            assert "managed_config" in stale.health.failed_sources
            assert stale.config.managed_locked_key_count == 1
            assert "private-confined-fixture" not in stale.model_dump_json()
        managed.write_text("{}\n")
        current = collector.collect()
        assert "managed_config" not in current.health.failed_sources
        assert current.config.managed_locked_key_count == 0


def test_lsp_inventory_reports_only_confined_binary_shims(hermes_home: Path) -> None:
    lsp = hermes_home / "lsp" / "bin"
    lsp.mkdir(parents=True)
    binary = lsp / "fixture-server"
    binary.touch()
    (lsp / ".hidden").touch()
    (lsp / "not-a-binary").mkdir()
    (lsp / "confined-shim").symlink_to(binary)
    outside = hermes_home.parent / "outside.bin"
    outside.touch()
    (lsp / "external-shim").symlink_to(outside)

    with closing(Collector(hermes_home)) as collector:
        state = collector.collect()
        assert "config_profile_posture" not in state.health.failed_sources
        assert state.config.lsp_installed_servers == ["confined-shim", "fixture-server"]


@pytest.mark.parametrize(
    ("relative_path", "good", "malformed", "source", "field"),
    [
        (
            "shell-hooks-allowlist.json",
            '[{"command":"fixture"}]',
            '{"approvals":1}',
            "shell_hook_allowlist",
            "shell_hook_allowlist_count",
        ),
        (
            "mcp_event_subscriptions.json",
            '{"subscriptions":{"fixture":{}}}',
            "[]",
            "mcp_event_subscriptions",
            "mcp_event_subscription_count",
        ),
        (
            "mcp_event_subscriptions.json",
            '{"subscriptions":{"fixture":{}}}',
            '{"subscriptions":[]}',
            "mcp_event_subscriptions",
            "mcp_event_subscription_count",
        ),
        (
            "mcp_event_subscriptions.json",
            '{"subscriptions":{"fixture":{}}}',
            "1",
            "mcp_event_subscriptions",
            "mcp_event_subscription_count",
        ),
        (
            "telegram_flood_cooldown_123.json",
            '{"until":{"fixture":200}}',
            '{"until":[]}',
            "telegram_flood_cooldowns",
            "telegram_flood_active_count",
        ),
        (
            "telegram_flood_cooldown_123.json",
            '{"until":{"fixture":200}}',
            "[]",
            "telegram_flood_cooldowns",
            "telegram_flood_active_count",
        ),
    ],
)
def test_invalid_journal_shapes_preserve_the_prior_count(
    hermes_home: Path,
    relative_path: str,
    good: str,
    malformed: str,
    source: str,
    field: str,
) -> None:
    marker = hermes_home / relative_path
    marker.write_text(good)
    with closing(Collector(hermes_home, clock=lambda: 100)) as collector:
        assert getattr(collector.collect().integrations, field) == 1
        marker.write_text(malformed)
        state = collector.collect()
        assert source in state.health.failed_sources
        assert getattr(state.integrations, field) == 1


@pytest.mark.parametrize(("yaml_text", "count"), [("", 0), ("set: fixture\nunset: null\n", 1)])
def test_managed_config_counts_only_set_leaf_paths(
    tmp_path: Path, yaml_text: str, count: int
) -> None:
    managed = tmp_path / "managed.yaml"
    managed.write_text(yaml_text)

    assert security._read_managed_config(managed) == (True, count)


def test_non_mapping_managed_config_does_not_look_like_zero_locks(tmp_path: Path) -> None:
    managed = tmp_path / "managed.yaml"
    managed.write_text("[fixture]\n")

    with pytest.raises(RuntimeError, match="must be a YAML mapping"):
        security._read_managed_config(managed)


def test_managed_config_leaf_counter_rejects_recursive_mapping() -> None:
    contents: dict[object, object] = {}
    contents["fixture"] = contents

    with pytest.raises(RuntimeError, match="recursive YAML mapping"):
        security._count_leaf_keys(contents)


def test_security_metadata_refuses_a_parent_outside_the_profile(
    hermes_home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "advisory_banner_seen").touch()
    cache = hermes_home / "alternate-cache"
    cache.symlink_to(outside, target_is_directory=True)

    with pytest.raises(RuntimeError, match="path is outside its profile"):
        security._read_advisory_banner_seen(cache / "advisory_banner_seen", hermes_home)


def test_security_metadata_errors_hide_path_details(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = hermes_home / "advisory-banner"
    lstat = Path.lstat

    def restricted(path: Path) -> os.stat_result:
        if path == marker:
            raise PermissionError("fixture private path")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", restricted)
    with pytest.raises(RuntimeError, match=r"^Security advisory marker metadata is unreadable$"):
        security._read_advisory_banner_seen(marker, hermes_home)


def test_security_json_bounds_a_file_that_grows_after_metadata_read(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = hermes_home / "mcp_event_subscriptions.json"
    marker.write_text("{}")
    opener = security._open_regular_file

    def grow_after_stat(path: Path):
        marker.write_text(json.dumps({"subscriptions": {"fixture": {}}}))
        return opener(path)

    monkeypatch.setattr(security, "_MAX_TEXT_READ_BYTES", 16)
    monkeypatch.setattr(security, "_open_regular_file", grow_after_stat)
    with pytest.raises(RuntimeError, match="exceeds the byte limit"):
        security._read_mcp_event_subscriptions(marker, hermes_home, now=100)


@pytest.mark.parametrize(
    ("payload", "expected_count"),
    [
        ({}, 0),
        ({"allowlist": {"legacy": {"mtime": 10}, "other": None}}, 1),
        ([{"mtime": 10, "command": ""}, {"mtime": 10, "command": "'"}, None], 2),
    ],
)
def test_shell_hook_journal_accepts_legacy_shapes_and_inert_commands(
    hermes_home: Path, payload: object, expected_count: int
) -> None:
    marker = hermes_home / "shell-hooks-allowlist.json"
    marker.write_text(json.dumps(payload))

    assert security._read_shell_hooks_allowlist(marker, hermes_home) == (True, expected_count, 0)


@pytest.mark.skipif(os.name != "posix", reason="Shell hook drift uses POSIX file descriptors")
@pytest.mark.parametrize("blocked", ["profile", "directory", "symlink"])
def test_approved_hook_metadata_failures_are_distinguished_from_script_drift(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    directory = hermes_home / "hooks"
    directory.mkdir()
    script = directory / "fixture.sh"
    script.touch()
    os.utime(script, (100, 100))
    marker = hermes_home / "shell-hooks-allowlist.json"
    marker.write_text(json.dumps([{"script_path": str(script), "mtime": 100}]))
    open_fd = os.open

    def restricted(path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == hermes_home and blocked == "profile":
            raise PermissionError("fixture root denied")
        if path == directory.name and dir_fd is not None:
            if blocked == "symlink":
                raise OSError(errno.ELOOP, "fixture directory resolved to symlink")
            raise PermissionError("fixture child denied")
        return open_fd(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(security.os, "open", restricted)
    if blocked == "symlink":
        assert security._read_shell_hooks_allowlist(marker, hermes_home) == (True, 1, 0)
    else:
        description = "home" if blocked == "profile" else "metadata"
        with pytest.raises(RuntimeError, match=f"Approved shell hook {description} is unreadable"):
            security._read_shell_hooks_allowlist(marker, hermes_home)


def test_webapp_journal_with_wrong_json_shape_keeps_last_good_registration(
    hermes_home: Path,
) -> None:
    marker = hermes_home / "webapp" / "sign-in-registration.json"
    marker.parent.mkdir()
    marker.write_text(
        '{"own_client":true,"client_id":"agent:fixture","portal":"https://example.test"}'
    )

    with closing(Collector(hermes_home)) as collector:
        assert collector.collect().config.webapp_sign_in_registered
        marker.write_text("[]")
        degraded = collector.collect()

    assert "config_profile_posture" in degraded.health.failed_sources
    assert degraded.config.webapp_sign_in_registered


def test_ciphertext_keeps_vault_presence_when_keychain_reference_disappears(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = hermes_home / "vault"
    vault.mkdir()
    pointer = vault / "vault.keyref"
    pointer.write_text('{"storage":"keychain","account":"fixture"}')
    ciphertext = vault / "vault.json.enc"
    ciphertext.touch()
    opener = security._open_regular_file

    def disappear_before_open(path: Path):
        if path == pointer:
            pointer.unlink()
        else:
            pytest.fail("Vault ciphertext must be checked by metadata only")
        return opener(path)

    monkeypatch.setattr(security, "_open_regular_file", disappear_before_open)
    assert security._read_vault_status(vault, hermes_home) == (True, "", None)
    ciphertext.unlink()
    assert security._read_vault_status(vault, hermes_home) == (False, "", None)


def test_unrecognized_vault_storage_is_reported_as_unreadable(hermes_home: Path) -> None:
    vault = hermes_home / "vault"
    vault.mkdir()
    (vault / "vault.keyref").write_text('{"storage":"other"}')

    with pytest.raises(RuntimeError, match="invalid storage"):
        security._read_vault_status(vault, hermes_home)


def test_mcp_counts_iso_expiry_and_skips_non_records(hermes_home: Path) -> None:
    marker = hermes_home / "mcp_event_subscriptions.json"
    expires = datetime.fromtimestamp(100, UTC).isoformat()
    marker.write_text(json.dumps({"subscriptions": {"valid": {"expires_at": expires}, "skip": 1}}))

    assert security._read_mcp_event_subscriptions(marker, hermes_home, now=100) == (1, 1, 0)


def test_telegram_cooldowns_skip_missing_deadlines_and_disappearing_records(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = hermes_home / "telegram_flood_cooldown_gone.json"
    gone.write_text("{}")
    (hermes_home / "telegram_flood_cooldown_empty.json").write_text("{}")
    active = hermes_home / "telegram_flood_cooldown_active.json"
    active.write_text('{"until":{"active":1000,"expired":99,"invalid":"fixture"}}')
    opener = security._open_regular_file

    def disappear_before_open(path: Path):
        if path == gone:
            gone.unlink()
        return opener(path)

    monkeypatch.setattr(security, "_open_regular_file", disappear_before_open)
    assert security._read_telegram_flood_cooldowns(hermes_home, now=100) == (1, 300)


def test_unreadable_telegram_directory_keeps_last_good_summary(
    hermes_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = hermes_home / "telegram_flood_cooldown_fixture.json"
    marker.write_text('{"until":{"fixture":200}}')
    scandir = os.scandir

    def restricted(path: Path):
        if path == hermes_home:
            raise PermissionError("fixture private telegram directory")
        return scandir(path)

    assert security._read_telegram_flood_cooldowns(hermes_home / "absent", now=100) == (0, None)
    with closing(Collector(hermes_home, clock=lambda: 100)) as collector:
        assert collector.collect().integrations.telegram_flood_active_count == 1
        monkeypatch.setattr(security.os, "scandir", restricted)
        state = collector.collect()

    assert "telegram_flood_cooldowns" in state.health.failed_sources
    assert state.integrations.telegram_flood_active_count == 1
    assert state.health.errors["telegram_flood_cooldowns"] == (
        "RuntimeError: Telegram flood cooldown directory is unreadable"
    )
