from dataclasses import dataclass, field, replace

from horus.network.address import is_valid_ip
from horus.network.listener import PORT_MAX, PORT_MIN, PROTOCOLS
from horus.session.auth import hash_password

DEFAULT_SHELL = "unix"  # the remote shell a host runs unless it says otherwise


class HostError(Exception):
    """Base class for host-related errors."""
    pass

class HostNotFoundError(HostError):
    """Raised when a specified host is not found."""
    def __init__(self, hostname):
        super().__init__(f"Host '{hostname}' not found.")
        
FIREWALL_ACTIONS = ("allow", "deny", "reject")
FIREWALL_DIRECTIONS = ("in", "out")
FIREWALL_PROTOCOLS = (*PROTOCOLS, "icmp")  # icmp (ping) has no ports


@dataclass(frozen=True)
class FirewallRule:
    """Represents a firewall rule."""
    protocol: str                 # "tcp" | "udp" | "icmp"
    port: int | None              # PORT_MIN..PORT_MAX, None for icmp
    action: str                   # "allow" | "deny" | "reject"
    host: str | None = None       # IP address of the other end -- None: any
    direction: str = "in"         # "in" (to us) | "out" (from us)

    def __post_init__(self) -> None:
        if self.protocol not in FIREWALL_PROTOCOLS:
            raise ValueError(f"unknown protocol '{self.protocol}' (expected one of {', '.join(FIREWALL_PROTOCOLS)})")
        if self.protocol == "icmp":
            if self.port is not None:
                raise ValueError("icmp has no ports")
        elif self.port is None or not PORT_MIN <= self.port <= PORT_MAX:
            raise ValueError(f"port {self.port} out of range {PORT_MIN}-{PORT_MAX}")
        if self.action not in FIREWALL_ACTIONS:
            raise ValueError(f"unknown action '{self.action}' (expected one of {', '.join(FIREWALL_ACTIONS)})")
        if self.direction not in FIREWALL_DIRECTIONS:
            raise ValueError(f"unknown direction '{self.direction}' (expected 'in' or 'out')")
        if self.host is not None and not is_valid_ip(self.host):
            raise ValueError(f"invalid host address: {self.host}")

    def to_dict(self) -> dict:
        return {
            "protocol": self.protocol,
            "port": self.port,
            "action": self.action,
            "host": self.host,
            "direction": self.direction,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FirewallRule":
        data = dict(data)
        if "source" in data:  # saved when the other end was still called the source
            data["host"] = data.pop("source")
        return cls(**data)


@dataclass(frozen=True)
class Firewall:
    """A firewall: rules that are checked in order, the first one that fits
    decides; if none does, the policy does. Immutable -- a change makes a new
    firewall (see with_rule), so hosts never share a firewall by accident."""
    rules: tuple[FirewallRule, ...] = ()
    policy: str = "allow"  # what happens to traffic no rule fits: "allow" | "deny" | "reject"

    def __post_init__(self) -> None:
        if self.policy not in FIREWALL_ACTIONS:
            raise ValueError(f"unknown policy '{self.policy}' (expected one of {', '.join(FIREWALL_ACTIONS)})")
        object.__setattr__(self, "rules", tuple(self.rules))  # a list is fine as input

    def with_rule(self, rule: FirewallRule, position: int | None = None) -> "Firewall":
        """A copy with `rule` added at the end, or at `position` (0 = checked first)."""
        rules = list(self.rules)
        rules.insert(len(rules) if position is None else position, rule)
        return replace(self, rules=tuple(rules))

    def without_rule(self, index: int) -> "Firewall":
        """A copy without the rule at `index`. Raises IndexError if there is none."""
        if not 0 <= index < len(self.rules):
            raise IndexError(f"no rule {index}")
        return replace(self, rules=self.rules[:index] + self.rules[index + 1:])

    def check(self, protocol: str, port: int | None, host: str | None = None, direction: str = "in") -> str:
        """What happens to traffic of `protocol` on `port` coming from ("in")
        or going to ("out") `host`: "allow", "deny" (dropped silently) or
        "reject" (refused)."""
        rule = self.matching_rule(protocol, port, host, direction)
        return rule.action if rule is not None else self.policy

    def matching_rule(self, protocol: str, port: int | None, host: str | None = None,
                      direction: str = "in") -> FirewallRule | None:
        """The rule that decides about this traffic -- None if the policy does."""
        return next((rule for rule in self.rules
                     if rule.direction == direction and rule.protocol == protocol and rule.port == port
                     and (rule.host is None or rule.host == host)), None)

    def to_dict(self) -> dict:
        return {"rules": [rule.to_dict() for rule in self.rules], "policy": self.policy}

    @classmethod
    def from_dict(cls, data: dict) -> "Firewall":
        return cls(rules=tuple(FirewallRule.from_dict(rule) for rule in data.get("rules", [])),
                   policy=data.get("policy", "allow"))


@dataclass(frozen=True)
class Service:
    """Represents a network service."""
    protocol: str                 # "tcp" | "udp"
    port: int                     # PORT_MIN..PORT_MAX
    name: str                     # e.g. "ssh", "http", "dns"
    
    def __post_init__(self) -> None:
        if self.protocol not in PROTOCOLS:
            raise ValueError(f"unknown protocol '{self.protocol}' (expected one of {', '.join(PROTOCOLS)})")
        if not PORT_MIN <= self.port <= PORT_MAX:
            raise ValueError(f"port {self.port} out of range {PORT_MIN}-{PORT_MAX}")
        
    def to_dict(self) -> dict:
        return {
            "protocol": self.protocol,
            "port": self.port,
            "name": self.name,
        }
        
    @classmethod
    def from_dict(cls, data: dict) -> "Service":
        return cls(**data)
        
         
@dataclass
class HostEntry:
    """Represents a single host entry with a hostname and its corresponding IP address."""
    name: str
    ip: str
    latency_ms: float = 0.0  # latency in milliseconds, default is 0.0
    online: bool = True  # online status, default is True
    services: tuple[Service, ...] = ()  # tuple of Service instances, default is empty
    shell: str = DEFAULT_SHELL  # which remote shell it runs (see apps.netman.remote_profiles)
    accounts: dict[str, str] = field(default_factory=dict)  # who may log in: user name -> password hash
    firewall: Firewall | None = None  # optional firewall rules for this host

    def __post_init__(self) -> None:
        if not is_valid_ip(self.ip):
            raise ValueError(f"Invalid IP address '{self.ip}'.")
        if not (0 <= self.latency_ms <= 10000):  # Arbitrary upper limit for latency
            raise ValueError(f"Latency {self.latency_ms} ms is out of valid range (0-10000 ms).")
        if len(set((s.protocol, s.port) for s in self.services)) != len(self.services):
            raise ValueError("Duplicate services are not allowed in the services tuple.")
        
    def port_state(self, protocol: str, port: int, source: str | None = None) -> str:
        """Returns the state of a given port on this host: "open", "closed", or "filtered"."""
        action = self.firewall.check(protocol, port, source) if self.firewall is not None else "allow"
        if action == "deny":
            return "filtered"                       # dropped: no answer at all
        if action == "reject":
            return "closed"                         # refused: looks like nothing is there
        listening = any(s.protocol == protocol and s.port == port for s in self.services)
        return "open" if listening else "closed"
    
    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ip": self.ip,
            "latency_ms": self.latency_ms,
            "online": self.online,
            "services": [s.to_dict() for s in self.services],
            "shell": self.shell,
            "accounts": dict(self.accounts),
            "firewall": self.firewall.to_dict() if self.firewall is not None else None,
        }
        
    @classmethod
    def from_dict(cls, data: dict) -> "HostEntry":
        services = tuple(Service.from_dict(s) for s in data.get("services", []))
        accounts = data.get("accounts")
        if accounts is None:  # saved before hosts had accounts -- a standard host gets its own
            standard = STANDARD_HOSTS.get(data["name"])
            accounts = standard.accounts if standard is not None else {}
        return cls(
            name=data["name"],
            ip=data["ip"],
            latency_ms=data.get("latency_ms", 0.0),
            online=data.get("online", True),
            services=services,
            shell=data.get("shell", DEFAULT_SHELL),
            accounts=dict(accounts),
            firewall=Firewall.from_dict(data.get("firewall", {})) if data.get("firewall") is not None else None,
        )      
        
