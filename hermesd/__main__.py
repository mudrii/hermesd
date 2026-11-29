from __future__ import annotations

import argparse
import contextlib
import os
import secrets
import signal
import stat
import sys
from pathlib import Path
from types import FrameType

from hermesd import __version__
from hermesd.defaults import DEFAULT_LOG_TAIL_BYTES, DEFAULT_REFRESH_RATE, MAX_REFRESH_RATE
from hermesd.paths import default_hermes_home

# Argparse reports a type function's ValueError as "invalid <__name__> value",
# so every type function raises ArgumentTypeError with its own message instead.


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid positive integer: {value!r}") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return parsed


def _refresh_rate(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > MAX_REFRESH_RATE:
        raise argparse.ArgumentTypeError(f"value must be at most {MAX_REFRESH_RATE} seconds")
    return parsed


def _non_empty_path(value: str) -> Path:
    # Path("") is ".", which would silently target the working directory.
    if not value:
        raise argparse.ArgumentTypeError("path must not be empty")
    return Path(value)


def _snapshot_panel_num(value: str) -> int:
    from hermesd.panels import PANEL_NAMES

    try:
        parsed = int(value)
    except ValueError:
        parsed = None
    if parsed == 0:
        parsed = 10
    if parsed not in PANEL_NAMES:
        available = ", ".join(str(panel) for panel in sorted(PANEL_NAMES))
        raise argparse.ArgumentTypeError(f"snapshot panel must be one of: {available}")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="hermesd",
        description="TUI monitoring dashboard for Hermes AI agent",
    )
    parser.add_argument(
        "--hermes-home",
        type=_non_empty_path,
        default=None,
        help="Override ~/.hermes (default: $HERMES_HOME or ~/.hermes)",
    )
    parser.add_argument(
        "--refresh-rate",
        type=_refresh_rate,
        default=DEFAULT_REFRESH_RATE,
        help=f"Polling interval in seconds (default: {DEFAULT_REFRESH_RATE})",
    )
    parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help="Read profile-scoped data from ~/.hermes/profiles/<name> (default: root only)",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable color output",
    )
    parser.add_argument(
        "--snapshot",
        action="store_true",
        help="Render one overview snapshot to stdout and exit",
    )
    parser.add_argument(
        "--snapshot-file",
        type=_non_empty_path,
        default=None,
        help="Write the one-shot snapshot to a file instead of stdout",
    )
    parser.add_argument(
        "--snapshot-panel",
        type=_snapshot_panel_num,
        default=None,
        help="Select a panel by number (0 aliases panel 10); text snapshots render that detail view, JSON snapshots annotate full-state output",
    )
    parser.add_argument(
        "--snapshot-format",
        choices=("text", "json"),
        default="text",
        help="Snapshot output format (default: text)",
    )
    parser.add_argument(
        "--log-tail-bytes",
        type=_positive_int,
        default=DEFAULT_LOG_TAIL_BYTES,
        help=(
            "Bytes read from the end of each log file and cron output excerpt "
            f"per refresh (default: {DEFAULT_LOG_TAIL_BYTES})"
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"hermesd {__version__}",
    )
    return parser.parse_args(argv)


def resolve_hermes_home(args: argparse.Namespace) -> Path:
    cli_home: Path | None = args.hermes_home
    if cli_home is not None:
        return cli_home.expanduser()
    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env).expanduser()
    return default_hermes_home()


def resolve_profile_name(args: argparse.Namespace) -> str | None:
    profile: str | None = args.profile
    if profile:
        return profile
    env = os.environ.get("HERMES_PROFILE")
    if env:
        return env
    return None


def _snapshot_file_inside_hermes_home(snapshot_file: Path, hermes_home: Path) -> bool:
    from hermesd.collect.common import _path_is_within

    return _path_is_within(snapshot_file.expanduser(), hermes_home.expanduser())


