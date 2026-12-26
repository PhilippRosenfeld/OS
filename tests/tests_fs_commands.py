"""cd, mkdir, rm, chmod, touch, cp, mv and ls -R -- run against SQLiteVFS, the backend the
game itself uses."""
from types import SimpleNamespace

import pytest

from horus.display.screen_buffer import ScreenBuffer
from horus.filesystem.backend.memory import InMemoryVFS
from horus.filesystem.backend.sqlite import SQLiteVFS
from horus.filesystem.node import NodeType
from horus.kernel.commands.cmd_fs import cd, chmod, cp, ls, mkdir, mv, rm, touch
from horus.session.context import Context


def full_text(buffer):
    return "\n".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))


@pytest.fixture
def shell(tmp_path):
    """A root shell in /home on a fresh SQLiteVFS; returns (run, ctx, fs).
    run(command, *argv) clears the screen first, so it returns only what
    that one call printed."""
    fs = SQLiteVFS(tmp_path / "horus.db")
    fs.mkdir("/home", user="root")
    buffer = ScreenBuffer(100, 20)
    ctx = Context(session_id="s", user="root", cwd="/home", fs=fs, screen=buffer)

    def run(cmd, *argv):
        buffer.clear()
        buffer.cursor_row, buffer.cursor_col = 0, 0
        cmd(ctx, list(argv))
        return full_text(buffer)

    yield run, ctx, fs
    fs.close()


def as_user(ctx, user):
    ctx.user = ctx.effective_user = user


# --- cd ---

def test_cd_into_a_subdirectory_relative_and_absolute(shell):
    run, ctx, fs = shell
    fs.mkdir("/home/docs", user="root")
    run(cd, "docs")
    assert ctx.cwd == "/home/docs"
    run(cd, "..")
    assert ctx.cwd == "/home"
    run(cd, "/home/docs")
    assert ctx.cwd == "/home/docs"


def test_cd_to_a_missing_path_or_a_file_is_refused(shell):
    run, ctx, fs = shell
    fs.write_file("/home/notes.txt", "hi", user="root")
    assert "cd: No such file or directory: nope" in run(cd, "nope")
    assert "cd: No such file or directory: notes.txt" in run(cd, "notes.txt")
    assert ctx.cwd == "/home"


def test_cd_without_a_path_stays_put(shell):
    run, ctx, _ = shell
    run(cd)
    assert ctx.cwd == "/home"


# --- mkdir ---

def test_mkdir_creates_a_directory(shell):
    run, _, fs = shell
    assert run(mkdir, "docs").strip() == ""
    assert fs.get_file_type("/home/docs") == ".dir"


@pytest.mark.parametrize("flag,attribute", [("-H", "hidden"), ("-p", "protected"), ("-i", "immutable")])
def test_mkdir_flags_set_the_attribute(shell, flag, attribute):
    run, _, fs = shell
    run(mkdir, flag, "docs")
    assert getattr(fs.get_meta("/home/docs"), attribute) is True


def test_mkdir_reports_an_existing_directory(shell):
    run, _, fs = shell
    fs.mkdir("/home/docs", user="root")
    assert "mkdir: cannot create directory 'docs': File exists" in run(mkdir, "docs")


def test_mkdir_reports_a_missing_parent(shell):
    run, _, fs = shell
    assert "mkdir: cannot create directory 'a/b'" in run(mkdir, "a/b")
    assert not fs.exists("/home/a/b")


def test_mkdir_inside_a_protected_directory_needs_root(shell):
    run, ctx, fs = shell
    fs.mkdir("/home/vault", user="root", protected=True)
    as_user(ctx, "user1")
    assert "mkdir: " in run(mkdir, "vault/x")
    assert not fs.exists("/home/vault/x")


def test_mkdir_works_on_the_in_memory_backend_too():
    fs = InMemoryVFS()
    fs.mkdir("/home", user="root")
    ctx = Context(session_id="s", user="root", cwd="/home", fs=fs, screen=ScreenBuffer(80, 5))
    mkdir(ctx, ["docs"])
    assert fs.exists("/home/docs")


# --- rm ---

