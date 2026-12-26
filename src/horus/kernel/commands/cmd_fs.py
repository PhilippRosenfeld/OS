import logging
import random
import re
import secrets
from sqlite3 import NotSupportedError

import pyglet

from horus.filesystem.cipher import WrongKeyError
from horus.filesystem.disk_usage import drive_of, free_kb
from horus.filesystem.file_types import FILE_TYPES
from horus.filesystem.node import DirectoryNotEmptyError, NodeType, ProtectedFileError
from horus.filesystem.permissions import AccessDeniedError, can_write, permissions_to_octal
from horus.kernel.commands.command_parser import CommandArgumentParser, CommandParseError
from horus.kernel.registry import command
from horus.processes.process import process as Process
from horus.ui.screens.loading_screen import LoadingScreen

logger = logging.getLogger(__name__)


def _spawn_crypto_process(ctx, name: str):
    """Adds a visible process to the table for the duration of an encrypt/
    decrypt operation, so it shows up in top/ps while the progress bar runs
    -- ProcessTable.add_process() publishes ProcessStartedEvent itself, so
    nothing else here needs to touch the event bus directly. Returns None
    (and does nothing) if this context has no process table, e.g. a minimal
    test Context."""
    if ctx.process_table is None:
        return None
    return ctx.process_table.add_process(
        Process(name=name, pid=0, owner=ctx.effective_user, cpu_mhz=800.0, mem_kb=4096, volatility=2.5)
    )


def _finish_crypto_process(ctx, proc) -> None:
    """Removes a process spawned by _spawn_crypto_process() once the
    operation it represented has finished. No-op if that spawn was itself a
    no-op (no process table available)."""
    if proc is None or ctx.process_table is None:
        return
    ctx.process_table.remove_process(proc.pid, user=ctx.effective_user)

_PROGRESS_BAR_WIDTH = 24
_PROGRESS_STALL_CHANCE = 0.35  # chance a tick makes no progress at all -- a stutter
_PROGRESS_MIN_STEP = 3  # percentage points gained on a non-stalled tick
_PROGRESS_MAX_STEP = 12


def _render_progress_bar(ctx, row: int, percent: float) -> None:
    percent = max(0.0, min(100.0, percent))
    filled = round(_PROGRESS_BAR_WIDTH * percent / 100)
    bar = "#" * filled + "-" * (_PROGRESS_BAR_WIDTH - filled)
    ctx.screen.write_string(0, row, f"[{bar}] {percent:3.0f}%")


def _run_with_progress_bar(ctx, sound_name: str, on_complete, interval: float) -> None:
    """Shows a progress bar on the line right after the cursor's current
    position, ticking forward at random (and sometimes stalling entirely --
    a stutter, not steady progress) until it hits 100%, then calls
    on_complete(). Plays `sound_name` on loop for exactly as long as the bar
    takes, stopping the instant it completes. Total duration is therefore
    different every time, not a fixed animation length.

    Only call this once the operation is already known to succeed -- it's a
    purely cosmetic delay before revealing a result that's already decided,
    not a validation step. Pushes a LoadingScreen for the duration so the
    shell underneath doesn't print a fresh prompt or blink its cursor over
    the animation (the calling command has already returned by the time the
    ticks are still running). In a program's window that screen would cover
    every window, so there only the window's own input waits."""
    bar_row = ctx.screen.cursor_row
    player = ctx.sounds.play_looped(sound_name) if ctx.sounds is not None else None
    window_input = ctx.input_handler if ctx.window_name != "shell" else None
    loading_screen = None
    if window_input is not None:
        window_input.begin_job()
    elif ctx.screens is not None:
        loading_screen = LoadingScreen(ctx.screen, ctx.screens)
        ctx.screens.push(loading_screen)

    state = {"percent": 0.0}
    _render_progress_bar(ctx, bar_row, 0.0)

    def _tick(dt: float) -> None:
        if random.random() < _PROGRESS_STALL_CHANCE:
            return  # stutter: this tick makes no progress

        state["percent"] += random.uniform(_PROGRESS_MIN_STEP, _PROGRESS_MAX_STEP)
        if state["percent"] >= 100:
            pyglet.clock.unschedule(_tick)
            if player is not None:
                player.pause()
            on_complete()  # writes the result at bar_row before start_line() below overwrites it
            if loading_screen is not None:
                ctx.screens.pop()
            if window_input is not None:
                window_input.end_job()
        else:
            _render_progress_bar(ctx, bar_row, state["percent"])

    pyglet.clock.schedule_interval(_tick, interval)

