import pytest

from horus.apps.netman.commands import LOCAL_LATENCY_MS, REMOTE_LATENCY_MS, netman_commands
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.kernel.kernel import Kernel
from horus.network.listener import Listener
from horus.network.netd import NetDaemon
from horus.network.port_table import PortTable
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.session.context import Context
from horus.session.user import UserRole


def full_text(buffer):
    return "\n".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))


def running_netd(hardware, port_table=None):
    """A NetDaemon whose netd process is running; returns (netd, process_table)."""
    processes = ProcessTable()
    processes.add_process(Process(name="netd", pid=0, owner="root"))
    return NetDaemon(hardware, processes, port_table=port_table), processes


@pytest.fixture
def netman():
    """Runs a netman command line against default hardware with netd running;
    returns (run, hardware, buffer)."""
    buffer = ScreenBuffer(80, 20)
    hardware = HardwareSpec()
    netd, _ = running_netd(hardware)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=hardware, netd=netd)
    kernel = Kernel(registry=netman_commands, bus=EventBus())

    def run(line):
        kernel.execute(line, ctx)
        return full_text(buffer)

    return run, hardware, buffer


def eth0(hardware):
    return hardware.motherboard.network_interfaces[0]


def test_status_lists_every_interface(netman):
    run, hardware, _ = netman
    assert f"eth0  {eth0(hardware).ip_address}  UP" in run("status")


def test_iface_shows_details_or_reports_an_unknown_interface(netman):
    run, hardware, _ = netman
    out = run("iface eth0")
    assert "Interface   | eth0" in out
    assert f"IP Address  | {eth0(hardware).ip_address}" in out
    assert f"MAC Address | {eth0(hardware).mac_address}" in out
    assert "Mbps (down/up)" in out and "Status      | UP" in out
    assert "Interface 'wlan9' not found." in run("iface wlan9")


@pytest.fixture
def netman_with_ports():
    """Like `netman`, plus a port table: one port on every interface, one
    on eth0's own IP, one on another interface's IP."""
    buffer = ScreenBuffer(80, 30)
    hardware = HardwareSpec()
    ports = PortTable()
    ports.add(Listener("tcp", 22, pid=1, service="ssh"), role=UserRole.ROOT)
    ports.add(Listener("udp", 5353, pid=1, service="mdns", address=eth0(hardware).ip_address))
    ports.add(Listener("tcp", 8080, pid=1, service="other-nic", address="192.168.9.9"))
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=hardware, port_table=ports)
    kernel = Kernel(registry=netman_commands, bus=EventBus())

    def run(line):
        kernel.execute(line, ctx)
        return full_text(buffer)

    return run, hardware


def test_iface_lists_only_the_ports_reachable_through_that_interface(netman_with_ports):
    run, _ = netman_with_ports
    out = run("iface eth0")
    assert "ssh" in out and "mdns" in out          # bound to all interfaces / to eth0's IP
    assert "other-nic" not in out                 # bound to a different interface's IP


def test_iface_shows_tcp_as_listen_udp_without_state_and_down_when_disabled(netman_with_ports):
    run, hardware = netman_with_ports
    out = run("iface eth0")
    assert any("22" in line and "LISTEN" in line for line in out.splitlines())
    assert any("5353" in line and "-" in line and "LISTEN" not in line for line in out.splitlines())
    eth0(hardware).enabled = False
    out = run("iface eth0")
    assert sum("DOWN" in line for line in out.splitlines() if "ssh" in line or "mdns" in line) == 2


def test_iface_without_a_port_table_still_shows_the_interface(netman):
    run, _, _ = netman
    out = run("iface eth0")
    assert "Interface   | eth0" in out and "Ports" not in out


def test_down_and_up_switch_the_interface(netman):
    run, hardware, _ = netman
    run("down eth0")
    assert eth0(hardware).enabled is False
    run("up eth0")
    assert eth0(hardware).enabled is True


def test_set_ip_accepts_valid_and_rejects_invalid_addresses(netman):
    run, hardware, _ = netman
    run("set-ip eth0 10.0.0.42")
    assert eth0(hardware).ip_address == "10.0.0.42"
    assert "Invalid IP address: 300.1.1.1" in run("set-ip eth0 300.1.1.1")
    assert eth0(hardware).ip_address == "10.0.0.42"


def test_speed_sets_the_link_speeds_as_numbers(netman):
    run, hardware, _ = netman
    assert "speed set to 100/20 Mbps" in run("speed eth0 100 20")
    assert eth0(hardware).link_speed_down_mbps == 100
    assert eth0(hardware).link_speed_up_mbps == 20


@pytest.mark.parametrize("line,message", [
    ("speed eth0 fast 20", "Usage: speed"),
    ("speed eth0 100", "Usage: speed"),
    ("speed eth0 -5 20", "must not be negative"),
    ("speed wlan9 100 20", "Interface 'wlan9' not found."),
])
def test_speed_rejects_bad_input_and_leaves_the_interface_alone(netman, line, message):
    run, hardware, _ = netman
    before = (eth0(hardware).link_speed_down_mbps, eth0(hardware).link_speed_up_mbps)
    assert message in run(line)
    assert (eth0(hardware).link_speed_down_mbps, eth0(hardware).link_speed_up_mbps) == before


# --- changes go through netd ---

