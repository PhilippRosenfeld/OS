import pytest

from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.network.address import is_valid_ip
from horus.network.hosts import HostEntry, HostTable
from horus.network.netd import (
    NetDaemon,
    NetdDnsUnreachableError,
    NetdError,
    NetdInterfaceNotFoundError,
    NetdInvalidConfigError,
    NetdNoRouteError,
    NetdNotRunningError,
)
from horus.network.port_table import PortInUseError, PortTable
from horus.processes.processTable import ProcessTable
from horus.processes.services import find_service, start_service
from horus.session.user import UserRole


@pytest.fixture
def system():
    """Hardware, a process table with netd started from its blueprint, a
    port table and a NetDaemon on top; returns (netd, hardware, processes, ports)."""
    bus = EventBus()
    hardware = HardwareSpec()
    processes = ProcessTable(events=bus)
    ports = PortTable(processes, events=bus)
    start_service(find_service("netd"), processes, ports)
    hosts = HostTable({"files.test": HostEntry(name="files.test", ip="10.0.0.5")})
    netd = NetDaemon(hardware, processes, hosts=hosts, port_table=ports)
    return netd, hardware, processes, ports


def eth0(hardware):
    return hardware.motherboard.network_interfaces[0]


def kill(processes, name):
    pid = next(p.pid for p in processes.list_processes() if p.name == name)
    processes.remove_process(pid, user="root", role=UserRole.ROOT)


@pytest.mark.parametrize("ip,valid", [("10.0.0.1", True), ("255.255.255.255", True), ("300.1.1.1", False),
                                      ("10.0.0", False), ("a.b.c.d", False), ("", False)])
def test_is_valid_ip(ip, valid):
    assert is_valid_ip(ip) is valid


def test_netd_runs_as_long_as_its_process_does(system):
    netd, _, processes, _ = system
    assert netd.is_running()
    kill(processes, "netd")
    assert not netd.is_running()


def test_interfaces_can_be_changed_while_netd_runs(system):
    netd, hardware, _, _ = system
    netd.set_enabled("eth0", False)
    netd.set_ip("eth0", "10.0.0.42")
    netd.set_speed("eth0", 100, 20)
    iface = eth0(hardware)
    assert (iface.enabled, iface.ip_address, iface.link_speed_down_mbps, iface.link_speed_up_mbps) == (False, "10.0.0.42", 100, 20)


def test_no_change_without_netd(system):
    netd, hardware, processes, _ = system
    kill(processes, "netd")
    before = vars(eth0(hardware)).copy()
    for change in (lambda: netd.set_enabled("eth0", False), lambda: netd.set_ip("eth0", "10.0.0.42"),
                   lambda: netd.set_speed("eth0", 1, 1)):
        with pytest.raises(NetdNotRunningError):
            change()
    assert vars(eth0(hardware)) == before
    assert netd.interface("eth0") is eth0(hardware)          # reading still works


def test_bad_values_and_unknown_interfaces_are_refused(system):
    netd, hardware, _, _ = system
    before = vars(eth0(hardware)).copy()
    with pytest.raises(NetdInvalidConfigError):
        netd.set_ip("eth0", "300.1.1.1")
    with pytest.raises(NetdInvalidConfigError):
        netd.set_speed("eth0", -5, 20)
    with pytest.raises(NetdInterfaceNotFoundError):
        netd.set_enabled("wlan9", True)
    assert vars(eth0(hardware)) == before


def test_every_refusal_is_a_netd_error():
    for error in (NetdNotRunningError, NetdInterfaceNotFoundError, NetdInvalidConfigError):
        assert issubclass(error, NetdError)


def test_resolve_needs_netd_for_names_but_not_for_ips(system):
    netd, _, processes, _ = system
    assert netd.resolve("files.test") == "10.0.0.5"
    assert netd.resolve("nowhere.local") is None
    kill(processes, "netd")
    assert netd.resolve("10.0.0.7") == "10.0.0.7"
    with pytest.raises(NetdNotRunningError):
        netd.resolve("files.test")


def test_a_restarted_netd_reopens_its_port_and_works_again(system):
    netd, _, processes, ports = system
    kill(processes, "netd")
    assert not ports.is_open("udp", 53)
    start_service(find_service("netd"), processes, ports)
    assert netd.is_running() and ports.is_open("udp", 53)
    netd.set_enabled("eth0", False)


