from unittest.mock import patch

import pytest

from horus.apps.netman.commands import netman_commands
from horus.apps.netman.remote_profiles import PROFILES, profile_for
from horus.apps.netman.remote_shell import RemoteProfile, RemoteShellWindow
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.kernel.kernel import Kernel
from horus.kernel.registry import Registry, command
from horus.network.hosts import DEFAULT_SHELL, HostEntry, HostTable
from horus.network.netd import NetDaemon
from horus.network.port_table import PortTable
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.session.auth import hash_password, verify_password
from horus.session.context import Context
from horus.session.history import CommandHistory
from horus.session.user import UserRole
from horus.shell.input_handler import InputHandler
from horus.ui.screen_manager import ScreenManager


@pytest.fixture(autouse=True)
def no_clock():
    with patch("pyglet.clock.schedule_interval"), patch("pyglet.clock.unschedule"):
        yield


def full_text(buffer):
    return "\n".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))


class Setup:
    """netman's commands against default hardware and hosts, with netd running."""

    def __init__(self):
        bus = EventBus()
        self.buffer = ScreenBuffer(100, 30)
        self.processes = ProcessTable(events=bus)
        self.processes.add_process(Process(name="netd", pid=0, owner="root"))
        self.ports = PortTable(self.processes, events=bus)
        self.hosts = HostTable()
        self.hosts.get_host("server.local").accounts = {"admin": hash_password("secret")}
        self.hardware = HardwareSpec()
        self.screens = ScreenManager()
        netd = NetDaemon(self.hardware, self.processes, hosts=self.hosts, port_table=self.ports)
        self.ctx = Context(session_id="s", user="root", cwd="/", screen=self.buffer, screens=self.screens,
                           events=bus, process_table=self.processes, port_table=self.ports,
                           host_table=self.hosts, hardware=self.hardware, netd=netd)
        self.kernel = Kernel(registry=netman_commands, bus=bus)
        self.history = CommandHistory()
        self.input = InputHandler(self.buffer, self.history,
                                  on_submit=lambda line: self.kernel.execute(line, self.ctx))
        self.ctx.input_handler = self.input

    def run(self, line):
        self.kernel.execute(line, self.ctx)
        return full_text(self.buffer)

    def answer(self, password):
        """Types `password` at the password prompt."""
        self.input._handle_text(password)
        self.input._handle_enter()
        return full_text(self.buffer)

    def connect(self, line="connect admin@server.local", password="secret"):
        """Returns (window, manager) of the remote shell `line` opened."""
        self.run(line)
        self.answer(password)
        manager = self.screens.active
        return manager.focused, manager


@pytest.fixture
def setup():
    return Setup()


def type_line(manager, line):
    manager.handle_text(line)
    manager.handle_enter()


def test_connect_opens_a_remote_shell_on_the_host(setup):
    window, _ = setup.connect()
    assert isinstance(window, RemoteShellWindow)
    assert window.title == "admin@server.local"
    assert setup.processes.get_process(window.pid).name == "ssh"
    text = full_text(window.shell_buffer)
    assert "Connected to server.local." in text and "admin@server.local>" in text


def test_the_connection_is_listed_while_the_window_is_open(setup):
    window, _ = setup.connect()
    [connection] = setup.ports.connections()
    assert (connection.dest_ip, connection.dest_port, connection.pid) == ("192.168.1.23", 22, window.pid)
    assert connection.source_ip == setup.hardware.motherboard.network_interfaces[0].ip_address


def test_exit_closes_the_connection_and_the_process(setup):
    window, manager = setup.connect()
    pid = window.pid
    type_line(manager, "exit")
    assert not window.is_open
    assert setup.ports.connections() == []
    assert setup.processes.get_process(pid) is None


def test_killing_the_process_closes_window_and_connection(setup):
    window, _ = setup.connect()
    setup.processes.remove_process(window.pid, user="root", role=UserRole.ROOT)
    assert not window.is_open
    assert setup.ports.connections() == []


def test_every_remote_shell_has_its_own_connection(setup):
    first, manager = setup.connect()
    second, _ = setup.connect()
    assert first is not second and len(setup.ports.connections()) == 2
    type_line(manager, "exit")
    assert [c.pid for c in setup.ports.connections()] == [first.pid]


def test_the_remote_shell_has_its_own_commands(setup):
    window, manager = setup.connect()
    type_line(manager, "hostname")
    type_line(manager, "whoami")
    type_line(manager, "scan gateway")  # a netman command, not one of the host's
    lines = [line.rstrip() for line in full_text(window.shell_buffer).splitlines()]
    assert "server.local" in lines and "admin" in lines
    assert "scan: Command not found" in lines


