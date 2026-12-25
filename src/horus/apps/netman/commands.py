import argparse
import ipaddress
import random
from dataclasses import dataclass

from horus.apps.netman.command_help import argument, command_with_help
from horus.apps.netman.remote_profiles import profile_for, unix_commands
from horus.apps.netman.remote_shell import RemoteShellWindow
from horus.apps.window_manager import show_window
from horus.filesystem.disk_usage import free_kb
from horus.filesystem.node import NodeType
from horus.filesystem.permissions import AccessDeniedError
from horus.kernel.registry import Registry
from horus.network.address import is_valid_ip
from horus.network.hosts import FIREWALL_DIRECTIONS, FirewallRule, HostError
from horus.network.listener import ANY_ADDRESS
from horus.network.netd import NetdError, NetdNoRouteError, NetdNotRunningError
from horus.network.network_view import (
    connection_lines,
    host_lines,
    host_services_lines,
    port_lines,
    route_table_lines,
)
from horus.network.topology import subnet_of
from horus.session.auth import verify_password
from horus.session.user import UserRole
from horus.shell.jobs import run_timed

netman_commands = Registry()

PING_DEFAULT_COUNT = 4
PING_MAX_COUNT = 20
PING_INTERVAL_S = 0.5   # pause between two packets
PING_TIMEOUT_S = 2.0    # how long a lost packet is waited for
TRACEROUTE_PROBES = 3   # probes per hop, each shown with its own time
SCAN_PER_PORT_S = 0.002   # time spent on every port that is probed
SCAN_TIMEOUT_S = 1.0      # how long a probe of a filtered port is waited for
CONNECT_TIMEOUT_S = 2.0   # ... and a connection to one
LOCAL_LATENCY_MS = (1, 10)      # simulated latency of a new host in a local network
REMOTE_LATENCY_MS = (30, 150)   # ... and of one behind the gateway
TRANSFER_MIN_S = 1.0
TRANSFER_STEPS = 10

@command_with_help("status", "Show the network interfaces", target=netman_commands)
def status(ctx, argv):
    for iface in ctx.hardware.motherboard.network_interfaces:
        ctx.write_line(f"{iface.name}  {iface.ip_address}  {'UP' if iface.enabled else 'DOWN'}")

@command_with_help("iface", "Show the network interface details", target=netman_commands, arguments=[argument("interface", "name of the interface, e.g. eth0")])
def iface(ctx, argv):
    if len(argv) < 1:
        ctx.write_line("Usage: iface <interface_name>")
        return

    iface_name = argv[0]
    iface = next((i for i in ctx.hardware.motherboard.network_interfaces if i.name == iface_name), None)

    if iface is None:
        ctx.write_line(f"Interface '{iface_name}' not found.")
        return
        
    ctx.write_line(f"Interface   | {iface.name}")
    ctx.write_line(f"IP Address  | {iface.ip_address}")
    ctx.write_line(f"MAC Address | {iface.mac_address}")
    ctx.write_line(f"Link Speed  | {iface.link_speed_down_mbps}/{iface.link_speed_up_mbps} Mbps (down/up)")
    ctx.write_line(f"Latency     | {iface.latency_ms} ms")
    ctx.write_line(f"Packet Loss | {iface.packet_loss_percentage} %")
    ctx.write_line(f"Status      | {'UP' if iface.enabled else 'DOWN'}")
    
    if ctx.port_table is None:
        return
    bound = [listener for listener in ctx.port_table.list()
             if listener.address in (iface.ip_address, ANY_ADDRESS)]
    ctx.write_line("-" * 40)
    ctx.write_line("Ports" if bound else "Ports: none")
    ctx.write_line(f"{'Proto':<6} {'Port':<8} {'State':<8} {'Service'}")
    for listener in bound:
        ctx.write_line(f" {listener.protocol:<6} {listener.port:<7} {_port_state(listener, iface, ctx.netd):<9} {listener.service}")

@command_with_help("up", "Bring up the specified network interface", target=netman_commands, arguments=[argument("interface", "name of the interface, e.g. eth0")])
def up(ctx, argv):
    if len(argv) < 1:
        ctx.write_line("Usage: up <interface_name>")
        return
    iface = _configure(ctx, lambda netd: netd.set_enabled(argv[0], True))
    if iface is not None:
        ctx.write_line(f"Interface '{iface.name}' is now UP.")

@command_with_help("down", "Bring down the specified network interface", target=netman_commands, arguments=[argument("interface", "name of the interface, e.g. eth0")])
def down(ctx, argv):
    if len(argv) < 1:
        ctx.write_line("Usage: down <interface_name>")
        return
    iface = _configure(ctx, lambda netd: netd.set_enabled(argv[0], False))
    if iface is not None:
        ctx.write_line(f"Interface '{iface.name}' is now DOWN.")

