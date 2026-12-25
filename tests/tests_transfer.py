"""`get` and `put` in a remote shell: copying files from and to the host."""

from unittest.mock import patch

import pyglet
import pytest
from tests_remote_shell import Setup, full_text, type_line

from horus.apps.netman.commands import TRANSFER_MIN_S, netman_commands
from horus.apps.netman.remote_profiles import unix_commands
from horus.filesystem.backend.memory import InMemoryVFS
from horus.session.user import UserRole


@pytest.fixture(autouse=True)
def clock():
    """Nothing happens by itself: what was scheduled waits for tick()."""
    pending = []  # (delay, callback)

    def unschedule(callback):
        pending[:] = [(delay, other) for delay, other in pending if other is not callback]

    with patch("pyglet.clock.schedule_interval"), \
            patch("pyglet.clock.schedule_once", side_effect=lambda callback, delay: pending.append((delay, callback))), \
            patch("pyglet.clock.unschedule", side_effect=unschedule):
        yield pending


def tick(clock, times=100):
    """Runs what is scheduled, at most `times` steps; returns the time they stand for."""
    waited = 0.0
    for _ in range(times):
        if not clock:
            break
        delay, callback = clock.pop(0)
        waited += delay
        callback(delay)
    return waited


@pytest.fixture(autouse=True)
def host_files(tmp_path, monkeypatch):
    """server.local gets exactly these files instead of the shipped ones."""
    home = tmp_path / "server.local" / "home" / "admin"
    home.mkdir(parents=True)
    (home / "notes.txt").write_text("remote notes", encoding="utf-8")
    monkeypatch.setattr("horus.filesystem.seed.HOSTS_DIR", tmp_path)


class Connected:
    """A remote shell on server.local, next to a local filesystem of its own."""

    def __init__(self):
        self.local = InMemoryVFS()
        self.local.mkdir("/work", user="root")
        self.local.mkdir("/other", user="root")
        self.setup = Setup()
        self.setup.ctx.fs = self.local
        self.setup.ctx.cwd = "/work"
        self.window, self.manager = self.setup.connect()
        self.remote = self.window.ctx.fs

    def type(self, line):
        type_line(self.manager, line)

    @property
    def text(self):
        return full_text(self.window.shell_buffer)

    def files(self):
        return sorted(node.name for node in self.local.list_dir("/work") + self.local.list_dir("/other"))


@pytest.fixture
def shell():
    return Connected()


def test_get_copies_a_file_into_the_local_directory(shell, clock):
    shell.type("get notes.txt")
    tick(clock)

    assert shell.local.read_file("/work/notes.txt", user="root") == "remote notes"
    assert "100%" in shell.text and "Downloaded 'notes.txt' to: /work/notes.txt" in shell.text
    assert not shell.window.input.busy and shell.text.rstrip().endswith("admin@server.local>")
    assert shell.remote.read_file("/home/admin/notes.txt", user="admin") == "remote notes"  # still there
    assert shell.setup.ctx.cwd == "/work"


def test_the_local_file_belongs_to_the_local_user_and_follows_their_rights(shell, clock):
    shell.local.mkdir("/work/safe", user="root", protected=True)  # out of reach for a remote "admin"

    shell.type("get notes.txt /work/safe")
    tick(clock)

    assert shell.local.get_meta("/work/safe/notes.txt").owner == "root"


@pytest.mark.parametrize("line, path", [
    ("get notes.txt copy.txt", "/work/copy.txt"),           # relative to the local directory
    ("get notes.txt /other", "/other/notes.txt"),           # into a directory: keeps its name
    ("get notes.txt /other/copy.txt", "/other/copy.txt"),
    ("get notes.txt /", "/notes.txt"),
    ("get /home/admin/notes.txt", "/work/notes.txt"),       # an absolute path on the host
    ("get ../admin/notes.txt", "/work/notes.txt"),
])
def test_where_the_file_goes(shell, clock, line, path):
    shell.type(line)
    tick(clock)

    assert shell.local.read_file(path, user="root") == "remote notes"


def test_an_encrypted_file_arrives_encrypted_and_can_be_decrypted_at_home(shell, clock):
    shell.remote.encrypt_file("/home/admin/notes.txt", "admin", UserRole.USER, "abc")

    shell.type("get notes.txt.crypt")
    tick(clock)
    shell.local.decrypt_file("/work/notes.txt.crypt", "root", UserRole.ROOT, "abc")

    assert shell.local.read_file("/work/notes.txt", user="root") == "remote notes"