@pytest.fixture
def netman_with_netd():
    """Like `netman`, but also hands out a way to kill netd."""
    buffer = ScreenBuffer(80, 30)
    hardware = HardwareSpec()
    netd, processes = running_netd(hardware)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=hardware, netd=netd)
    kernel = Kernel(registry=netman_commands, bus=EventBus())

    def run(line):
        kernel.execute(line, ctx)
        return full_text(buffer)

    def kill_netd():
        pid = next(p.pid for p in processes.list_processes() if p.name == "netd")
        processes.remove_process(pid, user="root", role=UserRole.ROOT)

    return run, hardware, kill_netd


@pytest.mark.parametrize("line", ["down eth0", "up eth0", "set-ip eth0 10.0.0.42", "speed eth0 100 20"])
def test_changes_are_refused_while_netd_is_not_running(netman_with_netd, line):
    run, hardware, kill_netd = netman_with_netd
    before = vars(eth0(hardware)).copy()
    kill_netd()
    assert "netd is not running" in run(line)
    assert vars(eth0(hardware)) == before


def test_reading_the_interfaces_works_without_netd(netman_with_netd):
    run, hardware, kill_netd = netman_with_netd
    kill_netd()
    assert f"eth0  {eth0(hardware).ip_address}  UP" in run("status")
    assert "Interface   | eth0" in run("iface eth0")


def test_changes_are_refused_without_a_netd_at_all():
    buffer = ScreenBuffer(80, 20)
    hardware = HardwareSpec()
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=hardware)
    Kernel(registry=netman_commands, bus=EventBus()).execute("down eth0", ctx)
    assert "netd is not running" in full_text(buffer)
    assert eth0(hardware).enabled is True


@pytest.mark.parametrize("line", ["up wlan9", "down wlan9", "set-ip wlan9 10.0.0.42"])
def test_changes_to_an_unknown_interface_are_reported(netman, line):
    run, _, _ = netman
    assert "Interface 'wlan9' not found." in run(line)


# --- ports and usage ---

def test_ports_lists_every_open_port_with_its_process(netman_with_ports):
    run, _ = netman_with_ports
    lines = run("ports").splitlines()
    assert "Protocol" in lines[0] and "PID" in lines[0]
    assert any(line.split()[:2] == ["tcp", "22"] and "ssh" in line for line in lines)
    assert any(line.split()[:3] == ["tcp", "8080", "192.168.9.9"] for line in lines)
    assert any(line.split()[:2] == ["udp", "5353"] for line in lines)


def test_ports_without_any_open_port():
    buffer = ScreenBuffer(80, 5)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=HardwareSpec(), port_table=PortTable())
    Kernel(registry=netman_commands, bus=EventBus()).execute("ports", ctx)
    assert "No open ports." in full_text(buffer)


@pytest.mark.parametrize("line,usage", [
    ("iface", "Usage: iface <interface_name>"),
    ("up", "Usage: up <interface_name>"),
    ("down", "Usage: down <interface_name>"),
    ("set-ip eth0", "Usage: set-ip <interface_name> <ip_address>"),
])
def test_commands_without_enough_arguments_show_their_usage(netman, line, usage):
    run, hardware, _ = netman
    before = vars(eth0(hardware)).copy()
    assert usage in run(line)
    assert vars(eth0(hardware)) == before


def test_iface_matches_ports_against_the_interfaces_current_ip(netman_with_ports):
    run, hardware = netman_with_ports
    hardware.motherboard.network_interfaces[0].ip_address = "10.9.9.9"
    out = run("iface eth0")
    assert "ssh" in out                      # bound to every interface, so still there
    assert "mdns" not in out                 # was bound to the old IP


def test_iface_without_reachable_ports_says_none():
    buffer = ScreenBuffer(80, 20)
    hardware = HardwareSpec()
    ports = PortTable()
    ports.add(Listener("tcp", 8080, pid=1, service="other-nic", address="192.168.9.9"))
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=hardware, port_table=ports)
    Kernel(registry=netman_commands, bus=EventBus()).execute("iface eth0", ctx)
    assert "Ports: none" in full_text(buffer)
    assert "other-nic" not in full_text(buffer)


# --- ping ---

@pytest.fixture
def pinger():
    """netman with netd running and a host table; returns (run, hardware, hosts, kill_netd)."""
    from horus.network.hosts import HostEntry, HostTable
    buffer = ScreenBuffer(100, 40)
    hardware = HardwareSpec()
    eth0(hardware).ip_address = "192.168.1.2"             # in the 192.168.1.0/24 the test hosts and the gateway are in
    hosts = HostTable({"files.test": HostEntry(name="files.test", ip="192.168.1.5", latency_ms=20.0)})
    processes = ProcessTable()
    processes.add_process(Process(name="netd", pid=0, owner="root"))
    netd = NetDaemon(hardware, processes, hosts=hosts)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=hardware, netd=netd,
                  host_table=hosts)
    kernel = Kernel(registry=netman_commands, bus=EventBus())

    def run(line):
        buffer.clear()
        buffer.cursor_row, buffer.cursor_col = 0, 0
        kernel.execute(line, ctx)
        return full_text(buffer)

    def kill_netd():
        processes.remove_process(processes.get_process_by_name("netd").pid, user="root", role=UserRole.ROOT)

    return run, hardware, hosts, kill_netd


def replies(out):
    return sum(line.startswith("Reply from") for line in out.splitlines())


