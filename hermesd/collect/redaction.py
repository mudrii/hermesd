"""Secret redaction for URLs, argv, config values and log text."""

from __future__ import annotations

import collections
import hashlib
import json
import re
import shlex
import threading
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, unquote_plus, urlsplit, urlunsplit

from hermesd.collect.common import _strip_controls

_OAUTH_FIELD_NAMES = {"id_token", "access_token", "refresh_token"}


_API_KEY_FIELD_NAMES = {"api_key", "secret", "token", "user_token"}


# Canonical secret-key vocabulary, matched against normalized names
# (lowercase, `_` folded to `-` — see _secret_key_name).
_SECRET_KEY_NAMES = {
    "access-token",
    "api-key",
    "auth",
    "auth-token",
    "authorization",
    "bearer",
    "client-secret",
    "cookie",
    "credential",
    "credentials",
    "id-token",
    "key",
    "pass",
    "passphrase",
    "passwd",
    "password",
    "pin",
    "pwd",
    "refresh-token",
    "secret",
    "set-cookie",
    "token",
    "x-api-key",
    "user-token",
}


_SECRET_KEY_SUFFIXES = (
    "token",
    "key",
    "secret",
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "credential",
    "credentials",
    "cookie",
    "signature",
)


_SECRET_KEY_FUSED = {"apikey", "sessionid"}


def _secret_key_name(value: object) -> str:
    return str(value).strip().lower().replace("_", "-")


def _is_secret_key(normalized_key: str) -> bool:
    # Composed names match only at a `-` boundary (private-token, session-key),
    # so fused words like monkey or tokenize stay visible.
    if normalized_key in _SECRET_KEY_NAMES or normalized_key in _SECRET_KEY_FUSED:
        return True
    return any(normalized_key.endswith("-" + suffix) for suffix in _SECRET_KEY_SUFFIXES)


def _is_secret_url_query_key(key: str) -> bool:
    return _is_secret_key(_secret_key_name(key))


_SECRET_OPTION_NAMES = {
    "access-token",
    "api-key",
    "apikey",
    "auth",
    "auth-token",
    "authorization",
    "bearer",
    "client-secret",
    "credential",
    "h",
    "header",
    "id-token",
    "k",
    "key",
    "p",
    "pass",
    "passwd",
    "password",
    "pin",
    "pwd",
    "refresh-token",
    "secret",
    "t",
    "token",
    "u",
    "user",
    "x-api-key",
    "user-token",
}
_ATTACHED_SHORT_SECRET_FLAGS = frozenset({"h", "k", "p", "t", "u"})


def _normalize_secret_option_name(option: str) -> str:
    return option.lstrip("-").lower().replace("_", "-")


def _is_secret_option(option: str) -> bool:
    normalized = _normalize_secret_option_name(option)
    return normalized in _SECRET_OPTION_NAMES or _is_secret_key(normalized)


# Tokens carried in the URL path rather than userinfo or query: Telegram's
# /bot<id>:<token>/, Discord's /webhooks/<id>/<token>, and Slack incoming
# webhooks (hooks.slack.com/services/<team>/<bot>/<secret>).
_SECRET_URL_PATH_RES = (
    re.compile(r"(/bot)\d+:[^/?#]+"),
    re.compile(r"(/webhooks/\d+/)[^/?#]+"),
)
_SLACK_HOOK_PATH_RE = re.compile(r"(/services/[^/]+/[^/]+/)[^/?#]+")


def _redact_secret_url_path(host: str, path: str) -> str:
    for pattern in _SECRET_URL_PATH_RES:
        path = pattern.sub(r"\1[REDACTED]", path)
    if host == "hooks.slack.com":
        path = _SLACK_HOOK_PATH_RE.sub(r"\1[REDACTED]", path)
    return path


_MAX_URL_REDACT_DEPTH = 8


def _redact_url_value(value: str, *, _depth: int = 0) -> str:
    if _depth < _MAX_URL_REDACT_DEPTH:
        if "://" in value:
            return _redact_secret_url(value, _depth=_depth + 1)
        if "%3a%2f%2f" in value.lower():
            decoded = unquote_plus(value)
            if "://" in decoded:
                return _redact_secret_url(decoded, _depth=_depth + 1)
    return _redact_bare_credentials(value, token_start=True)


