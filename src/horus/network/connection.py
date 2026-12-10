from dataclasses import dataclass

from horus.network.listener import PORT_MAX, PORT_MIN, PROTOCOLS


@dataclass
class Connection:
    """Represents a network connection between two hosts."""
    source_ip: str
    source_port: int
    dest_ip: str
    dest_port: int
    pid: int  # process ID of the source process
    protocol: str  # "tcp" or "udp"
    state: str = "ESTABLISHED"

    def __post_init__(self):
        if self.protocol not in PROTOCOLS:
            raise ValueError(f"Invalid protocol: {self.protocol}. Must be 'tcp' or 'udp'.")
        if not PORT_MIN <= self.source_port <= PORT_MAX:
            raise ValueError(f"Invalid source port: {self.source_port}. Must be between {PORT_MIN} and {PORT_MAX}.")
        if not PORT_MIN <= self.dest_port <= PORT_MAX:
            raise ValueError(f"Invalid destination port: {self.dest_port}. Must be between {PORT_MIN} and {PORT_MAX}.")
    