_FLAG_ALIASES = {
    "p": "protected", "protected": "protected",
    "H": "hidden", "hidden": "hidden",  # capital H -- lowercase "-h" is taken by --help
    "i": "immutable", "immutable": "immutable",
}

_CHATTR_HELP = """usage: chattr <flags> <path>

Toggles protected/hidden/immutable flags on a file or directory.
Flags are a sign ('+' or '-') followed by either a shorthand letter
(p, H, i) or the full name, and can be combined:

  chattr +p secret.txt          protect secret.txt
  chattr -H notes.txt           unhide notes.txt
  chattr +pi archive/           protect and make archive/ immutable
  chattr +protected-hidden f    protect and unhide f in one call"""

# One sign followed by either one long name, or a run of one-letter shorthands.
_FLAG_GROUP = re.compile(r"([+-])(protected|hidden|immutable|[pHi]+)")

def _parse_flags(flags_str: str) -> dict[str, bool]:
    """Parses strings like '+p+h-i', '+pi-h', or '+protected-hidden' into
    {'protected': True, 'hidden': True, 'immutable': False}."""
    matches = _FLAG_GROUP.findall(flags_str)
    consumed = "".join(f"{sign}{body}" for sign, body in matches)
    if consumed != flags_str:
        raise ValueError(f"invalid flag syntax: '{flags_str}'")

    updates: dict[str, bool] = {}
    for sign, body in matches:
        value = (sign == "+")
        if body in ("protected", "hidden", "immutable"):
            updates[body] = value
        else:
            for letter in body:
                updates[_FLAG_ALIASES[letter]] = value
    return updates

def _build_ls_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="ls", add_help=True, description="List current directory content")
    parser.add_argument("-a", "--all", action="store_true", help="Show all files, including directory entries and hidden files")
    parser.add_argument("-m", "--meta", action="store_true", help="Shows the metadata")
    parser.add_argument("-r", "--recursive", action="store_true", help="Recursively displays sub-directories.")
    parser.add_argument("-R", "--tree", action="store_true", help="Show subdirectories treelike, indented. Ignores -m argument.")
    return parser

def _build_cd_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="cd", add_help=True, description="Change current directory")
    parser.add_argument("path", nargs="*") 
    return parser

def _build_mkdir_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="mkdir", add_help=True, description="Create a new directory")
    parser.add_argument("path")
    parser.add_argument("-p", "--protected", action="store_true", help="Makes directory protected")
    parser.add_argument("-H", "--hidden", action="store_true", help="Makes directory hidden")
    parser.add_argument("-i", "--immutable", action="store_true", help="Makes directory immutable")
    return parser

def _build_rm_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="rm", add_help=True, description="Remove a file or directory")
    parser.add_argument("path", nargs=1)
    parser.add_argument("-r", "--recursive", action="store_true", help="Remove a directory with everything in it")
    parser.add_argument("-f", "--force", action="store_true", help="Do not report a missing file")
    return parser

def _build_chmod_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="chmod", add_help=True,
                                    description="Change file/directory permissions")
    parser.add_argument("mode", help="3-digit octal mode, e.g. 755")
    parser.add_argument("path")
    return parser

def _build_chattr_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="chattr", add_help=False,
                                    description="Toggle protected/hidden/immutable flags")
    return parser

def _build_cat_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="cat", add_help=True, description="Print a file's contents")
    parser.add_argument("path")
    return parser