def _redact_url_fragment(fragment: str, *, _depth: int = 0) -> str:
    if not fragment:
        return ""
    if "=" in fragment:
        pairs = []
        for pair in fragment.split("&"):
            key, sep, item_value = pair.partition("=")
            if sep and _is_secret_url_query_key(unquote_plus(key)):
                pairs.append(f"{key}=[REDACTED]")
            elif sep:
                pairs.append(f"{key}={_redact_url_value(item_value, _depth=_depth)}")
            else:
                pairs.append(_redact_url_value(pair, _depth=_depth))
        return "&".join(pairs)
    return _redact_url_value(fragment, _depth=_depth)


def _redact_secret_url(value: str, *, _depth: int = 0) -> str:
    if not value:
        return ""
    if _depth >= _MAX_URL_REDACT_DEPTH:
        return _redact_bare_credentials(value, token_start=True)
    try:
        parts = urlsplit(value)
    except ValueError:
        return _redact_malformed_url(value, _depth=_depth)
    if not parts.scheme or not parts.netloc:
        return value
    parts = parts._replace(
        path=_redact_secret_url_path(parts.hostname or "", parts.path),
        fragment=_redact_url_fragment(parts.fragment, _depth=_depth),
    )
    netloc = parts.netloc
    if parts.username or parts.password:
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = parts.port
        except ValueError:
            port = None
        if port is not None:
            host = f"{host}:{port}"
        netloc = f"[REDACTED]@{host}"
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not query_pairs:
        return urlunsplit(parts._replace(netloc=netloc))
    redacted_query = "&".join(
        f"{key}={'[REDACTED]' if _is_secret_url_query_key(key) else _redact_url_value(item_value, _depth=_depth)}"
        for key, item_value in query_pairs
    )
    return urlunsplit(parts._replace(netloc=netloc, query=redacted_query))


_SCP_USERINFO_RE = re.compile(r"(?<!\S)[^/@:\s]+:[^/@\s]+@(\[[^\]\s/]+\]:|[A-Za-z0-9._-]+:)")
_REDACT_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_URL_REDACTION_INPUT_LIMIT = 4096


def _redact_url_capped(raw: object, max_chars: int = 200) -> str:
    """Strip control chars, redact URL/SCP/query/bare secrets, then cap length.

    Handles scheme-with-empty-netloc URIs (``sqlite:///a.db?api_key=...``),
    SCP-style Git remotes (``user:pass@github.com:org/repo.git``), bare
    credentials, and embedded ANSI escape sequences.
    """
    if raw is None or isinstance(raw, bool):
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if len(text) > _URL_REDACTION_INPUT_LIMIT:
        return "[REDACTED]"[:max_chars]
    text = _REDACT_CONTROL_RE.sub("", _strip_controls(text))
    text = _SCP_USERINFO_RE.sub(r"[REDACTED]@\1", text)
    text = _redact_secret_url(text)
    # Handle scheme-with-empty-netloc query strings (e.g. sqlite:///db?api_key=x)
    # where _redact_secret_url short-circuits on empty netloc.
    if "?" in text or "#" in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            parts = None
        if parts is not None and parts.scheme and not parts.netloc:
            q_pairs = parse_qsl(parts.query, keep_blank_values=True)
            redacted_q = (
                "&".join(
                    f"{k}={'[REDACTED]' if _is_secret_url_query_key(k) else _redact_url_value(v)}"
                    for k, v in q_pairs
                )
                if q_pairs
                else ""
            )
            redacted_f = _redact_url_fragment(parts.fragment) if parts.fragment else ""
            text = urlunsplit(parts._replace(query=redacted_q, fragment=redacted_f))
    text = _redact_secret_text(text)
    return text[:max_chars]


def _redact_malformed_query_pair(pair: str, *, _depth: int = 0) -> str:
    key, sep, item_value = pair.partition("=")
    if sep and _is_secret_url_query_key(unquote_plus(key)):
        return f"{key}=[REDACTED]"
    if sep:
        return f"{key}={_redact_url_value(item_value, _depth=_depth)}"
    return _redact_url_value(pair, _depth=_depth)


