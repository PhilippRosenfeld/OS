"""Saving and restoring the host table and the default gateway. The
interface settings are part of the hardware save (see HardwareSpec.save)."""

import json
import logging
from pathlib import Path

from horus.network.address import is_valid_ip
from horus.network.hosts import HostTable

logger = logging.getLogger(__name__)


def save_network(path: Path, host_table: HostTable, gateway: str | None) -> None:
    data = {"gateway": gateway, "hosts": host_table.to_dict()}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_network(path: Path) -> tuple[HostTable, str | None]:
    """The saved host table and gateway. Without a usable save: the standard
    hosts and None, which lets netd pick its default gateway."""
    if not path.exists():
        return HostTable(), None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        gateway = data.get("gateway")
        if gateway is not None and not is_valid_ip(gateway):
            raise ValueError(f"Invalid gateway '{gateway}'.")
        return HostTable.from_dict(data["hosts"]), gateway
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        logger.warning("Ignoring the unreadable network save %s: %s", path, error)
        return HostTable(), None