@pytest.mark.parametrize("line, message", [
    ("get", "Usage: get [-f] <file> [destination]"),
    ("get a b c", "Usage: get [-f] <file> [destination]"),
    ("get nope.txt", "get: no such file: nope.txt"),
    ("get /home", "get: no such file: /home"),
    ("get secret.txt", "get: permission denied: secret.txt"),
    ("get notes.txt /work/taken", "get: '/work/taken/notes.txt' is a directory"),
])
def test_what_cannot_be_downloaded(shell, clock, line, message):
    shell.remote.write_file("/home/admin/secret.txt", "for root only", user="root")
    shell.remote.chmod("/home/admin/secret.txt", "600", user="root")
    shell.local.mkdir("/work/taken", user="root")
    shell.local.mkdir("/work/taken/notes.txt", user="root")

    shell.type(line)

    assert message in shell.text
    assert not clock and not shell.window.input.busy  # said right away, nothing was transferred
    assert shell.files() == ["taken"]


@pytest.mark.parametrize("line, message", [
    ("get notes.txt /missing/notes.txt", "get: no such directory for '/missing/notes.txt'"),
    ("get -f notes.txt /work/locked", "get: permission denied: '/work/locked'"),
])
def test_a_destination_that_cannot_be_written(shell, clock, line, message):
    shell.local.write_file("/work/locked", "keep", user="root")
    shell.local.set_attributes("/work/locked", user="root")
    shell.local.get_meta("/work/locked").immutable = True

    shell.type(line)
    tick(clock)

    assert message in shell.text and "Downloaded" not in shell.text
    assert shell.local.read_file("/work/locked", user="root") == "keep" and not shell.window.input.busy


def test_the_file_is_only_there_once_the_transfer_is_complete(shell, clock):
    shell.type("get notes.txt")
    tick(clock, times=4)

    assert "40%" in shell.text and shell.window.input.busy
    assert not shell.local.exists("/work/notes.txt")


def test_ctrl_c_stops_the_download_and_leaves_no_file(shell, clock):
    shell.type("get notes.txt")
    tick(clock, times=4)

    shell.window.input._handle_key(pyglet.window.key.C, pyglet.window.key.MOD_CTRL)
    tick(clock)

    assert "^C" in shell.text and "Downloaded" not in shell.text
    assert not shell.local.exists("/work/notes.txt") and not shell.window.input.busy and not clock


def test_closing_the_window_ends_the_download(shell, clock):
    shell.type("get notes.txt")
    tick(clock, times=4)

    shell.window.close()
    tick(clock)

    assert not shell.local.exists("/work/notes.txt") and not clock


def test_killing_the_ssh_process_ends_the_download(shell, clock):
    shell.type("get notes.txt")
    tick(clock, times=4)

    shell.setup.processes.remove_process(shell.window.pid, user="root", role=UserRole.ROOT)
    tick(clock)

    assert not shell.local.exists("/work/notes.txt") and not clock


def test_even_a_tiny_file_takes_a_moment(shell, clock):
    shell.type("get notes.txt")

    assert tick(clock) == pytest.approx(TRANSFER_MIN_S)


def test_a_big_file_takes_as_long_as_the_link_needs(shell, clock):
    shell.remote.write_file("/home/admin/big.bin", "x" * 2_500_000, user="admin")
    shell.setup.hardware.motherboard.network_interfaces[0].link_speed_down_mbps = 10

    shell.type("get big.bin")

    assert 2.0 <= tick(clock) < 3.0  # 20 Mbit at 10 Mbps, plus the round trip


def _host_goes_offline(shell):
    shell.setup.hosts.get_host("server.local").online = False


def _interface_goes_down(shell):
    shell.setup.hardware.motherboard.network_interfaces[0].enabled = False


def _netd_dies(shell):
    netd = next(p for p in shell.setup.processes.list_processes() if p.name == "netd")
    shell.setup.processes.remove_process(netd.pid, user="root", role=UserRole.ROOT)


def _no_download_bandwidth(shell):
    shell.setup.hardware.motherboard.network_interfaces[0].link_speed_down_mbps = 0