def test_rm_removes_a_file_and_an_empty_directory(shell):
    run, _, fs = shell
    fs.write_file("/home/notes.txt", "hi", user="root")
    fs.mkdir("/home/empty", user="root")
    assert "Removed: notes.txt" in run(rm, "notes.txt")
    assert "Removed: empty" in run(rm, "empty")
    assert not fs.exists("/home/notes.txt") and not fs.exists("/home/empty")


def test_rm_reports_a_missing_file(shell):
    run, _, _ = shell
    assert "rm: cannot remove 'nope': No such file or directory" in run(rm, "nope")


def test_rm_of_someone_elses_file_is_denied(shell):
    run, ctx, fs = shell
    fs.write_file("/home/root.txt", "hi", user="root")
    as_user(ctx, "user1")
    assert "rm: cannot remove 'root.txt': Permission denied" in run(rm, "root.txt")
    assert fs.exists("/home/root.txt")


def test_rm_of_a_non_empty_directory_is_reported(shell):
    run, _, fs = shell
    fs.mkdir("/home/full", user="root")
    fs.write_file("/home/full/a.txt", "hi", user="root")
    assert "rm: cannot remove 'full': Directory not empty" in run(rm, "full")
    assert fs.exists("/home/full/a.txt")


# --- chmod ---

def test_chmod_sets_the_permissions(shell):
    run, _, fs = shell
    fs.write_file("/home/notes.txt", "hi", user="root")
    run(chmod, "640", "notes.txt")
    assert fs.get_meta("/home/notes.txt").permissions == "rw-r-----"


@pytest.mark.parametrize("mode", ["75", "7555", "789", "abc"])
def test_chmod_rejects_an_invalid_mode(shell, mode):
    run, _, fs = shell
    fs.write_file("/home/notes.txt", "hi", user="root")
    before = fs.get_meta("/home/notes.txt").permissions
    assert "chmod: invalid" in run(chmod, mode, "notes.txt")
    assert fs.get_meta("/home/notes.txt").permissions == before


def test_chmod_reports_a_missing_file(shell):
    run, _, _ = shell
    assert "chmod: cannot access 'nope': No such file or directory" in run(chmod, "755", "nope")


def test_chmod_of_someone_elses_file_is_not_permitted(shell):
    run, ctx, fs = shell
    fs.write_file("/home/root.txt", "hi", user="root")
    before = fs.get_meta("/home/root.txt").permissions
    as_user(ctx, "user1")
    assert "chmod: changing permissions of 'root.txt': Operation not permitted" in run(chmod, "777", "root.txt")
    assert fs.get_meta("/home/root.txt").permissions == before


# --- ls -R (tree) ---

def test_ls_tree_indents_subdirectories_and_marks_them(shell):
    run, _, fs = shell
    fs.mkdir("/home/a", user="root")
    fs.mkdir("/home/a/b", user="root")
    fs.write_file("/home/a/b/deep.txt", "hi", user="root")
    fs.write_file("/home/top.txt", "hi", user="root")
    lines = [line.rstrip() for line in run(ls, "-R").splitlines() if line.strip()]
    assert lines == ["a/", "  b/", "    deep.txt", "top.txt"]


def test_ls_tree_hides_hidden_entries_unless_all(shell):
    run, _, fs = shell
    fs.mkdir("/home/secret", user="root", hidden=True)
    assert "secret/" not in run(ls, "-R")
    assert "secret/" in run(ls, "-R", "-a")


def test_ls_in_a_deleted_directory_reports_it(shell):
    run, ctx, _ = shell
    ctx.cwd = "/home/gone"
    assert "ls: File not found" in run(ls)


# --- touch ---

def test_touch_creates_an_empty_file(shell):
    run, _, fs = shell
    assert run(touch, "new.txt").strip() == ""
    assert fs.read_file("/home/new.txt", user="root") == ""


def test_touch_keeps_the_content_of_an_existing_file(shell):
    run, _, fs = shell
    fs.write_file("/home/notes.txt", "hi", user="root")
    run(touch, "notes.txt")
    assert fs.read_file("/home/notes.txt", user="root") == "hi"


def test_touch_without_write_permission_is_refused(shell):
    run, ctx, fs = shell
    as_user(ctx, "user1")
    assert "touch: new.txt: Permission denied" in run(touch, "new.txt")
    assert not fs.exists("/home/new.txt")