@command_with_help("set-ip", "Set the IP address of the specified network interface", target=netman_commands, arguments=[argument("interface", "name of the interface, e.g. eth0"), argument("ip_address", "its new address")])
def set_ip(ctx, argv):
    if len(argv) < 2:
        ctx.write_line("Usage: set-ip <interface_name> <ip_address>")
        return
    iface = _configure(ctx, lambda netd: netd.set_ip(argv[0], argv[1]))
    if iface is not None:
        ctx.write_line(f"Interface '{iface.name}' IP address set to {iface.ip_address}.")
        
@command_with_help("set-gw", "Set the default gateway for outgoing connections", target=netman_commands, arguments=[argument("gateway_ip", "address of the gateway, in a local network")])
def set_gw(ctx, argv):
    if len(argv) != 1:
        ctx.write_line("Usage: set-gw <gateway_ip>")
        return
    gateway = _configure(ctx, lambda netd: netd.set_gateway(argv[0]))
    if gateway is not None:
        ctx.write_line(f"Default gateway set to {gateway}.")

@command_with_help("set-mask", "Set the netmask (prefix length) of the specified network interface", target=netman_commands, arguments=[argument("interface", "name of the interface, e.g. eth0"), argument("prefix_length", "0 to 32, e.g. 24")])
def set_mask(ctx, argv):
    if len(argv) != 2:
        ctx.write_line("Usage: set-mask <interface_name> <prefix_length>")
        return
    iface = _configure(ctx, lambda netd: netd.set_netmask(argv[0], argv[1]))
    if iface is None:
        return
    ctx.write_line(f"Interface '{iface.name}' netmask set to /{iface.netmask_length} ({iface.network}).")
    gateway = ctx.netd.gateway
    if gateway is not None and not _reachable(ctx, gateway):
        ctx.write_line(f"Warning: gateway {gateway} is no longer in any local network -- "
                       "everything outside is unreachable.")
        
@command_with_help("set-dns", "Set the DNS server for hostname resolution", target=netman_commands, arguments=[argument("host_or_ip", "name or IP address of the DNS server")])
def set_dns(ctx, argv):
    if len(argv) != 1:
        ctx.write_line("Usage: set-dns <host_or_ip>")
        return
    dns_server = _configure(ctx, lambda netd: netd.set_dns_server(argv[0]))
    if dns_server is not None:
        ctx.write_line(f"DNS server set to {dns_server}.")

@command_with_help("speed", "Set the speed of the specified network interface", target=netman_commands, arguments=[argument("interface", "name of the interface, e.g. eth0"), argument("down_mbps", "download speed in Mbit/s"), argument("up_mbps", "upload speed in Mbit/s")])
def speed(ctx, argv):
    if len(argv) < 3:
        ctx.write_line("Usage: speed <interface_name> <down_mbps> <up_mbps>")
        return
    try:
        down_mbps, up_mbps = int(argv[1]), int(argv[2])
    except ValueError:
        ctx.write_line("Usage: speed <interface_name> <down_mbps> <up_mbps>")
        return
    iface = _configure(ctx, lambda netd: netd.set_speed(argv[0], down_mbps, up_mbps))
    if iface is not None:
        ctx.write_line(f"Interface '{iface.name}' speed set to {down_mbps}/{up_mbps} Mbps (down/up).")

@command_with_help("ports", "List the open ports and their processes, with -a also the connections",
                   target=netman_commands, arguments=[argument("-a", "also list the connections", action="store_true")])
def ports(ctx, argv):
    if argv not in ([], ["-a"]):
        ctx.write_line("Usage: ports [-a]")
        return
    lines = port_lines(ctx.port_table)
    if argv:
        lines += [""] + connection_lines(ctx.port_table)
    for line in lines:
        ctx.write_line(line)

@command_with_help("hosts", "List the known hosts, or the services of one", target=netman_commands, arguments=[argument("name_or_ip", "show the services of this host", nargs="?")])
def hosts(ctx, argv):
    if len(argv) > 1:
        ctx.write_line("Usage: hosts [name_or_ip]")
        return
    if not argv:
        for line in host_lines(ctx.host_table):
            ctx.write_line(line)
        return
    target = argv[0]
    entries = ctx.host_table.list_hosts() if ctx.host_table is not None else []
    host = next((entry for entry in entries if target in (entry.name, entry.ip)), None)
    if host is None:
        ctx.write_line(f"hosts: unknown host '{target}'")
        return
    for line in host_services_lines(host):
        ctx.write_line(line)

