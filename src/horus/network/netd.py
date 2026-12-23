import ipaddress
from dataclasses import dataclass

from horus.hardware.network_interface import NetworkInterface
from horus.network.address import is_valid_ip
from horus.network.hosts import Firewall, FirewallRule, HostNotFoundError, HostTable
from horus.network.topology import LOCAL_SUBNET, ROUTER_ADDRESS, subnet_of


@dataclass  
class Route:
    iface: NetworkInterface
    via: str | None  # the next hop's IP address, or None for a directly connected host

def link_down_reason(hardware) -> str | None:
    """"eth0 is down" while no interface is up -- nothing leaves this machine
    then. None as soon as one is up."""
    interfaces = hardware.motherboard.network_interfaces
    if not interfaces or any(iface.enabled for iface in interfaces):
        return None
    return f"{', '.join(iface.name for iface in interfaces)} is down"


class NetdError(Exception):
    """Base class for netd-related errors."""

class NetdNotRunningError(NetdError):
    """Raised when the netd service is not running."""
    def __init__(self):
        super().__init__("netd is not running")

class NetdInterfaceNotFoundError(NetdError):
    """Raised when a specified network interface is not found."""
    def __init__(self, iface_name):
        super().__init__(f"Interface '{iface_name}' not found.")

class NetdInvalidConfigError(NetdError):
    """Raised when a configuration value (IP address, link speed) is rejected."""
    def __init__(self, message):
        super().__init__(f"Invalid configuration: {message}")
    
class NetdNoRouteError(NetdError):
    """Raised when a route to a host cannot be found."""
    def __init__(self, host):
        super().__init__(f"Network unreachable: No route to {host}")
        
class NetdDnsUnreachableError(NetdError):
    """Raised when a DNS server is not reachable."""
    def __init__(self, server):
        super().__init__(f"DNS server {server} is not reachable")


