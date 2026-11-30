"""Coercion, path-safety and file-stat primitives shared by every collector."""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import re
import threading
import time
from collections.abc import Generator, Iterable, Iterator
from copy import copy
from datetime import UTC, datetime
from itertools import islice, tee
from pathlib import Path
from stat import S_ISDIR, S_ISLNK, S_ISREG
from typing import Any, BinaryIO

import yaml
from yaml.nodes import MappingNode, Node, SequenceNode

# Strips ANSI/OSC/DCS/SOS/PM/APC escape sequences and C0/C1 control codes at
# the collector boundary so untrusted excerpts never carry terminal controls.
_CONTROL_ESCAPE_RE = re.compile(
    r"\x1b[\]P_X^][^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[\]P_X^][^\x07\x1b\x9c\n]*"
    r"|[\x9d\x90\x98\x9e\x9f][^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)?"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]+[@-~]"
    r"|\x1b."
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"
)

# Upper bound on any plain-text file read whole (memory cards, manifests,
# frontmatter, excerpts): ~/.hermes is untrusted input for a read-only viewer.
_MAX_TEXT_READ_BYTES = 256 * 1024
# Width of the one-line previews shown in compact panels (SOUL.md and cron
# output excerpts); wide enough for a headline, short enough for a cell.
_EXCERPT_MAX_CHARS = 80
_MAX_YAML_ITEMS = 10_000
_MAX_YAML_DEPTH = 64
_YAML_MERGE_TAG = "tag:yaml.org,2002:merge"
_DirectoryEntries = Iterable[os.DirEntry[str]]


@contextlib.contextmanager
def _directory_entries(
    path: Path, entries: _DirectoryEntries | None = None
) -> Iterator[_DirectoryEntries]:
    if entries is not None:
        yield entries
    else:
        with os.scandir(path) as scanned:
            yield scanned


def _bounded_directory_paths(path: Path, limit: int) -> list[Path]:
    """Read only the requested prefix of a directory before filtering or sorting."""
    with _directory_entries(path) as entries:
        return [path / entry.name for entry in islice(entries, limit)]


@contextlib.contextmanager
def _shared_directory_entries(
    path: Path, limit: int
) -> Iterator[tuple[_DirectoryEntries, _DirectoryEntries]]:
    """Replay one bounded scan to two consumers with independent stopping points."""

    def scan() -> Generator[os.DirEntry[str] | OSError, None, None]:
        try:
            with os.scandir(path) as entries:
                yield from islice(entries, limit)
        except OSError as error:
            # Replay errors to every consumer that reaches the failing entry.
            yield error.with_traceback(None)

    def read(entries: Iterator[os.DirEntry[str] | OSError]) -> Iterator[os.DirEntry[str]]:
        for entry in entries:
            if isinstance(entry, OSError):
                raise copy(entry) from None
            yield entry

    with contextlib.closing(scan()) as source:
        first, second = tee(source)
        yield read(first), read(second)


class _BoundedSafeLoader(yaml.SafeLoader):
    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._remaining = _MAX_YAML_ITEMS
        self._depth = 0
        self._merging: set[MappingNode] = set()
        self._merged: set[MappingNode] = set()

    def _charge(self, count: int) -> None:
        self._remaining -= count
        if self._remaining < 0:
            raise yaml.YAMLError("YAML item limit exceeded")

    def compose_node(self, parent: Node | None, index: object) -> Node | None:
        self._charge(1)
        if self._depth >= _MAX_YAML_DEPTH:
            raise yaml.YAMLError("YAML nesting limit exceeded")
        self._depth += 1
        try:
            return super().compose_node(parent, index)  # type: ignore[arg-type]  # Accepts keys and None.
        finally:
            self._depth -= 1

    def get_single_node(self) -> Node | None:
        node = super().get_single_node()
        remaining = _MAX_YAML_ITEMS

        def visit(current: Node, depth: int) -> None:
            nonlocal remaining
            remaining -= 1
            if remaining < 0 or depth > _MAX_YAML_DEPTH:
                raise yaml.YAMLError("YAML reference limit exceeded")
            if isinstance(current, MappingNode):
                for key, value in current.value:
                    visit(key, depth + 1)
                    visit(value, depth + 1)
            elif isinstance(current, SequenceNode):
                for value in current.value:
                    visit(value, depth + 1)

        if node is not None:
            visit(node, 1)
        return node

    def flatten_mapping(self, node: MappingNode) -> None:
        if node in self._merged:
            return
        if node in self._merging:
            raise yaml.YAMLError("Recursive YAML merge")
        self._merging.add(node)
        # Account for merge expansion before SafeLoader copies any inputs.
        for key, value in node.value:
            if key.tag != _YAML_MERGE_TAG:
                continue
            for source in value.value if isinstance(value, SequenceNode) else (value,):
                if isinstance(source, MappingNode):
                    self.flatten_mapping(source)
                    self._charge(len(source.value))
        super().flatten_mapping(node)
        self._merging.remove(node)
        self._merged.add(node)