@pytest.mark.parametrize("path", ["missing/new.txt", "notes.txt/new.txt"])
def test_touch_outside_a_directory_is_reported(shell, path):
    run, _, fs = shell
    fs.write_file("/home/notes.txt", "hi", user="root")
    assert f"touch: {path}: No such file or directory" in run(touch, path)


# --- cp ---

@pytest.fixture
def files(shell):
    """`shell` with /home/a.txt and an empty directory /home/docs."""
    _, _, fs = shell
    fs.write_file("/home/a.txt", "hello", user="root")
    fs.mkdir("/home/docs", user="root")
    return shell


def test_cp_copies_a_file_and_keeps_the_source(files):
    run, _, fs = files
    assert "Copied: a.txt -> /home/b.txt" in run(cp, "a.txt", "b.txt")
    assert fs.read_file("/home/b.txt", user="root") == "hello"
    assert fs.read_file("/home/a.txt", user="root") == "hello"


def test_cp_into_a_directory_keeps_the_name(files):
    run, ctx, fs = files
    run(cp, "a.txt", "docs")
    assert fs.read_file("/home/docs/a.txt", user="root") == "hello"
    fs.write_file("/home/docs/b.txt", "there", user="root")
    run(cp, "docs/b.txt", ".")
    assert fs.read_file("/home/b.txt", user="root") == "there"


@pytest.mark.parametrize("destination", ["b.txt", "docs"])
def test_cp_overwrites_only_with_force(files, destination):
    run, _, fs = files
    target = "/home/b.txt" if destination == "b.txt" else "/home/docs/a.txt"
    fs.write_file(target, "old", user="root")
    assert "File already exists (use -f to overwrite)" in run(cp, "a.txt", destination)
    assert fs.read_file(target, user="root") == "old"
    run(cp, "-f", "a.txt", destination)
    assert fs.read_file(target, user="root") == "hello"


@pytest.mark.parametrize("destination", ["a.txt", "."])
def test_cp_onto_itself_is_refused(files, destination):
    run, _, fs = files
    assert "Source and destination are the same" in run(cp, "-f", "a.txt", destination)
    assert fs.read_file("/home/a.txt", user="root") == "hello"


@pytest.mark.parametrize("source,message", [
    ("nope", "cp: nope: No such file or directory"),
    ("docs", "cp: docs: Is a directory"),
])
def test_cp_needs_a_file_as_source(files, source, message):
    run, _, fs = files
    assert message in run(cp, source, "b.txt")
    assert not fs.exists("/home/b.txt")


def test_cp_does_not_replace_a_directory_of_the_same_name(files):
    run, _, fs = files
    fs.mkdir("/home/docs/a.txt", user="root")
    assert "cp: docs: Is a directory" in run(cp, "-f", "a.txt", "docs")
    assert fs.get_meta("/home/docs/a.txt").type == NodeType.DIRECTORY


@pytest.mark.parametrize("destination", ["missing/b.txt", "a.txt/b.txt"])
def test_cp_to_a_missing_directory_is_reported(files, destination):
    run, _, _ = files
    assert f"cp: {destination}: No such file or directory" in run(cp, "a.txt", destination)


def test_cp_needs_permission_to_read_the_source(files):
    run, ctx, fs = files
    fs.chmod("/home/a.txt", mode="700", user="root")
    as_user(ctx, "user1")
    assert "cp: a.txt: Permission denied" in run(cp, "a.txt", "b.txt")
    assert not fs.exists("/home/b.txt")


def test_cp_needs_permission_to_write_the_destination(files):
    run, ctx, fs = files
    as_user(ctx, "user1")
    assert "cp: b.txt: Permission denied" in run(cp, "a.txt", "b.txt")
    assert not fs.exists("/home/b.txt")


def one_small_drive():
    """Hardware with a single drive of 1 KB, mounted at /."""
    drive = SimpleNamespace(mount_point="/", size=1)
    return SimpleNamespace(installed_storage=lambda: [drive])


def test_cp_refuses_to_overfill_a_drive(files):
    run, ctx, fs = files
    ctx.hardware = one_small_drive()
    fs.write_file("/home/big.txt", "x" * 800, user="root")
    assert "cp: copy.txt: No space left on device" in run(cp, "big.txt", "copy.txt")
    assert not fs.exists("/home/copy.txt")


