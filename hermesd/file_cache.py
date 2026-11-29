from __future__ import annotations

import json
import os
import stat as stat_mod
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeGuard, TypeVar

import yaml

from hermesd.collect.common import _load_bounded_yaml, _open_regular_file

T = TypeVar("T")
JsonMapping = dict[str, object]
JsonObjectList = list[JsonMapping]
# Size and inode complement mtime. Mode and ctime detect access changes,
# including ACL edits that leave the mode bits unchanged.
_Signature = tuple[int, int, int, int, int]

# Upper bound on a single JSON/YAML document parsed whole and then retained for
# the life of the process. ~/.hermes ships a 4.5 MB models_dev_cache.json, so
# the cap has to clear that with headroom while still refusing a file large
# enough to stall a refresh or exhaust memory.
_MAX_PARSED_FILE_BYTES = 8 * 1024 * 1024
# Upper bound on distinct paths retained per cache table so ephemeral/rotated
# files cannot accumulate unboundedly in a long-running TUI session.
_MAX_CACHED_PATHS = 1024
# A path can serve callers with different read limits. Bound the number of
# observed limits so an older usable projection cannot grow without limit.
_MAX_JSON_LIMITS_PER_PATH = 4


class _OversizedFileError(OSError):
    """A file read crossed _MAX_PARSED_FILE_BYTES after the stat-based check."""


