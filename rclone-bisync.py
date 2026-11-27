#!/usr/bin/env python3

"""
Two-way sync of home folders with Backblaze B2, using `rclone bisync`.

A folder is synced on this machine only if its local folder exists and it has
been set up here with `init`. Run `init` once per folder per machine, then run
`sync` as often as you like:

    $ rclone-bisync.py status -v
    $ rclone-bisync.py init ~/Documents
    $ rclone-bisync.py sync

To stop syncing a folder on this machine, delete bisync's listing files for it
from rclone's cache folder, usually `~/.cache/rclone/bisync/`.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import enum
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys


CHECK_CONTENTS = 'Used by `rclone bisync --check-access`. Do not delete.\n'
MIN_VERSION = (1, 66)
INSTALL_HINT = (
    'Install the latest version with:\n'
    '    go install github.com/rclone/rclone@latest\n'
    'then make sure that ~/go/bin is on your PATH.'
)

# Options common to both resync and normal runs.
COMMON_OPTIONS = [
    '--fast-list',
    '--resilient',
    '--recover',
    '--max-lock', '2m',
    '--conflict-resolve', 'newer',
    '--conflict-loser', 'num',
    # Use B2's free SHA1s, but only hash local files that are being transferred.
    '--compare', 'size,modtime,checksum',
    '--slow-hash-sync-only',
]


class ScriptError(Exception):
    """
    An error with a message fit to show the user.
    """


class RcloneNotFound(ScriptError):
    """
    The rclone command is not installed, or not on the PATH.
    """
    def __init__(self) -> None:
        super().__init__(f"rclone command not found.\n{INSTALL_HINT}")


class State(enum.Enum):
    """
    Whether a folder is synced on this machine.
    """
    OFF = enum.auto()
    NOT_SET_UP = enum.auto()
    ON = enum.auto()
    MISSING = enum.auto()


@dataclass(frozen=True)
class Folder:
    """
    A local folder and the remote it is synced with.
    """
    name: str
    local: Path
    remote: str

    @property
    def check_filename(self) -> str:
        """
        Name of the hidden file that `--check-access` looks for on both sides.
        """
        bucket = self.remote.partition(':')[2].split('/')[0]
        return f".rclone-check-access-{bucket}"

    @property
    def local_arg(self) -> str:
        """
        Local path as given to rclone, with trailing slash.
        """
        return f"{self.local}/"

    def listing_base(self, cache: Path) -> Path:
        """
        Path to bisync's listing files for this folder, minus their suffixes.
        """
        name = f"{canonical(str(self.local))}..{canonical(self.remote)}"
        return cache / 'bisync' / name

    def last_sync(self, cache: Path) -> datetime | None:
        """
        Time of the last successful sync, or None if never set up.
        """
        base = self.listing_base(cache)
        listings = [Path(f"{base}.path{n}.lst") for n in (1, 2)]
        if not all(path.exists() for path in listings):
            return None
        return datetime.fromtimestamp(listings[0].stat().st_mtime)

    def state(self, cache: Path) -> State:
        """
        Find whether this folder is synced on this machine.
        """
        exists = self.local.is_dir()
        set_up = self.last_sync(cache) is not None
        if exists:
            return State.ON if set_up else State.NOT_SET_UP
        return State.MISSING if set_up else State.OFF


HOME = Path.home()
FOLDERS = {folder.name: folder for folder in (
    Folder('3d-prints', HOME / '3d-prints', 'remote:leon-3d-prints'),
    Folder('books', HOME / 'Books', 'remote:leon-books'),
    Folder('documents', HOME / 'Documents', 'remote:leon-documents'),
    Folder('music', HOME / 'Music', 'remote:leon-music'),
    Folder('photos', HOME / 'Photos', 'remote:leon-photos'),
)}


def canonical(path: str) -> str:
    """
    Convert path into the form bisync uses when naming its listing files.
    """
    # Mirrors CanonicalPath() in rclone's cmd/bisync/bilib/canonical.go
    return re.sub(r'[\s\\/:?*]', '_', path.strip('\\/'))


def folder_from_path(argument: str) -> Folder:
    """
    Find the folder whose local path matches the given path.

    Relative paths may be relative to the current folder or to the home folder.
    """
    path = Path(argument).expanduser()
    # Use abspath() rather than resolve(), so symlinked folders still match.
    candidates = {Path(os.path.abspath(path)), Path(os.path.abspath(HOME / path))}
    for folder in FOLDERS.values():
        if folder.local in candidates:
            return folder
    choices = ', '.join(tilde(folder.local) for folder in FOLDERS.values())
    raise argparse.ArgumentTypeError(
        f"not a synced folder: {argument!r} (choose from {choices})"
    )


def human_size(size: int) -> str:
    """
    Format a size in bytes using decimal units, eg. '410.7 GB'.
    """
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    value = float(size)
    unit = units.pop(0)
    while value >= 1000 and units:
        value /= 1000
        unit = units.pop(0)
    return f"{size} B" if unit == 'B' else f"{value:.1f} {unit}"


def mount_point(path: Path) -> Path:
    """
    Find the mount point of the filesystem that holds path, or would hold it.
    """
    while not path.exists():
        path = path.parent
    # Resolve symlinks, eg. a folder linked to a USB drive.
    path = path.resolve()
    while not os.path.ismount(path):
        path = path.parent
    return path


def print_table(rows: list[tuple[str, ...]], right: frozenset[int] = frozenset()) -> None:
    """
    Print rows as aligned columns, right-aligning the given column numbers.
    """
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    for row in rows:
        cells = [
            cell.rjust(width) if i in right else cell.ljust(width)
            for i, (cell, width) in enumerate(zip(row, widths))
        ]
        print('  '.join([*cells, row[-1]]))


def remote_size(remote: str) -> int:
    """
    Total size in bytes of the current versions of all files in remote.
    """
    output = rclone_output('size', remote, '--fast-list', '--json')
    size: int = json.loads(output)['bytes']
    return size


def tilde(path: Path) -> str:
    """
    Shorten path by replacing home folder with a tilde.
    """
    try:
        return f"~/{path.relative_to(HOME)}"
    except ValueError:
        return str(path)


def rclone_output(*args: str) -> str:
    """
    Run rclone and return its standard output.
    """
    try:
        result = subprocess.run(
            ['rclone', *args], capture_output=True, check=True, text=True,
        )
    except FileNotFoundError as e:
        raise RcloneNotFound() from e
    except subprocess.CalledProcessError as e:
        message = f"Command failed: {shlex.join(e.cmd)}\n{e.stderr.strip()}"
        raise ScriptError(message) from e
    return result.stdout


def rclone_run(*args: str) -> int:
    """
    Run rclone in the foreground and return its exit code.
    """
    command = ['rclone', *args]
    if sys.stdout.isatty():
        command.append('--progress')
    print(shlex.join(command), flush=True)
    try:
        process = subprocess.Popen(command)
    except FileNotFoundError as e:
        raise RcloneNotFound() from e

    interrupted = False
    while True:
        try:
            returncode = process.wait()
            break
        except KeyboardInterrupt:
            # rclone gets the SIGINT too, so give it time to shut down cleanly.
            interrupted = True
    if interrupted:
        raise KeyboardInterrupt
    return returncode


def cache_dir() -> Path:
    """
    Find rclone's cache folder, where bisync keeps its listing files.
    """
    output = rclone_output('config', 'paths')
    match = re.search(r'^Cache dir:\s*(.+)$', output, re.MULTILINE)
    if match is None:
        raise ScriptError(f"Cache dir not found in output of 'rclone config paths':\n{output}")
    return Path(match[1].strip())


def check_version() -> None:
    """
    Raise an error if the installed rclone is too old for our bisync options.
    """
    output = rclone_output('version')
    match = re.search(r'\bv(\d+)\.(\d+)', output)
    if match is None:
        raise ScriptError(f"Could not read version from 'rclone version':\n{output}")
    version = (int(match[1]), int(match[2]))
    if version < MIN_VERSION:
        found = '.'.join(map(str, version))
        needed = '.'.join(map(str, MIN_VERSION))
        raise ScriptError(f"rclone v{found} is too old, need v{needed} or newer.\n{INSTALL_HINT}")


def confirm() -> bool:
    """
    Ask the user to confirm by typing 'yes'.
    """
    print()
    print("###########################")
    print("# Does this look correct? #")
    print("###########################")
    try:
        reply = input("Type 'yes' to execute: ")
    except EOFError:
        return False
    return reply.strip().lower() == 'yes'


def cmd_init(args: argparse.Namespace) -> int:
    """
    Set up a folder for syncing on this machine, using a resync.
    """
    folder: Folder = args.folder
    label = tilde(folder.local)
    check_version()
    cache = cache_dir()

    if not folder.local.is_dir():
        raise ScriptError(
            f"Local folder not found: {folder.local}\n"
            f"Create it first to turn on syncing for {label}"
        )
    if folder.last_sync(cache) is not None and not args.force:
        raise ScriptError(
            f"{label} is already set up on this machine.\n"
            "Resyncing again can bring back files that were deleted on other machines.\n"
            "Use --force if you are sure."
        )

    # No --check-access here, as bisync enforces it even during a resync.
    command = [
        'bisync', folder.local_arg, folder.remote,
        '--resync', '--resync-mode', 'newer',
        *COMMON_OPTIONS,
    ]
    print("DRY RUN")
    if rclone_run(*command, '--dry-run') != 0:
        raise ScriptError("Dry run failed, aborting.")

    if not confirm():
        print("Aborted")
        return 1

    check_file = folder.local / folder.check_filename
    if not check_file.exists():
        check_file.write_text(CHECK_CONTENTS)

    print()
    returncode = rclone_run(*command)
    if returncode != 0:
        print(f"\nInit failed for {label} (exit code {returncode})", file=sys.stderr)
    return returncode


def cmd_status(args: argparse.Namespace) -> int:
    """
    Show the sync state of every folder on this machine.
    """
    cache = cache_dir()
    sizes: dict[str, int] = {}
    if args.verbose:
        print("Measuring remote buckets...", file=sys.stderr, flush=True)
        remotes = [folder.remote for folder in FOLDERS.values()]
        with ThreadPoolExecutor() as executor:
            sizes = dict(zip(remotes, executor.map(remote_size, remotes)))

    rows: list[tuple[str, ...]] = [('NAME', 'LOCAL', 'REMOTE', 'STATE')]
    if args.verbose:
        rows[0] = ('NAME', 'LOCAL', 'REMOTE', 'SIZE', 'STATE')
    for folder in FOLDERS.values():
        state = folder.state(cache)
        last_sync = folder.last_sync(cache)
        if state is State.ON:
            assert last_sync is not None
            description = f"on, last sync {last_sync:%Y-%m-%d %H:%M}"
        elif state is State.NOT_SET_UP:
            description = f"not set up, run 'init {tilde(folder.local)}' to turn on"
        elif state is State.MISSING:
            description = "local folder missing!"
        else:
            description = "off"
        row = [folder.name, tilde(folder.local), folder.remote, description]
        if args.verbose:
            row.insert(3, human_size(sizes[folder.remote]))
        rows.append(tuple(row))
    print_table(rows, right=frozenset({3}) if args.verbose else frozenset())

    if args.verbose:
        print()
        mounts: dict[Path, list[Folder]] = {}
        for folder in FOLDERS.values():
            mounts.setdefault(mount_point(folder.local), []).append(folder)
        for mount, folders in mounts.items():
            free = human_size(shutil.disk_usage(mount).free)
            names = ', '.join(tilde(folder.local) for folder in folders)
            print(f"Free space: {free} on {mount} ({names})")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """
    Run bisync on folders that are turned on for this machine.
    """
    cache = cache_dir()
    explicit = bool(args.names)
    names = args.names or list(FOLDERS)
    failures = []

    for name in names:
        folder = FOLDERS[name]
        state = folder.state(cache)
        if state is State.OFF:
            if explicit:
                print(f"Skipping {name!r}: local folder not found: {folder.local}", file=sys.stderr)
                failures.append(name)
            continue
        if state is State.NOT_SET_UP:
            print(f"Skipping {name!r}: not set up, run 'init {tilde(folder.local)}' to turn on")
            if explicit:
                failures.append(name)
            continue
        if state is State.MISSING:
            base = folder.listing_base(cache)
            print(
                f"Skipping {name!r}: local folder missing: {folder.local}\n"
                f"To stop syncing it here, delete: {base}.*",
                file=sys.stderr,
            )
            failures.append(name)
            continue

        print(f"\n==> {name}: {tilde(folder.local)} <-> {folder.remote}")
        command = [
            'bisync', folder.local_arg, folder.remote,
            '--check-access', '--check-filename', folder.check_filename,
            *COMMON_OPTIONS,
        ]
        if args.dry_run:
            command.append('--dry-run')
        returncode = rclone_run(*command)
        if returncode != 0:
            print(
                f"Sync failed for {name!r} (exit code {returncode}).\n"
                f"If bisync asks for a resync, find out why first, then run "
                f"'init {tilde(folder.local)} --force'.",
                file=sys.stderr,
            )
            failures.append(name)

    if failures:
        print(f"\nProblems with: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


def parse_args() -> argparse.Namespace:
    """
    Parse command-line arguments.
    """
    parser = argparse.ArgumentParser(
        description=__doc__.strip().splitlines()[0] if __doc__ else None,
    )
    subparsers = parser.add_subparsers(required=True, metavar='COMMAND')

    status = subparsers.add_parser('status', help='show sync state of every folder')
    status.add_argument(
        '-v', '--verbose', action='store_true',
        help='also show bucket sizes and free disk space (slower, lists every bucket)',
    )
    status.set_defaults(func=cmd_status)

    init = subparsers.add_parser('init', help='set up a folder for syncing on this machine')
    init.add_argument(
        'folder', type=folder_from_path, metavar='FOLDER',
        help=', '.join(tilde(folder.local) for folder in FOLDERS.values()),
    )
    init.add_argument('--force', action='store_true', help='resync even if already set up')
    init.set_defaults(func=cmd_init)

    sync = subparsers.add_parser('sync', help='sync folders turned on for this machine')
    sync.add_argument(
        'names', nargs='*', choices=FOLDERS, metavar='NAME',
        help='folders to sync (default: all turned on)',
    )
    sync.add_argument('-n', '--dry-run', action='store_true', help='show changes only')
    sync.set_defaults(func=cmd_sync)

    if len(sys.argv) == 1:
        parser.print_help()
        parser.exit()
    return parser.parse_args()


def main() -> int:
    # Keep our stdout in order with stderr and rclone's output when piped.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    args = parse_args()
    try:
        returncode: int = args.func(args)
    except ScriptError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        return 130
    return returncode


if __name__ == '__main__':
    sys.exit(main())