def test_ping_a_known_host_by_name_gets_replies_with_its_latency(pinger):
    run, hardware, _, _ = pinger
    out = run("ping files.test")
    assert "Pinging files.test [192.168.1.5] via eth0" in out
    assert replies(out) == 4
    assert "Sent = 4, Received = 4, Lost = 0 (0% loss)" in out
    times = [int(line.split("time=")[1].split("ms")[0]) for line in out.splitlines() if "time=" in line]
    expected = eth0(hardware).latency_ms + 20.0           # interface + host latency, +-20 % (and rounding)
    assert all(int(expected * 0.8) <= t <= round(expected * 1.2) for t in times)


def test_ping_count_is_configurable_and_capped(pinger):
    run, _, _, _ = pinger
    assert replies(run("ping files.test 2")) == 2
    assert replies(run("ping files.test 999")) == 20


@pytest.mark.parametrize("line", ["ping", "ping a b c", "ping files.test lots"])
def test_ping_with_bad_arguments_shows_its_usage(pinger, line):
    run, _, _, _ = pinger
    assert "Usage: ping <hostname_or_ip> [count]" in run(line)


def test_ping_an_unknown_name(pinger):
    run, _, _, _ = pinger
    assert "ping: unknown host 'nowhere.test'" in run("ping nowhere.test")


def test_ping_by_name_needs_netd_but_by_ip_does_not(pinger):
    run, _, _, kill_netd = pinger
    kill_netd()
    assert "cannot resolve 'files.test': netd is not running" in run("ping files.test")
    assert replies(run("ping 192.168.1.5")) == 4


def test_ping_an_offline_or_unknown_ip_times_out(pinger):
    run, _, hosts, _ = pinger
    hosts.get_host("files.test").online = False
    out = run("ping 192.168.1.5")
    assert replies(out) == 0 and out.count("Request timed out.") == 4
    assert "Lost = 4 (100% loss)" in out and "Round trip" not in out
    assert replies(run("ping 10.9.9.9")) == 0


def test_ping_needs_an_interface_that_is_up(pinger):
    run, hardware, _, _ = pinger
    eth0(hardware).enabled = False
    out = run("ping 192.168.1.5")
    assert "Network unreachable: No route to 192.168.1.5" in out and replies(out) == 0


def test_ping_drops_packets_by_the_interfaces_packet_loss(pinger):
    run, hardware, _, _ = pinger
    eth0(hardware).packet_loss_percentage = 100.0
    assert "Lost = 4 (100% loss)" in run("ping files.test")


def test_ping_the_own_address_answers(pinger):
    run, hardware, _, _ = pinger
    assert replies(run(f"ping {eth0(hardware).ip_address}")) == 4
    assert replies(run("ping 127.0.0.1")) == 4


# --- ping follows the route ---

def test_ping_a_local_host_goes_out_directly(pinger):
    run, _, _, _ = pinger
    out = run("ping files.test 1")
    assert "via eth0 with" in out and "gateway" not in out


def test_ping_a_remote_host_goes_via_the_gateway_and_adds_its_latency(pinger):
    run, hardware, hosts, _ = pinger
    hosts.add_host("far.test", "172.16.9.9", latency_ms=100.0)
    out = run("ping far.test")
    assert "via eth0, gateway [192.168.1.10]" in out and replies(out) == 4
    expected = eth0(hardware).latency_ms + hosts.get_host("gateway").latency_ms + 100.0
    times = [int(line.split("time=")[1].split("ms")[0]) for line in out.splitlines() if "time=" in line]
    assert all(int(expected * 0.8) <= t <= round(expected * 1.2) for t in times)


def test_ping_behind_a_gateway_that_is_offline_times_out(pinger):
    run, _, hosts, _ = pinger
    hosts.add_host("far.test", "172.16.9.9", latency_ms=100.0)
    hosts.get_host("gateway").online = False
    out = run("ping 172.16.9.9 2")                          # by IP: without the gateway there is no DNS either
    assert out.count("Request timed out.") == 2
    assert replies(run("ping 192.168.1.5 1")) == 1         # the local network doesn't need the gateway


def test_ping_after_moving_into_another_network_has_no_route(pinger):
    run, hardware, _, _ = pinger
    eth0(hardware).ip_address = "192.168.5.5"
    assert "ping: Network unreachable: No route to 192.168.1.5" in run("ping 192.168.1.5")


# --- route ---

def test_route_to_a_local_host_is_direct(pinger):
    run, _, _, _ = pinger
    assert "files.test [192.168.1.5] dev eth0 (direct)" in run("route files.test")


def test_route_to_a_remote_host_goes_via_the_gateway(pinger):
    run, _, _, _ = pinger
    assert "172.16.4.10 [172.16.4.10] via 192.168.1.10 dev eth0" in run("route 172.16.4.10")


def test_route_shows_the_way_even_to_a_host_that_is_offline(pinger):
    run, _, hosts, _ = pinger
    hosts.get_host("files.test").online = False
    assert "dev eth0 (direct)" in run("route files.test")


def test_route_to_the_own_address_and_loopback_is_local(pinger):
    run, hardware, _, _ = pinger
    assert "dev eth0 (local)" in run(f"route {eth0(hardware).ip_address}")
    assert "dev lo (local)" in run("route 127.0.0.1")


def test_route_by_name_needs_netd_but_by_ip_does_not(pinger):
    run, _, _, kill_netd = pinger
    kill_netd()
    assert "route: cannot resolve 'files.test': netd is not running" in run("route files.test")
    assert "(direct)" in run("route 192.168.1.5")


def test_route_errors_carry_the_route_prefix(pinger):
    run, hardware, _, _ = pinger
    assert "route: unknown host 'nowhere.test'" in run("route nowhere.test")
    eth0(hardware).enabled = False
    assert "route: Network unreachable: No route to 192.168.1.5" in run("route 192.168.1.5")