@pytest.mark.parametrize("breakage, message", [
    (_host_goes_offline, "get: connection to server.local timed out"),
    (_interface_goes_down, "get: Network unreachable: No route to 192.168.1.23"),
    (_netd_dies, "get: netd is not running"),
    (_no_download_bandwidth, "has no download bandwidth"),
])
def test_without_a_working_network_nothing_is_downloaded(shell, clock, breakage, message):
    breakage(shell)

    shell.type("get notes.txt")
    tick(clock)

    assert message in shell.text
    assert not shell.local.exists("/work/notes.txt") and not shell.window.input.busy


def test_get_and_put_are_commands_of_the_remote_shell_only():
    for name in ("get", "put"):
        assert name in unix_commands.names() and name not in netman_commands.names()


# --- put ---

@pytest.fixture
def upload(shell):
    """The `shell` with a local file to upload."""
    shell.local.write_file("/work/report.txt", "local report", user="root")
    return shell


def test_put_copies_a_file_into_the_current_directory_of_the_host(upload, clock):
    upload.type("put report.txt")
    tick(clock)

    assert upload.remote.read_file("/home/admin/report.txt", user="admin") == "local report"
    assert upload.remote.get_meta("/home/admin/report.txt").owner == "admin"
    assert "100%" in upload.text and "Uploaded 'report.txt' to: /home/admin/report.txt" in upload.text
    assert not upload.window.input.busy and upload.local.exists("/work/report.txt")


@pytest.mark.parametrize("line, path", [
    ("put report.txt copy.txt", "/home/admin/copy.txt"),     # relative to the directory on the host
    ("put report.txt /home/admin/in", "/home/admin/in/report.txt"),
    ("put /work/report.txt in/copy.txt", "/home/admin/in/copy.txt"),
    ("put ../work/report.txt", "/home/admin/report.txt"),    # relative to the local directory
])
def test_where_an_uploaded_file_goes(upload, clock, line, path):
    upload.remote.mkdir("/home/admin/in", user="admin")

    upload.type(line)
    tick(clock)

    assert upload.remote.read_file(path, user="admin") == "local report"


@pytest.mark.parametrize("line, message", [
    ("put", "Usage: put [-f] <file> [destination]"),
    ("put -f", "Usage: put [-f] <file> [destination]"),
    ("put nope.txt", "put: no such file: nope.txt"),
    ("put /other", "put: no such file: /other"),
])
def test_what_cannot_be_uploaded(upload, clock, line, message):
    upload.type(line)

    assert message in upload.text and not clock and not upload.window.input.busy


def test_put_reads_with_the_rights_of_the_local_user(upload, clock):
    upload.local.chmod("/work/report.txt", "600", user="root")
    upload.setup.ctx.effective_user = "guest"

    upload.type("put report.txt")

    assert "put: permission denied: report.txt" in upload.text and not clock


def test_put_writes_with_the_rights_of_the_remote_user(upload, clock):
    upload.remote.mkdir("/etc", user="root")

    upload.type("put report.txt /etc")
    tick(clock)

    assert "put: permission denied: '/etc/report.txt'" in upload.text
    assert not upload.remote.exists("/etc/report.txt")


# --- overwriting ---

TRANSFERS = [("get", "remote"), ("put", "local")]  # command, the end the file comes from


def two_versions(shell, command):
    """A file called x.txt at both ends; returns (line, filesystem and path of the destination)."""
    shell.local.write_file("/work/x.txt", "local x", user="root")
    shell.remote.write_file("/home/admin/x.txt", "remote x", user="admin")
    if command == "get":
        return "get x.txt", shell.local, "/work/x.txt", "remote x"
    return "put x.txt", shell.remote, "/home/admin/x.txt", "local x"


@pytest.mark.parametrize("command", ["get", "put"])
def test_an_existing_file_is_only_replaced_with_f(shell, clock, command):
    line, fs, path, new = two_versions(shell, command)
    old = fs.read_file(path, user="root")

    shell.type(line)

    assert f"{command}: '{path}' already exists (use -f to overwrite)" in shell.text
    assert not clock and fs.read_file(path, user="root") == old

    shell.type(line.replace(command, f"{command} -f"))
    tick(clock)

    assert fs.read_file(path, user="root") == new


def test_f_may_also_follow_the_file(shell, clock):
    line, fs, path, new = two_versions(shell, "get")

    shell.type(f"{line} -f")
    tick(clock)

    assert fs.read_file(path, user="root") == new