STANDARD_HOSTS = {
    "gateway": HostEntry(name="gateway", ip="192.168.1.10", latency_ms=10.0,
                         services=(Service(protocol="tcp", port=80, name="http"), Service(protocol="tcp", port=443, name="https"))),
    "server.local": HostEntry(name="server.local", ip="192.168.1.23", latency_ms=50.0, 
                              services=(Service(protocol="tcp", port=22, name="ssh"), Service(protocol="tcp", port=80, name="http")), accounts={"admin": hash_password("letmein")}, firewall=Firewall(rules=[FirewallRule(protocol="tcp", port=22, action="allow")], policy="allow")),
    "mainframe.corp": HostEntry(name="mainframe.corp", ip="172.16.4.10", latency_ms=150.0, 
                                services=(Service(protocol="tcp", port=23, name="telnet"), Service(protocol="tcp", port=443, name="https"))),
    "dns": HostEntry(name="dns", ip="192.168.1.52", latency_ms=20.0,  
                     services=(Service(protocol="tcp", port=53, name="dns"),)),
    "db": HostEntry(name="db", ip="172.16.4.20", latency_ms=30.0, 
                     services=(Service(protocol="tcp", port=5432, name="postgres"),)),
    "db_backup": HostEntry(name="db_backup", ip="172.16.4.27", latency_ms=35.0, online=False, 
                     services=(Service(protocol="tcp", port=5432, name="postgres"),)),
    "wiki": HostEntry(name="wiki", ip="192.168.1.100", latency_ms=70.0, 
                     services=(Service(protocol="tcp", port=80, name="http"), Service(protocol="tcp", port=443, name="https"))),
}
        
