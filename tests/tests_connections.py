import pytest

from horus.apps.netman.commands import netman_commands
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.kernel.commands.cmd_sys import _network_detail_lines
from horus.kernel.kernel import Kernel
from horus.network.connection import Connection
from horus.network.port_table import EPHEMERAL_PORTS, NoSuchProcessError, PortTable
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.session.context import Context
from horus.session.user import UserRole


@pytest.fixture
def system():
    """A port table wired to a process table with one process; returns (ports, processes, pid)."""
    bus = EventBus()
    processes = ProcessTable(events=bus)
    processes.add_process(Process(name="client", pid=0, owner="root"))
    return PortTable(processes, events=bus), processes, processes.get_process_by_name("client").pid


def connect(ports, pid, dest_port=22):
    return ports.open_connection("192.168.1.2", "192.168.1.23", dest_port, "tcp", pid)


def test_opening_a_connection_registers_it_on_an_ephemeral_port(system):
    ports, _, pid = system
    connection = connect(ports, pid)
    assert connection.source_port in EPHEMERAL_PORTS
    assert (connection.source_ip, connection.dest_ip, connection.dest_port) == ("192.168.1.2", "192.168.1.23", 22)
    assert (connection.pid, connection.protocol, connection.state) == (pid, "tcp", "ESTABLISHED")
    assert ports.connections() == [connection]


def test_every_connection_gets_its_own_local_port(system):
    ports, _, pid = system
    first, second = connect(ports, pid), connect(ports, pid)
    assert first.source_port != second.source_port
    assert not ports.is_free("tcp", first.source_port, first.source_ip)
    assert not ports.is_free("tcp", first.source_port)               # nor on all interfaces at once


def test_closing_a_connection_releases_its_port(system):
    ports, _, pid = system
    connection = connect(ports, pid)
    assert ports.close_connection(connection)
    assert ports.connections() == [] and ports.is_free("tcp", connection.source_port, connection.source_ip)
    assert not ports.close_connection(connection)                    # already closed
    assert connect(ports, pid).source_port == connection.source_port


def test_a_dying_process_takes_its_connections_with_it(system):
    ports, processes, pid = system
    processes.add_process(Process(name="other", pid=0, owner="root"))
    other = processes.get_process_by_name("other").pid
    connect(ports, pid)
    kept = connect(ports, other)
    processes.remove_process(pid, user="root", role=UserRole.ROOT)
    assert ports.connections() == [kept]


def test_a_connection_needs_an_existing_process(system):
    ports, _, _ = system
    with pytest.raises(NoSuchProcessError):
        connect(ports, 9999)
    assert ports.connections() == []


@pytest.mark.parametrize("source_port,dest_port,protocol", [
    (-1, 22, "tcp"), (50000, 70000, "tcp"), (50000, 22, "icmp"),
])
def test_a_connection_rejects_bad_ports_and_protocols(source_port, dest_port, protocol):
    with pytest.raises(ValueError):
        Connection("10.0.0.1", source_port, "10.0.0.2", dest_port, 1, protocol)


@pytest.fixture
def netman(system):
    ports, _, pid = system
    buffer = ScreenBuffer(100, 20)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=HardwareSpec(), port_table=ports)
    kernel = Kernel(registry=netman_commands, bus=EventBus())

    def run(line):
        buffer.clear()
        buffer.cursor_row, buffer.cursor_col = 0, 0
        kernel.execute(line, ctx)
        return "\n".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))

    return run, ports, pid


def test_ports_dash_a_also_lists_the_connections(netman):
    run, ports, pid = netman
    connection = connect(ports, pid)
    out = run("ports -a")
    assert f"192.168.1.2:{connection.source_port}" in out
    assert "192.168.1.23:22" in out and "ESTABLISHED" in out
    assert "ESTABLISHED" not in run("ports")


def test_ports_dash_a_without_any_connection(netman):
    run, _, _ = netman
    assert "No open connections." in run("ports -a")


def test_ports_with_an_unknown_argument_shows_its_usage(netman):
    run, _, _ = netman
    assert "Usage: ports [-a]" in run("ports -x")


def test_the_network_panel_shows_the_connections(system):
    ports, _, pid = system
    assert "Connections: 0" in _network_detail_lines(HardwareSpec(), None, ports)
    connection = connect(ports, pid)
    lines = _network_detail_lines(HardwareSpec(), None, ports)
    assert "Connections: 1" in lines
    assert f"  tcp :{connection.source_port} -> 192.168.1.23:22" in lines