def test_route_with_too_many_arguments_shows_its_usage(pinger):
    run, _, _, _ = pinger
    assert "Usage: route [hostname_or_ip]" in run("route a b")


def table_rows(out):
    return [line.split() for line in out.splitlines()[2:] if line.strip()]


def test_route_without_arguments_shows_the_routing_table(pinger):
    run, _, _, _ = pinger
    assert table_rows(run("route")) == [["192.168.1.0/24", "-", "eth0", "UP"],
                                         ["default", "192.168.1.10", "eth0", "UP"]]


def test_route_table_marks_a_down_interface_and_an_unreachable_gateway(pinger):
    run, hardware, _, _ = pinger
    eth0(hardware).enabled = False
    assert table_rows(run("route")) == [["192.168.1.0/24", "-", "eth0", "DOWN"],
                                         ["default", "192.168.1.10", "-", "unreachable"]]


# --- set-gw / set-mask ---

def test_set_gw_changes_the_gateway_ping_goes_via(pinger):
    run, _, hosts, _ = pinger
    hosts.add_host("gw2", "192.168.1.1", latency_ms=5.0)
    assert "Default gateway set to 192.168.1.1." in run("set-gw 192.168.1.1")
    assert "via eth0, gateway [192.168.1.1]" in run("ping 172.16.4.10 1")


@pytest.mark.parametrize("line,error", [
    ("set-gw 300.1.1.1", "Invalid IP address: 300.1.1.1"),
    ("set-gw 10.9.9.1", "Gateway 10.9.9.1 is not in any local network"),
])
def test_set_gw_refuses_a_bad_gateway(pinger, line, error):
    run, _, _, _ = pinger
    out = run(line)
    assert error in out and "Default gateway set" not in out


@pytest.mark.parametrize("line", ["set-gw", "set-gw 1.1.1.1 2.2.2.2", "set-mask eth0", "set-mask eth0 24 x"])
def test_set_commands_with_the_wrong_arguments_show_their_usage(pinger, line):
    run, _, _, _ = pinger
    assert "Usage: " + line.split()[0] in run(line)


def test_set_mask_changes_what_is_local(pinger):
    run, hardware, _, _ = pinger
    out = run("set-mask eth0 28")
    assert "Interface 'eth0' netmask set to /28 (192.168.1.0/28)." in out
    assert "Warning" not in out                                     # the gateway .10 is still inside
    assert eth0(hardware).netmask_length == 28
    assert "via 192.168.1.10" in run("route server.local")          # .23 is outside /28 now


def test_set_mask_warns_when_the_gateway_falls_outside(pinger):
    run, _, _, _ = pinger
    out = run("set-mask eth0 29")
    assert "Warning: gateway 192.168.1.10 is no longer in any local network" in out
    assert "No route to 172.16.4.10" in run("ping 172.16.4.10 1")


@pytest.mark.parametrize("line", ["set-mask eth0 33", "set-mask eth0 abc"])
def test_set_mask_refuses_a_bad_prefix_length(pinger, line):
    run, hardware, _, _ = pinger
    assert "Invalid configuration" in run(line)
    assert eth0(hardware).netmask_length == 24


def test_set_commands_need_netd(pinger):
    run, hardware, _, kill_netd = pinger
    kill_netd()
    assert "netd is not running" in run("set-gw 192.168.1.1")
    assert "netd is not running" in run("set-mask eth0 16")
    assert eth0(hardware).netmask_length == 24


# --- traceroute ---

def hop_lines(out):
    return [line.rstrip() for line in out.splitlines() if line[:3].strip().isdigit()]


def hop_times(line):
    return [int(t) for t in line.split("ms")[0:-1] for t in [t.split()[-1]]]


def test_traceroute_to_a_remote_host_lists_the_gateway_then_the_target(pinger):
    run, hardware, hosts, _ = pinger
    out = run("traceroute 172.16.4.10")
    assert "Tracing route to 172.16.4.10 [172.16.4.10] via eth0, gateway [192.168.1.10]:" in out
    first, second = hop_lines(out)
    assert first.endswith("gateway [192.168.1.10]") and second.endswith("mainframe.corp [172.16.4.10]")
    gateway_rtt = eth0(hardware).latency_ms + hosts.get_host("gateway").latency_ms
    target_rtt = gateway_rtt + hosts.get_host("mainframe.corp").latency_ms
    assert all(int(gateway_rtt * 0.8) <= t <= round(gateway_rtt * 1.2) for t in hop_times(first))
    assert all(int(target_rtt * 0.8) <= t <= round(target_rtt * 1.2) for t in hop_times(second))
    assert out.rstrip().endswith("Trace complete.")


def test_traceroute_to_a_local_host_is_a_single_hop(pinger):
    run, _, _, _ = pinger
    out = run("traceroute files.test")
    assert "via eth0:" in out and "gateway" not in out
    assert [line.split("  ")[-1] for line in hop_lines(out)] == ["files.test [192.168.1.5]"]


def test_traceroute_shows_where_the_way_breaks_off(pinger):
    run, _, hosts, _ = pinger
    hosts.get_host("mainframe.corp").online = False
    first, second = hop_lines(run("traceroute mainframe.corp"))
    assert first.endswith("gateway [192.168.1.10]")
    assert second.endswith("Request timed out.") and second.count("*") == 3