def test_cp_may_overwrite_a_file_of_the_same_size_on_a_full_drive(files):
    run, ctx, fs = files
    ctx.hardware = one_small_drive()
    fs.write_file("/home/big.txt", "x" * 800, user="root")
    fs.write_file("/home/copy.txt", "y" * 800, user="root")
    run(cp, "-f", "big.txt", "copy.txt")
    assert fs.read_file("/home/copy.txt", user="root") == "x" * 800


def test_cp_on_a_remote_host_ignores_the_own_drives(files):
    run, ctx, fs = files
    ctx.hardware = one_small_drive()
    ctx.remote_host = SimpleNamespace(name="server")
    fs.write_file("/home/big.txt", "x" * 800, user="root")
    run(cp, "big.txt", "copy.txt")
    assert fs.exists("/home/copy.txt")


# --- mv ---

def test_mv_renames_a_file(files):
    run, _, fs = files
    assert "Moved: a.txt -> /home/b.txt" in run(mv, "a.txt", "b.txt")
    assert fs.read_file("/home/b.txt", user="root") == "hello"
    assert not fs.exists("/home/a.txt")


def test_mv_into_a_directory_keeps_the_name(files):
    run, _, fs = files
    run(mv, "a.txt", "docs")
    assert fs.read_file("/home/docs/a.txt", user="root") == "hello"
    run(mv, "docs/a.txt", ".")
    assert fs.read_file("/home/a.txt", user="root") == "hello"


def test_mv_moves_a_directory_with_its_content(files):
    run, _, fs = files
    fs.write_file("/home/docs/x.txt", "x", user="root")
    run(mv, "docs", "papers")
    assert fs.read_file("/home/papers/x.txt", user="root") == "x"
    assert not fs.exists("/home/docs")


def test_mv_takes_the_current_directory_along(files):
    run, ctx, fs = files
    fs.mkdir("/home/docs/sub", user="root")
    ctx.cwd = "/home/docs/sub"
    run(mv, "/home/docs", "/home/papers")
    assert ctx.cwd == "/home/papers/sub"


def test_mv_overwrites_only_with_force(files):
    run, _, fs = files
    fs.write_file("/home/b.txt", "old", user="root")
    assert "File already exists (use -f to overwrite)" in run(mv, "a.txt", "b.txt")
    assert fs.read_file("/home/b.txt", user="root") == "old"
    run(mv, "-f", "a.txt", "b.txt")
    assert fs.read_file("/home/b.txt", user="root") == "hello"
    assert not fs.exists("/home/a.txt")


@pytest.mark.parametrize("source,destination,message", [
    ("a.txt", "a.txt", "mv: a.txt: Source and destination are the same"),
    ("a.txt", ".", "mv: a.txt: Source and destination are the same"),
    ("nope", "b.txt", "mv: nope: No such file or directory"),
    ("a.txt", "missing/a.txt", "mv: missing/a.txt: No such file or directory"),
    ("docs", "a.txt", "mv: a.txt: File already exists"),
    ("docs", "docs", "mv: docs: Cannot move a directory into itself"),
])
def test_mv_reports_what_it_cannot_do(files, source, destination, message):
    run, _, fs = files
    assert message in run(mv, "-f", source, destination)
    assert fs.read_file("/home/a.txt", user="root") == "hello"
    assert fs.exists("/home/docs")


def test_mv_without_write_permission_is_refused(files):
    run, ctx, fs = files
    as_user(ctx, "user1")
    assert "mv: a.txt: Permission denied" in run(mv, "a.txt", "b.txt")
    assert fs.exists("/home/a.txt") and not fs.exists("/home/b.txt")


def two_drives():
    """Hardware with a drive mounted at / and a 1 KB one at /mnt/m1."""
    drives = [SimpleNamespace(mount_point="/", size=100), SimpleNamespace(mount_point="/mnt/m1", size=1)]
    return SimpleNamespace(installed_storage=lambda: drives)


