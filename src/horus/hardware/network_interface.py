import ipaddress
from typing import Optional


class NetworkInterface:
    def __init__(self, 
                 name: str, 
                 mac_address: str, 
                 ip_address: str,
                 manufacturer: str, 
                 power_usage_watts: int, 
                 link_speed_up_mbps: Optional[int] = 1,
                 link_speed_down_mbps: Optional[int] = 10,
                 packet_loss_percentage: Optional[float] = 0.0,
                 enabled: Optional[bool] = True,
                 latency_ms: Optional[float] = 0.0,
                 load_down: Optional[float] = 0.0,
                 load_up: Optional[float] = 0.0,
                 netmask_length: int = 24,
                 ):
        
        self.name = name
        self.mac_address = mac_address
        self.ip_address = ip_address
        self.manufacturer = manufacturer
        self.power_usage_watts = power_usage_watts
        self.link_speed_up_mbps = link_speed_up_mbps
        self.link_speed_down_mbps = link_speed_down_mbps
        self.packet_loss_percentage = packet_loss_percentage
        self.enabled = enabled
        self.latency_ms = latency_ms
        self._load_down = load_down  # the background traffic, see load_down
        self._load_up = load_up
        self.netmask_length = int(netmask_length)  # older saves stored it as a string
        self._transfers = {False: 0, True: 0}  # running file transfers, by "is an upload"

    # --- load: 0.0 (idle) to 1.0 (saturated) ---

    @property
    def load_down(self) -> float:
        return 1.0 if self.enabled and self._transfers[False] else self._load_down

    @load_down.setter
    def load_down(self, load: float) -> None:
        self._load_down = load

    @property
    def load_up(self) -> float:
        return 1.0 if self.enabled and self._transfers[True] else self._load_up

    @load_up.setter
    def load_up(self, load: float) -> None:
        self._load_up = load

    def start_transfer(self, upload: bool) -> None:
        """A file transfer takes all the link has in its direction until
        end_transfer."""
        self._transfers[upload] += 1

    def end_transfer(self, upload: bool) -> None:
        self._transfers[upload] = max(0, self._transfers[upload] - 1)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "mac_address": self.mac_address,
            "ip_address": self.ip_address,
            "manufacturer": self.manufacturer,
            "power_usage_watts": self.power_usage_watts,
            "link_speed_up_mbps": self.link_speed_up_mbps,
            "link_speed_down_mbps": self.link_speed_down_mbps,
            "packet_loss_percentage": self.packet_loss_percentage,
            "enabled": self.enabled,
            "latency_ms": self.latency_ms,
            "load_down": self._load_down,
            "load_up": self._load_up,
            "netmask_length": self.netmask_length,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "NetworkInterface":
        return cls(**data)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, NetworkInterface) and self.to_dict() == other.to_dict()
    
    @property
    def network(self):
        return ipaddress.ip_interface(f"{self.ip_address}/{self.netmask_length}").network
