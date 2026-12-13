"""Which subnets there are and how they are connected -- the one place that says
so. No imports from the rest of horus.network, so everything can use it."""

import ipaddress
from dataclasses import dataclass


@dataclass(frozen=True)
class Subnet:
    name: str
    network: ipaddress.IPv4Network


STANDARD_SUBNETS = [ 
    Subnet("LAN", ipaddress.IPv4Network("192.168.1.0/24")),
    Subnet("CORP", ipaddress.IPv4Network("172.16.4.0/24"))
]
    
LOCAL_SUBNET = STANDARD_SUBNETS[0]  # the one this machine is plugged into
ROUTER_ADDRESS = "192.168.1.10"  # the only device that connects the subnets


def subnet_of(ip: str) -> Subnet | None:
    """The subnet `ip` belongs to -- None for an address outside all of them."""
    address = ipaddress.ip_address(ip)
    return next((subnet for subnet in STANDARD_SUBNETS if address in subnet.network), None)