@pytest.fixture
def drives(files):
    """`files` with two drives and a 2000 byte file on the first one."""
    _, ctx, fs = files
    ctx.hardware = two_drives()
    fs.mkdir("/mnt", user="root")
    fs.mkdir("/mnt/m1", user="root")
    fs.write_file("/home/big.txt", "x" * 2000, user="root")
    return files


@pytest.mark.parametrize("path", ["/mnt", "/mnt/m1"])
def test_mv_leaves_mount_points_alone(drives, path):
    run, _, fs = drives
    assert f"mv: {path}: Device or resource busy" in run(mv, path, "/home/moved")
    assert fs.exists("/mnt/m1")


def test_mv_to_another_drive_needs_room_there(drives):
    run, _, fs = drives
    assert "No space left on device" in run(mv, "big.txt", "/mnt/m1")
    assert fs.exists("/home/big.txt") and not fs.exists("/mnt/m1/big.txt")


def test_mv_within_a_drive_needs_no_space(drives):
    run, ctx, fs = drives
    ctx.hardware.installed_storage()[0].size = 1  # already overfull
    run(mv, "big.txt", "docs")
    assert fs.exists("/home/docs/big.txt")


# --- cp -r ---

@pytest.fixture
def folder(files):
    """`files` with a filled /home/docs: a file, a hidden one and two
    subdirectories, one of them empty."""
    _, _, fs = files
    fs.mkdir("/home/docs/sub", user="root")
    fs.mkdir("/home/docs/empty", user="root")
    fs.write_file("/home/docs/x.txt", "x", user="root")
    fs.write_file("/home/docs/.secret", "s", user="root")
    fs.set_attributes("/home/docs/.secret", user="root", hidden=True)
    fs.write_file("/home/docs/sub/deep.txt", "deep", user="root")
    return files


def test_cp_needs_r_for_a_directory(folder):
    run, _, fs = folder
    assert "cp: docs: Is a directory (use -r)" in run(cp, "docs", "backup")
    assert not fs.exists("/home/backup")


def test_cp_r_copies_a_whole_tree(folder):
    run, _, fs = folder
    assert "Copied: docs -> /home/backup" in run(cp, "-r", "docs", "backup")
    for path, content in [("x.txt", "x"), (".secret", "s"), ("sub/deep.txt", "deep")]:
        assert fs.read_file(f"/home/backup/{path}", user="root") == content
        assert fs.read_file(f"/home/docs/{path}", user="root") == content
    assert fs.get_file_type("/home/backup/empty") == ".dir"


def test_cp_r_into_an_existing_directory_keeps_the_name(folder):
    run, _, fs = folder
    fs.mkdir("/home/backup", user="root")
    run(cp, "-r", "docs", "backup")
    assert fs.read_file("/home/backup/docs/sub/deep.txt", user="root") == "deep"
    assert not fs.exists("/home/backup/x.txt")


def test_cp_r_merges_and_overwrites_only_with_force(folder):
    run, _, fs = folder
    fs.mkdir("/home/backup", user="root")
    fs.mkdir("/home/backup/docs", user="root")
    fs.write_file("/home/backup/docs/x.txt", "old", user="root")
    fs.write_file("/home/backup/docs/own.txt", "own", user="root")

    output = run(cp, "-r", "docs", "backup")
    assert "/home/backup/docs/x.txt: File already exists (use -f to overwrite)" in output
    assert "Copied:" not in output
    assert fs.read_file("/home/backup/docs/x.txt", user="root") == "old"
    assert fs.read_file("/home/backup/docs/sub/deep.txt", user="root") == "deep"  # the rest was copied

    assert "Copied:" in run(cp, "-rf", "docs", "backup")
    assert fs.read_file("/home/backup/docs/x.txt", user="root") == "x"
    assert fs.read_file("/home/backup/docs/own.txt", user="root") == "own"


@pytest.mark.parametrize("source,destination,message", [
    ("docs", "docs", "Cannot copy a directory into itself"),
    ("docs", "docs/sub/copy", "Cannot copy a directory into itself"),
    ("docs", ".", "Source and destination are the same"),
    ("/", "copy", "Cannot copy a directory into itself"),
    ("docs", "a.txt", "cp: a.txt: Not a directory"),
    ("docs", "missing/copy", "cp: missing/copy: No such file or directory"),
])
def test_cp_r_reports_what_it_cannot_do(folder, source, destination, message):
    run, _, fs = folder
    before = [node.name for node in fs.list_dir("/home", show_all=True, recursive=True)]
    assert message in run(cp, "-r", "-f", source, destination)
    assert [node.name for node in fs.list_dir("/home", show_all=True, recursive=True)] == before