def test_behind_an_offline_gateway_nothing_answers(pinger):
    run, _, hosts, _ = pinger
    hosts.get_host("gateway").online = False
    lines = hop_lines(run("traceroute 172.16.4.10"))
    assert len(lines) == 2 and all(line.endswith("Request timed out.") for line in lines)


def test_traceroute_loses_probes_by_the_interfaces_packet_loss(pinger):
    run, hardware, _, _ = pinger
    eth0(hardware).packet_loss_percentage = 100.0
    assert all(line.count("*") == 3 for line in hop_lines(run("traceroute mainframe.corp")))


def test_traceroute_to_the_own_address_answers_at_once(pinger):
    run, hardware, _, _ = pinger
    (line,) = hop_lines(run(f"traceroute {eth0(hardware).ip_address}"))
    assert hop_times(line) == [1, 1, 1]                          # under a millisecond, shown as 1 ms


@pytest.mark.parametrize("line,error", [
    ("traceroute", "Usage: traceroute <hostname_or_ip>"),
    ("traceroute a b", "Usage: traceroute <hostname_or_ip>"),
    ("traceroute nowhere.test", "traceroute: unknown host 'nowhere.test'"),
])
def test_traceroute_refusals(pinger, line, error):
    run, _, _, _ = pinger
    assert error in run(line)


def test_traceroute_without_a_route(pinger):
    run, hardware, _, _ = pinger
    eth0(hardware).enabled = False
    out = run("traceroute 172.16.4.10")
    assert "traceroute: Network unreachable: No route to 172.16.4.10" in out and not hop_lines(out)


def test_traceroute_by_name_needs_netd_but_by_ip_does_not(pinger):
    run, _, _, kill_netd = pinger
    kill_netd()
    assert "traceroute: cannot resolve 'files.test': netd is not running" in run("traceroute files.test")
    assert len(hop_lines(run("traceroute 172.16.4.10"))) == 2


# --- host-add / host-del ---

HOST_EDITS = ["host-add pc.local 192.168.1.50", "host-del server.local"]


def host_names(hosts):
    return [entry.name for entry in hosts.list_hosts()]


def test_host_add_adds_a_host_that_can_be_listed_and_used_by_name(pinger):
    run, _, hosts, _ = pinger
    assert "Host 'pc.local' added with IP 192.168.1.50." in run("host-add pc.local 192.168.1.50")
    assert hosts.get_host("pc.local").ip == "192.168.1.50"
    assert "pc.local" in run("hosts")
    assert "pc.local [192.168.1.50] dev eth0 (direct)" in run("route pc.local")


@pytest.mark.parametrize("ip,expected_range", [
    ("192.168.1.50", LOCAL_LATENCY_MS),
    ("172.16.9.9", REMOTE_LATENCY_MS),
])
def test_host_add_simulates_a_latency_by_how_far_away_the_host_is(pinger, ip, expected_range):
    run, _, hosts, _ = pinger
    run(f"host-add new.test {ip}")
    low, high = expected_range
    assert low <= hosts.get_host("new.test").latency_ms <= high


@pytest.mark.parametrize("line,error", [
    ("host-add server.local 192.168.1.50", "Error adding host: Host 'server.local' already exists."),
    ("host-add pc.local 999.1.1.1", "Error adding host: Invalid IP address '999.1.1.1'."),
    ("host-add pc.local nonsense", "Error adding host: Invalid IP address 'nonsense'."),
])
def test_host_add_rejects_bad_input_and_changes_nothing(pinger, line, error):
    run, _, hosts, _ = pinger
    before = hosts.list_hosts()
    out = run(line)
    assert error in out and "added" not in out
    assert hosts.list_hosts() == before


def test_host_del_removes_a_host(pinger):
    run, _, hosts, _ = pinger
    assert "Host 'server.local' removed." in run("host-del server.local")
    assert "server.local" not in host_names(hosts)
    assert "route: unknown host 'server.local'" in run("route server.local")


def test_host_del_reports_an_unknown_host(pinger):
    run, _, hosts, _ = pinger
    before = hosts.list_hosts()
    out = run("host-del nowhere.test")
    assert "Error removing host: Host 'nowhere.test' not found." in out and "removed" not in out
    assert hosts.list_hosts() == before


def test_host_del_refuses_the_default_gateway(pinger):
    run, _, hosts, _ = pinger
    assert "Cannot remove host 'gateway'" in run("host-del gateway")
    assert "gateway" in host_names(hosts)


def test_host_del_protects_whichever_host_is_the_gateway_now(pinger):
    run, _, hosts, _ = pinger
    run(f"set-gw {hosts.get_host('server.local').ip}")
    assert "Cannot remove host 'server.local'" in run("host-del server.local")
    assert "Host 'gateway' removed." in run("host-del gateway")
    assert "server.local" in host_names(hosts) and "gateway" not in host_names(hosts)


@pytest.mark.parametrize("line,usage", [
    ("host-add", "Usage: host-add"),
    ("host-add pc.local", "Usage: host-add"),
    ("host-add pc.local 192.168.1.50 10 extra", "Usage: host-add"),
    ("host-del", "Usage: host-del"),
    ("host-del server.local extra", "Usage: host-del"),
])
def test_host_commands_with_the_wrong_arguments_show_their_usage(pinger, line, usage):
    run, _, hosts, _ = pinger
    before = hosts.list_hosts()
    assert usage in run(line)
    assert hosts.list_hosts() == before


