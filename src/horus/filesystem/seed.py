import string
from pathlib import Path

from horus.filesystem.backend.memory import InMemoryVFS
from horus.filesystem.backend.sqlite import SQLiteVFS
from horus.filesystem.vfs import VFS
from horus.paths import HOSTS_DIR, VFS_SEED_DIR

# Plain-text content authored as real .txt files on disk (under VFS_SEED_DIR)
# instead of Python string literals, so longer content is easier to write and
# edit. Each entry is (path relative to VFS_SEED_DIR, destination VFS path) --
# add more here to seed additional files; the destination's parent directory
# must already exist by the time _seed_text_files() runs.
_TEXT_FILE_SEEDS: list[tuple[str, str]] = [
    ("readme.txt", "/system/root/readme.txt"),
    ("poem.txt", "/system/root/poems/poem.txt"),
    ("solstice.txt", "/system/root/poems/solstice.txt"),
    ("ozymandias.txt", "/system/root/poems/ozymandias.txt"),
    ("audio.wav", "/system/root/media/audio.wav"),
    ("video.mp4", "/system/root/media/video.mp4"),
]


def _seed_text_files(fs: VFS) -> None:
    for disk_name, vfs_path in _TEXT_FILE_SEEDS:
        content = (VFS_SEED_DIR / disk_name).read_text(encoding="utf-8")
        fs.write_file(vfs_path, content, user="root")


def build_host_fs(host_name: str, fs: VFS | None = None) -> VFS:
    """The filesystem a remote host starts with: the folders and files under
    data/hosts/<host_name>/ -- empty if there is no such folder. What lies in
    /home/<user> belongs to that user, everything else to root. They are put
    into `fs`, or into a new in-memory filesystem if none is given."""
    fs = InMemoryVFS() if fs is None else fs
    source = HOSTS_DIR / host_name
    is_folder_name = Path(host_name).name == host_name and host_name not in ("", "..")  # nothing outside HOSTS_DIR
    if is_folder_name and source.is_dir():
        for path in sorted(source.rglob("*")):  # sorted: a folder comes before what is in it
            target = "/" + path.relative_to(source).as_posix()
            if path.is_dir():
                fs.mkdir(target, user="root")
            else:
                fs.write_file(target, path.read_text(encoding="utf-8"), user="root")
            parts = target.split("/")[1:]
            if len(parts) > 1 and parts[0] == "home":
                fs.set_owner(target, parts[1])
    return fs


_PLAIN_FILE_NAME_CHARS = set(string.ascii_lowercase + string.digits + ".-")


def _host_save_name(host_name: str) -> str:
    """A file name for `host_name` that every system takes: what a file name
    can't hold, and capitals (Windows ignores case), is spelled out."""
    encoded = "".join(c if c in _PLAIN_FILE_NAME_CHARS else f"_{ord(c):x}_" for c in host_name)
    return f"host-{encoded}.db"


def open_host_fs(host_name: str, directory: Path) -> VFS:
    """The saved filesystem of a remote host, one database per host in
    `directory`. Changes are written right away; only the first time it is
    filled with what build_host_fs puts in."""
    path = directory / _host_save_name(host_name)
    if not path.exists():
        unfinished = path.with_suffix(".tmp")  # renamed when complete, so a crash leaves no half-filled save
        unfinished.unlink(missing_ok=True)
        fs = SQLiteVFS(unfinished)
        try:
            build_host_fs(host_name, fs)
        finally:
            fs.close()
        unfinished.replace(path)
    return SQLiteVFS(path)


def seed_minimal(fs: VFS) -> None:
    """Creates a minimal directory structure so the terminal isn't
    completely empty on first boot. Called once at startup, before
    the Context is built."""
    fs.mkdir("/system", user="root")
    fs.mkdir("/system/hidden", user="root", hidden=True)
    fs.mkdir("/system/protected", user="root", protected=True)
    fs.mkdir("/system/root", user="root")
    fs.mkdir("/system/tmp", user="root")
    fs.mkdir("/system/logs", user="root")
    fs.mkdir("/system/root/poems", user="root")
    fs.mkdir("/system/root/media", user="root")
    _seed_text_files(fs)