@command_with_help("ping", "Ping a host to check its reachability", target=netman_commands, arguments=[argument("hostname_or_ip", "name or IP address of the host"), argument("count", "number of packets (default 4, at most 20)", nargs="?")])
def ping(ctx, argv):
    if len(argv) < 1 or len(argv) > 2 or (len(argv) == 2 and not argv[1].isdigit()):
        ctx.write_line("Usage: ping <hostname_or_ip> [count]")
        return
    target = argv[0]
    count = max(0, min(int(argv[1]), PING_MAX_COUNT)) if len(argv) == 2 else PING_DEFAULT_COUNT
    
    if count == 0:
        ctx.write_line("No packets sent.")
        return

    ip_address = _resolve_target(ctx, target)
    if ip_address is None:
        return

    path = _path(ctx, ip_address)
    if path is None:
        return

    via = f"{path.device}, gateway [{path.gateway}]" if path.gateway else path.device
    ctx.write_line(f"Pinging {target} [{ip_address}] via {via} with 32 bytes of data:")
    blocked = _outbound(ctx, "icmp", None, ip_address) != "allow"
    sent = 0
    times = []

    def packets():
        """One step per packet: it shows up after its round trip (a lost one
        after the timeout), the next one is sent PING_INTERVAL later."""
        nonlocal sent
        for i in range(count):
            gap = PING_INTERVAL_S if i > 0 else 0.0
            if blocked or path.latency_ms is None or random.random() * 100 < path.packet_loss_percentage:
                yield gap + PING_TIMEOUT_S, lambda: ctx.write_line("Request timed out.")
            else:
                rtt = max(0.0, path.latency_ms * random.uniform(0.8, 1.2))
                yield gap + rtt / 1000, lambda rtt=rtt: _reply(rtt)
            sent += 1

    def _reply(rtt):
        times.append(rtt)
        ctx.write_line(f"Reply from {ip_address}: bytes=32 time={rtt:.0f}ms TTL=64")

    def statistics():
        if sent == 0:
            return
        lost = sent - len(times)
        ctx.write_line(f"Ping statistics for {ip_address}:")
        ctx.write_line(f"    Packets: Sent = {sent}, Received = {len(times)}, Lost = {lost} ({lost * 100 // sent}% loss)")
        if times:
            ctx.write_line(f"    Round trip: min = {min(times):.0f}ms, max = {max(times):.0f}ms, "
                           f"avg = {sum(times) / len(times):.0f}ms")

    run_timed(ctx, packets(), finish=statistics)
    
@command_with_help("route", "Show the routing table, or the route to a host", target=netman_commands, arguments=[argument("hostname_or_ip", "show the route to this host", nargs="?")])
def route(ctx, argv):
    if len(argv) > 1:
        ctx.write_line("Usage: route [hostname_or_ip]")
        return
    if not argv:
        _route_table(ctx)
        return

    target = argv[0]
    ip_address = _resolve_target(ctx, target, prog="route")
    if ip_address is None:
        return
    interfaces = ctx.hardware.motherboard.network_interfaces
    own = next((i for i in interfaces if i.enabled and i.ip_address == ip_address), None)
    if own is not None or ip_address.startswith("127."):
        ctx.write_line(f"{target} [{ip_address}] dev {own.name if own is not None else 'lo'} (local)")
        return
    if ctx.netd is None:
        ctx.write_line(f"route: Network unreachable: No route to {ip_address}")
        return
    try:
        path = ctx.netd.route(ip_address)
    except NetdNoRouteError as error:
        ctx.write_line(f"route: {error}")
        return
    subnet = subnet_of(ip_address)
    suffix = f" -- subnet {subnet.name}" if subnet else ""
    if path.via is None:
        ctx.write_line(f"{target} [{ip_address}] dev {path.iface.name} (direct){suffix}")
    else:
        ctx.write_line(f"{target} [{ip_address}] via {path.via} dev {path.iface.name}{suffix}")
        
@command_with_help("traceroute", "Trace the route to a host, hop by hop", target=netman_commands, arguments=[argument("hostname_or_ip", "name or IP address of the host")])
def traceroute(ctx, argv):
    if len(argv) != 1:
        ctx.write_line("Usage: traceroute <hostname_or_ip>")
        return
    target = argv[0]
    ip_address = _resolve_target(ctx, target, prog="traceroute")
    if ip_address is None:
        return
    path = _path(ctx, ip_address, prog="traceroute")
    if path is None:
        return

    via = f"{path.device}, gateway [{path.gateway}]" if path.gateway else path.device
    ctx.write_line(f"Tracing route to {target} [{ip_address}] via {via}:")
    traced = 0

    def hops():
        """One step per hop: TRACEROUTE_PROBES probes, the line shows up
        once all of them are back (a lost one after the timeout). Behind a
        hop that doesn't answer, nothing further does either."""
        nonlocal traced
        for number, hop in enumerate(path.hops, start=1):
            rtt = path.round_trip_to(number)
            probes = []
            for _ in range(TRACEROUTE_PROBES):
                if rtt is None or random.random() * 100 < path.packet_loss_percentage:
                    probes.append(None)
                else:
                    probes.append(max(0.0, rtt * random.uniform(0.8, 1.2)))
            wait = sum(PING_TIMEOUT_S if probe is None else probe / 1000 for probe in probes)
            yield wait, lambda number=number, hop=hop, probes=probes: _hop_line(number, hop, probes)
            traced += 1

    def _hop_line(number, hop, probes):
        times = "".join(f"{'*':>8}" if probe is None else f"{max(1, round(probe)):>5} ms" for probe in probes)
        answered = any(probe is not None for probe in probes)
        where = (f"{hop.name} [{hop.ip}]" if hop.name else hop.ip) if answered else "Request timed out."
        ctx.write_line(f"{number:>3} {times}  {where}")

    def finish():
        if traced == len(path.hops):
            ctx.write_line("Trace complete.")

    run_timed(ctx, hops(), finish=finish)

