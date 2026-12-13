import json

import pytest

from horus.apps.netman.commands import netman_commands
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.kernel.kernel import Kernel
from horus.network.hosts import STANDARD_HOSTS, Firewall, FirewallRule, HostTable
from horus.network.netd import NetDaemon
from horus.network.persistence import load_network, save_network
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.session.context import Context
from horus.session.seed import seed_users
from horus.session.user import UserRegistry


def full_text(buffer):
    return "\n".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))


def start_system(tmp_path, save=None):
    """Boots the network from the saves in tmp_path, like the game does.
    Returns (run, hardware, hosts, netd, saved), where `saved` collects one
    entry per save. `save` replaces the real save function."""
    hardware_path, network_path = tmp_path / "hardware.json", tmp_path / "network.json"
    hardware = HardwareSpec.load(hardware_path)
    hosts, gateway, dns_server, firewall = load_network(network_path)
    processes = ProcessTable()
    processes.add_process(Process(name="netd", pid=0, owner="root"))
    netd = NetDaemon(hardware, processes, hosts=hosts, gateway=gateway, dns_server=dns_server,
                     firewall=firewall)
    saved = []

    def save_config():
        saved.append(True)
        hardware.save(hardware_path)
        save_network(network_path, hosts, netd.gateway, netd.dns_server, netd.firewall)

    buffer = ScreenBuffer(100, 40)
    users = UserRegistry()
    seed_users(users)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, users=users, hardware=hardware, netd=netd,
                  host_table=hosts, save_network=save or save_config)
    kernel = Kernel(registry=netman_commands, bus=EventBus())

    def run(line):
        buffer.clear()
        buffer.cursor_row, buffer.cursor_col = 0, 0
        kernel.execute(line, ctx)
        return full_text(buffer)

    return run, hardware, hosts, netd, saved


def test_the_host_table_survives_a_round_trip_with_its_services(tmp_path):
    path = tmp_path / "network.json"
    hosts = HostTable()
    hosts.add_host("pc.local", "192.168.1.50", latency_ms=7.0, online=False)
    firewall = Firewall(rules=(FirewallRule("icmp", None, "deny", direction="out"),))
    save_network(path, hosts, "192.168.1.23", "192.168.1.30", firewall)

    loaded, gateway, dns_server, loaded_firewall = load_network(path)

    assert loaded.list_hosts() == hosts.list_hosts()
    assert loaded.get_host("server.local").services == hosts.get_host("server.local").services
    assert (gateway, dns_server) == ("192.168.1.23", "192.168.1.30")
    assert loaded_firewall == firewall


def test_a_deleted_standard_host_stays_deleted(tmp_path):
    path = tmp_path / "network.json"
    hosts = HostTable()
    hosts.remove_host("server.local")
    save_network(path, hosts, None)

    loaded, _, _, _ = load_network(path)

    assert [h.name for h in loaded.list_hosts()] == sorted(set(STANDARD_HOSTS) - {"server.local"})


def test_without_a_save_the_standard_hosts_are_used(tmp_path):
    hosts, gateway, dns_server, firewall = load_network(tmp_path / "missing.json")
    assert hosts.list_hosts() == HostTable().list_hosts() and (gateway, dns_server, firewall) == (None, None, None)


@pytest.mark.parametrize("content", [
    "",
    "not json",
    "[]",
    "{}",
    '{"hosts": []}',
    '{"hosts": {"a": {}}}',
    '{"hosts": {"a": {"name": "a", "ip": "nonsense"}}}',
    '{"hosts": {}, "gateway": "nonsense"}',
    '{"hosts": {}, "dns_server": "nonsense"}',
    '{"hosts": {}, "firewall": {"policy": "nonsense"}}',
    '{"hosts": {}, "firewall": {"rules": [{"protocol": "tcp"}]}}',
])
def test_a_corrupt_network_save_falls_back_to_the_defaults(tmp_path, content):
    path = tmp_path / "network.json"
    path.write_text(content, encoding="utf-8")
    hosts, gateway, dns_server, firewall = load_network(path)
    assert hosts.list_hosts() == HostTable().list_hosts() and (gateway, dns_server, firewall) == (None, None, None)


