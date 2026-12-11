"""Saving and restoring the host table, the default gateway and the DNS server. The
interface settings are part of the hardware save (see HardwareSpec.save)."""

import json
import logging
from pathlib import Path

from horus.network.address import is_valid_ip
from horus.network.hosts import HostTable

logger = logging.getLogger(__name__)


def save_network(path: Path, host_table: HostTable, gateway: str | None, dns_server: str | None = None) -> None:
    data = {"gateway": gateway, "dns_server": dns_server, "hosts": host_table.to_dict()}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_network(path: Path) -> tuple[HostTable, str | None, str | None]:
    """The saved host table, gateway and DNS server. Without a usable save:
    the standard hosts and None for both, which lets netd pick its defaults."""
    if not path.exists():
        return HostTable(), None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        gateway = data.get("gateway")
        if gateway is not None and not is_valid_ip(gateway):
            raise ValueError(f"Invalid gateway '{gateway}'.")
        dns_server = data.get("dns_server")
        if dns_server is not None and not is_valid_ip(dns_server):
            raise ValueError(f"Invalid DNS server '{dns_server}'.")
        return HostTable.from_dict(data["hosts"]), gateway, dns_server
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        logger.warning("Ignoring the unreadable network save %s: %s", path, error)
        return HostTable(), None, None
