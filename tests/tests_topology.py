"""The subnets: which there are, what is reached directly and what only through
the router, and how netman shows it."""

import pytest

from horus.apps.netman.commands import netman_commands
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.kernel.kernel import Kernel
from horus.network.hosts import STANDARD_HOSTS, HostTable
from horus.network.netd import NetDaemon, NetdNoRouteError
from horus.network.network_view import host_lines, route_table_lines
from horus.network.topology import LOCAL_SUBNET, ROUTER_ADDRESS, STANDARD_SUBNETS, subnet_of
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.session.context import Context

LAN_HOSTS = sorted(h.ip for h in STANDARD_HOSTS.values() if subnet_of(h.ip) == LOCAL_SUBNET)
REMOTE_HOSTS = sorted(h.ip for h in STANDARD_HOSTS.values() if subnet_of(h.ip) != LOCAL_SUBNET)


def make_netd(ip="192.168.1.6", mask=24, gateway=None):
    """netd on default hardware and hosts -- `gateway` None is the standard one."""
    hardware = HardwareSpec()
    iface = hardware.motherboard.network_interfaces[0]
    iface.ip_address, iface.netmask_length = ip, mask
    processes = ProcessTable()
    processes.add_process(Process(name="netd", pid=0, owner="root"))
    return NetDaemon(hardware, processes, hosts=HostTable(), gateway=gateway), hardware


def how(netd, ip):
    """"direct", "routed" or "unreachable"."""
    try:
        route = netd.route(ip)
    except NetdNoRouteError:
        return "unreachable"
    return "direct" if route.via is None else "routed"


# --- the topology itself ---

def test_there_are_at_least_two_subnets_with_several_hosts_each():
    assert len(STANDARD_SUBNETS) >= 2
    for subnet in STANDARD_SUBNETS:
        assert len([h for h in STANDARD_HOSTS.values() if subnet_of(h.ip) == subnet]) >= 2, subnet.name


def test_every_standard_host_is_in_a_subnet_and_the_subnets_do_not_overlap():
    assert all(subnet_of(host.ip) is not None for host in STANDARD_HOSTS.values())
    for number, subnet in enumerate(STANDARD_SUBNETS):
        assert not any(subnet.network.overlaps(other.network) for other in STANDARD_SUBNETS[number + 1:])
    assert len({host.ip for host in STANDARD_HOSTS.values()}) == len(STANDARD_HOSTS)


def test_the_router_is_the_gateway_host_in_the_local_subnet():
    assert STANDARD_HOSTS["gateway"].ip == ROUTER_ADDRESS
    assert subnet_of(ROUTER_ADDRESS) == LOCAL_SUBNET


def test_an_address_outside_all_subnets_belongs_to_none():
    assert subnet_of("10.0.0.1") is None and subnet_of("172.16.5.1") is None


# --- what is reached how ---

def test_local_hosts_are_direct_and_all_others_go_through_the_router():
    netd, _ = make_netd()
    assert {how(netd, ip) for ip in LAN_HOSTS} == {"direct"}
    assert {how(netd, ip) for ip in REMOTE_HOSTS} == {"routed"}
    assert netd.route(REMOTE_HOSTS[0]).via == ROUTER_ADDRESS
    assert how(netd, "10.0.0.5") == "routed"  # an unknown network lies behind the router too


@pytest.mark.parametrize("gateway", ["192.168.1.23", "192.168.1.254"])
def test_only_the_router_forwards_to_other_subnets(gateway):
    netd, _ = make_netd(gateway=gateway)
    assert {how(netd, ip) for ip in REMOTE_HOSTS} == {"unreachable"}
    assert {how(netd, ip) for ip in LAN_HOSTS} == {"direct"}


@pytest.mark.parametrize("mask", [0, 1])
def test_a_netmask_too_wide_takes_other_subnets_for_neighbours_and_misses_them(mask):
    netd, _ = make_netd(mask=mask)
    assert {how(netd, ip) for ip in REMOTE_HOSTS} == {"unreachable"}
    assert {how(netd, ip) for ip in LAN_HOSTS} == {"direct"}


def test_a_netmask_too_narrow_sends_local_hosts_through_the_router():
    netd, _ = make_netd(mask=28)  # 192.168.1.0 - .15: the router is inside, server.local is not
    assert how(netd, "192.168.1.23") == "routed" and how(netd, "172.16.4.10") == "routed"


def test_a_netmask_without_the_router_in_it_leaves_only_the_neighbours():
    netd, _ = make_netd(mask=29)  # 192.168.1.0 - .7
    assert how(netd, "192.168.1.5") == "direct"
    assert how(netd, "192.168.1.23") == how(netd, "172.16.4.10") == "unreachable"


