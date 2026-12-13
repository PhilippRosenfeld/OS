"""Text tables of the network state, shared by netman's commands and the
'sys' Network screen so the two can never show it differently."""

from horus.network.netd import NetdNoRouteError
from horus.network.topology import LOCAL_SUBNET, STANDARD_SUBNETS, subnet_of


def route_table_lines(hardware, netd) -> list[str]:
    """One direct route per interface (its network), plus the default
    route via the gateway -- 'unreachable' if no UP interface reaches it.
    Without a netd there is no gateway known, so no default route."""
    lines = [f"{'Destination':<18} {'Gateway':<15} {'Iface':<6} Status", "-" * 48]
    for iface in hardware.motherboard.network_interfaces:
        status = "UP" if iface.enabled else "DOWN"
        lines.append(f"{str(iface.network):<18} {'-':<15} {iface.name:<6} {status}")
    gateway = netd.gateway if netd is not None else None
    if gateway is None:
        return lines

    def via_gateway(destination: str, address: str) -> str:
        try:
            iface_name, status = netd.route(address).iface.name, "UP"
        except NetdNoRouteError:
            iface_name, status = "-", "unreachable"
        return f"{destination:<18} {gateway:<15} {iface_name:<6} {status}"

    for subnet in STANDARD_SUBNETS:
        if subnet != LOCAL_SUBNET:  # that one is an interface's own network
            lines.append(via_gateway(str(subnet.network), str(subnet.network[1])))
    lines.append(via_gateway("default", "0.0.0.0"))  # 0.0.0.0/0: everything else
    return lines


def port_lines(port_table) -> list[str]:
    """Every open port with the process listening on it."""
    listeners = port_table.list() if port_table is not None else []
    if not listeners:
        return ["No open ports."]
    lines = [f"{'Protocol':<10} {'Port':<6} {'Address':<15} {'PID':<6} {'Service':<20}", "-" * 60]
    for listener in listeners:
        lines.append(f"{listener.protocol:<10} {listener.port:<6} {listener.address:<15} {listener.pid:<6} {listener.service:<20}")
    return lines


def connection_lines(port_table) -> list[str]:
    """Every open connection with both of its ends."""
    connections = port_table.connections() if port_table is not None else []
    if not connections:
        return ["No open connections."]
    lines = [f"{'Proto':<6} {'Local':<21} {'Remote':<21} {'PID':<5} State", "-" * 68]
    for c in connections:
        local, remote = f"{c.source_ip}:{c.source_port}", f"{c.dest_ip}:{c.dest_port}"
        lines.append(f"{c.protocol:<6} {local:<21} {remote:<21} {c.pid:<5} {c.state}")
    return lines


def host_services_lines(host) -> list[str]:
    """One host and the services it offers, sorted by port."""
    lines = [f"{host.name} [{host.ip}]  {'online' if host.online else 'offline'}"]
    if not host.services:
        return lines + ["No services."]
    lines += [f"{'Protocol':<10} {'Port':<6} Service", "-" * 30]
    for service in sorted(host.services, key=lambda s: (s.port, s.protocol)):
        lines.append(f"{service.protocol:<10} {service.port:<6} {service.name}")
    return lines


def host_lines(host_table) -> list[str]:
    """The known hosts with their address, latency and whether they answer."""
    hosts = host_table.list_hosts() if host_table is not None else []
    if not hosts:
        return ["No known hosts."]
    lines = [f"{'Host':<18} {'Address':<15} {'Subnet':<7} {'Latency':<9} Status", "-" * 58]
    for host in hosts:
        subnet = subnet_of(host.ip)
        lines.append(f"{host.name:<18} {host.ip:<15} {subnet.name if subnet else '-':<7} "
                     f"{f'{host.latency_ms:.0f} ms':<9} {'online' if host.online else 'offline'}")
    return lines