def test_cp_r_does_not_mix_up_files_and_directories(folder):
    run, _, fs = folder
    fs.mkdir("/home/backup", user="root")
    fs.mkdir("/home/backup/docs", user="root")
    fs.write_file("/home/backup/docs/sub", "a file", user="root")
    fs.mkdir("/home/backup/docs/x.txt", user="root")
    output = run(cp, "-rf", "docs", "backup")
    assert "/home/backup/docs/sub: Not a directory" in output
    assert "/home/backup/docs/x.txt: Is a directory" in output
    assert fs.read_file("/home/backup/docs/sub", user="root") == "a file"
    assert fs.read_file("/home/backup/docs/.secret", user="root") == "s"


def test_cp_r_skips_what_may_not_be_read(folder):
    run, ctx, fs = folder
    fs.chmod("/home/docs/x.txt", mode="700", user="root")
    fs.mkdir("/home/own", user="root")
    fs.set_owner("/home/own", "user1")
    as_user(ctx, "user1")
    output = run(cp, "-r", "docs", "own")
    assert "cp: /home/docs/x.txt: Permission denied" in output
    assert "Copied:" not in output
    assert not fs.exists("/home/own/docs/x.txt")
    assert fs.read_file("/home/own/docs/sub/deep.txt", user="root") == "deep"


def test_cp_r_needs_permission_to_write_the_destination(folder):
    run, ctx, fs = folder
    as_user(ctx, "user1")
    assert "cp: /home/backup: Permission denied" in run(cp, "-r", "docs", "backup")
    assert not fs.exists("/home/backup")


def test_cp_r_checks_the_space_for_the_whole_tree_first(folder):
    run, ctx, fs = folder
    ctx.hardware = one_small_drive()
    for name in ("one.txt", "two.txt"):  # each would fit on its own
        fs.write_file(f"/home/docs/sub/{name}", "x" * 600, user="root")
    assert "cp: backup: No space left on device" in run(cp, "-r", "docs", "backup")
    assert not fs.exists("/home/backup")


# --- cp keeps permissions and flags ---

def attributes(fs, path):
    meta = fs.get_meta(path)
    return meta.permissions, meta.hidden, meta.protected, meta.immutable


def flag_all(fs, path):
    fs.chmod(path, mode="540", user="root")
    fs.set_attributes(path, user="root", hidden=True, protected=True, immutable=True)


FLAGGED = ("r-xr-----", True, True, True)


def test_cp_gives_the_copy_the_permissions_and_flags(files):
    run, _, fs = files
    flag_all(fs, "/home/a.txt")
    assert "Copied:" in run(cp, "a.txt", "b.txt")
    assert attributes(fs, "/home/b.txt") == FLAGGED


def test_cp_onto_an_existing_file_keeps_the_attributes_of_that_file(files):
    run, _, fs = files
    fs.write_file("/home/b.txt", "old", user="root")
    fs.chmod("/home/a.txt", mode="700", user="root")
    run(cp, "-f", "a.txt", "b.txt")
    assert attributes(fs, "/home/b.txt") == ("rwxr-xr-x", False, False, False)


def test_cp_r_gives_every_new_copy_the_permissions_and_flags(folder):
    run, _, fs = folder
    for path in ("/home/docs/x.txt", "/home/docs/sub/deep.txt", "/home/docs/sub", "/home/docs"):
        flag_all(fs, path)
    assert "Copied:" in run(cp, "-r", "docs", "backup")
    for path in ("x.txt", "sub/deep.txt", "sub"):
        assert attributes(fs, f"/home/backup/{path}") == FLAGGED
    assert attributes(fs, "/home/backup") == FLAGGED
    assert fs.read_file("/home/backup/sub/deep.txt", user="root") == "deep"