def _load_bounded_yaml(text: str) -> object:
    """Parse a single safe YAML document with bounded graph and merge traversal."""
    loader = _BoundedSafeLoader(text)
    try:
        return loader.get_single_data()
    except ValueError:
        raise yaml.YAMLError("Invalid YAML value") from None
    finally:
        loader.dispose()


def _iso_to_epoch(value: object) -> float | None:
    """Epoch seconds for an ISO-8601 stamp; naive values are UTC, garbage is None.

    The single ISO parser for every collector: ``~/.hermes`` writes timestamps
    with a trailing ``Z``, with an explicit offset, and without either.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _age_seconds(epoch: float | None, now: float) -> float | None:
    """Age of `epoch` at `now`, clamped at zero so clock skew never goes negative."""
    if epoch is None or not math.isfinite(epoch):
        return None
    return max(0.0, now - epoch)


def _today_epoch(now: float) -> float:
    """Epoch seconds of local midnight on the day containing `now`."""
    moment = datetime.fromtimestamp(now)
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.timestamp()


def _local_date(now: float) -> str:
    """Local calendar date of `now` as YYYY-MM-DD."""
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _open_regular_file(path: Path, *, follow_symlinks: bool = False) -> BinaryIO:
    """Open path read-only, refusing FIFOs, devices, directories, and symlinks by default.

    Opening a FIFO that has no writer blocks forever, which would hang the
    collector thread. A stat-then-open pre-check would leave a race — the path
    can be swapped for a FIFO or symlink between the check and the open — so
    the descriptor is opened nonblocking (and ``O_NOFOLLOW`` unless
    ``follow_symlinks=True``, which is reserved for dotfiles-symlinked
    ``config.yaml``) and the opened descriptor itself is validated as a regular
    file: the fstat is the only check, with no gap to race.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if not follow_symlinks:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        is_regular = S_ISREG(os.fstat(fd).st_mode)
    except BaseException:
        os.close(fd)
        raise
    if not is_regular:
        os.close(fd)
        raise OSError(f"{path} is not a regular file")
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _read_text_capped(path: Path, root: Path | None = None) -> str:
    """Read at most _MAX_TEXT_READ_BYTES of a non-symlinked file under root."""
    if path.is_symlink() or (root is not None and not _path_resolves_under(path, root)):
        return ""
    try:
        with _open_regular_file(path) as handle:
            return handle.read(_MAX_TEXT_READ_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _read_text_capped_strict(path: Path, root: Path | None = None) -> str:
    """Like ``_read_text_capped``, but an I/O failure raises instead of reading as empty.

    The signature-cached readers (word/card counts, SOUL excerpt, skill
    frontmatter) key on ``_file_signature`` — (path, mtime_ns, size): a failed
    read returned as "" would be recorded under the new signature as a
    *successful* empty, blanking the panel, hiding the source from
    health.failed_sources, and surviving even after the file becomes readable
    again. Raising lets the caller fail the source to its last-good value and
    retry on the next poll. Unsafe paths (symlink, escaping root) still read
    as absent, matching the lenient reader.
    """
    if path.is_symlink() or (root is not None and not _path_resolves_under(path, root)):
        return ""
    with _open_regular_file(path) as handle:
        return handle.read(_MAX_TEXT_READ_BYTES).decode("utf-8", errors="replace")


def _safe_capped_file(path: Path, root: Path) -> bool:
    """True when path is an existing non-symlinked regular file under root within the byte cap."""
    if path.is_symlink() or not _path_resolves_under(path, root):
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return S_ISREG(st.st_mode) and st.st_size <= _MAX_TEXT_READ_BYTES


def _exists_strict(path: Path) -> bool:
    """Like Path.exists(), but only absence is False; other OSErrors propagate.

    Python 3.14 made Path.exists() return False on EACCES too, which would turn
    an unreadable ~/.hermes directory into "no data" instead of a failed source.
    """
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _is_regular_file_strict(path: Path) -> bool:
    """Check for a regular file without following symlinks or hiding I/O errors."""
    try:
        return S_ISREG(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _is_directory_strict(path: Path) -> bool:
    """Check for a real directory without following symlinks or hiding I/O errors.

    Python 3.14's ``Path.is_dir()`` returns False on EACCES, which would read a
    listable-but-unsearchable directory's children as absent.
    """
    try:
        return S_ISDIR(path.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _read_tail_text(path: Path, max_bytes: int) -> str:
    """Read at most the last max_bytes of path, decoded with replacement.

    A window that starts mid-line drops that partial first line: its label
    (``api_key=``) may be cut off, leaving a bare secret tail no redaction
    rule can recognise. A window with no line break at all is dropped whole.
    """
    with _open_regular_file(path) as handle:
        handle.seek(0, 2)
        size = handle.tell()
        is_cut = size > max_bytes
        # A cut window reads one byte early, so a window that opens exactly on
        # a line start keeps that line (the extra byte is the "\n" before it).
        start = size - max_bytes - 1 if is_cut else 0
        handle.seek(start)
        # Bound the read so bytes appended after the size check are excluded.
        data = handle.read(size - start)
    if is_cut:
        data = data.partition(b"\n")[2]
    return data.decode("utf-8", errors="replace")


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _safe_mtime(path: Path) -> float:
    return _mtime(path) or 0.0


def _mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


_FileSignature = tuple[str, int, int, int]


def _file_signature(path: Path) -> _FileSignature | None:
    try:
        metadata = path.lstat()
    except OSError:
        return None
    if not S_ISREG(metadata.st_mode):
        return None
    return str(path), metadata.st_mtime_ns, metadata.st_size, metadata.st_ino


_DbFileSignature = tuple[int, int, int, int, int]
_DbSourceSignature = tuple[_DbFileSignature, _DbFileSignature | None, _DbFileSignature | None]


def _db_file_signature(path: Path, label: str) -> _DbFileSignature:
    info = path.lstat()
    if not S_ISREG(info.st_mode):
        raise OSError(f"{label} is not a regular file: {path.name}")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_db_source_signature(db_path: Path) -> _DbSourceSignature:
    """Fingerprint the database and both sidecars, propagating unreadable input."""
    main = _db_file_signature(db_path, "SQLite input")
    sidecars: list[_DbFileSignature | None] = []
    for suffix in ("-wal", "-journal"):
        path = db_path.with_name(db_path.name + suffix)
        try:
            sidecars.append(_db_file_signature(path, "unsafe SQLite sidecar"))
        except FileNotFoundError:
            sidecars.append(None)
    return main, sidecars[0], sidecars[1]


def _db_source_signature(db_path: Path) -> _DbSourceSignature | None:
    """Return an unknown cache key when a source cannot be fully fingerprinted."""
    try:
        return _read_db_source_signature(db_path)
    except OSError:
        return None


# Confinement roots (the Hermes home, a profile home) are checked ~200 times a
# refresh but almost never move. Cache roots with regular ancestry. An alias
# can depend on secondary links outside its lexical ancestry, so resolve it again.
_ROOT_RESOLVE_LOCK = threading.Lock()
_ROOT_RESOLVE_CACHE: dict[str, tuple[tuple[tuple[int, int, int], ...], Path]] = {}
_ROOT_RESOLVE_CACHE_LIMIT = 64


def _resolved_root(root: Path) -> Path:
    try:
        ancestry = tuple(os.lstat(ancestor) for ancestor in (root, *root.parents))
    except OSError:
        return _resolve_path_or_oserror(root)
    if any(S_ISLNK(st.st_mode) for st in ancestry):
        return _resolve_path_or_oserror(root)
    signature = tuple((st.st_ino, st.st_dev, st.st_mtime_ns) for st in ancestry)
    key = str(root)
    with _ROOT_RESOLVE_LOCK:
        cached = _ROOT_RESOLVE_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    resolved = _resolve_path_or_oserror(root)
    with _ROOT_RESOLVE_LOCK:
        if len(_ROOT_RESOLVE_CACHE) >= _ROOT_RESOLVE_CACHE_LIMIT:
            _ROOT_RESOLVE_CACHE.clear()
        _ROOT_RESOLVE_CACHE[key] = (signature, resolved)
    return resolved


def _path_resolves_under(path: Path, root: Path) -> bool:
    try:
        resolved_path = _resolve_path_or_oserror(path)
        resolved_root = _resolved_root(root)
    except (OSError, RuntimeError):
        return False
    return resolved_path == resolved_root or resolved_path.is_relative_to(resolved_root)


def _safe_child_path(path: Path, root: Path) -> bool:
    return not path.is_symlink() and _path_resolves_under(path, root)


def _resolve_path_or_oserror(path: Path) -> Path:
    """Resolve a possibly absent path and reject symlink loops on all supported Pythons."""
    try:
        try:
            return path.resolve(strict=True)
        except FileNotFoundError:
            # A first-run home or a new snapshot destination may not exist yet.
            return path.resolve()
    except RuntimeError as exc:
        raise OSError(errno.ELOOP, "Unable to resolve path", path) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(errno.ELOOP, "Unable to resolve path", path) from exc
        raise


def _path_is_within(path: Path, root: Path) -> bool:
    path = _resolve_path_or_oserror(path)
    root = _resolve_path_or_oserror(root)
    if path.is_relative_to(root):
        return True
    # Directory identity also recognizes aliases on case-insensitive filesystems.
    try:
        root_stat = root.stat()
    except OSError:
        return False
    for ancestor in (path, *path.parents):
        with contextlib.suppress(OSError):
            if os.path.samestat(ancestor.stat(), root_stat):
                return True
    return False


def _safe_or_absent_child_path(path: Path, root: Path) -> bool:
    if path.is_symlink() or not _path_resolves_under(path, root):
        return False
    # Propagate EACCES (Python 3.14 Path.exists() would swallow it); absence is safe.
    _exists_strict(path)
    return True


def _len_if_sized(value: object) -> int:
    if isinstance(value, dict | list | tuple | set):
        return len(value)
    return 0


def _int_mapping(value: object) -> dict[str, int]:
    raw = _as_dict(value)
    return {str(key): _coerce_int(count) for key, count in raw.items() if str(key)}


def _as_dict(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        return value
    return []


def _coerce_int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        # inf/nan raise on int(); match _coerce_float and fall back to 0.
        return int(value) if math.isfinite(value) else 0
    if isinstance(value, str):
        try:
            return int(value or "0")
        except ValueError:
            return 0
    if isinstance(value, (bytes, bytearray)):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


_TRUTHY_STATE_VALUES = frozenset({"1", "true", "yes", "on"})
# os.kill() passes pid as a C pid_t; reject out-of-range ints everywhere.
_MAX_PID = 2**31 - 1


def _coerce_pid(value: object) -> int:
    """A valid positive POSIX PID (rejecting booleans and out-of-range ints), else 0."""
    if isinstance(value, bool):
        return 0
    pid = _coerce_int(value)
    return pid if 0 < pid <= _MAX_PID else 0


def _coerce_finite_float_or_none(value: object) -> float | None:
    """Convert an untrusted JSON/YAML number to a finite float, or None.

    Rejects booleans, non-numeric types, NaN/±inf, and arbitrary-precision ints
    that overflow IEEE-754 double range.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _coerce_bool(value: object) -> bool:
    """Boolean read for untrusted state, where ``bool()`` is wrong.

    ``bool("false")`` is True, so a corrupted or foreign payload could flip a
    warning on with a stringified flag. Only the shapes the writers actually
    produce count as truth: JSON ``true``, SQLite ``1`` (or a float), and the
    ``"1"`` / ``"true"`` / ``"yes"`` / ``"on"`` spellings upstream itself accepts
    (``gateway/scale_to_zero.py:38``). Everything else — including ``"false"``,
    ``"0"``, ``None`` and junk — is False.

    Use it for values read out of *state payloads and database rows* — files and
    tables a program writes, where a string in a boolean slot is corruption. Do
    **not** use it for settings a human authored (``config.yaml``, SKILL.md
    frontmatter): upstream reads those truthily when it decides what to do, so a
    strict read here would describe a policy the agent does not actually apply.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        # Handle arbitrary-precision ints directly so 10**400 never overflows float.
        return value != 0
    if isinstance(value, float):
        # NaN and the infinities are not booleans any writer produces, and both
        # compare unequal to zero: a JSON ``NaN`` would otherwise read as set.
        return math.isfinite(value) and value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_STATE_VALUES
    return False


def _coerce_float(value: object) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float):
        try:
            result = float(value)
        except OverflowError:
            # An int past the float range (JSON allows arbitrary precision).
            return 0.0
        return result if math.isfinite(result) else 0.0
    if isinstance(value, str):
        try:
            result = float(value or "0")
        except ValueError:
            return 0.0
        return result if math.isfinite(result) else 0.0
    return 0.0


def _optional_epoch(value: object) -> float | None:
    """A persisted epoch, or None when the column holds no usable deadline.

    NULL, ``0`` and anything that coerces to a non-positive or non-finite number
    all read as "no deadline". ``0`` in particular is not an epoch: upstream
    stores it to mean *disarmed* (``set_compression_recovery_deadline`` writes
    ``normalized or None``, ``hermes_state_compression.py:413-431``), and
    surfacing it as a timestamp would render as January 1970.
    """
    coerced = _coerce_float(value)
    return coerced if coerced > 0.0 else None


# Bound on a JSON column read out of a database. The column itself can hold
# megabytes (SQLite does not enforce a length), and the payload is rendered, so
# anything past this reads as absent rather than being parsed. A 64 KiB cap
# comfortably holds a real goal's full contract and subgoal list.
_JSON_COLUMN_MAX_BYTES = 64 * 1024


def _json_object_capped(
    raw: object, max_bytes: int = _JSON_COLUMN_MAX_BYTES
) -> dict[str, Any] | None:
    """Decode a JSON object column, refusing payloads over ``max_bytes``.

    None means "no usable object" — absent, over the cap, malformed, or not a
    JSON object — which lets callers distinguish that from a genuine ``{}``.
    ``RecursionError`` joins the suppressed set because nesting deep enough to
    exhaust the decoder is just more junk: it must not fail the source.
    """
    if not isinstance(raw, str) or not raw:
        return None
    if len(raw.encode("utf-8", errors="replace")) > max_bytes:
        return None
    with contextlib.suppress(json.JSONDecodeError, ValueError, RecursionError):
        decoded = json.loads(raw)
        if isinstance(decoded, dict):
            return decoded
    return None


# Head of an untrusted free-text value that an excerpt scans: far more than any
# cell shows, small enough that a megabyte error column is never redacted whole.
_EXCERPT_SCAN_CHARS = 4096


def _strip_controls(value: str) -> str:
    if not value:
        return value
    return _CONTROL_ESCAPE_RE.sub("", value)


def _excerpt(value: object, cap: int) -> str:
    """One-line excerpt of untrusted text: whitespace collapsed, redacted, control-stripped, then capped.

    Redaction runs before the cap: slicing first can cut the ``Bearer ``/``key=``
    marker off a credential and keep the token itself.
    """
    # Deferred so this leaf module keeps no import-time dependency on redaction.
    from hermesd.collect.redaction import _redact_secret_text

    collapsed = " ".join(_strip_controls(str(value)[:_EXCERPT_SCAN_CHARS]).split())
    return _redact_secret_text(collapsed)[:cap]


def _optional_int(value: object) -> int | None:
    """Coerce to int, preserving a genuine null (an exit code that never happened)."""
    return None if value is None else _coerce_int(value)


def _printable_capped(value: object, cap: int) -> str:
    """Printable, length-capped text safe to hand to a panel; "" for non-str.

    Control characters are stripped here, in the collector: a panel escapes
    markup but must not be the place an escape sequence is neutralised.
    """
    if not isinstance(value, str):
        return ""
    cleaned = _strip_controls(value)
    return "".join(islice((char for char in cleaned if char.isprintable()), cap))