class NetDaemon:
    """A daemon that manages network interfaces and ports. Reading the
    interfaces always works; changing them needs the netd process running."""

    PROCESS_NAME = "netd"

    def __init__(self, hardware, process_table, hosts: HostTable | None = None, port_table=None, gateway: str | None = None, dns_server: str | None = None,
                 firewall: Firewall | None = None):
        self._hardware = hardware
        self._processes = process_table
        self._ports = port_table
        self._dns = hosts if hosts is not None else HostTable()  # hostname -> IP address
        self._gateway = gateway if gateway is not None else self._default_gateway()
        self._dns_server = dns_server if dns_server is not None else self._default_dns_server()
        self._firewall = firewall if firewall is not None else Firewall()  # this machine's own

    def _default_gateway(self):
        """The IP of the host called 'gateway' in the host table, if there is one."""
        try:
            return self._dns.get_host("gateway").ip
        except HostNotFoundError:
            return None

    def _default_dns_server(self):
        """The IP of the host called 'dns' in the host table, if there is one --
        otherwise the gateway's."""
        try:
            return self._dns.get_host("dns").ip
        except HostNotFoundError:
            return self._gateway

    def is_running(self):
        """Returns True if the netd process is running, False otherwise."""
        return any(p.name == self.PROCESS_NAME for p in self._processes.list_processes())

    def _require(self):
        if not self.is_running():
            raise NetdNotRunningError()
        
    def _check_dns(self):
        """Raises NetdDnsUnreachableError unless the DNS server answers: it
        needs a route, and it -- and the gateway on the way, if the route
        leads through it -- must be a known host that is online. Without a
        DNS server there is nothing to ask, names come from the host table."""
        server = self._dns_server
        if server is None:
            return
        try:
            route = self.route(server)
        except NetdNoRouteError:
            raise NetdDnsUnreachableError(server) from None
        for ip in ([route.via] if route.via is not None else []) + [server]:
            host = self._dns.get_host_by_ip(ip)
            if host is None or not host.online:
                raise NetdDnsUnreachableError(server)

    def interface(self, name):
        return next((i for i in self._hardware.motherboard.network_interfaces if i.name == name), None)

    def _configurable(self, name):
        """The interface to change -- only while netd runs and the interface exists."""
        self._require()
        iface = self.interface(name)
        if iface is None:
            raise NetdInterfaceNotFoundError(name)
        return iface

    def set_enabled(self, name, enabled):
        iface = self._configurable(name)
        iface.enabled = enabled
        return iface

    def set_ip(self, name, ip):
        iface = self._configurable(name)
        if not is_valid_ip(ip):
            raise NetdInvalidConfigError(f"Invalid IP address: {ip}")
        iface.ip_address = ip
        return iface

    def set_speed(self, name, down_mbps, up_mbps):
        iface = self._configurable(name)
        if down_mbps < 0 or up_mbps < 0:
            raise NetdInvalidConfigError("Speeds must not be negative.")
        iface.link_speed_down_mbps = down_mbps
        iface.link_speed_up_mbps = up_mbps
        return iface
    
    def set_dns_server(self, host_or_ip):
        """Set the DNS server for name resolution and return its IP address.
        A name is looked up in the host table itself -- the DNS server can't
        be asked for its own address. It doesn't have to be reachable.
        Raises NetdInvalidConfigError for an unknown name or an invalid IP."""
        self._require()
        ip = host_or_ip
        if not is_valid_ip(ip):
            try:
                ip = self._dns.get_host(host_or_ip).ip
            except HostNotFoundError:
                raise NetdInvalidConfigError(f"Unknown host or invalid IP address: {host_or_ip}") from None
        self._dns_server = ip
        return ip
    
    @property
    def firewall(self) -> Firewall:
        """This machine's firewall. Like the gateway it applies whether or not
        netd runs; only changing it needs netd."""
        return self._firewall

    def add_firewall_rule(self, rule: FirewallRule) -> int:
        """Appends `rule` and returns its id (its position, from 1)."""
        self._require()
        self._firewall = self._firewall.with_rule(rule)
        return len(self._firewall.rules)

    def remove_firewall_rule(self, rule_id: int) -> FirewallRule:
        """Removes the rule with `rule_id` and returns it. The ids behind it
        move up. Raises NetdInvalidConfigError if there is no such rule."""
        self._require()
        if not 1 <= rule_id <= len(self._firewall.rules):
            raise NetdInvalidConfigError(f"No rule with id {rule_id}")
        rule = self._firewall.rules[rule_id - 1]
        self._firewall = self._firewall.without_rule(rule_id - 1)
        return rule

    def set_gateway(self, ip):
        """Set the default gateway for outgoing connections and return it.
        Raises NetdInvalidConfigError if `ip` is not a valid IP address or
        lies in none of the interfaces' networks -- nothing could be routed
        via it."""
        self._require()
        if not is_valid_ip(ip):
            raise NetdInvalidConfigError(f"Invalid IP address: {ip}")
        address = ipaddress.ip_address(ip)
        if not any(address in iface.network for iface in self._hardware.motherboard.network_interfaces):
            raise NetdInvalidConfigError(f"Gateway {ip} is not in any local network")
        self._gateway = ip
        return ip

    def set_netmask(self, name, length):
        """Set an interface's netmask as a prefix length (0-32, e.g. 24 for
        255.255.255.0) -- what counts as its local network."""
        iface = self._configurable(name)
        try:
            length = int(length)
        except ValueError:
            raise NetdInvalidConfigError(f"Invalid prefix length: {length}") from None
        if not 0 <= length <= 32:
            raise NetdInvalidConfigError("Prefix length must be between 0 and 32.")
        iface.netmask_length = length
        return iface

    def resolve(self, name_or_ip):
        """Resolve a hostname to an IP address, or None if it is unknown. An IP
        address is returned as it is. Raises, for a hostname, NetdNotRunningError
        while netd is not running and NetdDnsUnreachableError if the DNS server
        doesn't answer."""
        if is_valid_ip(name_or_ip):
            return name_or_ip
        self._require()
        self._check_dns()  # raises NetdDnsUnreachableError if the DNS server is unreachable
        try:
            return self._dns.get_host(name_or_ip).ip
        except HostNotFoundError:
            return None
        
    def reverse_resolve(self, ip):
        """Resolve an IP address to a hostname, or None if it is unknown. Raises
        NetdNotRunningError while netd is not running and NetdDnsUnreachableError
        if the DNS server doesn't answer."""
        if not is_valid_ip(ip):
            raise ValueError(f"Invalid IP address: {ip}")
        self._require()
        self._check_dns()  # raises NetdDnsUnreachableError if the DNS server is unreachable
        
        host_entry = self._dns.get_host_by_ip(ip)
        return host_entry.name if host_entry is not None else None
        

    @property
    def gateway(self) -> str | None:
        return self._gateway
    
    @property
    def dns_server(self) -> str | None:
        """The IP address of the server names are resolved by -- None if there is none."""
        return self._dns_server

    @property
    def dns(self) -> HostTable:
        return self._dns

    def route(self, ip) -> Route:
        """How `ip` is reached from this machine, which is plugged into
        LOCAL_SUBNET: directly if the netmask says it is a neighbour, otherwise
        via the gateway. Only reads the configuration, so it works without netd
        running. Raises NetdNoRouteError if the packets would never arrive."""
        target = ipaddress.ip_address(ip)
        # with an address from another subnet no answer finds its way back
        usable = [i for i in self._hardware.motherboard.network_interfaces
                  if i.enabled and subnet_of(i.ip_address) == LOCAL_SUBNET]
        for iface in usable:
            if target in iface.network:            # the netmask says: a neighbour
                if subnet_of(ip) != LOCAL_SUBNET:  # ... but nobody on this wire answers for it
                    raise NetdNoRouteError(ip)
                return Route(iface, via=None)
        if self._gateway == ROUTER_ADDRESS:        # nothing else forwards packets
            for iface in usable:
                if ipaddress.ip_address(self._gateway) in iface.network:
                    return Route(iface, via=self._gateway)
        raise NetdNoRouteError(ip)