def _redact_malformed_url(value: str, *, _depth: int = 0) -> str:
    # urlsplit failed (e.g. an unmatched IPv6 bracket); strip credentials with
    # bounded string ops so userinfo, secret paths, query params, and fragments
    # never pass through.
    scheme_end = value.find("://")
    if scheme_end < 0:
        return "[REDACTED]"
    authority_start = scheme_end + 3
    path_start = min(
        (pos for sep in "/?#" if (pos := value.find(sep, authority_start)) >= 0),
        default=len(value),
    )
    authority = value[authority_start:path_start]
    host_part = authority.rsplit("@", 1)[1] if "@" in authority else authority
    host_hint = host_part.split(":", 1)[0].strip("[]").lower()
    if "@" in authority:
        authority = f"[REDACTED]@{host_part}"
    rest = value[path_start:]
    frag_sep = rest.find("#")
    if frag_sep >= 0:
        fragment = _redact_url_fragment(rest[frag_sep + 1 :], _depth=_depth)
        rest = rest[:frag_sep]
    else:
        fragment = ""
    query_start = rest.find("?")
    if query_start >= 0:
        path_part = _redact_secret_url_path(host_hint, rest[:query_start])
        redacted_pairs = [
            _redact_malformed_query_pair(p, _depth=_depth)
            for p in rest[query_start + 1 :].split("&")
        ]
        rest = f"{path_part}?{'&'.join(redacted_pairs)}"
    else:
        rest = _redact_secret_url_path(host_hint, rest)
    suffix = f"#{fragment}" if frag_sep >= 0 else ""
    return f"{value[:authority_start]}{authority}{rest}{suffix}"


def _redact_secret_args(args: object) -> list[str]:
    if not isinstance(args, list):
        return []
    redacted: list[str] = []
    redact_next = False
    for raw_arg in args:
        if redact_next:
            redacted.append("[REDACTED]")
            redact_next = False
            continue
        if isinstance(raw_arg, list):
            redacted.extend(_redact_secret_args(raw_arg))
            continue
        if isinstance(raw_arg, dict):
            redacted.append(str(_redact_secret_structure(raw_arg)))
            continue
        arg = _redact_secret_url(str(raw_arg))
        if (
            arg.startswith("-")
            and not arg.startswith("--")
            and len(arg) > 2
            and arg[2] != "="
            and arg[1].lower() in _ATTACHED_SHORT_SECRET_FLAGS
            and not (arg[1].lower() == "p" and arg[2:].isdigit())
        ):
            redacted.append(f"{arg[:2]}[REDACTED]")
            continue
        if "=" in arg:
            option, option_value = arg.split("=", 1)
            if _is_secret_option(option):
                redacted.append(f"{option}=[REDACTED]")
                continue
            if "://" in option:
                redacted.append(_redact_secret_url(arg))
                continue
            redacted.append(f"{option}={_redact_secret_text(option_value)}")
            continue
        if arg.startswith("-") and _is_secret_option(arg):
            redacted.append(arg)
            redact_next = True
            continue
        redacted.append(_redact_secret_text(arg))
    return redacted