@command_with_help("host-add", "Add a host entry to the host table", target=netman_commands, arguments=[argument("hostname", "name of the new host"), argument("ip_address", "its address")])
def host_add(ctx, argv):
    if len(argv) != 2:
        ctx.write_line("Usage: host-add <hostname> <ip_address>")
        return
    hostname = argv[0]
    ip_address = argv[1]
    
    if ctx.netd is None or not ctx.netd.is_running():
        ctx.write_line("Error: netd is not running.")
        return

    # an invalid address gets no latency -- add_host rejects it below
    latency_ms = _simulated_latency(ctx, ip_address) if is_valid_ip(ip_address) else 0.0
    try:
        ctx.host_table.add_host(hostname, ip_address, latency_ms)
    except HostError as e:
        ctx.write_line(f"Error adding host: {e}")
        return

    ctx.write_line(f"Host '{hostname}' added with IP {ip_address}.")
    _save(ctx)
        
@command_with_help("host-del", "Remove a host entry from the host table", target=netman_commands, arguments=[argument("hostname", "the host to remove")])
def host_del(ctx, argv):
    if len(argv) != 1:
        ctx.write_line("Usage: host-del <hostname>")
        return
    hostname = argv[0]
    
    if ctx.netd is None or not ctx.netd.is_running():
        ctx.write_line("Error: netd is not running.")
        return

    gateway = ctx.netd.gateway
    
    if gateway is not None:
        host_entry = ctx.host_table.get_host_by_ip(gateway)
        if host_entry is not None and host_entry.name == hostname:
            ctx.write_line(f"Cannot remove host '{hostname}': it is currently set as the default gateway.")
            return

    try:
        ctx.host_table.remove_host(hostname)
    except HostError as e:
        ctx.write_line(f"Error removing host: {e}")
        return
    ctx.write_line(f"Host '{hostname}' removed.")
    _save(ctx)

@command_with_help("scan", "Scan a host for open ports", target=netman_commands, arguments=[argument("name_or_ip", "name or IP address of the host")])
def scan(ctx, argv):
    if len(argv) != 1:
        ctx.write_line("Usage: scan <name_or_ip>")
        return

    if ctx.netd is None or not ctx.netd.is_running():
        ctx.write_line("Error: netd is not running.")
        return

    target = argv[0]
    ip_address = _resolve_target(ctx, target, prog="scan")
    if ip_address is None:
        return
    path = _path(ctx, ip_address, prog="scan")
    if path is None:
        return
    if path.latency_ms is None:
        ctx.write_line(f"scan: host '{target}' does not respond")
        return

    # what a firewall drops without a rule naming the port is only summed up
    rows, policy_filters = _scan_rows(ctx, ip_address, _source_ip(ctx, path, ip_address))
    ctx.write_line(f"Scanning {target} [{ip_address}]...")
    if not rows:
        ctx.write_line("All ports are filtered." if policy_filters else "No open ports found.")
        return
    ctx.write_line(f"{'PORT':<10} {'STATE':<9} SERVICE")
    found = 0

    def ports():
        """One step per listed port: it shows up after a probe and its round
        trip -- a filtered one only once the probe timed out."""
        nonlocal found
        previous = 0
        for protocol, port, state, service in rows:
            delay = (port - previous) * SCAN_PER_PORT_S + path.latency_ms / 1000
            if state == "filtered":
                delay += SCAN_TIMEOUT_S
            previous = port
            line = f"{f'{port}/{protocol}':<10} {state:<9} {service}"
            yield delay, lambda line=line: ctx.write_line(line)
            found += 1

    def finish():
        if found == len(rows):
            if policy_filters:
                ctx.write_line("All other ports are filtered.")
            ctx.write_line("Scan complete.")

    run_timed(ctx, ports(), finish=finish)

def reach_service(ctx, target, port, prog):
    """Everything between this machine and a tcp service: netd, the name, a
    route, the host answering, both firewalls, the port. Returns (host entry,
    its IP address, our address towards it, the service) -- or None after
    saying what is wrong (a filtered port only once the connection timed out)."""
    if ctx.netd is None or not ctx.netd.is_running():
        ctx.write_line("Error: netd is not running.")
        return None
    ip_address = _resolve_target(ctx, target, prog=prog)
    if ip_address is None:
        return None
    path = _path(ctx, ip_address, prog=prog)
    if path is None:
        return None
    if path.latency_ms is None:
        ctx.write_line(f"{prog}: host '{target}' does not respond")
        return None

    entry = ctx.host_table.get_host_by_ip(ip_address)
    source_ip = _source_ip(ctx, path, ip_address)
    state = {"allow": None, "deny": "filtered", "reject": "closed"}[_outbound(ctx, "tcp", port, ip_address)]
    if state is None:  # our own firewall let it out -- now it is up to the host
        state = entry.port_state("tcp", port, source_ip) if entry is not None else "closed"
    if state == "filtered":
        message = f"{prog}: connection to '{target}' port {port} timed out"
        run_timed(ctx, [(CONNECT_TIMEOUT_S, lambda: ctx.write_line(message))])
        return None
    if state == "closed":
        ctx.write_line(f"{prog}: port {port} on '{target}' is closed")
        return None
    return entry, ip_address, source_ip, next(s for s in entry.services if s.protocol == "tcp" and s.port == port)