@pytest.mark.parametrize("line", HOST_EDITS)
def test_host_commands_need_a_running_netd(pinger, line):
    run, _, hosts, kill_netd = pinger
    kill_netd()
    before = hosts.list_hosts()
    assert "netd is not running" in run(line)
    assert hosts.list_hosts() == before


@pytest.mark.parametrize("line", HOST_EDITS)
def test_host_commands_without_a_netd_at_all(line):
    from horus.network.hosts import HostTable
    buffer = ScreenBuffer(80, 20)
    hosts = HostTable()
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, hardware=HardwareSpec(), host_table=hosts)
    before = hosts.list_hosts()
    Kernel(registry=netman_commands, bus=EventBus()).execute(line, ctx)
    assert "netd is not running" in full_text(buffer)
    assert hosts.list_hosts() == before


# --- services of a host ---

@pytest.mark.parametrize("target", ["server.local", "192.168.1.23"])
def test_hosts_with_a_name_or_ip_lists_that_hosts_services(pinger, target):
    run, _, _, _ = pinger
    out = run(f"hosts {target}")
    assert "server.local [192.168.1.23]  online" in out
    rows = [line.split() for line in out.splitlines() if line.startswith("tcp")]
    assert rows == [["tcp", "22", "ssh"], ["tcp", "80", "http"]]
    assert "mainframe.corp" not in out


def test_hosts_says_when_a_host_offers_no_services(pinger):
    run, _, _, _ = pinger
    assert "No services." in run("hosts files.test")


@pytest.mark.parametrize("line,message", [
    ("hosts nowhere.test", "hosts: unknown host 'nowhere.test'"),
    ("hosts 10.9.9.9", "hosts: unknown host '10.9.9.9'"),
    ("hosts a b", "Usage: hosts [name_or_ip]"),
])
def test_hosts_refusals(pinger, line, message):
    run, _, _, _ = pinger
    assert message in run(line)


@pytest.mark.parametrize("protocol,port", [("icmp", 22), ("tcp", -1), ("tcp", 65536)])
def test_a_service_needs_a_known_protocol_and_a_valid_port(protocol, port):
    from horus.network.hosts import Service
    with pytest.raises(ValueError):
        Service(protocol, port, "x")


def test_a_host_offers_each_port_only_once_per_protocol():
    from horus.network.hosts import HostEntry, Service
    HostEntry("a", "10.0.0.1", services=(Service("tcp", 53, "dns"), Service("udp", 53, "dns")))
    with pytest.raises(ValueError):
        HostEntry("a", "10.0.0.1", services=(Service("tcp", 80, "http"), Service("tcp", 80, "web")))


# --- scan ---

def port_rows(out):
    return [line.split() for line in out.splitlines() if "/tcp" in line or "/udp" in line]


@pytest.mark.parametrize("target", ["server.local", "192.168.1.23"])
def test_scan_lists_the_open_ports_of_a_host(pinger, target):
    run, _, _, _ = pinger
    out = run(f"scan {target}")
    assert f"Scanning {target} [192.168.1.23]..." in out
    assert port_rows(out) == [["22/tcp", "open", "ssh"], ["80/tcp", "open", "http"]]
    assert "Scan complete." in out


def test_scan_reaches_a_host_behind_the_gateway(pinger):
    run, _, _, _ = pinger
    assert port_rows(run("scan mainframe.corp")) == [["23/tcp", "open", "telnet"], ["443/tcp", "open", "https"]]


@pytest.mark.parametrize("target", ["files.test", "127.0.0.1"])
def test_scan_says_when_there_are_no_open_ports(pinger, target):
    run, _, _, _ = pinger
    out = run(f"scan {target}")
    assert "No open ports found." in out and not port_rows(out)


@pytest.mark.parametrize("target", ["server.local", "192.168.1.200"])
def test_scan_of_a_host_that_does_not_answer(pinger, target):
    run, _, hosts, _ = pinger
    hosts.get_host("server.local").online = False
    out = run(f"scan {target}")
    assert f"scan: host '{target}' does not respond" in out and not port_rows(out)


@pytest.mark.parametrize("line,message", [
    ("scan", "Usage: scan <name_or_ip>"),
    ("scan a b", "Usage: scan <name_or_ip>"),
    ("scan nowhere.test", "scan: unknown host 'nowhere.test'"),
])
def test_scan_refusals(pinger, line, message):
    run, _, _, _ = pinger
    assert run(line).count(message) == 1


def test_scan_without_a_route(pinger):
    run, hardware, _, _ = pinger
    eth0(hardware).enabled = False
    out = run("scan 172.16.4.10")
    assert "scan: Network unreachable: No route to 172.16.4.10" in out and not port_rows(out)


def test_scan_needs_netd(pinger):
    run, _, _, kill_netd = pinger
    kill_netd()
    assert "netd is not running" in run("scan 192.168.1.23")


# --- nslookup and the DNS server ---

def test_nslookup_resolves_a_name_and_names_the_server(pinger):
    run, _, _, _ = pinger
    out = run("nslookup files.test")
    assert "Server:  gateway [192.168.1.10]" in out and "files.test has address 192.168.1.5" in out


def test_nslookup_resolves_an_address_back_to_its_name(pinger):
    run, _, _, _ = pinger
    assert "192.168.1.5 has name files.test" in run("nslookup 192.168.1.5")


@pytest.mark.parametrize("target", ["nowhere.test", "10.9.9.9"])
def test_nslookup_of_something_unknown_is_an_error(pinger, target):
    run, _, _, _ = pinger
    out = run(f"nslookup {target}")
    assert f"nslookup: unknown host '{target}'" in out and "Server:" not in out


