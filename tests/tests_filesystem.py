import time

import pytest

from horus.filesystem.backend.memory import InMemoryVFS
from horus.filesystem.backend.sqlite import SQLiteVFS
from horus.filesystem.cipher import WrongKeyError
from horus.filesystem.node import NodeType
from horus.filesystem.path_utils import resolve_path
from horus.filesystem.permissions import AccessDeniedError, octal_to_permissions, permissions_to_octal
from horus.session.user import UserRole

ROOT = "root"
ROOT_ROLE = UserRole.ROOT


_opened: list[SQLiteVFS] = []


def open_sqlite(db_path):
    """Opens a SQLiteVFS that the autouse fixture below closes after the test,
    so a test doesn't have to (and can't forget to) close its own connection
    -- an unclosed one only shows up later as a ResourceWarning."""
    fs = SQLiteVFS(db_path)
    _opened.append(fs)
    return fs


@pytest.fixture(autouse=True)
def _close_opened_sqlite():
    yield
    while _opened:
        _opened.pop().close()


def make(tmp_path):
    return open_sqlite(tmp_path / "horus.db")


@pytest.fixture(params=["memory", "sqlite"])
def fs(request, tmp_path):
    """Runs a test against both backends, since the protected-node contract is
    part of the VFS interface, not a SQLite-only concern."""
    if request.param == "sqlite":
        return open_sqlite(tmp_path / "horus.db")
    return InMemoryVFS()


# --- path_utils.resolve_path (shared by every backend) ---

@pytest.mark.parametrize("path,cwd,expected", [
    ("foo", "/home", "/home/foo"),
    ("/foo", "/home", "/foo"),
    ("..", "/home/root", "/home"),
    ("../../etc", "/home/root", "/etc"),
    ("", "/home", "/home"),
    (".", "/home", "/home"),
    ("../../../..", "/home", "/"),
])
def test_resolve_path(path, cwd, expected):
    assert resolve_path(path, cwd) == expected


def test_resolve_path_requires_cwd():
    with pytest.raises(ValueError):
        resolve_path("foo", "")


def test_inmemory_and_sqlite_resolve_path_agree(tmp_path):
    mem = InMemoryVFS()
    sql = make(tmp_path)
    assert mem.resolve_path("../etc", "/home/root") == sql.resolve_path("../etc", "/home/root")


# --- InMemoryVFS: remove ---

def test_inmemory_remove_deletes_a_file():
    fs = InMemoryVFS()
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "x", user=ROOT)
    fs.remove("/home/f.txt", user=ROOT)
    assert fs.exists("/home/f.txt") is False


def test_inmemory_remove_non_empty_directory_raises():
    fs = InMemoryVFS()
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "x", user=ROOT)
    with pytest.raises(OSError):
        fs.remove("/home", user=ROOT)
    assert fs.exists("/home/f.txt") is True


# --- SQLiteVFS: schema / root ---