def test_cp_r_leaves_the_attributes_of_existing_directories(folder):
    run, _, fs = folder
    fs.mkdir("/home/backup", user="root")
    fs.mkdir("/home/backup/docs", user="root")
    fs.chmod("/home/docs", mode="700", user="root")
    run(cp, "-r", "docs", "backup")
    assert attributes(fs, "/home/backup/docs") == ("rwxr-xr-x", False, False, False)


def test_cp_by_a_user_owns_the_copy_but_keeps_a_protection(folder):
    run, ctx, fs = folder
    fs.set_attributes("/home/docs", user="root", protected=True)
    fs.mkdir("/home/own", user="root")
    fs.set_owner("/home/own", "user1")
    as_user(ctx, "user1")
    assert "Copied:" in run(cp, "-r", "docs", "own")
    copy = fs.get_meta("/home/own/docs")
    assert (copy.owner, copy.protected) == ("user1", True)
    assert fs.read_file("/home/own/docs/sub/deep.txt", user="user1") == "deep"


# --- rm -r ---

def names(fs, path="/home"):
    return sorted(node.name for node in fs.list_dir(path, show_all=True, recursive=True))


def test_rm_r_removes_a_directory_with_everything_in_it(folder):
    run, _, fs = folder
    assert "Removed: docs" in run(rm, "-r", "docs")
    assert names(fs) == ["a.txt"]


def test_rm_r_works_on_a_file_too(folder):
    run, _, fs = folder
    assert "Removed: a.txt" in run(rm, "-r", "a.txt")
    assert not fs.exists("/home/a.txt")


def test_rm_without_r_keeps_a_filled_directory_and_names_the_option(folder):
    run, _, fs = folder
    assert "Directory not empty (use -r)" in run(rm, "docs")
    assert fs.exists("/home/docs/sub/deep.txt")


def test_rm_f_is_quiet_about_a_missing_file(folder):
    run, _, fs = folder
    assert run(rm, "-f", "nope").strip() == ""
    assert run(rm, "-rf", "nope").strip() == ""
    assert "No such file or directory" in run(rm, "-r", "nope")


def test_rm_r_keeps_what_may_not_be_removed_and_the_way_to_it(folder):
    run, ctx, fs = folder
    fs.set_owner("/home/docs", "user1")
    fs.set_owner("/home/docs/sub", "user1")
    fs.set_owner("/home/docs/x.txt", "user1")
    as_user(ctx, "user1")
    output = run(rm, "-rf", "docs")
    assert "rm: cannot remove '/home/docs/sub/deep.txt': Permission denied" in output
    assert "Removed:" not in output
    assert fs.exists("/home/docs/sub/deep.txt")
    assert not fs.exists("/home/docs/x.txt")  # the rest is gone


def test_rm_r_leaves_the_content_of_an_immutable_directory(folder):
    run, _, fs = folder
    fs.set_attributes("/home/docs/sub", user="root", immutable=True)
    assert "cannot remove '/home/docs/sub': Permission denied" in run(rm, "-rf", "docs")
    assert fs.exists("/home/docs/sub/deep.txt")
    assert not fs.exists("/home/docs/x.txt")


@pytest.mark.parametrize("path,message", [
    (".", "rm: refusing to remove '.'"),
    ("..", "rm: refusing to remove '..'"),
    ("docs/..", "rm: refusing to remove 'docs/..'"),
    ("/", "rm: cannot remove '/': Device or resource busy"),
])
@pytest.mark.parametrize("remote", [False, True])
def test_rm_r_refuses_to_remove_too_much(folder, path, message, remote):
    run, ctx, fs = folder
    if remote:
        ctx.remote_host = SimpleNamespace(name="server")
    before = names(fs, "/")
    assert message in run(rm, "-rf", path)
    assert names(fs, "/") == before


@pytest.mark.parametrize("path", ["/mnt", "/mnt/m1"])
def test_rm_r_leaves_mount_points_alone(drives, path):
    run, _, fs = drives
    assert f"rm: cannot remove '{path}': Device or resource busy" in run(rm, "-r", path)
    assert fs.exists("/mnt/m1")


def test_rm_r_of_the_current_directory_goes_up(folder):
    run, ctx, fs = folder
    ctx.cwd = "/home/docs/sub"
    run(rm, "-r", "/home/docs")
    assert ctx.cwd == "/home"