def test_nslookup_needs_netd_and_one_argument(pinger):
    run, _, _, kill_netd = pinger
    assert "Usage: nslookup <hostname_or_ip>" in run("nslookup")
    kill_netd()
    assert "netd is not running" in run("nslookup files.test")
    assert "netd is not running" in run("nslookup 192.168.1.5")


def test_without_a_reachable_dns_server_names_fail_but_addresses_still_work(pinger):
    run, _, hosts, _ = pinger
    hosts.get_host("gateway").online = False
    assert "nslookup: DNS server 192.168.1.10 is not reachable" in run("nslookup files.test")
    assert "nslookup: DNS server 192.168.1.10 is not reachable" in run("nslookup 192.168.1.5")
    assert "ping: cannot resolve 'files.test': DNS server 192.168.1.10 is not reachable" in run("ping files.test")
    assert "traceroute: cannot resolve 'files.test': DNS server" in run("traceroute files.test")
    assert replies(run("ping 192.168.1.5 1")) == 1


def test_set_dns_takes_a_host_name_or_an_address(pinger):
    run, _, _, _ = pinger
    assert "DNS server set to 192.168.1.5." in run("set-dns files.test")
    assert "Server:  files.test [192.168.1.5]" in run("nslookup files.test")
    assert "DNS server set to 192.168.1.23." in run("set-dns 192.168.1.23")
    assert "Server:  server.local [192.168.1.23]" in run("nslookup files.test")


def test_a_dns_server_that_goes_offline_takes_name_resolution_with_it(pinger):
    run, _, hosts, _ = pinger
    run("set-dns files.test")
    hosts.get_host("files.test").online = False
    assert "cannot resolve 'server.local': DNS server 192.168.1.5 is not reachable" in run("ping server.local")
    assert replies(run("ping 192.168.1.10 1")) == 1


@pytest.mark.parametrize("line,message", [
    ("set-dns", "Usage: set-dns <host_or_ip>"),
    ("set-dns nowhere.test", "Unknown host or invalid IP address: nowhere.test"),
    ("set-dns 300.1.1.1", "Unknown host or invalid IP address: 300.1.1.1"),
])
def test_set_dns_refuses_bad_input_and_changes_nothing(pinger, line, message):
    run, _, _, _ = pinger
    assert message in run(line)
    assert "Server:  gateway [192.168.1.10]" in run("nslookup files.test")


def test_set_dns_needs_netd(pinger):
    run, _, _, kill_netd = pinger
    kill_netd()
    assert "netd is not running" in run("set-dns 192.168.1.23")


# --- scan and the firewall ---

def shield(hosts, *rules, policy="allow", name="server.local"):
    """Puts a firewall with `rules`, given as (action, port[, source]), in front of a host."""
    from horus.network.hosts import Firewall, FirewallRule
    hosts.get_host(name).firewall = Firewall(
        rules=tuple(FirewallRule("tcp", port, action, *source) for action, port, *source in rules), policy=policy)


def test_scan_shows_a_port_a_rule_drops_as_filtered_without_naming_the_service(pinger):
    run, _, hosts, _ = pinger
    shield(hosts, ("deny", 22))
    out = run("scan server.local")
    assert port_rows(out) == [["22/tcp", "filtered", "unknown"], ["80/tcp", "open", "http"]]
    assert "All other ports" not in out and "Scan complete." in out


def test_scan_looks_the_same_on_a_dropped_port_with_and_without_a_service(pinger):
    run, _, hosts, _ = pinger
    shield(hosts, ("deny", 22), ("deny", 25))
    assert port_rows(run("scan server.local"))[:2] == [["22/tcp", "filtered", "unknown"],
                                                       ["25/tcp", "filtered", "unknown"]]


def test_scan_sums_up_what_a_deny_policy_drops(pinger):
    run, _, hosts, _ = pinger
    shield(hosts, ("allow", 80), policy="deny")
    out = run("scan server.local")
    assert port_rows(out) == [["80/tcp", "open", "http"]]           # ssh is not given away
    assert "All other ports are filtered." in out


def test_scan_of_a_host_that_drops_everything(pinger):
    run, _, hosts, _ = pinger
    shield(hosts, policy="deny")
    out = run("scan server.local")
    assert "All ports are filtered." in out and not port_rows(out)


@pytest.mark.parametrize("rules,policy", [((("reject", 22), ("reject", 80)), "allow"), ((), "reject")])
def test_scan_does_not_list_rejected_ports(pinger, rules, policy):
    run, _, hosts, _ = pinger
    shield(hosts, *rules, policy=policy)
    out = run("scan server.local")
    assert "No open ports found." in out and not port_rows(out)


def test_scan_applies_rules_for_the_address_it_comes_from(pinger):
    run, hardware, hosts, _ = pinger
    shield(hosts, ("allow", 22, eth0(hardware).ip_address), policy="deny")
    assert port_rows(run("scan server.local")) == [["22/tcp", "open", "ssh"]]
    eth0(hardware).ip_address = "192.168.1.3"
    assert "All ports are filtered." in run("scan server.local")


def test_a_filtered_port_takes_a_timeout_longer_to_show(pinger, monkeypatch):
    from horus.apps.netman import commands
    run, _, hosts, _ = pinger
    delays = []
    monkeypatch.setattr(commands, "run_timed", lambda ctx, steps, finish=None: delays.extend(d for d, _ in steps))
    run("scan server.local")
    open_22, open_80 = delays
    delays.clear()
    shield(hosts, ("deny", 22))
    run("scan server.local")
    assert delays == [pytest.approx(open_22 + commands.SCAN_TIMEOUT_S), pytest.approx(open_80)]