@command_with_help("connect", "Open a remote shell on a host", target=netman_commands, arguments=[argument("host", "[user@]host to log in to"), argument("port", "its ssh port (default 22)", nargs="?")])
def connect(ctx, argv):
    if len(argv) not in (1, 2):
        ctx.write_line("Usage: connect [user@]<host> [port]")
        return

    user, _, host = argv[0].rpartition("@")
    user = user or ctx.effective_user
    port = argv[1] if len(argv) == 2 else 22

    try:
        port = int(port)
    except ValueError:
        ctx.write_line(f"Invalid port: {port}")
        return

    reached = reach_service(ctx, host, port, prog="connect")
    if reached is None:
        return
    entry, ip_address, source_ip, service = reached
    if service.name != "ssh":
        ctx.write_line(f"connect: port {port} on '{host}' is {service.name}, not ssh")
        return

    def login(password: str) -> None:
        # the same answer for an unknown user, so nobody can probe which accounts exist
        stored = entry.accounts.get(user)
        if stored is None or not verify_password(password, stored):
            ctx.write_line(f"connect: permission denied for {user}@{host}")
            return
        ctx.write_line(f"Connecting to {host} ({ip_address}) on port {port}...")
        show_window(ctx, RemoteShellWindow(ctx, entry, user, port, source_ip, profile_for(entry)))

    ctx.write_line(f"Password for {user}@{host}:")
    ctx.request_input(login, masked=True)

@command_with_help("nslookup", "Resolve a hostname to an IP address or vice versa", target=netman_commands, arguments=[argument("hostname_or_ip", "name or IP address of the host")])
def nslookup(ctx, argv):
    if len(argv) != 1:
        ctx.write_line("Usage: nslookup <hostname_or_ip>")
        return

    if ctx.netd is None or not ctx.netd.is_running():
        ctx.write_line("Error: netd is not running.")
        return

    target = argv[0]
    try:
        answer = ctx.netd.reverse_resolve(target) if is_valid_ip(target) else ctx.netd.resolve(target)
    except NetdError as error:
        ctx.write_line(f"nslookup: {error}")
        return
    if answer is None:
        ctx.write_line(f"nslookup: unknown host '{target}'")
        return

    server = ctx.netd.dns_server
    entry = ctx.netd.dns.get_host_by_ip(server) if server is not None else None
    if server is None:
        server_line = "none (host table)"
    else:
        server_line = f"{entry.name} [{server}]" if entry is not None else server
    ctx.write_line(f"Server:  {server_line}")
    ctx.write_line(f"{target} has name {answer}" if is_valid_ip(target) else f"{target} has address {answer}")
    
@command_with_help("fw", "Manage this machine's firewall", target=netman_commands,
                   usage="fw [-h] list | add ... | del <id>", formatter_class=argparse.RawDescriptionHelpFormatter,
                   epilog='''commands:
  fw list                                          show the rules
  fw add allow|deny in|out tcp|udp <port> [host]   add a rule
  fw add allow|deny in|out icmp [host]             add a rule for ping
  fw del <id>                                      remove a rule''')
def fw(ctx, argv):
    if ctx.netd is None:
        ctx.write_line(str(NetdNotRunningError()))
        return
    if argv == ["list"]:
        _list_firewall(ctx)
    elif len(argv) >= 4 and argv[0] == "add" and argv[1] in ("allow", "deny") and argv[2] in FIREWALL_DIRECTIONS:
        _add_firewall_rule(ctx, argv[1], argv[2], argv[3], argv[4:])
    elif len(argv) == 2 and argv[0] == "del":
        _remove_firewall_rule(ctx, argv[1])
    else:
        _fw_usage(ctx)

@command_with_help("get", "Download a file from the host", target=unix_commands, arguments=[argument("-f", "overwrite an existing file", action="store_true"), argument("file", "the file to copy"), argument("destination", "where to put it (default: the current directory)", nargs="?")])
def get(ctx, argv):
    _transfer_file(ctx, argv, "get", source=ctx, target=ctx.local_ctx, upload=False)


@command_with_help("put", "Upload a file to the host", target=unix_commands, arguments=[argument("-f", "overwrite an existing file", action="store_true"), argument("file", "the file to copy"), argument("destination", "where to put it (default: the current directory)", nargs="?")])
def put(ctx, argv):
    _transfer_file(ctx, argv, "put", source=ctx.local_ctx, target=ctx, upload=True)