class LastGoodFileCache:
    def __init__(self) -> None:
        # Guards the signature/value/bad-signature cache dicts below shared
        # across threads.
        self._lock = threading.RLock()
        self._json_signatures: dict[str, _Signature] = {}
        self._json_list_signatures: dict[str, _Signature] = {}
        self._yaml_signatures: dict[str, _Signature] = {}
        self._json_values: dict[str, JsonMapping] = {}
        self._json_values_by_limit: dict[str, dict[int, JsonMapping]] = {}
        self._json_lists: dict[str, JsonObjectList] = {}
        self._yaml_values: dict[str, JsonMapping] = {}
        self._json_bad_signatures: dict[str, _Signature] = {}
        self._json_list_bad_signatures: dict[str, _Signature] = {}
        self._yaml_bad_signatures: dict[str, _Signature] = {}
        # Failed reads only. The value records whether last-good data was available.
        self._failed_reads: dict[str, bool] = {}

    def last_read_was_stale(self, path: Path) -> bool:
        """Whether the last read of path fell back to a cached value."""
        with self._lock:
            return self._failed_reads.get(str(path), False)

    def last_read_failed(self, path: Path) -> bool:
        """Whether the last read failed, including before any successful read."""
        with self._lock:
            return str(path) in self._failed_reads

    def read_json_mapping(self, path: Path, *, max_bytes: int | None = None) -> JsonMapping:
        limit = _MAX_PARSED_FILE_BYTES if max_bytes is None else max_bytes
        load_fn: Callable[[], object] = (
            (lambda: _load_json(path))
            if max_bytes is None
            else (lambda: _load_json(path, max_bytes=limit))
        )
        with self._lock:
            key = str(path)
            previous = self._json_values_by_limit.get(key)
            value = self._cached_read(
                path,
                signatures=self._json_signatures,
                values=self._json_values,
                bad_signatures=self._json_bad_signatures,
                load=load_fn,
                # The decoder's depth error is a deterministic content failure.
                load_errors=(OSError, UnicodeError, json.JSONDecodeError, RecursionError),
                is_valid=_is_json_mapping,
                default_factory=dict,
                max_bytes=limit,
                prior=previous.get(limit) if previous is not None else None,
            )
            if key not in self._failed_reads:
                if key in self._json_signatures:
                    by_limit = self._json_values_by_limit.setdefault(key, {})
                    by_limit[limit] = value
                    if len(by_limit) > _MAX_JSON_LIMITS_PER_PATH:
                        by_limit.pop(next(iter(by_limit)))
                    self._trim_dict(self._json_values_by_limit)
                else:
                    # A confirmed deletion invalidates every limit's history.
                    self._json_values_by_limit.pop(key, None)
            return value

    def read_json_list(self, path: Path) -> JsonObjectList:
        return self._cached_read(
            path,
            signatures=self._json_list_signatures,
            values=self._json_lists,
            bad_signatures=self._json_list_bad_signatures,
            load=lambda: _load_json(path),
            load_errors=(OSError, UnicodeError, json.JSONDecodeError, RecursionError),
            is_valid=_is_json_object_list,
            default_factory=list,
        )

    def read_yaml_mapping(
        self,
        path: Path,
        *,
        follow_symlinks: bool = False,
        confirm_absence: Callable[[], None] | None = None,
    ) -> JsonMapping:
        """Read YAML and let the caller confirm absence before discarding history."""

        def load() -> object:
            document = (
                _load_yaml(path, follow_symlinks=True) if follow_symlinks else _load_yaml(path)
            )
            # A blank document can be a transient truncation after a good read.
            # An explicit empty mapping always clears the previous values.
            return (
                document if self._yaml_values.get(str(path)) else _empty_yaml_as_mapping(document)
            )

        return self._cached_read(
            path,
            signatures=self._yaml_signatures,
            values=self._yaml_values,
            bad_signatures=self._yaml_bad_signatures,
            load=load,
            # Deeply nested YAML exhausts the recursive composer the same way.
            load_errors=(OSError, UnicodeError, yaml.YAMLError, RecursionError),
            is_valid=_is_json_mapping,
            default_factory=dict,
            follow_symlinks=follow_symlinks,
            confirm_absence=confirm_absence,
        )

    def _cached_read(
        self,
        path: Path,
        signatures: dict[str, _Signature],
        values: dict[str, T],
        bad_signatures: dict[str, _Signature],
        load: Callable[[], object],
        load_errors: tuple[type[Exception], ...],
        is_valid: Callable[[object], TypeGuard[T]],
        default_factory: Callable[[], T],
        *,
        follow_symlinks: bool = False,
        max_bytes: int = _MAX_PARSED_FILE_BYTES,
        prior: T | None = None,
        confirm_absence: Callable[[], None] | None = None,
    ) -> T:
        with self._lock:
            key = str(path)
            cached_signature = signatures.get(key)
            cached = (
                values.get(key)
                if cached_signature is not None and cached_signature[1] <= max_bytes
                else prior
            )
            try:
                stat = path.stat() if follow_symlinks else path.lstat()
            except FileNotFoundError:
                if follow_symlinks:
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        pass
                    except OSError:
                        return self._stale(key, cached, default_factory)
                    else:
                        return self._stale(key, cached, default_factory)
                # The source is gone, not transiently unreadable: evict rather
                # than serve a deleted file's value forever.
                if confirm_absence is not None:
                    confirm_absence()
                signatures.pop(key, None)
                bad_signatures.pop(key, None)
                values.pop(key, None)
                self._failed_reads.pop(key, None)
                return default_factory()
            except OSError:
                return self._stale(key, cached, default_factory)
            if not follow_symlinks and stat_mod.S_ISLNK(stat.st_mode):
                # A symlink where a regular file is expected (including a
                # dangling symlink swapped in place of a previously good file)
                # must not follow the target or silently evict last-good state.
                return self._stale(key, cached, default_factory)
            signature = _signature(stat)
            if stat.st_size > max_bytes:
                # O(1) size check before opening or caching as permanently bad,
                # so a caller with a larger explicit max_bytes (e.g. 16 MiB
                # plugin-catalog.json) can still read the file cleanly.
                return self._stale(key, cached, default_factory)
            if cached is not None and cached_signature == signature:
                self._failed_reads.pop(key, None)
                return cached
            if bad_signatures.get(key) == signature:
                return self._stale(key, cached, default_factory)
            try:
                value = load()
            except load_errors as exc:
                # Transient I/O failures (permission, lock, file vanished
                # between stat and open) must NOT poison the signature: the
                # file may be readable again on the next refresh unchanged, and
                # bad-marking would serve the stale value forever.
                # Deterministic content failures (decode, parse) keep the
                # bad-signature cache so the file is not re-parsed every refresh.
                # _OversizedFileError subclasses OSError and is handled without
                # poisoning larger-cap callers.
                if isinstance(exc, OSError):
                    return self._stale(key, cached, default_factory)
                bad_signatures[key] = signature
                self._trim_dict(bad_signatures)
                return self._stale(key, cached, default_factory)
            if not is_valid(value):
                bad_signatures[key] = signature
                self._trim_dict(bad_signatures)
                return self._stale(key, cached, default_factory)
            try:
                post_stat = path.stat() if follow_symlinks else path.lstat()
                post_read_signature = _signature(post_stat)
            except OSError:
                post_read_signature = signature
            if post_read_signature != signature:
                # The file was swapped mid-read: the parsed bytes may not match
                # the pre-read stat, so drop them uncached and let the next
                # refresh re-read a stable file. Not recorded as a bad
                # signature — the file is changing, not malformed.
                return self._stale(key, cached, default_factory)
            self._failed_reads.pop(key, None)
            signatures[key] = signature
            bad_signatures.pop(key, None)
            # is_valid is a TypeGuard, so `value` is narrowed to T here: the
            # runtime shape check and the static type stay in lock step.
            values[key] = value
            self._trim_tables(signatures, values, bad_signatures)
            return values[key]

    def _trim_dict(self, mapping: dict[str, Any]) -> None:
        while len(mapping) > _MAX_CACHED_PATHS:
            oldest = next(iter(mapping))
            mapping.pop(oldest, None)

    def _trim_tables(
        self,
        signatures: dict[str, _Signature],
        values: dict[str, T],
        bad_signatures: dict[str, _Signature],
    ) -> None:
        while len(values) > _MAX_CACHED_PATHS:
            oldest = next(iter(values))
            values.pop(oldest, None)
            signatures.pop(oldest, None)
            bad_signatures.pop(oldest, None)
            self._failed_reads.pop(oldest, None)

    def _stale(
        self,
        key: str,
        cached: T | None,
        default_factory: Callable[[], T],
    ) -> T:
        self._failed_reads[key] = cached is not None
        self._trim_dict(self._failed_reads)
        return cached if cached is not None else default_factory()