def test_opening_a_pre_protected_column_db_migrates_it(tmp_path):
    import sqlite3
    db_path = tmp_path / "horus.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE nodes (
            path TEXT PRIMARY KEY,
            parent_path TEXT,
            name TEXT NOT NULL,
            type TEXT NOT NULL,
            owner TEXT NOT NULL DEFAULT 'root',
            permissions TEXT NOT NULL DEFAULT 'rwxr-xr-x',
            created_at TEXT NOT NULL,
            modified_at TEXT NOT NULL,
            hidden INTEGER NOT NULL DEFAULT 0,
            size INTEGER NOT NULL DEFAULT 0,
            content TEXT
        )
    """)
    conn.execute(
        "INSERT INTO nodes (path, parent_path, name, type, owner, permissions, created_at, modified_at, hidden, size) "
        "VALUES ('/', NULL, '/', 'directory', 'root', 'rwxr-xr-x', '2020-01-01T00:00:00', '2020-01-01T00:00:00', 0, 0)"
    )
    conn.commit()
    conn.close()

    fs = open_sqlite(db_path)
    assert fs.get_meta("/").protected is False
    fs.mkdir("/home", user=ROOT, protected=True)
    assert fs.get_meta("/home").protected is True


def test_root_exists_on_a_fresh_database(tmp_path):
    fs = make(tmp_path)
    assert fs.exists("/")


def test_is_empty_true_for_a_fresh_database(tmp_path):
    fs = make(tmp_path)
    assert fs.is_empty() is True


def test_is_empty_false_after_creating_something(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    assert fs.is_empty() is False


def test_reopening_the_same_db_file_does_not_reset_the_schema(tmp_path):
    db_path = tmp_path / "horus.db"
    fs1 = SQLiteVFS(db_path)
    fs1.mkdir("/home", user=ROOT)
    fs1.close()

    fs2 = SQLiteVFS(db_path)
    assert fs2.exists("/home")
    fs2.close()


# --- mkdir / exists ---

def test_mkdir_creates_directory(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    assert fs.exists("/home")
    assert fs.get_meta("/home").type == NodeType.DIRECTORY


def test_mkdir_missing_parent_raises(tmp_path):
    fs = make(tmp_path)
    with pytest.raises(FileNotFoundError):
        fs.mkdir("/no/such/parent", user=ROOT)


def test_mkdir_duplicate_raises(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    with pytest.raises(FileExistsError):
        fs.mkdir("/home", user=ROOT)


def test_mkdir_hidden_flag(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/.secret", user=ROOT, hidden=True)
    assert fs.get_meta("/home/.secret").hidden is True


def test_exists_false_for_unknown_path(tmp_path):
    fs = make(tmp_path)
    assert fs.exists("/nope") is False


# --- write_file / read_file ---

def test_write_then_read_file(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/readme.txt", "hello", user=ROOT)
    assert fs.read_file("/home/readme.txt", user=ROOT) == "hello"


def test_write_file_missing_parent_raises(tmp_path):
    fs = make(tmp_path)
    with pytest.raises(FileNotFoundError):
        fs.write_file("/no/such/dir/file.txt", "x", user=ROOT)


def test_write_file_overwrites_existing_content_and_size(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "hello", user=ROOT)
    fs.write_file("/home/f.txt", "hi", user=ROOT)
    assert fs.read_file("/home/f.txt", user=ROOT) == "hi"
    assert fs.get_meta("/home/f.txt").size == 2


def test_read_file_missing_raises(tmp_path):
    fs = make(tmp_path)
    with pytest.raises(FileNotFoundError):
        fs.read_file("/nope.txt", user=ROOT)


def test_read_file_on_a_directory_raises(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    with pytest.raises(FileNotFoundError):
        fs.read_file("/home", user=ROOT)


# --- read_file permission checks ---

def test_read_file_denied_without_read_permission(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "eyes only", user=ROOT)
    fs.chmod("/home/secret.txt", mode="700", user=ROOT)  # owner-only, no read for others

    with pytest.raises(AccessDeniedError):
        fs.read_file("/home/secret.txt", user="user1")


def test_read_file_allowed_with_default_permissions(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/notes.txt", "hi", user=ROOT)  # default rwxr-xr-x: others can read
    assert fs.read_file("/home/notes.txt", user="user1") == "hi"


def test_read_file_owner_can_read_their_own_file_regardless_of_other_bits(fs):
    fs.mkdir("/home", user=ROOT)
    fs.chmod("/home", mode="777", user=ROOT)  # let user1 create things in here
    fs.mkdir("/home/user1", user="user1")
    fs.write_file("/home/user1/notes.txt", "mine", user="user1")
    fs.chmod("/home/user1/notes.txt", mode="700", user="user1")  # locks out everyone but the owner
    assert fs.read_file("/home/user1/notes.txt", user="user1") == "mine"


def test_root_can_always_read_a_file(fs):
    fs.mkdir("/home", user=ROOT)
    fs.chmod("/home", mode="777", user=ROOT)
    fs.mkdir("/home/user1", user="user1")
    fs.write_file("/home/user1/notes.txt", "mine", user="user1")
    fs.chmod("/home/user1/notes.txt", mode="700", user="user1")
    assert fs.read_file("/home/user1/notes.txt", user=ROOT) == "mine"


# --- list_dir ---

def test_list_dir_returns_children(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/root", user=ROOT)
    fs.write_file("/home/a.txt", "x", user=ROOT)
    names = {n.name for n in fs.list_dir("/home")}
    assert names == {"root", "a.txt"}


def test_list_dir_hides_hidden_entries_by_default(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/.secret", user=ROOT, hidden=True)
    assert fs.list_dir("/home") == []
    assert len(fs.list_dir("/home", show_all=True)) == 1


def test_list_dir_recursive_flattens_subdirectories(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/root", user=ROOT)
    fs.write_file("/home/root/f.txt", "x", user=ROOT)
    names = {n.name for n in fs.list_dir("/home", recursive=True)}
    assert names == {"root", "f.txt"}


def test_list_dir_missing_path_raises(tmp_path):
    fs = make(tmp_path)
    with pytest.raises(FileNotFoundError):
        fs.list_dir("/nope")


def test_list_dir_on_a_file_raises(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "x", user=ROOT)
    with pytest.raises(NotADirectoryError):
        fs.list_dir("/home/f.txt")


# --- get_meta ---

def test_get_meta_missing_raises(tmp_path):
    fs = make(tmp_path)
    with pytest.raises(FileNotFoundError):
        fs.get_meta("/nope")


def test_get_meta_reflects_written_file(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "hello", user=ROOT)
    meta = fs.get_meta("/home/f.txt")
    assert meta.name == "f.txt"
    assert meta.type == NodeType.FILE
    assert meta.size == 5


# --- get_file_type ---

def test_get_file_type_returns_extension_with_leading_dot(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/notes.txt", "hi", user=ROOT)
    assert fs.get_file_type("/home/notes.txt") == ".txt"


def test_get_file_type_returns_dot_dir_for_directories(fs):
    fs.mkdir("/home", user=ROOT)
    assert fs.get_file_type("/home") == ".dir"


def test_get_file_type_with_no_extension_returns_empty_string(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/README", "hi", user=ROOT)
    assert fs.get_file_type("/home/README") == ""


def test_get_file_type_uses_only_the_last_extension(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/archive.tar.gz", "hi", user=ROOT)
    assert fs.get_file_type("/home/archive.tar.gz") == ".gz"


def test_get_file_type_treats_a_leading_dot_as_no_extension(fs):
    """A dotfile like '.bashrc' isn't 'extension bashrc' -- matches
    pathlib.Path.suffix's own convention for leading-dot names."""
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/.bashrc", "hi", user=ROOT)
    assert fs.get_file_type("/home/.bashrc") == ""