def _transfer_file(ctx, argv, prog, source, target, upload):
    """get and put: copies one file between this machine and the host. `source`
    and `target` are the contexts of the two ends, each with its own files,
    user and current directory; `ctx` is the remote shell the command runs in."""
    force = "-f" in argv
    args = [arg for arg in argv if arg != "-f"]
    if len(args) not in (1, 2):
        ctx.write_line(f"Usage: {prog} [-f] <file> [destination]")
        return

    source_path = source.resolve_path(args[0])
    try:
        content = source.fs.read_file(source_path, user=source.effective_user)
    except FileNotFoundError:  # also raised for a directory
        ctx.write_line(f"{prog}: no such file: {args[0]}")
        return
    except AccessDeniedError:
        ctx.write_line(f"{prog}: permission denied: {args[0]}")
        return

    name = source_path.rsplit("/", 1)[-1]
    destination = target.resolve_path(args[1] if len(args) == 2 else name)

    def is_directory(path):
        return target.fs.exists(path) and target.fs.get_meta(path).type == NodeType.DIRECTORY

    def in_the_way() -> bool:
        if force or not target.fs.exists(destination):
            return False
        ctx.write_line(f"{prog}: '{destination}' already exists (use -f to overwrite)")
        return True

    def out_of_space() -> bool:
        if upload or target.hardware is None:  # a host's filesystem has no drives to fill up
            return False
        free = free_kb(target.fs, target.hardware.installed_storage(), destination)
        replaced = target.fs.get_meta(destination).size if target.fs.exists(destination) else 0
        needed = len(content) - replaced  # other writes may have overfilled the drive already
        if free is None or needed <= 0 or needed / 1024 <= free:
            return False
        ctx.write_line(f"{prog}: not enough free disk space for '{destination}'")
        return True

    if is_directory(destination):
        destination = target.resolve_path(f"{destination}/{name}")
    if is_directory(destination):
        ctx.write_line(f"{prog}: '{destination}' is a directory")
        return
    if in_the_way() or out_of_space():
        return

    if ctx.netd is None or not ctx.netd.is_running():
        ctx.write_line(f"{prog}: netd is not running")
        return
    path = _path(ctx, ctx.remote_host.ip, prog=prog)
    if path is None:
        return
    if path.latency_ms is None:
        ctx.write_line(f"{prog}: connection to {ctx.remote_host.name} timed out")
        return

    iface = ctx.netd.interface(path.device)
    speed = iface.link_speed_up_mbps if upload else iface.link_speed_down_mbps
    if speed == 0:  # "speed" allows it -- nothing would ever arrive
        ctx.write_line(f"{prog}: {path.device} has no {'upload' if upload else 'download'} bandwidth")
        return
    seconds = max(TRANSFER_MIN_S, path.latency_ms / 1000 + len(content) * 8 / (speed * 1_000_000))

    def save() -> None:
        if in_the_way() or out_of_space():  # created or filled up while the transfer was running
            return
        try:
            target.fs.write_file(destination, content, user=target.effective_user)
        except (FileNotFoundError, NotADirectoryError):
            ctx.write_line(f"{prog}: no such directory for '{destination}'")
        except AccessDeniedError:
            ctx.write_line(f"{prog}: permission denied: '{destination}'")
        else:
            ctx.write_line(f"{'Uploaded' if upload else 'Downloaded'} '{name}' to: {destination}")

    ctx.write_line("")  # a line of its own for the progress bar
    bar_row = ctx.screen.cursor_row - 1

    def transfer():
        from horus.kernel.commands.cmd_fs import _render_progress_bar  # late: that package imports netman

        for step in range(1, TRANSFER_STEPS + 1):
            percent = 100 * step / TRANSFER_STEPS
            yield seconds / TRANSFER_STEPS, lambda percent=percent: _render_progress_bar(ctx, bar_row, percent)
        yield 0.0, save  # not reached after Ctrl+C

    iface.start_transfer(upload)
    run_timed(ctx, transfer(), finish=lambda: iface.end_transfer(upload))  # also after Ctrl+C


def _fw_usage(ctx):
    ctx.write_line("Usage: fw list")
    ctx.write_line("       fw add allow|deny in|out tcp|udp <port> [host]")
    ctx.write_line("       fw add allow|deny in|out icmp [host]")
    ctx.write_line("       fw del <id>")


def _list_firewall(ctx):
    firewall = ctx.netd.firewall
    if firewall.rules:
        ctx.write_line(f"{'ID':<4} {'Action':<7} {'Dir':<4} {'Proto':<6} {'Port':<6} Host")
        for rule_id, rule in enumerate(firewall.rules, start=1):
            port = "-" if rule.port is None else rule.port
            ctx.write_line(f"{rule_id:<4} {rule.action:<7} {rule.direction:<4} {rule.protocol:<6} {port:<6} {rule.host or 'any'}")
    else:
        ctx.write_line("No firewall rules.")
    ctx.write_line(f"Default policy: {firewall.policy}")