@pytest.mark.parametrize("content", ["", "not json", "[]", "{}"])
def test_a_corrupt_hardware_save_falls_back_to_the_defaults(tmp_path, content):
    path = tmp_path / "hardware.json"
    path.write_text(content, encoding="utf-8")
    assert HardwareSpec.load(path).to_dict().keys() == HardwareSpec().to_dict().keys()


def test_a_host_saved_without_the_newer_fields_still_loads(tmp_path):
    path = tmp_path / "network.json"
    path.write_text(json.dumps({"hosts": {"old.test": {"name": "old.test", "ip": "10.0.0.1"}}}), encoding="utf-8")
    hosts, gateway, dns_server, firewall = load_network(path)
    entry = hosts.get_host("old.test")
    assert entry.services == () and entry.online and (gateway, dns_server, firewall) == (None, None, None)


def test_changes_made_in_netman_are_still_there_after_a_restart(tmp_path):
    run, *_ = start_system(tmp_path)
    for line in ["set-ip eth0 192.168.1.99", "set-mask eth0 16", "speed eth0 500 50", "down eth0",
                 "set-gw 192.168.1.23", "set-dns 192.168.1.23", "host-add pc.local 192.168.1.50", "host-del mainframe.corp"]:
        run(line)

    _, hardware, hosts, netd, _ = start_system(tmp_path)

    eth0 = hardware.motherboard.network_interfaces[0]
    assert (eth0.ip_address, eth0.netmask_length, eth0.enabled) == ("192.168.1.99", 16, False)
    assert (eth0.link_speed_down_mbps, eth0.link_speed_up_mbps) == (500, 50)
    assert netd.gateway == "192.168.1.23"
    assert netd.dns_server == "192.168.1.23"
    assert [h.name for h in hosts.list_hosts()] == sorted(set(STANDARD_HOSTS) - {"mainframe.corp"} | {"pc.local"})


@pytest.mark.parametrize("line", [
    "up eth0", "down eth0", "set-ip eth0 192.168.1.99", "set-mask eth0 16", "speed eth0 5 5",
    "set-gw 192.168.1.23", "set-dns 192.168.1.23", "set-dns server.local", "host-add pc.local 192.168.1.50",
    "host-del server.local", "fw add deny out icmp",
])
def test_every_change_is_saved_right_away(tmp_path, line):
    run, hardware, _, _, saved = start_system(tmp_path)
    hardware.motherboard.network_interfaces[0].ip_address = "192.168.1.2"   # so the gateway is in its network
    run(line)
    assert saved == [True]


@pytest.mark.parametrize("line", [
    "set-ip eth0 nonsense", "up wlan9", "host-add server.local 192.168.1.50", "host-del nowhere.test",
    "hosts", "status", "set-dns nowhere.test", "set-dns 300.1.1.1", "nslookup server.local",
    "fw list", "fw del 9", "fw add deny sideways tcp 1",
])
def test_nothing_is_saved_when_nothing_changes(tmp_path, line):
    run, _, _, _, saved = start_system(tmp_path)
    run(line)
    assert saved == []


def test_firewall_changes_are_still_there_after_a_restart(tmp_path):
    run, *_ = start_system(tmp_path)
    for line in ["fw add deny out icmp", "fw add deny in tcp 22", "fw add allow out udp 53 server.local", "fw del 2"]:
        run(line)

    _, _, _, netd, _ = start_system(tmp_path)

    assert netd.firewall.rules == (FirewallRule("icmp", None, "deny", direction="out"),
                                   FirewallRule("udp", 53, "allow", host="192.168.1.23", direction="out"))


def test_a_failing_save_is_reported_but_the_change_still_applies(tmp_path):
    def broken_save():
        raise OSError("disk full")

    run, _, hosts, _, _ = start_system(tmp_path, save=broken_save)
    out = run("host-add pc.local 192.168.1.50")
    assert "Warning: could not save the network configuration: disk full" in out
    assert hosts.get_host("pc.local").ip == "192.168.1.50"