def test_get_file_type_missing_path_raises(fs):
    with pytest.raises(FileNotFoundError):
        fs.get_file_type("/nope.txt")


# --- encrypt_file / decrypt_file ---

def test_encrypt_file_appends_crypt_extension_and_removes_old_path(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)

    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k")

    assert new_path == "/home/secret.txt.crypt"
    assert fs.exists("/home/secret.txt.crypt") is True
    assert fs.exists("/home/secret.txt") is False
    assert fs.get_file_type(new_path) == ".crypt"


def test_encrypted_content_is_not_the_plaintext(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k")
    assert "top secret" not in fs.read_file(new_path, user=ROOT)


def test_decrypt_file_restores_original_path_and_content(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k")

    restored_path = fs.decrypt_file(new_path, user=ROOT, role=ROOT_ROLE, key="k")

    assert restored_path == "/home/secret.txt"
    assert fs.exists("/home/secret.txt") is True
    assert fs.exists(new_path) is False
    assert fs.read_file("/home/secret.txt", user=ROOT) == "top secret"


def test_decrypt_file_with_aes_method_round_trips(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k", method="aes")

    restored_path = fs.decrypt_file(new_path, user=ROOT, role=ROOT_ROLE, key="k", method="aes")

    assert fs.read_file(restored_path, user=ROOT) == "top secret"


def test_decrypt_file_with_wrong_key_raises_and_leaves_file_untouched(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="right")

    with pytest.raises(WrongKeyError):
        fs.decrypt_file(new_path, user=ROOT, role=ROOT_ROLE, key="wrong")
    assert fs.exists(new_path) is True  # still encrypted -- nothing was silently corrupted


def test_decrypt_file_with_wrong_method_raises_even_with_the_right_key(fs):
    """The method is a real part of the secret, not just a hint -- decrypting
    with the wrong one fails exactly like the wrong key would, since it's
    never read back from the stored data."""
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k", method="xor")

    with pytest.raises(WrongKeyError):
        fs.decrypt_file(new_path, user=ROOT, role=ROOT_ROLE, key="k", method="aes")
    assert fs.exists(new_path) is True  # still encrypted


def test_encrypt_file_on_missing_path_raises(fs):
    with pytest.raises(FileNotFoundError):
        fs.encrypt_file("/nope.txt", user=ROOT, role=ROOT_ROLE, key="k")


def test_encrypt_file_on_a_directory_raises(fs):
    fs.mkdir("/home", user=ROOT)
    with pytest.raises(FileNotFoundError):
        fs.encrypt_file("/home", user=ROOT, role=ROOT_ROLE, key="k")


def test_encrypt_file_already_encrypted_raises(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k")
    with pytest.raises(ValueError):
        fs.encrypt_file(new_path, user=ROOT, role=ROOT_ROLE, key="k")


def test_decrypt_file_on_a_non_encrypted_file_raises(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/plain.txt", "hi", user=ROOT)
    with pytest.raises(ValueError):
        fs.decrypt_file("/home/plain.txt", user=ROOT, role=ROOT_ROLE, key="k")


def test_encrypt_file_requires_write_permission(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT, protected=True)
    with pytest.raises(AccessDeniedError):
        fs.encrypt_file("/home/secret.txt", user="alice", role=UserRole.USER, key="k")


# --- encrypt_file / decrypt_file: protected/immutable use a role-based check,
# not the plain username-based one every other write path uses ---

def test_encrypt_file_on_a_protected_file_allows_admin_role(fs):
    """Unlike every other write path (rm, chmod, write_file, ...), which only
    ever allows the literal 'root' account on a protected node, encrypt/decrypt
    accept ADMIN or higher."""
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT, protected=True)
    new_path = fs.encrypt_file("/home/secret.txt", user="bob", role=UserRole.ADMIN, key="k")
    assert fs.exists(new_path) is True


def test_encrypt_file_on_a_protected_file_rejects_plain_user_role(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT, protected=True)
    with pytest.raises(AccessDeniedError):
        fs.encrypt_file("/home/secret.txt", user="bob", role=UserRole.USER, key="k")


def test_encrypt_file_on_an_immutable_file_requires_root_role(fs):
    """Unlike can_write() (used by every other write path), which blocks
    immutable files for everyone -- even root -- unless chattr clears the
    flag first, encrypt/decrypt let ROOT act on it directly."""
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    fs.set_attributes("/home/secret.txt", user=ROOT, immutable=True)

    with pytest.raises(AccessDeniedError):
        fs.encrypt_file("/home/secret.txt", user="bob", role=UserRole.ADMIN, key="k")

    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=UserRole.ROOT, key="k")
    assert fs.exists(new_path) is True


def test_decrypt_file_on_an_immutable_encrypted_file_requires_root_role(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k")
    fs.set_attributes(new_path, user=ROOT, immutable=True)

    with pytest.raises(AccessDeniedError):
        fs.decrypt_file(new_path, user="bob", role=UserRole.ADMIN, key="k")

    restored_path = fs.decrypt_file(new_path, user=ROOT, role=UserRole.ROOT, key="k")
    assert fs.exists(restored_path) is True


def test_encrypt_file_on_a_plain_file_still_uses_permission_bits(fs):
    """Non-protected, non-immutable files fall back to the normal owner/other
    rwx bits -- role doesn't enter into it, same as can_write()."""
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/secret.txt", "top secret", user=ROOT)
    fs.chmod("/home/secret.txt", mode="600", user=ROOT)

    with pytest.raises(AccessDeniedError):
        fs.encrypt_file("/home/secret.txt", user="bob", role=UserRole.ADMIN, key="k")

    new_path = fs.encrypt_file("/home/secret.txt", user=ROOT, role=ROOT_ROLE, key="k")
    assert fs.exists(new_path) is True


def test_timestamps_are_stored_at_second_precision(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    meta = fs.get_meta("/home")
    assert meta.created_at.microsecond == 0
    assert meta.modified_at.microsecond == 0


# --- remove ---

def test_remove_deletes_a_file(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "x", user=ROOT)
    fs.remove("/home/f.txt", user=ROOT)
    assert fs.exists("/home/f.txt") is False


def test_remove_deletes_an_empty_directory(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.remove("/home", user=ROOT)
    assert fs.exists("/home") is False


def test_remove_non_empty_directory_raises(tmp_path):
    fs = make(tmp_path)
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "x", user=ROOT)
    with pytest.raises(OSError):
        fs.remove("/home", user=ROOT)
    assert fs.exists("/home/f.txt") is True


def test_remove_missing_path_raises(tmp_path):
    fs = make(tmp_path)
    with pytest.raises(FileNotFoundError):
        fs.remove("/nope", user=ROOT)


# --- protected nodes (both backends -- VFS-interface contract) ---
# New model: 'protected' means only root may write/remove the node --
# not even its owner. root can always bypass it directly; there is no
# separate 'force' escape hatch anymore.

def test_protected_file_cannot_be_written_by_non_root(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "original", user=ROOT, protected=True)

    with pytest.raises(AccessDeniedError):
        fs.write_file("/home/f.txt", "changed", user="user1")
    assert fs.read_file("/home/f.txt", user=ROOT) == "original"


def test_protected_file_can_still_be_written_by_root(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "original", user=ROOT, protected=True)

    fs.write_file("/home/f.txt", "changed", user=ROOT)
    assert fs.read_file("/home/f.txt", user=ROOT) == "changed"


def test_write_file_protected_flag_only_applies_on_creation():
    """Rewriting an existing (unprotected) file must not silently protect it."""
    fs = InMemoryVFS()
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "original", user=ROOT)
    fs.write_file("/home/f.txt", "changed", user=ROOT, protected=True)  # ignored on update
    fs.write_file("/home/f.txt", "changed again", user=ROOT)  # still not protected -> should work
    assert fs.read_file("/home/f.txt", user=ROOT) == "changed again"


def test_protected_directory_cannot_be_removed_by_non_root(fs):
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/locked", user=ROOT, protected=True)
    with pytest.raises(AccessDeniedError):
        fs.remove("/home/locked", user="user1")
    assert fs.exists("/home/locked") is True


def test_protected_directory_can_be_removed_by_root(fs):
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/locked", user=ROOT, protected=True)
    fs.remove("/home/locked", user=ROOT)
    assert fs.exists("/home/locked") is False


def test_non_owner_cannot_write_into_a_directory_without_write_permission(fs):
    """Baseline (non-protected) permission check: a directory owned by root
    with default 'rwxr-xr-x' permissions only grants write to root/owner."""
    fs.mkdir("/home", user=ROOT)
    with pytest.raises(AccessDeniedError):
        fs.write_file("/home/f.txt", "x", user="user1")
    assert fs.exists("/home/f.txt") is False


def test_root_can_always_write_into_an_unprotected_directory(fs):
    fs.mkdir("/home", user=ROOT)
    fs.write_file("/home/f.txt", "x", user=ROOT)
    assert fs.read_file("/home/f.txt", user=ROOT) == "x"


def test_removing_a_file_inside_a_protected_directory_by_non_root_raises(fs):
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/locked", user=ROOT, protected=True)
    fs.write_file("/home/locked/f.txt", "x", user=ROOT)

    with pytest.raises(AccessDeniedError):
        fs.remove("/home/locked/f.txt", user="user1")
    assert fs.exists("/home/locked/f.txt") is True

    fs.remove("/home/locked/f.txt", user=ROOT)
    assert fs.exists("/home/locked/f.txt") is False


def test_a_protected_child_inside_a_protected_directory_still_requires_root(fs):
    fs.mkdir("/home", user=ROOT)
    fs.mkdir("/home/locked", user=ROOT, protected=True)
    fs.mkdir("/home/locked/inner", user=ROOT, protected=True)

    with pytest.raises(AccessDeniedError):
        fs.remove("/home/locked/inner", user="user1")
    assert fs.exists("/home/locked/inner") is True

    fs.remove("/home/locked/inner", user=ROOT)
    assert fs.exists("/home/locked/inner") is False


# --- persistence across reconnects (the whole point of switching to SQLite) ---

def test_content_persists_across_reconnect(tmp_path):
    db_path = tmp_path / "horus.db"
    fs1 = SQLiteVFS(db_path)
    fs1.mkdir("/home", user=ROOT)
    fs1.write_file("/home/readme.txt", "welcome", user=ROOT)
    fs1.close()

    fs2 = SQLiteVFS(db_path)
    assert fs2.is_empty() is False
    assert fs2.read_file("/home/readme.txt", user=ROOT) == "welcome"  # not just "something survived"
    assert fs2.get_meta("/home").type == NodeType.DIRECTORY
    fs2.close()


# --- seed_minimal / disk-sourced text files ---

def test_seed_minimal_reads_readme_content_from_disk():
    """readme.txt's content is authored as a real file under VFS_SEED_DIR,
    not a Python string literal -- this pins down that the seed step actually
    reads it rather than silently falling back to something else."""
    from horus.filesystem.seed import seed_minimal
    from horus.paths import VFS_SEED_DIR

    fs = InMemoryVFS()
    seed_minimal(fs)

    expected = (VFS_SEED_DIR / "readme.txt").read_text(encoding="utf-8")
    assert fs.read_file("/system/root/readme.txt", user=ROOT) == expected
    assert expected.strip() != ""  # sanity: the seed file itself isn't empty

# --- directory sizes: sum of everything inside, recursively ---

def _entry(fs, directory, name):
    return next(node for node in fs.list_dir(directory, show_all=True) if node.name == name)


def test_directory_size_is_the_recursive_sum_of_its_contents(fs):
    fs.mkdir("/a", user=ROOT)
    fs.mkdir("/a/b", user=ROOT)
    fs.mkdir("/a/b/c", user=ROOT)
    fs.write_file("/a/one.txt", "1" * 10, user=ROOT)
    fs.write_file("/a/b/two.txt", "2" * 20, user=ROOT)
    fs.write_file("/a/b/c/three.txt", "3" * 30, user=ROOT)

    assert _entry(fs, "/", "a").size == 60
    assert _entry(fs, "/a", "b").size == 50
    assert _entry(fs, "/a/b", "c").size == 30
    assert fs.get_meta("/a").size == 60
    assert fs.get_meta("/").size == 60


def test_directory_size_includes_hidden_entries(fs):
    fs.mkdir("/d", user=ROOT)
    fs.mkdir("/d/secret", user=ROOT, hidden=True)
    fs.write_file("/d/secret/x.txt", "x" * 7, user=ROOT)
    assert fs.get_meta("/d").size == 7


def test_directory_size_follows_writes_and_removals(fs):
    fs.mkdir("/d", user=ROOT)
    fs.write_file("/d/f.txt", "f" * 5, user=ROOT)
    assert fs.get_meta("/d").size == 5
    fs.write_file("/d/f.txt", "f" * 12, user=ROOT)
    assert fs.get_meta("/d").size == 12
    fs.remove("/d/f.txt", user=ROOT)
    assert fs.get_meta("/d").size == 0


def test_empty_directory_and_sibling_with_shared_prefix_are_not_mixed_up(fs):
    fs.mkdir("/data", user=ROOT)
    fs.mkdir("/data2", user=ROOT)
    fs.write_file("/data2/f.txt", "f" * 9, user=ROOT)
    assert fs.get_meta("/data").size == 0
    assert fs.get_meta("/data2").size == 9


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_nothing_can_be_created_inside_a_file(backend, tmp_path):
    fs = InMemoryVFS() if backend == "memory" else SQLiteVFS(tmp_path / "fs.db")
    fs.write_file("/file.txt", "text", user="root")

    with pytest.raises(NotADirectoryError):
        fs.mkdir("/file.txt/sub", user="root")
    with pytest.raises(NotADirectoryError):
        fs.write_file("/file.txt/other", "x", user="root")

    assert not fs.exists("/file.txt/sub") and not fs.exists("/file.txt/other")
    if backend == "sqlite":
        fs.close()


# --- touch (both backends) ---

def test_touch_creates_a_file_and_later_only_updates_its_time(fs):
    fs.touch("/a.txt", user="root")
    assert fs.read_file("/a.txt", user="root") == ""
    fs.write_file("/a.txt", "hi", user="root")
    before = fs.get_meta("/a.txt").modified_at
    time.sleep(1.05 if isinstance(fs, SQLiteVFS) else 0.05)  # SQLite stores whole seconds
    fs.touch("/a.txt", user="root")
    assert fs.get_meta("/a.txt").modified_at > before
    assert fs.read_file("/a.txt", user="root") == "hi"


def test_touch_respects_the_immutable_flag(fs):
    fs.touch("/a.txt", user="root")
    fs.set_attributes("/a.txt", user="root", immutable=True)
    with pytest.raises(AccessDeniedError):
        fs.touch("/a.txt", user="root")


# --- move (both backends) ---

@pytest.fixture
def tree(fs):
    """/docs with a nested file, and /docs_2, whose name starts the same way."""
    for path in ("/docs", "/docs/sub", "/docs_2"):
        fs.mkdir(path, user="root")
    fs.write_file("/docs/sub/deep.txt", "deep", user="root")
    fs.write_file("/docs_2/keep.txt", "keep", user="root")
    fs.write_file("/a.txt", "hello", user="root")
    return fs


def test_move_renames_a_file_and_keeps_its_metadata(tree):
    tree.chmod("/a.txt", mode="640", user="root")
    tree.set_attributes("/a.txt", user="root", hidden=True, protected=True)
    tree.set_owner("/a.txt", "user1")
    tree.move("/a.txt", "/docs/b.txt", user="root")
    assert not tree.exists("/a.txt")
    assert tree.read_file("/docs/b.txt", user="root") == "hello"
    meta = tree.get_meta("/docs/b.txt")
    assert (meta.name, meta.owner, meta.permissions, meta.hidden, meta.protected) == (
        "b.txt", "user1", "rw-r-----", True, True)


def test_move_takes_everything_inside_a_directory_along(tree):
    tree.move("/docs", "/papers", user="root")
    assert not tree.exists("/docs") and not tree.exists("/docs/sub/deep.txt")
    assert tree.read_file("/papers/sub/deep.txt", user="root") == "deep"
    assert [node.name for node in tree.list_dir("/papers/sub", show_all=True)] == ["deep.txt"]
    assert tree.read_file("/docs_2/keep.txt", user="root") == "keep"


def test_move_replaces_a_file(tree):
    tree.write_file("/old.txt", "old", user="root")
    tree.move("/a.txt", "/old.txt", user="root")
    assert tree.read_file("/old.txt", user="root") == "hello"
    assert not tree.exists("/a.txt")


@pytest.mark.parametrize("source,destination", [
    ("/a.txt", "/docs"), ("/docs", "/a.txt"), ("/docs_2", "/docs"),
])
def test_move_replaces_only_a_file_with_a_file(tree, source, destination):
    with pytest.raises(FileExistsError):
        tree.move(source, destination, user="root")
    assert tree.exists(source) and tree.exists("/docs/sub/deep.txt")


@pytest.mark.parametrize("destination", ["/docs", "/docs/sub/docs"])
def test_move_of_a_directory_into_itself_is_refused(tree, destination):
    with pytest.raises(ValueError):
        tree.move("/docs", destination, user="root")
    assert tree.read_file("/docs/sub/deep.txt", user="root") == "deep"


@pytest.mark.parametrize("source,destination", [("/nope", "/b.txt"), ("/a.txt", "/missing/a.txt")])
def test_move_needs_a_source_and_a_target_directory(tree, source, destination):
    with pytest.raises(FileNotFoundError):
        tree.move(source, destination, user="root")
    assert tree.exists("/a.txt")


def test_move_needs_write_permission(tree):
    with pytest.raises(AccessDeniedError):
        tree.move("/a.txt", "/b.txt", user="user1")
    tree.set_attributes("/a.txt", user="root", immutable=True)
    with pytest.raises(AccessDeniedError):
        tree.move("/a.txt", "/b.txt", user="root")
    assert tree.exists("/a.txt") and not tree.exists("/b.txt")


@pytest.mark.parametrize("mode", ["000", "754", "640", "777"])
def test_permissions_to_octal_reverses_octal_to_permissions(mode):
    assert permissions_to_octal(octal_to_permissions(mode)) == mode
