"""The files of the remote hosts are saved, one database per host."""

from unittest.mock import patch

import pytest
from tests_remote_shell import Setup, type_line

from horus.filesystem.backend.memory import InMemoryVFS
from horus.filesystem.backend.sqlite import SQLiteVFS
from horus.filesystem.seed import build_host_fs, open_host_fs
from horus.session.user import UserRole


@pytest.fixture(autouse=True)
def no_clock():
    with patch("pyglet.clock.schedule_interval"), patch("pyglet.clock.unschedule"):
        yield


@pytest.fixture(autouse=True)
def close_databases(monkeypatch):
    """Closes every database a test opened -- the game keeps them open."""
    opened = []
    connect = SQLiteVFS.__init__

    def connect_and_remember(fs, db_path):
        connect(fs, db_path)
        opened.append(fs)

    monkeypatch.setattr(SQLiteVFS, "__init__", connect_and_remember)
    yield
    for fs in opened:
        fs.close()


@pytest.fixture(autouse=True)
def host_files(tmp_path, monkeypatch):
    """server.local starts with exactly these files."""
    home = tmp_path / "data" / "server.local" / "home" / "admin"
    home.mkdir(parents=True)
    (home / "notes.txt").write_text("remote notes", encoding="utf-8")
    monkeypatch.setattr("horus.filesystem.seed.HOSTS_DIR", tmp_path / "data")


@pytest.fixture
def saves(tmp_path):
    return tmp_path / "saves" / "hosts"


def test_a_new_save_starts_with_the_files_of_the_host(saves):
    fs = open_host_fs("server.local", saves)
    assert fs.read_file("/home/admin/notes.txt", user="admin") == "remote notes"
    assert fs.get_meta("/home/admin").owner == "admin" and fs.get_meta("/home/admin/notes.txt").owner == "admin"
    assert fs.get_meta("/home").owner == "root"


def test_changes_are_still_there_when_the_save_is_opened_again(saves):
    fs = open_host_fs("server.local", saves)
    fs.write_file("/home/admin/upload.txt", "payload", user="admin")
    fs.mkdir("/home/admin/new", user="admin")
    fs.chmod("/home/admin/new", "700", user="admin")
    fs.set_attributes("/home/admin/new", user="admin", hidden=True)
    fs.encrypt_file("/home/admin/upload.txt", "admin", UserRole.USER, "key")
    fs.remove("/home/admin/notes.txt", user="admin")
    fs.close()

    again = open_host_fs("server.local", saves)

    assert again.exists("/home/admin/upload.txt.crypt") and not again.exists("/home/admin/notes.txt")
    new = again.get_meta("/home/admin/new")
    assert (new.owner, new.permissions, new.hidden) == ("admin", "rwx------", True)


def test_a_host_emptied_by_the_player_stays_empty(saves):
    fs = open_host_fs("server.local", saves)
    for path in ["/home/admin/notes.txt", "/home/admin", "/home"]:
        fs.remove(path, user="root")
    fs.close()

    assert open_host_fs("server.local", saves).list_dir("/") == []


def test_a_save_that_could_not_be_filled_is_filled_the_next_time(saves, monkeypatch):
    def break_off(host_name, fs):
        fs.mkdir("/home", user="root")
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("horus.filesystem.seed.build_host_fs", break_off)
        with pytest.raises(OSError):
            open_host_fs("server.local", saves)

    assert open_host_fs("server.local", saves).exists("/home/admin/notes.txt")


@pytest.mark.parametrize("first, second", [("pc", "PC"), ("a/b", "a_b"), ("a:b", "a_3a_b"), ("con", "nul")])
def test_different_hosts_never_share_a_save(saves, first, second):
    open_host_fs(first, saves).mkdir("/mine", user="root")
    assert not open_host_fs(second, saves).exists("/mine")


@pytest.mark.parametrize("name", ["..", "../outside", "..\\outside", "a:b?*<>|\""])
def test_a_host_name_never_leads_out_of_the_save_folder(saves, name):
    open_host_fs(name, saves).close()
    assert len(list(saves.glob("*.db"))) == 1 and list(saves.parent.iterdir()) == [saves]


def test_files_changed_over_ssh_survive_a_restart(saves):
    def start():
        setup = Setup()
        setup.ctx.open_host_fs = lambda host_name: open_host_fs(host_name, saves)
        return setup.connect()

    window, manager = start()
    type_line(manager, "mkdir kept")
    type_line(manager, "rm notes.txt")
    window.ctx.fs.close()

    window, _ = start()

    assert window.ctx.fs.exists("/home/admin/kept") and not window.ctx.fs.exists("/home/admin/notes.txt")


@pytest.fixture(params=["memory", "sqlite"])
def any_fs(request, tmp_path):
    """Both kinds of filesystem a host can have."""
    fs = InMemoryVFS() if request.param == "memory" else SQLiteVFS(tmp_path / "fs.db")
    fs.write_file("/file.txt", "text", user="root")
    return fs


def test_the_owner_can_be_set_up(any_fs):
    any_fs.set_owner("/file.txt", "admin")
    assert any_fs.get_meta("/file.txt").owner == "admin"
    with pytest.raises(FileNotFoundError):
        any_fs.set_owner("/missing", "admin")


def test_build_host_fs_fills_the_filesystem_it_is_given(tmp_path):
    fs = SQLiteVFS(tmp_path / "fs.db")
    assert build_host_fs("server.local", fs) is fs and fs.get_meta("/home/admin/notes.txt").owner == "admin"