def _build_encrypt_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="encrypt", add_help=True, description="Encrypt a file")
    parser.add_argument("path")
    parser.add_argument("-k", "--key", help="Optional encryption key")
    parser.add_argument("-m", "--method", choices=["xor", "aes"], default="xor", help="Encryption method to use (default: xor)")
    return parser

def _build_decrypt_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="decrypt", add_help=True, description="Decrypt a file")
    parser.add_argument("path")
    parser.add_argument("-k", "--key", required=True, help="Decryption key")
    parser.add_argument("-m", "--method", choices=["xor", "aes"], default="xor",
                         help="Must match the method the file was encrypted with (default: xor)")
    return parser

def _build_touch_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="touch", add_help=True, description="Create an empty file or update its mtime")
    parser.add_argument("path")
    return parser

def _build_cp_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="cp", add_help=True, description="Copy a file or directory")
    parser.add_argument("source")
    parser.add_argument("destination")
    parser.add_argument("-r", "--recursive", action="store_true", help="Recursively copy directories")
    parser.add_argument("-f", "--force", action="store_true", help="Overwrite existing files without prompting")
    return parser

def _build_mv_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="mv", add_help=True, description="Move or rename a file or directory")
    parser.add_argument("source")
    parser.add_argument("destination")
    parser.add_argument("-f", "--force", action="store_true", help="Overwrite an existing file")
    return parser

_ls_parser = _build_ls_parser()
_cd_parser = _build_cd_parser()
_mkdir_parser = _build_mkdir_parser()
_rm_parser = _build_rm_parser()
_chmod_parser = _build_chmod_parser()
_chattr_parser = _build_chattr_parser()
_cat_parser = _build_cat_parser()
_encrypt_parser = _build_encrypt_parser()
_decrypt_parser = _build_decrypt_parser()
_touch_parser = _build_touch_parser()
_cp_parser = _build_cp_parser()
_mv_parser = _build_mv_parser()

# Fixed column widths for 'ls -m', so C:/M: line up regardless of owner,
# type or size -- _format_size() never gets wider than _SIZE_WIDTH.
_OWNER_WIDTH = 8
_TYPE_WIDTH = len("DIRECTORY")
_SIZE_WIDTH = len("1023.9 KB")