@pytest.mark.parametrize("command, fs_name, path", [
    ("get notes.txt", "local", "/work/notes.txt"),
    ("put report.txt", "remote", "/home/admin/report.txt"),
])
def test_a_file_that_appears_during_the_transfer_is_kept(upload, clock, command, fs_name, path):
    fs = getattr(upload, fs_name)
    upload.type(command)
    tick(clock, times=4)
    fs.write_file(path, "newer", user="root")

    tick(clock)

    assert "already exists" in upload.text and fs.read_file(path, user="root") == "newer"
    assert not upload.window.input.busy


# --- the way up ---

def test_an_upload_takes_as_long_as_the_upstream_needs(upload, clock):
    upload.local.write_file("/work/big.bin", "x" * 2_500_000, user="root")
    iface = upload.setup.hardware.motherboard.network_interfaces[0]
    iface.link_speed_up_mbps, iface.link_speed_down_mbps = 10, 1000

    upload.type("put big.bin")

    assert 2.0 <= tick(clock) < 3.0


def test_without_upload_bandwidth_only_put_fails(upload, clock):
    upload.setup.hardware.motherboard.network_interfaces[0].link_speed_up_mbps = 0

    upload.type("put report.txt")

    assert "has no upload bandwidth" in upload.text and not clock

    upload.type("get notes.txt")
    tick(clock)

    assert upload.local.exists("/work/notes.txt")


def test_ctrl_c_stops_an_upload_and_leaves_no_file(upload, clock):
    upload.type("put report.txt")
    tick(clock, times=4)

    upload.window.input._handle_key(pyglet.window.key.C, pyglet.window.key.MOD_CTRL)
    tick(clock)

    assert not upload.remote.exists("/home/admin/report.txt") and not upload.window.input.busy



# --- free disk space and traffic ---

def fill_the_disk(shell):
    for drive in shell.setup.hardware.installed_storage():
        drive.size = 0


def test_get_fails_without_free_disk_space(shell, clock):
    fill_the_disk(shell)

    shell.type("get notes.txt")

    assert "get: not enough free disk space for '/work/notes.txt'" in shell.text
    assert not clock and not shell.window.input.busy and not shell.local.exists("/work/notes.txt")


def test_a_file_of_the_same_size_can_be_replaced_on_a_full_disk(shell, clock):
    shell.local.write_file("/work/notes.txt", "x" * len("remote notes"), user="root")
    fill_the_disk(shell)

    shell.type("get -f notes.txt")
    tick(clock)

    assert shell.local.read_file("/work/notes.txt", user="root") == "remote notes"


def test_a_disk_filled_up_during_the_transfer_takes_no_file(shell, clock):
    shell.type("get notes.txt")
    tick(clock, times=4)
    fill_the_disk(shell)
    tick(clock)

    assert "not enough free disk space" in shell.text and "Downloaded" not in shell.text
    assert not shell.local.exists("/work/notes.txt") and not shell.window.input.busy


def test_put_does_not_depend_on_the_local_disk(upload, clock):
    fill_the_disk(upload)

    upload.type("put report.txt")
    tick(clock)

    assert upload.remote.exists("/home/admin/report.txt")


def eth0_of(shell):
    return shell.setup.hardware.motherboard.network_interfaces[0]


def test_a_download_shows_as_traffic_until_it_is_done(shell, clock):
    iface = eth0_of(shell)

    shell.type("get notes.txt")
    assert (iface.load_down, iface.load_up) == (1.0, 0.0)
    iface.load_down = 0.1  # the monitoring tick sets the background traffic meanwhile
    assert iface.load_down == 1.0

    tick(clock)
    assert (iface.load_down, iface.load_up) == (0.1, 0.0)


def test_an_upload_shows_as_upstream_traffic(upload, clock):
    iface = eth0_of(upload)

    upload.type("put report.txt")
    assert (iface.load_down, iface.load_up) == (0.0, 1.0)

    tick(clock)
    assert (iface.load_down, iface.load_up) == (0.0, 0.0)


@pytest.mark.parametrize("stop", [
    lambda shell: shell.window.input._handle_key(pyglet.window.key.C, pyglet.window.key.MOD_CTRL),
    lambda shell: shell.window.close(),
], ids=["ctrl-c", "closed window"])
def test_a_stopped_transfer_leaves_no_traffic_behind(shell, clock, stop):
    shell.type("get notes.txt")
    tick(clock, times=4)

    stop(shell)

    assert eth0_of(shell).load_down == 0.0


def test_a_downed_interface_carries_no_transfer(shell, clock):
    shell.type("get notes.txt")
    eth0_of(shell).enabled = False
    eth0_of(shell).load_down = 0.0

    assert eth0_of(shell).load_down == 0.0
