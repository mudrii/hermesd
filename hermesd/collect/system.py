"""Process liveness, git checkpoint summaries and runtime activity age."""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import functools
import math
import os
import re
import struct
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from itertools import islice
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import NamedTuple

from hermesd.collect.common import (
    _MAX_TEXT_READ_BYTES,
    _age_seconds,
    _coerce_float,
    _coerce_int,
    _excerpt,
    _iso_to_epoch,
    _json_object_capped,
    _mtime,
    _mtime_ns,
    _open_regular_file,
    _optional_epoch,
    _read_text_capped,
    _resolve_path_or_oserror,
    _safe_child_path,
)
from hermesd.models import ProcessLiveness, WorkerIdentity
from hermesd.paths import HermesPaths

# Seconds a `git` call may run before it is abandoned. Two git subprocesses
# per checkpoint repo run on every collect tick, so a hung repo must not
# stall the pass.
_GIT_SUBPROCESS_TIMEOUT_SECONDS = 2
# An agent that touched state.db, the session index, the agent log or the
# gateway state within this window counts as running even with no live
# session and no gateway process.
_RECENT_ACTIVITY_WINDOW_SECONDS = 300.0
# os.kill() passes the pid to the C API as a pid_t, so anything wider raises
# OverflowError. A JSON file under ~/.hermes can hold an arbitrary integer, and
# no such value can name a live process anyway.
_MAX_PID = 2**31 - 1
# Seconds a `ps` start-time probe may run. Like git, it is on the collect tick.
_PS_START_TIMEOUT_SECONDS = 2
# `ps -o lstart=` reports whole seconds while the registry records fractional
# epoch seconds, so identity is compared within this window. Two seconds is far
# tighter than the pid wraparound a genuine reuse would require.
_PROCESS_START_TOLERANCE_SECONDS = 2.0
_LSTART_FORMAT = "%a %b %d %H:%M:%S %Y"
# macOS sysctl({CTL_KERN, KERN_PROC, KERN_PROC_PID, pid}) returns one
# ``struct kinfo_proc``; its first member, ``kp_proc.p_un.__p_starttime``, is a
# ``struct timeval`` (int64 seconds, int32 microseconds). psutil reads the same
# field. A kernel whose struct outgrows this buffer answers ENOMEM, which reads
# as "unobserved" and falls back to ps.
_KINFO_PROC_SIZE = 648
_CTL_KERN, _KERN_PROC, _KERN_PROC_PID = 1, 14, 1
_KERN_BOOTTIME = 21
_TIMEVAL = struct.Struct("=qi")
# In the 64-bit extern_proc header, p_stat follows a timeval-sized union,
# two pointers and the four-byte p_flag. XNU's SZOMB is 5 (sys/proc.h).
_DARWIN_PROC_STATUS_OFFSET = 36
_DARWIN_ZOMBIE_STATUS = 5


def _pid_exists(pid: int) -> bool:
    if pid <= 0 or pid > _MAX_PID:
        # os.kill(0, 0) targets this process group and os.kill(-1, 0) every
        # process the user owns; neither is a liveness check.
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        pass
    # The PID table keeps zombies until they are reaped. A successful signal
    # probe (or permission denial) does not prove the process can still run.
    if sys.platform == "linux":
        with contextlib.suppress(OSError, ValueError, IndexError):
            return _proc_stat_fields(pid)[0] not in {"Z", "X", "x"}
    elif sys.platform == "darwin":
        info = _darwin_process_info(pid)
        if info and len(info) > _DARWIN_PROC_STATUS_OFFSET:
            return info[_DARWIN_PROC_STATUS_OFFSET] != _DARWIN_ZOMBIE_STATUS
    return True


def _proc_boot_epoch() -> float | None:
    """Boot time from ``/proc/stat``, or None off Linux / on a read failure."""
    with contextlib.suppress(OSError, ValueError, IndexError):
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    return None


def _proc_stat_fields(pid: int) -> list[str]:
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    # Field 2 (comm) may contain spaces and parentheses. Start at field 3.
    return stat[stat.rindex(")") + 1 :].split()