# --- fw ---

def fw_rules(hosts, name="server.local"):
    """A host's rules as (protocol, port, action, source)."""
    firewall = hosts.get_host(name).firewall
    return [(r.protocol, r.port, r.action, r.source) for r in firewall.rules] if firewall is not None else []


@pytest.mark.parametrize("target", ["server.local", "192.168.1.23"])
def test_fw_lists_the_rules_with_numbers_and_the_policy(pinger, target):
    run, _, _, _ = pinger
    out = run(f"fw {target}")
    assert "Firewall rules for server.local [192.168.1.23]:" in out
    assert "1. TCP port 22 from any: ALLOW" in out and "Default policy: ALLOW" in out


def test_fw_of_a_host_without_a_firewall(pinger):
    run, _, hosts, _ = pinger
    assert "No firewall rules for gateway [192.168.1.10], default policy: ALLOW" in run("fw gateway")
    assert hosts.get_host("gateway").firewall is None             # looking changes nothing


def test_fw_shows_a_firewall_without_netd_and_without_dns(pinger):
    run, _, hosts, kill_netd = pinger
    hosts.get_host("gateway").online = False                      # the DNS server
    assert "Default policy" in run("fw server.local")
    kill_netd()
    assert "Default policy" in run("fw server.local")


def test_fw_adds_rules_for_tcp_and_udp_with_and_without_a_source(pinger):
    run, _, hosts, _ = pinger
    assert "Rule 1 added to gateway" in run("fw gateway deny 80")
    run("fw gateway reject 53/udp")
    run("fw gateway allow 443/tcp 192.168.1.2")
    assert fw_rules(hosts, "gateway") == [("tcp", 80, "deny", None), ("udp", 53, "reject", None),
                                          ("tcp", 443, "allow", "192.168.1.2")]
    assert "3. TCP port 443 from 192.168.1.2: ALLOW" in run("fw gateway")


def test_the_first_rule_on_a_host_does_not_lock_everything_else(pinger):
    run, _, hosts, _ = pinger
    run("fw gateway allow 80")
    assert hosts.get_host("gateway").firewall.policy == "allow"
    assert port_rows(run("scan gateway")) == [["80/tcp", "open", "http"], ["443/tcp", "open", "https"]]


def test_a_rule_added_with_fw_is_what_scan_sees(pinger):
    run, _, _, _ = pinger
    run("fw server.local deny 80")
    assert ["80/tcp", "filtered", "unknown"] in port_rows(run("scan server.local"))


@pytest.mark.parametrize("line", ["fw server.local deny 22", "fw server.local deny 22 192.168.1.2"])
def test_fw_warns_about_a_rule_that_can_never_apply(pinger, line):
    run, _, hosts, _ = pinger
    out = run(line)
    assert "Rule 2 added" in out and "Warning: rule 1 already decides this" in out
    assert len(fw_rules(hosts)) == 2


def test_fw_does_not_warn_about_a_wider_rule_after_a_narrow_one(pinger):
    run, _, _, _ = pinger
    run("fw gateway allow 80 192.168.1.2")
    assert "Warning" not in run("fw gateway deny 80")


def test_fw_removes_a_rule_by_its_number(pinger):
    run, _, hosts, _ = pinger
    run("fw server.local deny 80")
    assert "Rule 1 removed from server.local." in run("fw server.local del 1")
    assert fw_rules(hosts) == [("tcp", 80, "deny", None)]


def test_fw_sets_the_policy(pinger):
    run, _, hosts, _ = pinger
    assert "Default policy of server.local set to DENY" in run("fw server.local policy deny")
    assert hosts.get_host("server.local").firewall.policy == "deny"
    assert fw_rules(hosts) == [("tcp", 22, "allow", None)]        # the rules stay


@pytest.mark.parametrize("line,message", [
    ("fw nowhere.test", "fw: unknown host 'nowhere.test'"),
    ("fw server.local deny http", "fw: invalid port: http"),
    ("fw server.local deny -1", "fw: invalid port: -1"),
    ("fw server.local deny 70000", "fw: port 70000 out of range"),
    ("fw server.local deny 80/icmp", "fw: unknown protocol 'icmp'"),
    ("fw server.local deny 80 somewhere", "fw: invalid source address: somewhere"),
    ("fw server.local del 0", "fw: no rule number 0"),
    ("fw server.local del 2", "fw: no rule number 2"),
    ("fw server.local del x", "fw: no rule number x"),
    ("fw gateway del 1", "fw: no rule number 1"),
    ("fw server.local policy open", "fw: unknown policy 'open'"),
    ("fw", "Usage: fw <host>"),
    ("fw server.local deny", "Usage: fw <host>"),
    ("fw server.local drop 80", "Usage: fw <host>"),
])
def test_fw_refuses_bad_input_and_changes_nothing(pinger, line, message):
    run, _, hosts, _ = pinger
    before = {h.name: h.firewall for h in hosts.list_hosts()}
    out = run(line)
    assert message in out and "internal error" not in out
    assert {h.name: h.firewall for h in hosts.list_hosts()} == before


def test_fw_needs_netd_to_change_something(pinger):
    run, _, hosts, kill_netd = pinger
    kill_netd()
    assert "netd is not running" in run("fw server.local deny 80")
    assert fw_rules(hosts) == [("tcp", 22, "allow", None)]