def _format_size(size: int) -> str:
    """Bytes as-is below 1 KB, otherwise the largest fitting unit (KB, MB,
    GB) with one decimal -- e.g. 512 B, 1.5 KB, 12.0 MB."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB"):
        value /= 1024
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"


def _print_node(ctx, node, show_meta: bool) -> None:
    type = "DIRECTORY" if node.type is NodeType.DIRECTORY else "FILE"
    hidden = "H" if node.hidden else "V"
    protected = "P" if node.protected else "U"
    immutable = "I" if node.immutable else "M"
    if show_meta:
        created_at = node.created_at.isoformat(sep=" ", timespec="seconds")
        modified_at = node.modified_at.isoformat(sep=" ", timespec="seconds")
        ctx.write_line(f"{node.permissions}    {hidden}-{protected}-{immutable}    {node.owner:<{_OWNER_WIDTH}}   "
                       f"{type:<{_TYPE_WIDTH}}   {_format_size(node.size):>{_SIZE_WIDTH}}   "
                       f"C:{created_at}   M:{modified_at}   {node.name}")
    else:
        ctx.write_line(f"{node.permissions}   {node.owner}   {type}   {node.name}")

def _print_tree(ctx, fs, path: str, show_all: bool, depth: int = 0) -> None:
    """Recursively writes a directory's contents with indentation showing
    nesting depth. Called once per directory, not via list_dir(recursive=True),
    so parent/child structure is preserved for the indentation."""
    entries = fs.list_dir(path, show_all=show_all)
    entries.sort(key=lambda n: n.name)

    for entry in entries:
        indent = "  " * depth
        marker = "/" if entry.type == NodeType.DIRECTORY else ""
        ctx.write_line(f"{indent}{entry.name}{marker}")

        if entry.type == NodeType.DIRECTORY:
            child_path = path.rstrip("/") + "/" + entry.name
            _print_tree(ctx, fs, child_path, show_all, depth + 1)

def _list_directory(ctx, path: str, args) -> None:
    """Lists one directory's contents, then (if args.recursive) descends into each
    subdirectory in turn, printing a 'path:' header before each one."""
    nodes = ctx.fs.list_dir(path=path, show_all=args.all)
    if args.recursive:
        ctx.write_line(f"{path}:")
    for node in nodes:
        _print_node(ctx, node, args.meta)
    if args.recursive:
        for node in nodes:
            if node.type == NodeType.DIRECTORY:
                _list_directory(ctx, path.rstrip("/") + "/" + node.name, args)


@command("ls", help_text="List current directory content", category="filesystem")
def ls(ctx, argv: list[str]) -> None:
    try:
        args = _ls_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    try:
        if args.tree:
            _print_tree(ctx, ctx.fs, ctx.cwd, show_all=args.all)
        else:
            _list_directory(ctx, ctx.cwd, args)
    except FileNotFoundError as e:
        ctx.write_line(f"ls: File not found: {e}")
        return
    except NotADirectoryError as e:
        ctx.write_line(f"ls: Path does not lead to a directory: {e}")
        return

@command("cd", help_text="Change current directory", category="filesystem")
def cd(ctx, argv: list[str]) -> None:
    try:
        args = _cd_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    if ctx.fs.exists(ctx.resolve_path("/".join(args.path))) and ctx.fs.get_file_type(ctx.resolve_path("/".join(args.path))) == ".dir":  # Check if the path exists and is a directory
        ctx.cwd = ctx.resolve_path("/".join(args.path)) if args.path else ctx.cwd
    else:
        ctx.write_line(f"cd: No such file or directory: {'/'.join(args.path)}")
        
        
@command("mkdir", help_text="Create a new directory", category="filesystem")
def mkdir(ctx, argv: list[str]) -> None:
    try:
        args = _mkdir_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    path = ctx.resolve_path(args.path)

    try:
        ctx.fs.mkdir(path, user=ctx.effective_user, hidden=args.hidden, protected=args.protected, immutable=args.immutable)
    except FileExistsError:
        ctx.write_line(f"mkdir: cannot create directory '{args.path}': File exists")
    except ProtectedFileError:
        ctx.write_line(f"mkdir: cannot create directory '{args.path}': Directory is protected")
    except (FileNotFoundError, NotADirectoryError) as e:
        ctx.write_line(f"mkdir: cannot create directory '{args.path}': {e}")
    except Exception as e:
        ctx.write_line(f"mkdir: error creating directory '{args.path}': {e}")
        
        
@command("rm", help_text="Remove a file or directory", category="filesystem")
def rm(ctx, argv: list[str]) -> None:
    try:
        args = _rm_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    path = ctx.resolve_path(args.path[0])

    if args.recursive and _is_directory(ctx.fs, path):
        _remove_directory(ctx, args.path[0], path)
        return

    try:
        ctx.fs.remove(path, user=ctx.effective_user)
        ctx.write_line(f"Removed: {args.path[0]}")
    except FileNotFoundError:
        if not args.force:
            ctx.write_line(f"rm: cannot remove '{args.path[0]}': No such file or directory")
    except DirectoryNotEmptyError:
        ctx.write_line(f"rm: cannot remove '{args.path[0]}': Directory not empty (use -r)")
    except ProtectedFileError:
        ctx.write_line(f"rm: cannot remove '{args.path[0]}': File is protected")
    except AccessDeniedError:
        ctx.write_line(f"rm: cannot remove '{args.path[0]}': Permission denied")


def _remove_directory(ctx, shown: str, path: str) -> None:
    """rm -r on the directory `path`, which the user typed as `shown`."""
    if shown.rstrip("/").rsplit("/", 1)[-1] in (".", ".."):
        ctx.write_line(f"rm: refusing to remove '{shown}'")
        return
    if path == "/" or _holds_mount_point(ctx, path):
        ctx.write_line(f"rm: cannot remove '{shown}': Device or resource busy")
        return

    if _remove_tree(ctx, path):
        ctx.write_line(f"Removed: {shown}")
    while not ctx.fs.exists(ctx.cwd):  # never stay in a directory that is gone
        ctx.cwd = ctx.cwd.rsplit("/", 1)[0] or "/"


def _remove_tree(ctx, path: str) -> bool:
    """Removes `path` and everything in it. What may not be changed is reported
    and stays, a directory with all its content; so do the directories above.
    True if nothing stayed."""
    if not can_write(ctx.fs.get_meta(path), ctx.effective_user):
        ctx.write_line(f"rm: cannot remove '{path}': Permission denied")
        return False

    complete = True
    if _is_directory(ctx.fs, path):
        for node in ctx.fs.list_dir(path, show_all=True, recursive=False):
            complete = _remove_tree(ctx, f"{path}/{node.name}") and complete
    if complete:
        ctx.fs.remove(path, user=ctx.effective_user)
    return complete


@command("chmod", help_text="Change file/directory permissions", category="filesystem")
def chmod(ctx, argv: list[str]) -> None:
    try:
        args = _chmod_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    path = ctx.resolve_path(args.path)

    try: 
        ctx.fs.chmod(path, mode=args.mode, user=ctx.effective_user)
    except ValueError as e:
        ctx.write_line(f"chmod: {e}")
    except FileNotFoundError:
        ctx.write_line(f"chmod: cannot access '{args.path}': No such file or directory")
    except AccessDeniedError:
        ctx.write_line(f"chmod: changing permissions of '{args.path}': Operation not permitted")

@command("chattr", help_text="Toggle protected/hidden/immutable flags", category="filesystem")
def chattr(ctx, argv: list[str]) -> None:
    if not argv or argv[0] in ("-h", "--help"):
        ctx.write_line(_CHATTR_HELP)
        return

    if len(argv) != 2:
        ctx.write_line("usage: chattr <flags> <path>")
        return

    flags_str, raw_path = argv   # beide direkt aus argv, keine args.flags/args.path mehr

    try:
        updates = _parse_flags(flags_str)
    except ValueError as e:
        ctx.write_line(f"chattr: {e}")
        return

    if not updates:
        ctx.write_line("chattr: no flags given, e.g. +p, -hidden, +p+H-i")
        return

    path = ctx.resolve_path(raw_path)
    try:
        ctx.fs.set_attributes(path, user=ctx.effective_user, **updates)
    except FileNotFoundError:
        ctx.write_line(f"chattr: cannot access '{raw_path}': No such file or directory")
    except AccessDeniedError:
        ctx.write_line(f"chattr: changing attributes of '{raw_path}': Operation not permitted")


@command("cat", help_text="Print a file's contents", category="filesystem")
def cat(ctx, argv: list[str]) -> None:
    try:
        args = _cat_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    path = ctx.resolve_path(args.path)
    cat_supported_types = [ext for ext, category in FILE_TYPES.items() if category == "text"]

    try:
        file_type = ctx.fs.get_file_type(path)
        if file_type == ".crypt":
            ctx.write_line(f"cat: {args.path}: File is encrypted, decrypt it first")
            return
        elif file_type in cat_supported_types:
            content = ctx.fs.read_file(path, user=ctx.effective_user)
        else:
            raise NotSupportedError(f"cat: {args.path}: Not a text file")
    except FileNotFoundError:
        if ctx.fs.exists(path):
            ctx.write_line(f"cat: {args.path}: Is a directory")
        else:
            ctx.write_line(f"cat: {args.path}: No such file or directory")
        return
    except AccessDeniedError:
        ctx.write_line(f"cat: {args.path}: Permission denied")
        return
    except NotSupportedError:
        ctx.write_line(f"cat: {args.path}: Not a text file, supported file types: {cat_supported_types}")
        return

    ctx.write_line(content)

@command("encrypt", help_text="Encrypt a file", category="filesystem")
def encrypt(ctx, argv: list[str]) -> None:
    try:
        args = _encrypt_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    path = ctx.resolve_path(args.path)
    key = args.key or secrets.token_hex(4)

    try:
        new_path = ctx.fs.encrypt_file(path, user=ctx.effective_user, role=ctx.effective_role, key=key, method=args.method)
    except FileNotFoundError:
        if ctx.fs.exists(path):
            ctx.write_line(f"encrypt: {args.path}: Is a directory")
        else:
            ctx.write_line(f"encrypt: {args.path}: No such file or directory")
        return
    except AccessDeniedError:
        ctx.write_line(f"encrypt: {args.path}: Permission denied")
        return
    except (ValueError, FileExistsError) as e:
        ctx.write_line(f"encrypt: {e}")
        return

    logger.info(f"encrypt: '{path}' -> '{new_path}' key='{key}' method='{args.method}'")
    ctx.write_line(f"Encrypting {args.path}...")
    crypto_proc = _spawn_crypto_process(ctx, "encrypt")

    def _reveal_encrypt_result() -> None:
        _finish_crypto_process(ctx, crypto_proc)
        ctx.write_line(f"Encrypted: {args.path} -> {new_path.rsplit('/', 1)[-1]} (method={args.method})")
        if not args.key:
            ctx.write_line(f"Generated key: {key} -- remember it, you'll need it to decrypt")

    _run_with_progress_bar(ctx, "crypt", _reveal_encrypt_result, 0.15)


@command("decrypt", help_text="Decrypt a file", category="filesystem")
def decrypt(ctx, argv: list[str]) -> None:
    try:
        args = _decrypt_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    path = ctx.resolve_path(args.path)

    try:
        new_path = ctx.fs.decrypt_file(path, user=ctx.effective_user, role=ctx.effective_role, key=args.key, method=args.method)
    except FileNotFoundError:
        if ctx.fs.exists(path):
            ctx.write_line(f"decrypt: {args.path}: Is a directory")
        else:
            ctx.write_line(f"decrypt: {args.path}: No such file or directory")
        return
    except AccessDeniedError:
        ctx.write_line(f"decrypt: {args.path}: Permission denied")
        return
    except WrongKeyError:
        ctx.write_line(f"decrypt: {args.path}: wrong key or method")
        return
    except (ValueError, FileExistsError) as e:
        ctx.write_line(f"decrypt: {e}")
        return

    logger.info(f"decrypt: '{path}' -> '{new_path}' key='{args.key}' method='{args.method}'")
    ctx.write_line(f"Decrypting {args.path}...")
    crypto_proc = _spawn_crypto_process(ctx, "decrypt")

    def _reveal_decrypt_result() -> None:
        _finish_crypto_process(ctx, crypto_proc)
        ctx.write_line(f"Decrypted: {args.path} -> {new_path.rsplit('/', 1)[-1]}")

    _run_with_progress_bar(ctx, "crypt", _reveal_decrypt_result, 0.5)
    
@command("touch", help_text="Create an empty file or update its mtime", category="filesystem")
def touch(ctx, argv: list[str]) -> None:
    try:
        args = _touch_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    try:
        path = ctx.resolve_path(args.path)
        ctx.fs.touch(path, user=ctx.effective_user)
    except (FileNotFoundError, NotADirectoryError):
        ctx.write_line(f"touch: {args.path}: No such file or directory")
        return
    except AccessDeniedError:
        ctx.write_line(f"touch: {args.path}: Permission denied")
        return
    
@command("cp", help_text="Copy a file or directory", category="filesystem")
def cp(ctx, argv: list[str]) -> None:
    try:
        args = _cp_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    source = ctx.resolve_path(args.source)
    destination = ctx.resolve_path(args.destination)

    if _is_directory(ctx.fs, source):
        if not args.recursive:
            ctx.write_line(f"cp: {args.source}: Is a directory (use -r)")
            return
        _copy_directory(ctx, args, source, destination)
        return
    try:
        content = ctx.fs.read_file(source, user=ctx.effective_user)
    except FileNotFoundError:
        ctx.write_line(f"cp: {args.source}: No such file or directory")
        return
    except AccessDeniedError:
        ctx.write_line(f"cp: {args.source}: Permission denied")
        return

    if _is_directory(ctx.fs, destination):
        destination = ctx.resolve_path(f"{destination}/{source.rsplit('/', 1)[-1]}")
    if _is_directory(ctx.fs, destination):
        ctx.write_line(f"cp: {args.destination}: Is a directory")
        return
    if destination == source:
        ctx.write_line(f"cp: {args.source}: Source and destination are the same")
        return
    if ctx.fs.exists(destination) and not args.force:
        ctx.write_line(f"cp: {args.destination}: File already exists (use -f to overwrite)")
        return
    if not _has_space(ctx, destination, len(content)):
        ctx.write_line(f"cp: {args.destination}: No space left on device")
        return

    new = not ctx.fs.exists(destination)  # an overwritten file keeps its own attributes
    try:
        ctx.fs.write_file(destination, content, user=ctx.effective_user)
    except (FileNotFoundError, NotADirectoryError):
        ctx.write_line(f"cp: {args.destination}: No such file or directory")
    except AccessDeniedError:
        ctx.write_line(f"cp: {args.destination}: Permission denied")
    else:
        if new:
            _copy_attributes(ctx, source, destination)
        ctx.write_line(f"Copied: {args.source} -> {destination}")
    
    
def _is_directory(fs, path: str) -> bool:
    return fs.exists(path) and fs.get_meta(path).type == NodeType.DIRECTORY
    
def _has_room(ctx, path: str, needed: int) -> bool:
    """Whether `needed` more bytes fit on the drive `path` lies on."""
    if ctx.remote_host is not None or ctx.hardware is None or needed <= 0:  # a host has no drives to fill up
        return True
    free = free_kb(ctx.fs, ctx.hardware.installed_storage(), path)
    return free is None or needed / 1024 <= free


def _has_space(ctx, destination: str, size: int) -> bool:
    """Like _has_room, for a file of `size` bytes that may replace one."""
    replaced = ctx.fs.get_meta(destination).size if ctx.fs.exists(destination) else 0
    return _has_room(ctx, destination, size - replaced)


def _copy_attributes(ctx, source: str, target: str) -> None:
    """Gives the new copy `target` the permissions and flags of `source`. The
    flags come last: a protected entry would no longer take the permissions."""
    meta = ctx.fs.get_meta(source)
    ctx.fs.chmod(target, mode=permissions_to_octal(meta.permissions), user=ctx.effective_user)
    ctx.fs.set_attributes(target, user=ctx.effective_user, hidden=meta.hidden,
                          protected=meta.protected, immutable=meta.immutable)


def _copy_into(ctx, source: str, target: str, force: bool) -> str | None:
    """Copies one file of a tree; returns what went wrong, if anything."""
    if _is_directory(ctx.fs, target):
        return f"{target}: Is a directory"
    if ctx.fs.exists(target) and not force:
        return f"{target}: File already exists (use -f to overwrite)"
    try:
        content = ctx.fs.read_file(source, user=ctx.effective_user)
    except AccessDeniedError:
        return f"{source}: Permission denied"
    new = not ctx.fs.exists(target)
    try:
        ctx.fs.write_file(target, content, user=ctx.effective_user)
    except AccessDeniedError:
        return f"{target}: Permission denied"
    if new:
        _copy_attributes(ctx, source, target)
    return None


def _copy_tree(ctx, source: str, destination: str, force: bool) -> bool:
    """Copies the directory `source` to `destination`, merging with what is
    already there. What can't be copied is reported and skipped -- True if
    nothing was."""
    new = not ctx.fs.exists(destination)
    if new:
        try:
            ctx.fs.mkdir(destination, user=ctx.effective_user)
        except AccessDeniedError:
            ctx.write_line(f"cp: {destination}: Permission denied")
            return False

    complete = True
    for node in ctx.fs.list_dir(source, show_all=True, recursive=False):
        child, target = f"{source}/{node.name}", f"{destination}/{node.name}"
        if node.type != NodeType.DIRECTORY:
            problem = _copy_into(ctx, child, target, force)
        elif ctx.fs.exists(target) and not _is_directory(ctx.fs, target):
            problem = f"{target}: Not a directory"
        else:
            complete = _copy_tree(ctx, child, target, force) and complete
            continue
        if problem is not None:
            ctx.write_line(f"cp: {problem}")
            complete = False
    if new:  # only now: a read-only or flagged directory would refuse its content
        _copy_attributes(ctx, source, destination)
    return complete


def _copy_directory(ctx, args, source: str, destination: str) -> None:
    """cp -r: into `destination` if that is a directory, else to that name."""
    if _is_directory(ctx.fs, destination):
        destination = ctx.resolve_path(f"{destination}/{source.rsplit('/', 1)[-1]}")
    if destination == source:
        ctx.write_line(f"cp: {args.source}: Source and destination are the same")
        return
    if destination.startswith(source.rstrip("/") + "/"):
        ctx.write_line(f"cp: {args.source}: Cannot copy a directory into itself")
        return
    if ctx.fs.exists(destination) and not _is_directory(ctx.fs, destination):
        ctx.write_line(f"cp: {args.destination}: Not a directory")
        return
    if not _has_room(ctx, destination, ctx.fs.get_meta(source).size):
        ctx.write_line(f"cp: {args.destination}: No space left on device")
        return

    try:
        if _copy_tree(ctx, source, destination, args.force):
            ctx.write_line(f"Copied: {args.source} -> {destination}")
    except (FileNotFoundError, NotADirectoryError):
        ctx.write_line(f"cp: {args.destination}: No such file or directory")

def _same_drive(ctx, source: str, destination: str) -> bool:
    if ctx.hardware is None:
        return True
    drives = ctx.hardware.installed_storage()
    return drive_of(drives, source) is drive_of(drives, destination)


def _holds_mount_point(ctx, path: str) -> bool:
    """Whether `path` is a drive's mount point or has one somewhere inside."""
    if ctx.remote_host is not None or ctx.hardware is None:
        return False
    return any(d.mount_point == path or (d.mount_point or "").startswith(path + "/")
               for d in ctx.hardware.installed_storage())
    