def _may_change_firewall(ctx) -> bool:
    if ctx.effective_role >= UserRole.ADMIN:
        return True
    ctx.write_line("fw: permission denied -- changing the firewall requires admin rights")
    return False


def _add_firewall_rule(ctx, action, direction, protocol, args):
    """`args` is what follows the protocol: the port (not for icmp) and optionally a host."""
    if not _may_change_firewall(ctx):
        return
    port = None
    if protocol != "icmp":
        if not args or not args[0].isdigit():
            ctx.write_line(f"fw: invalid port: {args[0]}" if args else "fw: a port is required")
            return
        port, args = int(args[0]), args[1:]
    if len(args) > 1:
        _fw_usage(ctx)
        return
    host = args[0] if args else None
    if host is not None and not is_valid_ip(host):
        entry = next((e for e in ctx.host_table.list_hosts() if e.name == host), None) if ctx.host_table else None
        if entry is None:
            ctx.write_line(f"fw: unknown host '{host}'")
            return
        host = entry.ip
    try:
        rule = FirewallRule(protocol=protocol, port=port, action=action, host=host, direction=direction)
    except ValueError as error:
        ctx.write_line(f"fw: {error}")
        return

    shadowing = ctx.netd.firewall.matching_rule(rule.protocol, rule.port, rule.host, rule.direction)
    shadowing_id = ctx.netd.firewall.rules.index(shadowing) + 1 if shadowing is not None else None
    rule_id = _configure(ctx, lambda netd: netd.add_firewall_rule(rule))
    if rule_id is None:
        return
    ctx.write_line(f"Rule {rule_id} added.")
    if shadowing_id is not None:   # the first rule that fits wins, so the new one never will
        ctx.write_line(f"Warning: rule {shadowing_id} already decides this.")


def _remove_firewall_rule(ctx, rule_id):
    if not _may_change_firewall(ctx):
        return
    if not rule_id.isdigit():
        ctx.write_line(f"fw: invalid id: {rule_id}")
        return
    if _configure(ctx, lambda netd: netd.remove_firewall_rule(int(rule_id))) is not None:
        ctx.write_line(f"Rule {rule_id} removed.")

def _route_table(ctx):
    for line in route_table_lines(ctx.hardware, ctx.netd):
        ctx.write_line(line)


def _simulated_latency(ctx, ip) -> float:
    """A random latency for a new host: short if `ip` lies in the network of
    one of the interfaces, long otherwise."""
    address = ipaddress.ip_address(ip)
    local = any(address in iface.network for iface in ctx.hardware.motherboard.network_interfaces)
    return float(random.randint(*(LOCAL_LATENCY_MS if local else REMOTE_LATENCY_MS)))


def _reachable(ctx, ip) -> bool:
    """Whether netd has a route to `ip`."""
    try:
        ctx.netd.route(ip)
        return True
    except NetdNoRouteError:
        return False


def _resolve_target(ctx, target, prog="ping"):
    """The IP of target, or None after printing why there is none. IPs work
    without netd -- only names need it (and its DNS records)."""
    if is_valid_ip(target):
        return target
    try:
        if ctx.netd is None:
            raise NetdNotRunningError()
        ip_address = ctx.netd.resolve(target)
    except NetdError as error:
        ctx.write_line(f"{prog}: cannot resolve '{target}': {error}")
        return None
    if ip_address is None:
        ctx.write_line(f"{prog}: unknown host '{target}'")
    return ip_address


@dataclass(frozen=True)
class _Hop:
    """One station on the way: its IP, its name if it's a known host, and
    the latency it adds -- None if it doesn't answer (unknown or offline)."""
    ip: str
    name: str | None
    latency_ms: float | None


@dataclass(frozen=True)
class _Path:
    """How packets travel: out of `device`, via `gateway` (None: the target
    is in the local network), through `hops` -- the gateway if any, then the
    target. The interface adds its own latency before the first hop."""
    device: str
    gateway: str | None
    hops: tuple[_Hop, ...]
    interface_latency_ms: float
    packet_loss_percentage: float

    def round_trip_to(self, number: int) -> float | None:
        """The round trip to hop `number` (1-based) -- None if it, or a hop
        before it, doesn't answer."""
        latency = self.interface_latency_ms
        for hop in self.hops[:number]:
            if hop.latency_ms is None:
                return None
            latency += hop.latency_ms
        return latency

    @property
    def latency_ms(self) -> float | None:
        """The round trip to the target -- None if nothing answers there."""
        return self.round_trip_to(len(self.hops))


