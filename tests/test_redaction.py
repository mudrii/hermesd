from __future__ import annotations

import pytest

from hermesd.collect.redaction import (
    _DigestRedactionMemo,
    _redact_bare_credentials,
    _redact_command_string,
    _redact_malformed_url,
    _redact_secret_args,
    _redact_secret_structure,
    _redact_secret_text,
    _redact_secret_text_memo,
    _redact_secret_url,
    _safe_exception_text,
    clear_redaction_memo,
)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("GET https://api.telegram.org/bot123456789:AAHfakeTOKENabcdefghij/getUpdates", "AAHfake"),
        ("DB_PASSWORD=hunter2", "hunter2"),
        ("POSTGRES_PASSWORD: s3cr3tvalue", "s3cr3tvalue"),
        ("error sk-ant-api03-abcdefghijklmnop here", "abcdefghijklmnop"),
        ("Cookie: session=abc123", "abc123"),
        ("Set-Cookie: sid=zz9plural; Path=/", "zz9plural"),
        ("post https://discord.com/api/webhooks/123456/abcDEFtoken failed", "abcDEFtoken"),
        ("post https://hooks.slack.com/services/T000/B000/XXXXsecret failed", "XXXXsecret"),
        ("https://s3.amazonaws.com/b/k?X-Amz-Signature=abcsig&X-Amz-Date=1", "abcsig"),
        ("credentials=foo-cred", "foo-cred"),
        ("passphrase=bar-phrase", "bar-phrase"),
        ("my_passphrase: hidden-one", "hidden-one"),
    ],
)
def test_redact_secret_text_scrubs_credential_shapes(text: str, secret: str) -> None:
    redacted = _redact_secret_text(text)
    assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_redact_secret_url_keeps_non_secret_path_parts() -> None:
    assert _redact_secret_url("https://hooks.slack.com/services/T000/B000/XXXXsecret") == (
        "https://hooks.slack.com/services/T000/B000/[REDACTED]"
    )
    assert _redact_secret_url("https://api.telegram.org/bot123:AAHabcdef/getUpdates") == (
        "https://api.telegram.org/bot[REDACTED]/getUpdates"
    )
    assert _redact_secret_url("https://discord.com/api/webhooks/123456/tok?wait=true") == (
        "https://discord.com/api/webhooks/123456/[REDACTED]?wait=true"
    )
    assert _redact_secret_url("https://example.com/services/a/b/c") == (
        "https://example.com/services/a/b/c"
    )


@pytest.mark.parametrize(
    "text",
    [
        "password reset failed",
        "enter your password: ",
        "task-scheduler-component-name",
        "work-in-progress-branch",
        "cookie jar is empty",
    ],
)
def test_redact_secret_text_leaves_prose_visible(text: str) -> None:
    assert _redact_secret_text(text) == text


def test_redact_bare_credentials_requires_token_boundary() -> None:
    assert _redact_secret_text("ask-abcdefghijklmnop") == "ask-abcdefghijklmnop"
    assert _redact_secret_text("(sk-abcdefghijklmnop)") == "([REDACTED])"
    # Chat-controlled free text keeps matching glued prefixes.
    assert _redact_bare_credentials("Ask-abcdefghijklmnop") == "A[REDACTED]"


def test_redact_secret_structure_redacts_password_and_cookie_keys() -> None:
    assert _redact_secret_structure(
        {"DB_PASSWORD": "x", "my_passphrase": "y", "cookie": "z", "name": "ok"}
    ) == {
        "DB_PASSWORD": "[REDACTED]",
        "my_passphrase": "[REDACTED]",
        "cookie": "[REDACTED]",
        "name": "ok",
    }


def test_truncated_structured_secret_hides_tail() -> None:
    assert _redact_secret_text('token={"a":"sec') == "token=[REDACTED]"


def test_secret_key_without_value_is_untouched() -> None:
    assert _redact_secret_text("token=") == "token="


def test_redact_url_userinfo_with_ipv6_host() -> None:
    assert _redact_secret_url("https://u:p@[::1]:8080/x") == "https://[REDACTED]@[::1]:8080/x"


def test_malformed_url_without_scheme_separator_is_fully_redacted() -> None:
    assert _redact_malformed_url("user:pw@[::1") == "[REDACTED]"


def test_malformed_url_keeps_non_secret_query_pair() -> None:
    redacted = _redact_secret_url("https://u:p@[::1/x?page=2&token=abc")
    assert "page=2" in redacted
    assert "token=[REDACTED]" in redacted
    assert "u:p" not in redacted


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Bearer abc", "Authorization: [REDACTED]"),
        ("authorization=Bearer abc, x=1", "authorization=[REDACTED], x=1"),
        ("token: Bearer abc [REDACTED] tail", "token: [REDACTED]"),
    ],
)
def test_bearer_value_under_secret_key_leaves_no_stray_bracket(text: str, expected: str) -> None:
    assert _redact_secret_text(text) == expected


def test_secret_text_value_regex_is_linear_on_long_whitespace_runs() -> None:
    import time

    payload_text = "token=a" + (" " * 8000) + "x"
    payload_url = "token=a" + (" " * 8000) + "https://example.invalid/ok"

    start = time.perf_counter()
    out_text = _redact_secret_text(payload_text)
    out_url = _redact_secret_text(payload_url)
    elapsed = time.perf_counter() - start

    assert out_text == "token=[REDACTED]"
    assert out_url == "token=[REDACTED]" + (" " * 8000) + "https://example.invalid/ok"
    assert elapsed < 0.25