def test_start_service_rolls_back_when_a_port_is_taken(system):
    _, _, processes, ports = system                      # netd already holds udp 53
    count = len(processes.list_processes())
    with pytest.raises(PortInUseError):
        start_service(find_service("netd"), processes, ports)
    assert len(processes.list_processes()) == count
    assert len(ports.list()) == 1


def test_find_service():
    assert find_service("netd").ports == (("udp", 53, "netd"),)
    assert find_service("nope") is None


# --- routing ---

@pytest.fixture
def routed(system):
    """`system` with eth0 at 192.168.1.2/24 and the gateway 192.168.1.10 in that network."""
    netd, hardware, processes, ports = system
    eth0(hardware).ip_address, eth0(hardware).netmask_length = "192.168.1.2", 24
    return netd, hardware


def test_a_host_in_the_local_network_is_reached_directly(routed):
    netd, hardware = routed
    route = netd.route("192.168.1.23")
    assert route.iface is eth0(hardware) and route.via is None


def test_any_other_host_is_reached_via_the_gateway(routed):
    netd, hardware = routed
    route = netd.route("172.16.4.10")
    assert route.iface is eth0(hardware) and route.via == netd.gateway == "192.168.1.10"


def test_the_netmask_decides_what_is_local(routed):
    netd, hardware = routed
    eth0(hardware).netmask_length = 28                     # 192.168.1.0 - 192.168.1.15
    assert netd.route("192.168.1.23").via == "192.168.1.10"
    eth0(hardware).netmask_length = 16                     # takes 192.168.99.1 for a neighbour
    with pytest.raises(NetdNoRouteError):                  # ... which is not on this wire
        netd.route("192.168.99.1")


def test_a_gateway_outside_every_local_network_is_refused(routed):
    netd, _ = routed
    with pytest.raises(NetdInvalidConfigError):
        netd.set_gateway("10.9.9.1")
    assert netd.gateway == "192.168.1.10"
    assert netd.set_gateway("192.168.1.254") == "192.168.1.254"


def test_no_route_once_the_netmask_leaves_the_gateway_outside(routed):
    netd, _ = routed
    netd.set_netmask("eth0", 29)                           # 192.168.1.0 - .7: the gateway .10 is outside
    with pytest.raises(NetdNoRouteError):
        netd.route("172.16.4.10")
    assert netd.route("192.168.1.5").via is None           # the local network still works


@pytest.mark.parametrize("length", ["abc", "-1", "33"])
def test_a_bad_prefix_length_is_refused(routed, length):
    netd, hardware = routed
    with pytest.raises(NetdInvalidConfigError):
        netd.set_netmask("eth0", length)
    assert eth0(hardware).netmask_length == 24


def test_the_netmask_is_stored_as_a_number(routed):
    netd, hardware = routed
    netd.set_netmask("eth0", "16")
    assert eth0(hardware).netmask_length == 16


def test_no_route_while_the_interface_is_down(routed):
    netd, hardware = routed
    eth0(hardware).enabled = False
    for ip in ("192.168.1.23", "172.16.4.10"):
        with pytest.raises(NetdNoRouteError):
            netd.route(ip)


def test_routing_works_without_netd_but_changing_the_gateway_does_not(routed, system):
    netd, _ = routed
    kill(system[2], "netd")
    assert netd.route("172.16.4.10").via == "192.168.1.10"
    with pytest.raises(NetdNotRunningError):
        netd.set_gateway("192.168.1.254")
    assert netd.gateway == "192.168.1.10"


def test_the_default_gateway_is_the_hosts_gateway_entry(system):
    netd, hardware, processes, _ = system
    hosts = HostTable()
    assert NetDaemon(hardware, processes, hosts=hosts).gateway == hosts.get_host("gateway").ip
    assert NetDaemon(hardware, processes, hosts=hosts, gateway="10.1.1.1").gateway == "10.1.1.1"


def test_each_host_table_has_its_own_standard_hosts():
    first, second = HostTable(), HostTable()
    first.get_host("gateway").online = False
    assert second.get_host("gateway").online


# --- DNS ---

