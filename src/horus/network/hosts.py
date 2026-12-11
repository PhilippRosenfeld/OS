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

    def __post_init__(self) -> None:
        if not is_valid_ip(self.ip):
            raise ValueError(f"Invalid IP address '{self.ip}'.")
        if not (0 <= self.latency_ms <= 10000):  # Arbitrary upper limit for latency
            raise ValueError(f"Latency {self.latency_ms} ms is out of valid range (0-10000 ms).")
        if len(set((s.protocol, s.port) for s in self.services)) != len(self.services):
            raise ValueError("Duplicate services are not allowed in the services tuple.")
    
    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ip": self.ip,
            "latency_ms": self.latency_ms,
            "online": self.online,
            "services": [s.to_dict() for s in self.services],
            "shell": self.shell,
            "accounts": dict(self.accounts),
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
        )
        
STANDARD_HOSTS = {
    "gateway": HostEntry(name="gateway", ip="192.168.1.10", latency_ms=10.0, online=True, services=(Service(protocol="tcp", port=80, name="http"), Service(protocol="tcp", port=443, name="https"))),
    "server.local": HostEntry(name="server.local", ip="192.168.1.23", latency_ms=50.0, online=True, services=(Service(protocol="tcp", port=22, name="ssh"), Service(protocol="tcp", port=80, name="http")), accounts={"admin": hash_password("letmein")}),
    "mainframe.corp": HostEntry(name="mainframe.corp", ip="172.16.4.10", latency_ms=150.0, online=True, services=(Service(protocol="tcp", port=23, name="telnet"), Service(protocol="tcp", port=443, name="https"))),
}
        
class HostTable:
    """A simple mapping of hostnames to IP addresses."""
    
    def __init__(self, hosts: dict[str, HostEntry] | None = None):
        self._hosts = dict(hosts or {})  # e.g., {"server.local": HostEntry(name="server.local", ip="192.168.1.1")}
        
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