def _path(ctx, ip_address, prog="ping"):
    """The _Path to ip_address, or None after printing why there is no
    route. The own addresses (and 127.x) always answer, instantly."""
    interfaces = ctx.hardware.motherboard.network_interfaces
    own = next((i for i in interfaces if i.enabled and i.ip_address == ip_address), None)
    if own is not None or ip_address.startswith("127."):
        return _Path(own.name if own is not None else "lo", None, (_Hop(ip_address, None, 0.0),), 0.0, 0.0)

    if ctx.netd is None:
        ctx.write_line(f"{prog}: Network unreachable: No route to {ip_address}")
        return None
    try:
        route = ctx.netd.route(ip_address)
    except NetdNoRouteError as error:
        ctx.write_line(f"{prog}: {error}")
        return None

    hops = []
    for hop_ip in ([route.via] if route.via else []) + [ip_address]:   # the gateway, then the target
        host = ctx.host_table.get_host_by_ip(hop_ip) if ctx.host_table is not None else None
        answers = host is not None and host.online
        hops.append(_Hop(hop_ip, host.name if host is not None else None, host.latency_ms if answers else None))
    return _Path(route.iface.name, route.via, tuple(hops), route.iface.latency_ms, route.iface.packet_loss_percentage)


def _source_ip(ctx, path, ip_address) -> str:
    """The address a connection to `ip_address` along `path` comes from."""
    interface = ctx.netd.interface(path.device)
    return interface.ip_address if interface is not None else ip_address   # "lo" is no interface


def _is_own_address(ctx, ip) -> bool:
    """Whether `ip` is this machine -- its firewall doesn't stop what stays here."""
    return ip.startswith("127.") or any(i.enabled and i.ip_address == ip
                                        for i in ctx.hardware.motherboard.network_interfaces)


def _outbound(ctx, protocol, port, ip) -> str:
    """What this machine's firewall does with traffic going to `ip`."""
    if ctx.netd is None or _is_own_address(ctx, ip):
        return "allow"
    return ctx.netd.firewall.check(protocol, port, ip, direction="out")


def _scan_rows(ctx, ip_address, source_ip) -> tuple[list[tuple[str, int, str, str]], bool]:
    """What a scan of `ip_address` from `source_ip` lists: (protocol, port,
    state, service) for the open ports and the filtered ones a firewall rule
    names -- whether something listens behind a filtered port stays hidden.
    Also returns whether a deny policy filters everything not listed.

    A remote host answers with its services behind its own firewall, after
    ours let the probe out; this machine with its listeners behind our
    inbound rules."""
    local = ctx.netd.firewall
    if _is_own_address(ctx, ip_address):
        listeners = ctx.port_table.list() if ctx.port_table is not None else []
        names = {(entry.protocol, entry.port): entry.service for entry in listeners
                 if entry.address in (ANY_ADDRESS, ip_address)}
        rules = [r for r in local.rules if r.direction == "in"]
        policy_filters = local.policy == "deny"

        def probe(protocol, port):
            action = local.check(protocol, port, source_ip)
            if action == "deny":
                return "filtered", local.matching_rule(protocol, port, source_ip) is not None
            return ("open" if action == "allow" and (protocol, port) in names else "closed"), False
    else:
        host = ctx.host_table.get_host_by_ip(ip_address)
        firewall = host.firewall if host is not None else None
        names = {(s.protocol, s.port): s.name for s in host.services} if host is not None else {}
        rules = [r for r in local.rules if r.direction == "out"]
        rules += [r for r in firewall.rules if r.direction == "in"] if firewall is not None else []
        policy_filters = local.policy == "deny" or (firewall is not None and firewall.policy == "deny")

        def probe(protocol, port):
            action = local.check(protocol, port, ip_address, direction="out")
            if action == "deny":
                return "filtered", local.matching_rule(protocol, port, ip_address, "out") is not None
            if action == "reject" or host is None:
                return "closed", False
            named = firewall is not None and firewall.matching_rule(protocol, port, source_ip) is not None
            return host.port_state(protocol, port, source_ip), named

    candidates = set(names) | {(r.protocol, r.port) for r in rules if r.port is not None}
    rows = []
    for protocol, port in sorted(candidates, key=lambda p: (p[1], p[0])):
        state, named = probe(protocol, port)
        if state == "open":
            rows.append((protocol, port, state, names[protocol, port]))
        elif state == "filtered" and named:
            rows.append((protocol, port, state, "unknown"))
    return rows, policy_filters


def _port_state(listener, iface, netd=None) -> str:
    """Not stored on the Listener -- derived from its protocol, the interface
    and the inbound rules of the firewall."""
    if not iface.enabled:
        return "DOWN"
    if netd is not None and netd.firewall.check(listener.protocol, listener.port) != "allow":
        return "FILTERED"
    return "LISTEN" if listener.protocol == "tcp" else "  -"

def _configure(ctx, change):
    """Runs a change through netd -- the only way to reconfigure an interface --
    and saves it. Returns what netd returned (the changed interface or the new
    gateway), or None after printing why it was refused."""
    try:
        if ctx.netd is None:
            raise NetdNotRunningError()
        result = change(ctx.netd)
    except NetdError as error:
        ctx.write_line(str(error))
        return None
    _save(ctx)
    return result


def _save(ctx):
    """Writes the network configuration to disk, if this context can."""
    if ctx.save_network is None:
        return
    try:
        ctx.save_network()
    except OSError as error:
        ctx.write_line(f"Warning: could not save the network configuration: {error}")