@pytest.fixture
def dns_system(system):
    """The `system`, with eth0 in the network of the standard hosts so that the
    gateway and the default DNS server, the host `dns`, are reachable."""
    netd, hardware, processes, ports = system
    eth0(hardware).ip_address = "192.168.1.2"
    return netd, hardware, processes, ports


def test_the_dns_server_is_the_hosts_dns_entry(dns_system):
    netd, _, _, _ = dns_system
    assert netd.dns_server == netd.dns.get_host("dns").ip == "192.168.1.52"


def test_the_dns_server_can_be_given_from_the_start_or_is_the_gateway(system):
    _, hardware, processes, _ = system
    assert NetDaemon(hardware, processes, hosts=HostTable(), dns_server="192.168.1.31").dns_server == "192.168.1.31"
    hosts = HostTable()
    hosts.remove_host("dns")
    assert NetDaemon(hardware, processes, hosts=hosts, gateway="192.168.1.77").dns_server == "192.168.1.77"


def test_resolve_and_reverse_resolve_answer_while_the_dns_server_does(dns_system):
    netd, _, _, _ = dns_system
    assert netd.resolve("files.test") == "10.0.0.5"
    assert netd.reverse_resolve("10.0.0.5") == "files.test"
    assert netd.resolve("nowhere.test") is None and netd.reverse_resolve("10.9.9.9") is None


def test_reverse_resolve_needs_netd_and_a_valid_address(dns_system):
    netd, _, processes, _ = dns_system
    with pytest.raises(ValueError):
        netd.reverse_resolve("not-an-ip")
    kill(processes, "netd")
    with pytest.raises(NetdNotRunningError):
        netd.reverse_resolve("10.0.0.5")


@pytest.mark.parametrize("breakage", ["dns host offline", "no route", "unknown dns host", "gateway on the way offline"])
def test_without_a_reachable_dns_server_names_fail_but_addresses_do_not(dns_system, breakage):
    netd, hardware, _, _ = dns_system
    hosts = netd.dns
    if breakage == "dns host offline":
        hosts.get_host("dns").online = False
    elif breakage == "no route":
        eth0(hardware).enabled = False
    elif breakage == "unknown dns host":
        netd.set_dns_server("192.168.1.99")
    else:
        netd.set_dns_server("172.16.4.10")                   # behind the gateway
        hosts.get_host("gateway").online = False
    with pytest.raises(NetdDnsUnreachableError):
        netd.resolve("files.test")
    with pytest.raises(NetdDnsUnreachableError):
        netd.reverse_resolve("10.0.0.5")
    assert netd.resolve("10.0.0.5") == "10.0.0.5"


def test_a_dns_server_behind_the_gateway_works_while_the_gateway_does(dns_system):
    netd, _, _, _ = dns_system
    netd.set_dns_server("172.16.4.10")
    assert netd.resolve("files.test") == "10.0.0.5"


def test_without_any_dns_server_names_come_from_the_host_table(system):
    _, hardware, processes, _ = system
    hosts = HostTable()
    hosts.remove_host("gateway")
    hosts.remove_host("dns")
    netd = NetDaemon(hardware, processes, hosts=hosts)
    assert netd.dns_server is None and netd.resolve("server.local") == "192.168.1.23"


def test_set_dns_server_takes_an_address_or_a_known_host(dns_system):
    netd, _, _, _ = dns_system
    assert netd.set_dns_server("192.168.1.30") == "192.168.1.30" and netd.dns_server == "192.168.1.30"
    assert netd.set_dns_server("files.test") == "10.0.0.5" and netd.dns_server == "10.0.0.5"


@pytest.mark.parametrize("bad", ["nowhere.test", "300.1.1.1", ""])
def test_set_dns_server_refuses_what_is_neither_a_host_nor_an_address(dns_system, bad):
    netd, _, _, _ = dns_system
    before = netd.dns_server
    with pytest.raises(NetdInvalidConfigError):
        netd.set_dns_server(bad)
    assert netd.dns_server == before


def test_set_dns_server_needs_netd(dns_system):
    netd, _, processes, _ = dns_system
    kill(processes, "netd")
    with pytest.raises(NetdNotRunningError):
        netd.set_dns_server("192.168.1.30")


def test_the_unreachable_dns_error_is_a_netd_error():
    assert issubclass(NetdDnsUnreachableError, NetdError)