def _redact_secret_structure(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if _is_secret_key(_secret_key_name(key)) and item not in (None, "")
            else _redact_secret_structure(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_secret_structure(item) for item in value]
    if isinstance(value, str):
        return _redact_secret_text(value)
    return value


def _has_secret_material(data: dict[str, Any]) -> bool:
    for key, value in data.items():
        if _is_secret_key(_secret_key_name(key)) and value not in (None, ""):
            return True
        if isinstance(value, str) and _looks_like_secret_value(value):
            return True
        if isinstance(value, dict) and _has_secret_material(value):
            return True
        if isinstance(value, list) and any(_contains_secret_material(item) for item in value):
            return True
    return False


def _contains_secret_material(value: object) -> bool:
    if isinstance(value, dict):
        return _has_secret_material(value)
    if isinstance(value, list):
        return any(_contains_secret_material(item) for item in value)
    return isinstance(value, str) and _looks_like_secret_value(value)


def _looks_like_secret_value(value: str) -> bool:
    lowered = value.lower()
    return "bearer " in lowered or "authorization:" in lowered or "x-api-key" in lowered


# The key run is length-bounded: an unbounded [A-Za-z0-9_-]* backtracks at
# every letter position over long runs (base64 blobs, minified JS), turning
# this per-log-line finditer scan quadratic.
_SECRET_TEXT_FIELD_RE = re.compile(
    r"(?P<key_quote>[\"']?)(?P<key>[A-Za-z0-9][A-Za-z0-9_-]{0,63})(?P<key_end_quote>[\"']?)"
    r"(?P<sep>\s*[=:]\s*)",
    re.IGNORECASE,
)
# Bare (unquoted) values consume to a top-level `,`, `}`, `]`, or end-of-line
# so multi-word secrets cannot leak their tail. Disjoint non-space token
# branches plus a possessive horizontal-whitespace run (`[ \t]++`, Python 3.11+)
# prevent quadratic ReDoS backtracking on long whitespace runs while still
# keeping a following redacted URL visible.
_SECRET_TEXT_VALUE_RE = re.compile(
    r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
    r"""|(?:\[REDACTED\]|\[(?!REDACTED\])|[^\s,}\[\]\r\n])+"""
    r"""(?:[ \t]++(?!(?i:[a-z][a-z0-9+.-]{0,31})://)(?:\[REDACTED\]|\[(?!REDACTED\])|[^\s,}\[\]\r\n])+)*"""
)


def _redact_text_fields(text: str) -> str:
    pieces: list[str] = []
    consumed = 0
    for match in _SECRET_TEXT_FIELD_RE.finditer(text):
        if match.start() < consumed or not _is_secret_key(_secret_key_name(match.group("key"))):
            continue
        start = match.end()
        if text.startswith("[REDACTED]", start):
            after = text[start + len("[REDACTED]") : start + len("[REDACTED]") + 1]
            if not after or after.isspace() or after in "&,;}]#":
                continue
        if text[start : start + 1] in ("{", "[") and not text.startswith("[REDACTED]", start):
            try:
                _, end = json.JSONDecoder().raw_decode(text, start)
            except (ValueError, RecursionError):
                # An incomplete structured secret cannot safely expose its tail.
                end = len(text)
        else:
            value_match = _SECRET_TEXT_VALUE_RE.match(text, start)
            if value_match is None or value_match.group(0) == "[REDACTED]":
                continue
            end = value_match.end()
        quote = text[start : start + 1]
        if quote in ('"', "'") and (end <= start + 1 or text[end - 1] != quote):
            end = len(text)
        replacement = f"{quote}[REDACTED]{quote}" if quote in ('"', "'") else "[REDACTED]"
        pieces.extend((text[consumed:start], replacement))
        consumed = end
    return "".join((*pieces, text[consumed:]))


# Well-known credential prefixes (GitHub's ghp_/gho_/ghs_/ghu_/github_pat_,
# Slack's xox[baprs]-/xapp-, Google AIza, AWS AKIA/ASIA, Groq gsk_, HuggingFace
# hf_, GitLab glpat-, Telegram bot tokens, and JWT eyJ headers). Free text
# decoded from an untrusted source can carry such a value with no `key = value`
# shape, so the value shape itself is matched.
#
# Linearity: every alternative is a literal/fixed prefix plus one length-floored
# run that ends its branch, so the run is consumed greedily without backtracking.
_BARE_CREDENTIAL_PATTERN = (
    r"sk-[A-Za-z0-9_-]{12,}"
    r"|pk-[A-Za-z0-9_-]{12,}"
    r"|rk-[A-Za-z0-9_-]{12,}"
    r"|gh[pous]_[A-Za-z0-9]{12,}"
    r"|github_pat_[A-Za-z0-9_]{12,}"
    r"|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|xapp-[A-Za-z0-9-]{12,}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|A(?:KIA|SIA)[0-9A-Z]{16}"
    r"|gsk_[A-Za-z0-9]{20,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r"|glpat-[A-Za-z0-9_-]{12,}"
    r"|\d{6,16}:AA[A-Za-z0-9_-]{20,}"
    r"|eyJ[A-Za-z0-9_.-]{12,}"
)
_BARE_CREDENTIAL_RE = re.compile(_BARE_CREDENTIAL_PATTERN)
# General text (log lines, exception messages) is full of kebab-case words, so
# there the prefix must open a token: the fixed-width lookbehind keeps words
# that merely contain a prefix (task-..., work-...) visible.
_BOUNDED_BARE_CREDENTIAL_RE = re.compile(rf"(?<![A-Za-z0-9_-])(?:{_BARE_CREDENTIAL_PATTERN})")


def _redact_bare_credentials(value: str, *, token_start: bool = False) -> str:
    """Scrub bare well-known credential shapes anywhere in ``value``.

    The field-oriented redactor above only rewrites ``key = value`` shapes, so
    an unlabelled token in remote-controlled free text would pass through it.
    Text without a credential shape is returned unchanged.
    """
    if not value:
        return ""
    pattern = _BOUNDED_BARE_CREDENTIAL_RE if token_start else _BARE_CREDENTIAL_RE
    return pattern.sub("[REDACTED]", value)


def _redact_secret_text_uncached(value: str) -> str:
    if value.lstrip().startswith(("{", "[")):
        try:
            structured = json.loads(value)
            return json.dumps(_redact_secret_structure(structured), ensure_ascii=False)
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
            # Sanitization must never raise on malformed or deeply nested JSON:
            # fail closed to the line-oriented path below, which bounds its own
            # structured reads.
            pass
    # The scheme and optional userinfo runs are length-bounded so long runs
    # cannot turn per-log-line scans quadratic, while allowing commas inside
    # RFC 3986 userinfo passwords before `@`.
    redacted = re.sub(
        r"(?i)[a-z][a-z0-9+.-]{0,31}://(?:[^\s/@?#]{0,256}@)?[^,\s]+",
        lambda match: _redact_secret_url(match.group(0)),
        value,
    )
    redacted = re.sub(r"(?i)(bearer)\s+[^,\s]+", r"\1 [REDACTED]", redacted)
    return _redact_text_fields(_redact_bare_credentials(redacted, token_start=True))


# Log tails, delegation goals and error excerpts are re-read unchanged on every
# refresh, and the scan above is regex-heavy. Redaction is a pure function of
# the text, so a bounded memo keyed by cryptographic digest removes repeat work
# without retaining raw unredacted secrets in process memory; oversized text is
# skipped and Collector.close() clears the memo on shutdown.
_REDACTION_MEMO_SIZE = 1024
_REDACTION_MEMO_MAX_CHARS = 4096


class _CacheInfo(NamedTuple):
    hits: int
    misses: int
    maxsize: int
    currsize: int


class _DigestRedactionMemo:
    """Thread-safe bounded LRU keyed by (len, blake2b-128) so raw secrets aren't cached."""

    def __init__(self, maxsize: int) -> None:
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[tuple[int, bytes], str] = collections.OrderedDict()
        self._hits = 0
        self._misses = 0

    def __call__(self, value: str) -> str:
        digest = hashlib.blake2b(value.encode("utf-8", "surrogatepass"), digest_size=16).digest()
        key = (len(value), digest)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                self._hits += 1
                return cached
        redacted = _redact_secret_text_uncached(value)
        with self._lock:
            self._misses += 1
            self._entries[key] = redacted
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
        return redacted

    def cache_info(self) -> _CacheInfo:
        with self._lock:
            return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._entries))

    def cache_clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._hits = 0
            self._misses = 0


_redact_secret_text_memo = _DigestRedactionMemo(_REDACTION_MEMO_SIZE)


def clear_redaction_memo() -> None:
    """Drop cached redaction entries on shutdown so memoized strings do not linger."""
    _redact_secret_text_memo.cache_clear()


def _redact_secret_text(value: str) -> str:
    if len(value) > _REDACTION_MEMO_MAX_CHARS:
        return _redact_secret_text_uncached(value)
    return _redact_secret_text_memo(value)


def _safe_exception_text(exc: Exception) -> str:
    try:
        raw = str(exc)[:_REDACTION_MEMO_MAX_CHARS]
        return f"{type(exc).__name__}: {_redact_secret_text(raw)[:200]}"
    except Exception:
        # Sanitization must never raise: it runs inside error handling at the
        # collection boundary, where a secondary exception would escape.
        return type(exc).__name__


def _redact_command_string(command: str) -> str:
    if not command:
        return ""
    try:
        parts = shlex.split(command)
    except ValueError:
        return _redact_secret_text(command)
    return " ".join(_redact_secret_args(parts))