def test_redacted_prefix_does_not_short_circuit_compound_secret_value() -> None:
    redacted = _redact_secret_text("auth=sk-abcdef123456:my_real_secret_key")
    assert redacted == "auth=[REDACTED]"
    assert "my_real_secret_key" not in redacted


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("https://app.example/cb?foo=1#access_token=mysecretvalue", "mysecretvalue"),
        ("fetching https://proxy.local/?target=https://admin:hunter2@internal/api", "hunter2"),
        (
            "fetching https://proxy.local/?target=https%3A%2F%2Fadmin%3Ahunter2%40internal%2Fapi",
            "hunter2",
        ),
        ("https://[::1/bot123456:SECRET_TOKEN/getMe", "SECRET_TOKEN"),
        ("https://[::1/cb#access_token=FRAGSECRET", "FRAGSECRET"),
        ("err https://user:pass,with,comma@host/api", "pass,with,comma"),
    ],
)
def test_redact_secret_text_closes_url_fragment_nested_and_comma_bypasses(
    text: str, secret: str
) -> None:
    redacted = _redact_secret_text(text)
    assert secret not in redacted
    assert "[REDACTED]" in redacted


@pytest.mark.parametrize(
    ("argv", "secret"),
    [
        (["bash", "-c", "FOO=1; OPENAI_API_KEY=sk-1234567890abcdef python app.py"], "1234567890"),
        (
            [
                "bash",
                "-c",
                "echo hi; curl -H 'Authorization: Bearer mysecret12345' https://user:pass@api.example.com",
            ],
            "mysecret12345",
        ),
        (["curl", "-HAuthorization: Bearer mysecret12345", "https://example.com"], "mysecret12345"),
        (["mysql", "-pSuperSecret123", "mydb"], "SuperSecret123"),
        (["curl", "-u", "admin:hunter2", "https://example.com"], "hunter2"),
        (["curl", "-uadmin:hunter2", "https://example.com"], "hunter2"),
        (["npx", "-y", "srv", "ghp_1234567890abcdef123456"], "1234567890abcdef"),
    ],
)
def test_redact_secret_args_closes_shell_and_attached_flag_bypasses(
    argv: list[str], secret: str
) -> None:
    redacted = " ".join(_redact_secret_args(argv))
    assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_redact_secret_args_preserves_numeric_attached_port_flag() -> None:
    assert _redact_secret_args(["ssh", "-p2222", "host"]) == ["ssh", "-p2222", "host"]


def test_redact_command_string_scrubs_inline_shell_secrets() -> None:
    cmd = "bash -c 'curl -H \"Authorization: Bearer tok999\" https://u:pw@api.example/v1'"
    redacted = _redact_command_string(cmd)
    assert "tok999" not in redacted
    assert "pw" not in redacted


@pytest.mark.parametrize(
    ("token", "leak"),
    [
        ("xapp-1-A0123456789-abcdefghijkl", "abcdefghijkl"),
        ("AIzaSyD1234567890abcdefghijklmnopqrstuv", "1234567890abcdef"),
        ("AKIAIOSFODNN7EXAMPLE", "IOSFODNN7EXAMPLE"),
        ("ASIAIOSFODNN7EXAMPLE", "IOSFODNN7EXAMPLE"),
        ("gsk_1234567890abcdefghijklmno", "1234567890abcdef"),
        ("hf_1234567890abcdefghijklmno", "1234567890abcdef"),
        ("glpat-1234567890abcdef", "1234567890abcdef"),
        ("123456789:AAHfakeTOKENabcdefghijklm", "AAHfakeTOKEN"),
    ],
)
def test_redact_bare_credentials_covers_common_provider_prefixes(token: str, leak: str) -> None:
    redacted = _redact_secret_text(f"leaked {token} here")
    assert leak not in redacted
    assert "[REDACTED]" in redacted


def test_redaction_memo_does_not_retain_raw_secret_keys_and_clears() -> None:
    secret = "sk-live-DIGESTKEYSECRET0123456789"
    out = _redact_secret_text(f"api_key={secret}")
    assert secret not in out
    # Only digests are stored as keys, never the raw unredacted input.
    assert all(secret not in str(k) for k in _redact_secret_text_memo._entries)
    clear_redaction_memo()
    assert _redact_secret_text_memo.cache_info().currsize == 0


def test_redaction_memo_keys_are_local_to_each_cache() -> None:
    first = _DigestRedactionMemo(maxsize=2)
    second = _DigestRedactionMemo(maxsize=2)
    sample = "password=fixture-value"

    assert first(sample) == second(sample) == "password=[REDACTED]"
    assert first._entries.keys().isdisjoint(second._entries)
    assert first(sample) == "password=[REDACTED]"
    assert first.cache_info().hits == 1


def test_safe_exception_text_bounds_and_redacts_huge_exception() -> None:
    exc = RuntimeError("token=a" + (" " * 10000) + "x")
    rendered = _safe_exception_text(exc)
    assert rendered.startswith("RuntimeError: token=[REDACTED]")
    assert len(rendered) <= 220