@command("mv", help_text="Move or rename a file or directory", category="filesystem")
def mv(ctx, argv: list[str]) -> None:
    try:
        args = _mv_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    source = ctx.resolve_path(args.source)
    destination = ctx.resolve_path(args.destination)

    if not ctx.fs.exists(source):
        ctx.write_line(f"mv: {args.source}: No such file or directory")
        return
    if _holds_mount_point(ctx, source):
        ctx.write_line(f"mv: {args.source}: Device or resource busy")
        return
    if _is_directory(ctx.fs, destination):
        destination = ctx.resolve_path(f"{destination}/{source.rsplit('/', 1)[-1]}")
    if destination == source:
        ctx.write_line(f"mv: {args.source}: Source and destination are the same")
        return
    if ctx.fs.exists(destination):
        if _is_directory(ctx.fs, source) or _is_directory(ctx.fs, destination):
            ctx.write_line(f"mv: {args.destination}: File already exists")
            return
        if not args.force:
            ctx.write_line(f"mv: {args.destination}: File already exists (use -f to overwrite)")
            return
    # moving within a drive needs no space, moving to another one does
    if not _same_drive(ctx, source, destination) and not _has_space(ctx, destination, ctx.fs.get_meta(source).size):
        ctx.write_line(f"mv: {args.destination}: No space left on device")
        return

    try:
        ctx.fs.move(source, destination, user=ctx.effective_user)
    except (FileNotFoundError, NotADirectoryError):
        ctx.write_line(f"mv: {args.destination}: No such file or directory")
    except AccessDeniedError:
        ctx.write_line(f"mv: {args.source}: Permission denied")
    except ValueError:
        ctx.write_line(f"mv: {args.source}: Cannot move a directory into itself")
    else:
        if ctx.cwd == source or ctx.cwd.startswith(source + "/"):  # the current directory moved along
            ctx.cwd = destination + ctx.cwd[len(source):]
        ctx.write_line(f"Moved: {args.source} -> {destination}")