@pytest.mark.parametrize("ip", ["172.16.4.99", "10.0.0.9"])
def test_an_address_from_another_subnet_reaches_nothing(ip):
    netd, _ = make_netd(ip=ip)  # the cable is still in the local subnet
    assert {how(netd, other) for other in LAN_HOSTS + REMOTE_HOSTS if other != ip} == {"unreachable"}


# --- netman ---

class Netman:
    def __init__(self):
        self.netd, self.hardware = make_netd()
        self.hosts = self.netd.dns
        self.buffer = ScreenBuffer(100, 40)
        ctx = Context(session_id="s", user="root", cwd="/", screen=self.buffer, hardware=self.hardware,
                      netd=self.netd, host_table=self.hosts)
        self.ctx, self.kernel = ctx, Kernel(registry=netman_commands, bus=EventBus())

    def run(self, line):
        self.buffer.clear()
        self.buffer.cursor_row, self.buffer.cursor_col = 0, 0
        self.kernel.execute(line, self.ctx)
        return "\n".join("".join(self.buffer.get_cell(c, r).char for c in range(self.buffer.cols)).rstrip()
                         for r in range(self.buffer.rows)).rstrip()


@pytest.fixture
def netman():
    return Netman()


@pytest.mark.parametrize("line, silent", [
    ("ping mainframe.corp 1", "Request timed out."),
    ("traceroute mainframe.corp", "Request timed out."),
    ("scan mainframe.corp", "scan: host 'mainframe.corp' does not respond"),
    ("connect mainframe.corp 23", "connect: host 'mainframe.corp' does not respond"),
])
def test_an_offline_gateway_cuts_off_the_other_subnets(netman, line, silent):
    assert silent not in netman.run(line)

    netman.hosts.get_host("gateway").online = False

    assert silent in netman.run(line)
    assert "Reply from 192.168.1.23" in netman.run("ping server.local 1")  # the local subnet still works


def test_a_wrong_gateway_is_reported_and_can_be_put_right(netman):
    netman.run("set-gw server.local")
    netman.run("set-gw 192.168.1.23")
    assert "ping: Network unreachable: No route to 172.16.4.10" in netman.run("ping 172.16.4.10 1")

    netman.run("set-gw 192.168.1.10")
    assert "Reply from 172.16.4.10" in netman.run("ping 172.16.4.10 1")


@pytest.mark.parametrize("line, hops", [
    ("traceroute server.local", ["server.local"]),
    ("traceroute mainframe.corp", ["gateway", "mainframe.corp"]),
])
def test_traceroute_shows_the_router_on_the_way_to_another_subnet(netman, line, hops):
    rows = [row for row in netman.run(line).splitlines() if row.endswith("]") and " ms" in row]
    assert [row.split()[-2] for row in rows] == hops


@pytest.mark.parametrize("target, expected", [
    ("server.local", "server.local [192.168.1.23] dev eth0 (direct) -- subnet LAN"),
    ("mainframe.corp", "mainframe.corp [172.16.4.10] via 192.168.1.10 dev eth0 -- subnet CORP"),
    ("10.0.0.5", "10.0.0.5 [10.0.0.5] via 192.168.1.10 dev eth0"),
])
def test_route_to_a_host_names_its_subnet(netman, target, expected):
    out = netman.run(f"route {target}")
    assert expected in out
    assert ("subnet" in out) == ("subnet" in expected)


def test_hosts_shows_the_subnet_of_every_host(netman):
    rows = {row.split()[0]: row.split()[2] for row in netman.run("hosts").splitlines()[2:]}
    assert rows == {name: subnet_of(host.ip).name for name, host in STANDARD_HOSTS.items()}


def test_a_host_outside_all_subnets_is_listed_without_one():
    hosts = HostTable()
    hosts.add_host("far.away", "10.0.0.5")
    row = next(row for row in host_lines(hosts) if row.startswith("far.away"))
    assert row.split()[2] == "-"


@pytest.mark.parametrize("gateway, status", [(ROUTER_ADDRESS, ["eth0", "UP"]), ("192.168.1.23", ["-", "unreachable"])])
def test_the_routing_table_lists_the_other_subnets_behind_the_gateway(gateway, status):
    netd, hardware = make_netd(gateway=gateway)
    rows = [line.split() for line in route_table_lines(hardware, netd)[2:]]
    assert rows == [["192.168.1.0/24", "-", "eth0", "UP"],
                    ["172.16.4.0/24", gateway, *status],
                    ["default", gateway, *status]]