class HostTable:
    """A simple mapping of hostnames to IP addresses."""
    
    def __init__(self, hosts: dict[str, HostEntry] | None = None):
        self._hosts = dict(hosts or {})
        
        if STANDARD_HOSTS:
            for hostname, entry in STANDARD_HOSTS.items():
                self._hosts[hostname] = replace(entry)  # a copy -- each table changes only its own
        
        
    def add_host(self, hostname: str, ip: str, latency_ms: float = 0.0, online: bool = True) -> None:
        """Adds a new host entry to the table."""
        
        if hostname in self._hosts:
            raise HostError(f"Host '{hostname}' already exists.")
            
        if not is_valid_ip(ip):
            raise HostError(f"Invalid IP address '{ip}'.")
        
        if not (0 <= latency_ms <= 10000):  # Arbitrary upper limit for latency
            raise HostError(f"Latency {latency_ms} ms is out of valid range (0-10000 ms).")
        
        self._hosts[hostname] = HostEntry(name=hostname, ip=ip, latency_ms=latency_ms, online=online)
        
    def remove_host(self, hostname: str) -> None:
        """Removes a host entry from the table."""
        if hostname not in self._hosts:
            raise HostNotFoundError(hostname)
        del self._hosts[hostname]
        
    def get_host(self, hostname: str) -> HostEntry:
        """Retrieves a host entry by its hostname."""
        if hostname not in self._hosts:
            raise HostNotFoundError(hostname)
        return self._hosts[hostname]
    
    def list_hosts(self) -> list[HostEntry]:
        """Every known host, sorted by name."""
        return sorted(self._hosts.values(), key=lambda entry: entry.name)

    def get_host_by_ip(self, ip: str) -> HostEntry | None:
        """Retrieves a host entry by its IP address."""
        for entry in self._hosts.values():
            if entry.ip == ip:
                return entry
        return None
    
    def to_dict(self) -> dict:
        """Returns a dictionary representation of the host table."""
        return {hostname: entry.to_dict() for hostname, entry in self._hosts.items()}
    
    @classmethod
    def from_dict(cls, data: dict) -> "HostTable":
        """Creates a HostTable instance from a dictionary representation. It
        holds exactly the saved hosts, so a deleted standard host stays deleted."""
        table = cls()
        table._hosts = {hostname: HostEntry.from_dict(entry) for hostname, entry in data.items()}
        return table