def _open_snapshot_parent(parent: Path, protected_homes: tuple[Path, ...]) -> int:
    """Open the resolved output directory without following any new redirects."""
    from hermesd.collect.common import _resolve_path_or_oserror

    parent = _resolve_path_or_oserror(parent)
    protected = {_resolve_path_or_oserror(home) for home in protected_homes}
    protected_ids = set()
    for home in protected:
        if parent.is_relative_to(home):
            raise PermissionError("--snapshot-file must not write under hermes home")
        with contextlib.suppress(FileNotFoundError):
            metadata = home.stat()
            protected_ids.add((metadata.st_dev, metadata.st_ino))

    # Opening each directory for search also permits traversal without listing it.
    search_mode = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
    flags = search_mode | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.open(parent.anchor, flags)
    try:
        for part in parent.parts[1:]:
            try:
                child_fd = os.open(part, flags, dir_fd=parent_fd)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=parent_fd)
                child_fd = os.open(part, flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = child_fd
            metadata = os.fstat(parent_fd)
            if (metadata.st_dev, metadata.st_ino) in protected_ids:
                raise PermissionError("--snapshot-file must not write under hermes home")
    except BaseException:
        os.close(parent_fd)
        raise
    return parent_fd


def _write_snapshot_file(
    output_path: Path, snapshot_text: str, protected_homes: tuple[Path, ...] = ()
) -> None:
    parent_fd = _open_snapshot_parent(output_path.parent, protected_homes)
    temp_name: str | None = None
    try:
        with contextlib.suppress(FileNotFoundError):
            output = os.stat(output_path.name, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISLNK(output.st_mode):
                raise OSError("--snapshot-file must not be a symlink")

        name = f".hermesd-snapshot-{secrets.token_hex(8)}"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent_fd)
        temp_name = name
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as temp_file:
                temp_file.write(snapshot_text)
        finally:
            os.close(fd)
        os.replace(temp_name, output_path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except BaseException:
        if temp_name is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_name, dir_fd=parent_fd)
        raise
    finally:
        os.close(parent_fd)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    hermes_home = resolve_hermes_home(args)
    profile_name = resolve_profile_name(args)
    if not hermes_home.is_dir():
        print(f"Error: {hermes_home} does not exist", file=sys.stderr)
        sys.exit(1)
    if args.snapshot_file is not None:
        raw_snapshot_path = args.snapshot_file.expanduser()
        if raw_snapshot_path.is_symlink():
            print("Error: --snapshot-file must not be a symlink", file=sys.stderr)
            sys.exit(1)
        if _snapshot_file_inside_hermes_home(args.snapshot_file, hermes_home):
            print("Error: --snapshot-file must not write under hermes home", file=sys.stderr)
            sys.exit(1)
    from hermesd.app import DashboardApp

    try:
        app = DashboardApp(
            hermes_home=hermes_home,
            refresh_rate=args.refresh_rate,
            no_color=args.no_color,
            profile_name=profile_name,
            log_tail_bytes=args.log_tail_bytes,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if (
        args.snapshot
        or args.snapshot_file is not None
        or args.snapshot_panel is not None
        or args.snapshot_format != "text"
    ):
        # Mirror the signal handling in DashboardApp.run() so Ctrl+C/SIGTERM
        # during a slow collect exits cleanly instead of dumping a traceback.
        # The first signal is caught; the handler then re-arms the default
        # disposition so a second signal can still kill a wedged collect.
        interrupted_signal: list[int] = []

        def _snapshot_signal_handler(sig: int, frame: FrameType | None) -> None:
            interrupted_signal.append(sig)
            with contextlib.suppress(Exception):
                app._collector.interrupt_searches()
            signal.signal(sig, signal.SIG_DFL)

        previous_sigint = signal.signal(signal.SIGINT, _snapshot_signal_handler)
        previous_sigterm = signal.signal(signal.SIGTERM, _snapshot_signal_handler)
        try:
            if args.snapshot_format == "json":
                snapshot_text = app.render_snapshot_json(panel_num=args.snapshot_panel)
            else:
                snapshot_text = app.render_snapshot_text(panel_num=args.snapshot_panel)
            if interrupted_signal:
                sig = interrupted_signal[0]
                print(
                    f"Interrupted by signal {sig}; snapshot discarded.",
                    file=sys.stderr,
                )
                sys.exit(128 + sig)
            if args.snapshot_file is not None:
                output_path = args.snapshot_file.expanduser()
                if output_path.is_symlink():
                    print("Error: --snapshot-file must not be a symlink", file=sys.stderr)
                    sys.exit(1)
                if any(
                    _snapshot_file_inside_hermes_home(output_path, home)
                    for home in (app.root_home, hermes_home)
                ):
                    print(
                        "Error: --snapshot-file must not write under hermes home", file=sys.stderr
                    )
                    sys.exit(1)
                _write_snapshot_file(output_path, snapshot_text, (app.root_home, hermes_home))
            else:
                if args.snapshot_format == "json":
                    print(snapshot_text)
                else:
                    print(snapshot_text, end="")
        finally:
            signal.signal(signal.SIGINT, previous_sigint)
            signal.signal(signal.SIGTERM, previous_sigterm)
            app.close()
        return
    app.run()


def cli() -> None:
    """Run the command-line entry point with user-facing I/O errors."""
    try:
        main()
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess test
    cli()