@pytest.mark.parametrize("line,message", [
    ("connect", "Usage: connect [user@]<host> [port]"),
    ("connect server.local abc", "Invalid port: abc"),
    ("connect nowhere.local", "unknown host 'nowhere.local'"),
    ("connect server.local 23", "port 23 on 'server.local' is closed"),
    ("connect server.local 80", "port 80 on 'server.local' is http, not ssh"),
])
def test_a_failing_connect_opens_nothing(setup, line, message):
    assert message in setup.run(line)
    assert setup.screens.active is None
    assert setup.ports.connections() == []


def test_connect_to_an_offline_host_fails(setup):
    setup.hosts.get_host("server.local").online = False
    assert "does not respond" in setup.run("connect server.local")
    assert setup.ports.connections() == []


def test_connect_without_a_route_fails(setup):
    for interface in setup.hardware.motherboard.network_interfaces:
        interface.enabled = False
    assert "No route to" in setup.run("connect admin@server.local")
    assert setup.ports.connections() == []


def test_connect_asks_for_the_password_without_showing_it(setup):
    assert "Password for admin@server.local:" in setup.run("connect admin@server.local")
    assert setup.screens.active is None  # nothing opens before the password is in
    text = setup.answer("secret")
    assert "secret" not in text and "******" in text
    assert "secret" not in setup.history.all()


@pytest.mark.parametrize("line,password", [
    ("connect admin@server.local", "wrong"),
    ("connect admin@server.local", ""),
    ("connect nobody@server.local", "secret"),
    ("connect server.local", "secret"),  # no user given: the local one, which has no account there
])
def test_wrong_credentials_are_denied(setup, line, password):
    setup.run(line)
    assert "permission denied" in setup.answer(password)
    assert setup.screens.active is None
    assert setup.ports.connections() == []


def test_without_a_user_name_the_local_one_is_used(setup):
    setup.hosts.get_host("server.local").accounts = {"root": hash_password("toor")}
    window, _ = setup.connect("connect server.local", password="toor")
    assert window.title == "root@server.local"


def test_a_remote_user_gets_no_local_rights(setup):
    window, _ = setup.connect()
    assert window.ctx.effective_role == UserRole.USER
    assert setup.processes.get_process(window.pid).owner == "root"  # the ssh process is the local user's


def test_accounts_are_saved_with_the_host():
    host = HostEntry(name="x", ip="10.0.0.1", accounts={"admin": hash_password("secret")})
    assert HostEntry.from_dict(host.to_dict()).accounts == host.accounts


def test_a_save_without_accounts_gets_those_of_the_standard_host():
    standard = HostTable().get_host("server.local")
    data = standard.to_dict()
    del data["accounts"]
    assert HostEntry.from_dict(data).accounts == standard.accounts
    assert verify_password("letmein", standard.accounts["admin"])
    data["name"] = "own.host"
    assert HostEntry.from_dict(data).accounts == {}


def test_connect_needs_netd(setup):
    netd_pid = setup.processes.get_process_by_name("netd").pid
    setup.processes.remove_process(netd_pid, user="root", role=UserRole.ROOT)
    assert "netd is not running" in setup.run("connect 192.168.1.23")
    assert setup.ports.connections() == []


def test_a_host_can_run_a_different_kind_of_shell(setup, monkeypatch):
    german = Registry()

    @command("wer", help_text="Zeigt den Benutzer", target=german)
    def wer(ctx, argv):
        ctx.write_line(f"Du bist {ctx.effective_user}.")

    monkeypatch.setitem(PROFILES, "german", RemoteProfile(
        commands=german, prompt="{host}$ ", welcome=("Willkommen auf {host}.",),
        unknown_command="{command}: Befehl nicht gefunden", text_color=(1, 2, 3)))
    setup.hosts.get_host("server.local").shell = "german"

    window, manager = setup.connect()
    type_line(manager, "wer")
    type_line(manager, "whoami")
    text = full_text(window.shell_buffer)
    assert "Willkommen auf server.local." in text and "server.local$" in text
    assert "Du bist admin." in text and "whoami: Befehl nicht gefunden" in text
    assert window.shell_buffer.default_fg == (1, 2, 3)


def test_an_unknown_shell_falls_back_to_the_default():
    host = HostEntry(name="x", ip="10.0.0.1", shell="does-not-exist")
    assert profile_for(host) is PROFILES[DEFAULT_SHELL]


def test_the_shell_of_a_host_is_saved_and_old_saves_still_load():
    data = HostEntry(name="x", ip="10.0.0.1", shell="german").to_dict()
    assert HostEntry.from_dict(data).shell == "german"
    del data["shell"]
    assert HostEntry.from_dict(data).shell == DEFAULT_SHELL