def _proc_start_times(pids: Sequence[int]) -> dict[int, float]:
    """Linux start times as epoch seconds, from ``/proc/<pid>/stat`` field 22."""
    boot = _proc_boot_epoch()
    if boot is None:
        return {}
    try:
        tick = os.sysconf("SC_CLK_TCK")
    except (AttributeError, OSError, ValueError):
        return {}
    if tick <= 0:
        return {}
    observed: dict[int, float] = {}
    for pid in pids:
        with contextlib.suppress(OSError, ValueError, IndexError):
            observed[pid] = boot + int(_proc_stat_fields(pid)[19]) / tick
    return observed


def _parse_lstart(value: str) -> float | None:
    """Parse ``ps -o lstart=``, which prints local time without a zone.

    ``mktime`` resolves it in the current local zone, so a process started inside a
    DST-ambiguous hour can resolve an hour off and read as a different process.
    That is a one-hour window once a year, and it fails toward a false ``dead`` on
    a single entry — never toward a false ``live``.
    """
    try:
        return time.mktime(time.strptime(value, _LSTART_FORMAT))
    except ValueError:
        return None


def _ps_start_times(pids: Sequence[int]) -> dict[int, float]:
    """Start times for every pid from a single bounded ``ps`` call.

    One subprocess per surface per refresh tick would be far too expensive, so the
    whole pid set is asked at once. A non-zero exit is normal once some pids have
    already exited, so stdout is parsed regardless and absent pids just drop out.
    """
    try:
        completed = subprocess.run(
            ["ps", "-p", ",".join(str(pid) for pid in pids), "-o", "pid=,lstart="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "LC_ALL": "C"},
            timeout=_PS_START_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return {}
    observed: dict[int, float] = {}
    for line in completed.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid = _coerce_int(parts[0])
        epoch = _parse_lstart(parts[1].strip())
        if pid > 0 and epoch is not None:
            observed[pid] = epoch
    return observed


@functools.cache
def _darwin_libc() -> ctypes.CDLL | None:
    """libc for sysctl, loaded once; None when it cannot be loaded."""
    path = ctypes.util.find_library("c")
    if path is None:
        return None
    try:
        libc = ctypes.CDLL(path, use_errno=True)
        libc.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        libc.sysctl.restype = ctypes.c_int
        return libc
    except (OSError, AttributeError):
        return None


def _darwin_boot_epoch() -> float | None:
    """Current macOS boot time from the kernel, including clock adjustments."""
    if sys.platform != "darwin":
        return None
    libc = _darwin_libc()
    if libc is None:
        return None
    mib = (ctypes.c_int * 2)(_CTL_KERN, _KERN_BOOTTIME)
    buffer = ctypes.create_string_buffer(16)
    size = ctypes.c_size_t(len(buffer))
    if libc.sysctl(mib, 2, buffer, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        return None
    if size.value < _TIMEVAL.size:
        return None
    seconds, micros = _TIMEVAL.unpack_from(buffer.raw)
    if seconds > 0 and 0 <= micros < 1_000_000:
        return float(seconds) + float(micros) / 1_000_000
    return None


def _darwin_process_info(pid: int) -> bytes | None:
    libc = _darwin_libc()
    if libc is None:
        return None
    mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
    buffer = ctypes.create_string_buffer(_KINFO_PROC_SIZE)
    size = ctypes.c_size_t(_KINFO_PROC_SIZE)
    if libc.sysctl(mib, 4, buffer, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        return None
    return buffer.raw[: size.value]


def _darwin_start_times(pids: Sequence[int]) -> dict[int, float | None]:
    """macOS start times straight from the kernel, without spawning ``ps``.

    A pid maps to its epoch start time, or to None when the kernel reports no
    such process (a zero-length reply). A pid missing from the result could not
    be probed at all (sysctl error, out-of-range pid) and is left to ``ps``.
    Off macOS, or when libc cannot be loaded, the result is empty.
    """
    if sys.platform != "darwin":
        return {}
    observed: dict[int, float | None] = {}
    for pid in pids:
        if pid <= 0 or pid > _MAX_PID:
            continue
        info = _darwin_process_info(pid)
        if info is None:
            continue
        if not info:
            observed[pid] = None
            continue
        if len(info) < _TIMEVAL.size:
            continue
        seconds, micros = _TIMEVAL.unpack_from(info)
        if seconds > 0 and 0 <= micros < 1_000_000:
            observed[pid] = seconds + micros / 1_000_000
    return observed


class _WholeSecondStart(float):
    """A process start time whose precision comes from the ps fallback."""


def _observed_process_start_times(pids: Sequence[int]) -> dict[int, float]:
    """Observed start time per pid as epoch seconds, best effort.

    A pid that cannot be observed is absent from the result, which callers must
    read as *unverifiable* — never as dead. hermesd has no psutil dependency:
    Linux reads ``/proc``, macOS asks the kernel via sysctl, and only pids
    neither could answer fall back to one ``ps`` call.
    """
    unique = sorted({pid for pid in pids if 0 < pid <= _MAX_PID})
    if not unique:
        return {}
    observed = _proc_start_times(unique)
    missing = [pid for pid in unique if pid not in observed]
    if missing:
        kernel = _darwin_start_times(missing)
        observed.update({pid: start for pid, start in kernel.items() if start is not None})
        # A pid the kernel says does not exist needs no ps round-trip either.
        missing = [pid for pid in missing if pid not in kernel]
    if missing:
        observed.update(
            {pid: _WholeSecondStart(start) for pid, start in _ps_start_times(missing).items()}
        )
    return observed


def _surface_liveness(
    pid: int,
    recorded_start: float | None,
    observed: Mapping[int, float],
    pid_exists: Callable[[int], bool],
) -> ProcessLiveness:
    """Three-state liveness for one active-session registry entry.

    A pid that merely exists is not the recorded process, because pids are reused:
    only a matching start time proves identity. A start time that was never
    recorded, or that this host cannot observe, leaves the entry unverifiable
    rather than silently counting it as live.
    """
    if not (0 < pid <= _MAX_PID) or not pid_exists(pid):
        return ProcessLiveness.DEAD
    if recorded_start is None:
        return ProcessLiveness.UNVERIFIABLE
    seen = observed.get(pid)
    if seen is None:
        return ProcessLiveness.UNVERIFIABLE
    if abs(seen - recorded_start) <= _PROCESS_START_TOLERANCE_SECONDS:
        return ProcessLiveness.LIVE
    # The pid exists but belongs to a different process: the recorded one is gone.
    return ProcessLiveness.DEAD


def _lease_age_seconds(raw: object, now: float) -> float | None:
    """Age of an active-session lease stamp, or None when it is not an epoch.

    ``started_at``/``updated_at`` are ``time.time()`` floats upstream
    (``_lease_entry``, ``hermes_cli/active_sessions.py:426-433``). Anything else
    in that slot — an ISO string, ``null``, a non-positive number — reads as "no
    usable stamp", never as January 1970 and never as an age of ``now``.
    """
    return _age_seconds(_optional_epoch(raw), now)


_GIT_REF_SCAN_LIMIT = 500
_GIT_LOOSE_REF_VALIDATION_LIMIT = 8192
_GIT_OBJECT_VALIDATION_LIMIT = 100_000
_GIT_CONFIG_BYTE_LIMIT = 256 * 1024
_GIT_POINTER_BYTE_LIMIT = 4096
_GIT_CONFIG_SECTION = re.compile(rb'\[([a-zA-Z0-9.-]+)(?:\s+"(?:[^"\\]|\\.)*+")?\]\s*(?:[#;].*)?')

_HERMES_STABLE_TAG = re.compile(r"v(?:0|[1-9]\d{0,2})\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")

GitStoreSignature = tuple[tuple[str, int, int, int, int, int], ...]


def _git_ref_signature(repo_dir: Path) -> tuple[int, ...]:
    """Cheap bounded fingerprint of a bare repo's ref state (HEAD, refs tree, packed-refs)."""
    refs_dir = repo_dir / "refs"
    latest_ref = _mtime_ns(refs_dir)
    scanned = 0
    pending = [refs_dir]
    while pending and scanned < _GIT_REF_SCAN_LIMIT:
        directory = pending.pop()
        children: list[Path] = []
        with contextlib.suppress(OSError), os.scandir(directory) as entries:
            for entry in islice(entries, _GIT_REF_SCAN_LIMIT - scanned):
                scanned += 1
                path = Path(entry.path)
                latest_ref = max(latest_ref, _mtime_ns(path))
                if entry.is_dir(follow_symlinks=False):
                    children.append(path)
        pending.extend(reversed(children))
    return (
        _mtime_ns(repo_dir / "HEAD"),
        _mtime_ns(repo_dir / "packed-refs"),
        latest_ref,
    )


def _is_safe_checkpoint_hash(name: str) -> bool:
    """Validate a single-segment checkpoint project hash / ref suffix."""
    return (
        bool(name)
        and not name.startswith("-")
        and len(name) <= 64
        and all(ch in "0123456789abcdefABCDEF_-" for ch in name)
    )


def _is_checkpoint_oid(value: str) -> bool:
    return len(value) in (40, 64) and all(ch in "0123456789abcdef" for ch in value)


def _git_entry_signature(
    relative: str, info: os.stat_result
) -> tuple[str, int, int, int, int, int]:
    return relative, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _confined_git_signature(repo_dir: Path) -> GitStoreSignature:
    """Validate loose refs and local store paths before comparing cached Git results."""
    signature = []
    for relative, is_directory in (
        (".", True),
        ("HEAD", False),
        ("config", False),
        ("config.worktree", False),
        ("packed-refs", False),
        ("refs", True),
        ("objects", True),
        ("objects/info", True),
        ("objects/pack", True),
        ("info", True),
        ("info/grafts", False),
        ("shallow", False),
    ):
        try:
            info = (repo_dir / relative).lstat()
        except FileNotFoundError:
            continue
        if not (S_ISDIR(info.st_mode) if is_directory else S_ISREG(info.st_mode)):
            raise OSError(f"Refusing to inspect unsafe Git artifact: {relative}")
        # Project metadata lives alongside refs; a sibling write must not
        # invalidate the Git inventory. Keep the store's identity only here.
        if relative == ".":
            signature.append((relative, info.st_dev, info.st_ino, 0, 0, 0))
        else:
            signature.append(_git_entry_signature(relative, info))
    for relative in (
        "commondir",
        "objects/info/alternates",
        "objects/info/http-alternates",
        "reftable",
    ):
        try:
            (repo_dir / relative).lstat()
        except FileNotFoundError:
            continue
        raise OSError(f"Refusing to inspect redirected or unsupported Git store: {relative}")

    directories = [repo_dir / "refs"]
    visited = 0
    while directories:
        try:
            entries = os.scandir(directories.pop())
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                visited += 1
                if visited > _GIT_LOOSE_REF_VALIDATION_LIMIT:
                    raise OSError("Git loose-ref directory exceeded the verification limit")
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                path = Path(entry.path)
                if S_ISDIR(info.st_mode):
                    directories.append(path)
                elif not S_ISREG(info.st_mode):
                    raise OSError("Refusing to inspect unsafe nested Git ref")
                signature.append(_git_entry_signature(str(path.relative_to(repo_dir)), info))
    return tuple(sorted(signature))


def _read_confined_git(
    repo_dir: Path, *args: str, timeout: float = _GIT_SUBPROCESS_TIMEOUT_SECONDS
) -> str:
    _confined_git_signature(repo_dir)
    _validate_confined_git_contents(repo_dir)
    return _read_checkpoint_git(repo_dir, *args, timeout=timeout)


def _confined_git_config(config: bytes) -> bool:
    """Allow one section per line so every possible include section is checked."""
    if b"\x00" in config:
        return False
    for line in config.removeprefix(b"\xef\xbb\xbf").split(b"\n"):
        header = line.lstrip()
        if not header.startswith(b"["):
            continue
        section = _GIT_CONFIG_SECTION.fullmatch(header)
        if section is None or section[1].partition(b".")[0].lower() in (b"include", b"includeif"):
            return False
    return True


def _validate_confined_git_contents(repo_dir: Path) -> None:
    """Check deeper Git metadata only when a subprocess needs to read the store."""
    for name in ("config", "config.worktree"):
        try:
            with _open_regular_file(repo_dir / name) as handle:
                config = handle.read(_GIT_CONFIG_BYTE_LIMIT + 1)
        except FileNotFoundError:
            continue
        if len(config) > _GIT_CONFIG_BYTE_LIMIT or not _confined_git_config(config):
            raise OSError(
                "Refusing to inspect oversized, redirected, or unsupported Git configuration"
            )

    directories = [repo_dir / "objects"]
    visited = 0
    while directories:
        try:
            entries = os.scandir(directories.pop())
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                visited += 1
                if visited > _GIT_OBJECT_VALIDATION_LIMIT:
                    raise OSError("Refusing to inspect Git objects beyond the verification limit")
                if entry.is_dir(follow_symlinks=False):
                    directories.append(Path(entry.path))
                elif not entry.is_file(follow_symlinks=False):
                    raise OSError("Refusing to inspect unsafe Git object metadata")


def _read_checkpoint_git(
    repo_dir: Path, *args: str, timeout: float = _GIT_SUBPROCESS_TIMEOUT_SECONDS
) -> str:
    """Read Git metadata after the caller has validated its local store."""
    git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git_env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    git_prefix = [
        "git",
        "-c",
        f"safe.directory={repo_dir.resolve()}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "--git-dir",
        str(repo_dir),
    ]

    result = subprocess.run(
        [*git_prefix, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=git_env,
        check=False,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise OSError(f"git {args[0]} failed while reading checkpoint metadata")
    return result.stdout.rstrip("\n")


def _read_git_pointer(path: Path, root: Path) -> str:
    if not _safe_child_path(path, root):
        return ""
    with _open_regular_file(path) as handle:
        data = handle.read(_GIT_POINTER_BYTE_LIMIT + 1)
    if len(data) > _GIT_POINTER_BYTE_LIMIT:
        return ""
    value = data.decode("utf-8").strip()
    return value if not any(char in value for char in "\x00\n\r") else ""


def _linked_git_checkout(marker: Path, root: Path) -> tuple[Path, str] | None:
    """Resolve a registered worktree whose shared Git store is inside the home."""
    header, _, target = _read_git_pointer(marker, root).partition(" ")
    if header != "gitdir:" or not target:
        return None
    git_dir = marker.parent / target
    if not _safe_child_path(git_dir, root):
        return None
    git_dir = _resolve_path_or_oserror(git_dir)
    if git_dir.parent.name != "worktrees":
        return None
    common_dir = git_dir.parent.parent
    if not _safe_child_path(common_dir, root):
        return None
    backlink = _read_git_pointer(git_dir / "gitdir", root)
    common = _read_git_pointer(git_dir / "commondir", root)
    if (
        not backlink
        or _resolve_path_or_oserror(git_dir / backlink) != _resolve_path_or_oserror(marker)
        or not common
        or _resolve_path_or_oserror(git_dir / common) != common_dir
    ):
        return None
    # Only the worktree's HEAD needs reading. Git runs against the validated
    # shared store, so the private directory cannot change Git's config.
    head = _read_git_pointer(git_dir / "HEAD", root)
    ref = head.removeprefix("ref: ")
    if _is_checkpoint_oid(head) or (ref != head and ref.startswith("refs/heads/")):
        return common_dir, ref
    return None


def _read_installed_git_identity(
    repo_dir: Path, *, timeout: float, revision: str = "HEAD"
) -> tuple[str, str]:
    """Read the current commit and the highest reachable stable Hermes release."""
    head_args: tuple[str, ...]
    if revision.startswith("refs/heads/"):
        # Match the full literal ref name, without interpreting Git revision syntax.
        head_args = ("show-ref", "--verify", "--hash", "--", revision)
    else:
        target = revision if revision == "HEAD" else f"{revision}^{{commit}}"
        head_args = ("rev-parse", "--verify", target)
    try:
        commit = _read_confined_git(repo_dir, *head_args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return "", ""
    if not _is_checkpoint_oid(commit):
        return "", ""
    try:
        rows = _read_checkpoint_git(
            repo_dir,
            "for-each-ref",
            f"--merged={commit}",
            f"--count={_GIT_LOOSE_REF_VALIDATION_LIMIT + 1}",
            "--format=%(refname:strip=2)%09%(objectname)",
            "refs/tags/v[0-9]*",
            timeout=timeout,
        ).splitlines()
        if len(rows) > _GIT_LOOSE_REF_VALIDATION_LIMIT:
            return "", commit
        releases = []
        for row in rows:
            tag, _, oid = row.partition("\t")
            if _HERMES_STABLE_TAG.fullmatch(tag) and _is_checkpoint_oid(oid):
                releases.append((tuple(map(int, tag[1:].split("."))), tag[1:], oid))
        if releases:
            _, version, oid = max(releases)
            distance = _read_checkpoint_git(
                repo_dir, "rev-list", "--count", f"{oid}..{commit}", timeout=timeout
            )
            if not distance.isdecimal():
                return "", commit
            return (version if distance == "0" else f"{version}+{distance}"), commit
        legacy_version = _git_calver_project_version(repo_dir, commit, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return "", commit
    return legacy_version or f"git.{commit[:8]}", commit


def _git_calver_project_version(repo_dir: Path, commit: str, *, timeout: float) -> str:
    """Read the version attached to a legacy calendar release's project file."""
    try:
        described = _read_checkpoint_git(
            repo_dir,
            "describe",
            "--tags",
            "--long",
            "--match",
            "v2[0-9][0-9][0-9].*",
            commit,
            timeout=timeout,
        )
    except OSError:
        return ""
    match = re.fullmatch(r"(v2\d{3}\.\d+\.\d+)-(\d+)-g[0-9a-f]+", described)
    if match is None:
        return ""
    tag, distance = match.groups()
    entry = _read_checkpoint_git(
        repo_dir, "ls-tree", "-l", tag, "--", "pyproject.toml", timeout=timeout
    )
    blob = re.fullmatch(r"100(?:644|755) blob ([0-9a-f]{40,64}) +(\d+)\tpyproject\.toml", entry)
    if blob is None or int(blob[2]) > _MAX_TEXT_READ_BYTES:
        return ""
    # Reading the sized object by oid keeps the cap valid across ref changes.
    raw = _read_checkpoint_git(repo_dir, "cat-file", "blob", blob[1], timeout=timeout)
    try:
        project = tomllib.loads(raw).get("project")
    except tomllib.TOMLDecodeError:
        return ""
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not _HERMES_STABLE_TAG.fullmatch(f"v{version}"):
        return ""
    return version if distance == "0" else f"{version}+{distance}"


class GitCheckpointRef(NamedTuple):
    oid: str
    timestamp: float | None
    reason: str


def _git_v2_project_refs(store_dir: Path) -> dict[str, GitCheckpointRef]:
    """Read loose and packed v2 tips and their latest checkpoint metadata in one command."""
    output = _read_confined_git(
        store_dir,
        "for-each-ref",
        f"--count={_GIT_REF_SCAN_LIMIT}",
        "--format=%(refname)%09%(objectname)%09%(objecttype)%09%(committerdate:unix)%09%(subject)",
        "refs/hermes/",
    )
    refs = {}
    for row in output.split("\n"):
        fields = row.split("\t", 4)
        if len(fields) != 5:
            continue
        ref, oid, object_type, raw_timestamp, reason = fields
        project = ref.removeprefix("refs/hermes/")
        if (
            ref != project
            and _is_safe_checkpoint_hash(project)
            and _is_checkpoint_oid(oid)
            and object_type == "commit"
        ):
            refs[project] = GitCheckpointRef(oid, _coerce_float(raw_timestamp) or None, reason)
    return refs


def _git_checkpoint_count(repo_dir: Path, ref: str) -> int:
    if _is_checkpoint_oid(ref):
        raw_count = _read_checkpoint_git(repo_dir, "rev-list", "--count", ref, "--")
    elif ref == "HEAD" or (
        ref.startswith("refs/hermes/")
        and _is_safe_checkpoint_hash(ref.removeprefix("refs/hermes/"))
    ):
        raw_count = _read_checkpoint_git(
            repo_dir, "rev-list", "--count", "--ignore-missing", ref, "--"
        )
    else:
        raise ValueError("invalid checkpoint Git revision")
    try:
        return int(raw_count)
    except ValueError as exc:
        raise OSError(f"git rev-list returned invalid count: {raw_count!r}") from exc


def _git_checkpoint_summary(repo_dir: Path, *, ref: str = "HEAD") -> tuple[int, float | None, str]:
    _confined_git_signature(repo_dir)
    _validate_confined_git_contents(repo_dir)
    commit_count = _git_checkpoint_count(repo_dir, ref)
    if commit_count == 0:
        return 0, None, ""

    raw = _read_checkpoint_git(
        repo_dir, "log", "-1", "--no-show-signature", "--format=%ct%x09%s", ref, "--"
    ).strip()
    if "\t" not in raw:
        return commit_count, None, raw

    ts_text, reason = raw.split("\t", 1)
    timestamp = _coerce_float(ts_text)
    return commit_count, (timestamp or None), reason


def _latest_runtime_activity_age(paths: HermesPaths, now: float) -> float | None:
    candidates = [
        paths.profile_path("state.db"),
        paths.profile_path("state.db-wal"),
        paths.profile_path("sessions", "sessions.json"),
        paths.profile_path("logs", "agent.log"),
        paths.shared_path("gateway_state.json"),
    ]
    latest = max((_mtime(path) or 0.0) for path in candidates)
    if latest <= 0.0:
        return None
    return max(0.0, now - latest)


_ESTOP_SENTINEL_NAME = "ESTOP"
_ESTOP_REASON_MAX_CHARS = 120
_ESTOP_MAX_BYTES = 16 * 1024


def _read_estop(paths: HermesPaths, now: float) -> dict[str, object]:
    """The ``ESTOP`` sentinel as RuntimeStatus fields.

    ``hermes pause`` writes ``<home>/ESTOP`` with optional JSON
    ``{"reason", "engaged_at"}``; any existing file is engaged, including an
    empty or corrupt one (``agent/estop.py:1-8,64-73``). A profile process
    checks its own home first, then the fleet root (``:33-50``), so hermesd
    checks ``profile_path`` then ``shared_path``. Presence is an ``lstat``: a
    symlinked sentinel still counts, but its target is never read. A stat error
    other than absence propagates, so the ``estop`` source keeps its last-good
    value instead of reporting "not paused".
    """
    profile_sentinel = paths.profile_path(_ESTOP_SENTINEL_NAME)
    root_sentinel = paths.shared_path(_ESTOP_SENTINEL_NAME)
    candidates = [("root", root_sentinel)]
    if profile_sentinel != root_sentinel:
        candidates.insert(0, ("profile", profile_sentinel))
    for scope, path in candidates:
        try:
            stat = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        home = paths.profile_home if scope == "profile" else paths.root_home
        data = _json_object_capped(_read_text_capped(path, home), max_bytes=_ESTOP_MAX_BYTES) or {}
        engaged_at = _iso_to_epoch(data.get("engaged_at"))
        return {
            "estop_engaged": True,
            "estop_reason": _excerpt(data.get("reason") or "", _ESTOP_REASON_MAX_CHARS),
            "estop_age_seconds": _age_seconds(
                engaged_at if engaged_at is not None else stat.st_mtime, now
            ),
            "estop_scope": scope,
        }
    return {
        "estop_engaged": False,
        "estop_reason": "",
        "estop_age_seconds": None,
        "estop_scope": "",
    }


# psutil centiseconds since the epoch are ~1.8e11 today, while Linux /proc
# start ticks since boot stay far below this for any realistic uptime.
_EPOCH_CENTISECONDS_FLOOR = 10_000_000_000


def _fingerprint_start_epoch(fingerprint: str) -> float | None:
    """Epoch seconds of the start time inside a kanban ``worker_started_at``.

    The value is ``"<instantiation epoch>|<start>"`` or a bare legacy integer
    (``hermes_cli/kanban_db_dispatch.py:367-378,396-413``), where ``<start>`` is
    ``gateway.status.get_process_start_time``: ``/proc`` clock ticks since boot
    on Linux, psutil ``create_time() * 100`` elsewhere
    (``gateway/status.py:458-468``). The caller compares an instantiation
    epoch when presented with a modern fingerprint.
    None when the value is unparseable or cannot be placed on the epoch.
    """
    raw = fingerprint.rsplit("|", 1)[-1].strip()
    try:
        value = int(raw)
    except ValueError:
        return None
    if value <= 0:
        return None
    if value >= _EPOCH_CENTISECONDS_FLOOR:
        try:
            epoch = value / 100.0
        except OverflowError:
            return None
        return epoch if math.isfinite(epoch) else None
    boot = _proc_boot_epoch()
    try:
        tick = os.sysconf("SC_CLK_TCK")
    except (AttributeError, OSError, ValueError):
        return None
    if boot is None or tick <= 0:
        return None
    try:
        epoch = boot + value / tick
    except OverflowError:
        return None
    return epoch if math.isfinite(epoch) else None


def _worker_identity(
    pid: int,
    recorded_start: float | None,
    observed: Mapping[int, float],
    pid_exists: Callable[[int], bool],
    *,
    legacy: bool = False,
) -> WorkerIdentity:
    """Whether ``pid`` is still the process whose start time was recorded.

    ``legacy`` marks a record written before fingerprints existed: only the
    pid's existence can be checked. A recorded start that is missing or that
    this host cannot observe leaves the verdict unverified, never live.
    """
    if pid <= 0:
        return WorkerIdentity.NONE
    if not pid_exists(pid):
        return WorkerIdentity.DEAD
    if legacy:
        return WorkerIdentity.LEGACY
    seen = observed.get(pid)
    if recorded_start is None or seen is None:
        return WorkerIdentity.UNVERIFIED
    if abs(seen - recorded_start) <= _PROCESS_START_TOLERANCE_SECONDS:
        return WorkerIdentity.LIVE
    return WorkerIdentity.REUSED


def _kanban_worker_identity(
    pid: int,
    fingerprint: str,
    observed: Mapping[int, float],
    pid_exists: Callable[[int], bool],
    *,
    current_epoch: str = "",
) -> WorkerIdentity:
    """Verdict for one kanban ``worker_pid``/``worker_started_at`` pair."""
    stored_epoch, separator, raw_start = fingerprint.partition("|")
    if not separator:
        # Includes the producer's explicit "unverified" marker.
        return _worker_identity(
            pid, _fingerprint_start_epoch(fingerprint), observed, pid_exists, legacy=not fingerprint
        )
    if pid <= 0:
        return WorkerIdentity.NONE
    if not pid_exists(pid):
        return WorkerIdentity.DEAD
    if stored_epoch != current_epoch:
        return (
            WorkerIdentity.REUSED if stored_epoch and current_epoch else WorkerIdentity.UNVERIFIED
        )
    seen = observed.get(pid)
    if seen is None or isinstance(seen, _WholeSecondStart) or not math.isfinite(seen):
        return WorkerIdentity.UNVERIFIED
    try:
        start = int(raw_start)
    except ValueError:
        return WorkerIdentity.UNVERIFIED
    if start >= _EPOCH_CENTISECONDS_FLOOR:
        # The Agent rounds the native kernel birth to centiseconds off Linux.
        matches = round(seen * 100) == start
    else:
        expected = _fingerprint_start_epoch(raw_start)
        if not current_epoch or expected is None:
            return WorkerIdentity.UNVERIFIED
        matches = seen == expected
    return WorkerIdentity.LIVE if matches else WorkerIdentity.REUSED