def _signature(stat: os.stat_result) -> _Signature:
    return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_mode, stat.st_ctime_ns


def _is_json_mapping(value: object) -> TypeGuard[JsonMapping]:
    return isinstance(value, dict)


def _is_json_object_list(value: object) -> TypeGuard[JsonObjectList]:
    return isinstance(value, list) and all(isinstance(entry, dict) for entry in value)


def _read_capped(
    path: Path, *, follow_symlinks: bool = False, max_bytes: int = _MAX_PARSED_FILE_BYTES
) -> str:
    # The stat-based size check races with a growing or swapped file, so the
    # read itself is capped and anything past the cap is never decoded/parsed.
    with _open_regular_file(path, follow_symlinks=follow_symlinks) as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise _OversizedFileError(f"{path} grew past {max_bytes} bytes")
    return data.decode("utf-8")


def _load_json(path: Path, *, max_bytes: int = _MAX_PARSED_FILE_BYTES) -> object:
    return json.loads(_read_capped(path, max_bytes=max_bytes))


def _load_json_mapping(path: Path) -> JsonMapping:
    value = _load_json(path)
    if not _is_json_mapping(value):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _load_yaml(path: Path, *, follow_symlinks: bool = False) -> object:
    return _load_bounded_yaml(_read_capped(path, follow_symlinks=follow_symlinks))


def _empty_yaml_as_mapping(document: object) -> object:
    # Other non-mapping documents (false, 0, [], a list, a scalar) stay as-is.
    return {} if document is None else document
