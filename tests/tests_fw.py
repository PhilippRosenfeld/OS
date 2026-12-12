"""This machine's firewall: netd's part, the fw command and what the rules
do to ping, scan, connect and the local listeners."""
import pytest

from horus.apps.netman.commands import netman_commands
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.kernel.kernel import Kernel
from horus.network.hosts import Firewall, FirewallRule, HostTable
from horus.network.listener import Listener
from horus.network.netd import NetDaemon, NetdInvalidConfigError, NetdNotRunningError
from horus.network.port_table import PortTable
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.session.context import Context
from horus.session.seed import seed_users
from horus.session.user import UserRegistry, UserRole

OWN_IP = "192.168.1.2"


def full_text(buffer):
    return "\n".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)).rstrip()
                     for r in range(buffer.rows))


def port_rows(out):
    return [line.split() for line in out.splitlines() if "/tcp" in line or "/udp" in line]


def replies(out):
    return sum(line.startswith("Reply from") for line in out.splitlines())


class System:
    """netman for `user` on a machine with netd, the standard hosts and two
    local listeners (udp 53 and tcp 8080)."""

    def __init__(self, user="root"):
        hardware = HardwareSpec()
        self.iface = hardware.motherboard.network_interfaces[0]
        self.iface.ip_address = OWN_IP
        self.hosts = HostTable()
        self.processes = ProcessTable()
        self.pid = self.processes.add_process(Process(name="netd", pid=0, owner="root")).pid
        ports = PortTable(self.processes)
        ports.add(Listener("udp", 53, pid=self.pid, service="dns"), role=UserRole.ROOT)
        ports.add(Listener("tcp", 8080, pid=self.pid, service="web"), role=UserRole.ROOT)
        self.netd = NetDaemon(hardware, self.processes, hosts=self.hosts, port_table=ports)
        users = UserRegistry()
        seed_users(users)
        self.buffer = ScreenBuffer(100, 40)
        self.prompts = []
        self.ctx = Context(session_id="s", user=user, cwd="/", screen=self.buffer, users=users, hardware=hardware,
                           netd=self.netd, host_table=self.hosts, port_table=ports)
        self.ctx.request_input = lambda *args, **kwargs: self.prompts.append(args)   # records password prompts
        self.kernel = Kernel(registry=netman_commands, bus=EventBus())

    def run(self, *lines):
        for line in lines:
            self.buffer.clear()
            self.buffer.cursor_row, self.buffer.cursor_col = 0, 0
            self.kernel.execute(line, self.ctx)
        return full_text(self.buffer)

    def rules(self):
        return [(r.action, r.direction, r.protocol, r.port, r.host) for r in self.netd.firewall.rules]

    def stop_netd(self):
        self.processes.remove_process(self.pid, user="root", role=UserRole.ROOT)


@pytest.fixture
def system():
    return System()


# --- netd ---

def test_the_machines_firewall_starts_empty_and_allows_everything(system):
    firewall = system.netd.firewall
    assert firewall.rules == () and firewall.policy == "allow"


def test_netd_adds_and_removes_rules_by_id(system):
    first = FirewallRule("tcp", 22, "deny")
    second = FirewallRule("tcp", 80, "deny", direction="out")
    assert system.netd.add_firewall_rule(first) == 1 and system.netd.add_firewall_rule(second) == 2
    assert system.netd.remove_firewall_rule(1) == first
    assert system.netd.firewall.rules == (second,)


@pytest.mark.parametrize("rule_id", [0, -1, 1])
def test_netd_refuses_an_id_without_a_rule(system, rule_id):
    with pytest.raises(NetdInvalidConfigError):
        system.netd.remove_firewall_rule(rule_id)


def test_changing_the_firewall_needs_netd_but_it_keeps_applying(system):
    system.netd.add_firewall_rule(FirewallRule("icmp", None, "deny", direction="out"))
    system.stop_netd()
    with pytest.raises(NetdNotRunningError):
        system.netd.add_firewall_rule(FirewallRule("tcp", 22, "deny"))
    with pytest.raises(NetdNotRunningError):
        system.netd.remove_firewall_rule(1)
    assert system.netd.firewall.check("icmp", None, "10.0.0.1", "out") == "deny"


# --- fw list / add / del ---

def test_fw_list_of_an_empty_firewall(system):
    out = system.run("fw list")
    assert "No firewall rules." in out and "Default policy: allow" in out


def test_fw_adds_rules_and_lists_them_with_their_ids(system):
    assert "Rule 1 added." in system.run("fw add deny in tcp 8080")
    assert "Rule 2 added." in system.run("fw add allow out udp 53 192.168.1.10")
    assert "Rule 3 added." in system.run("fw add deny out icmp server.local")
    assert system.rules() == [("deny", "in", "tcp", 8080, None), ("allow", "out", "udp", 53, "192.168.1.10"),
                              ("deny", "out", "icmp", None, "192.168.1.23")]
    rows = [line.split() for line in system.run("fw list").splitlines()]
    assert rows[1:4] == [["1", "deny", "in", "tcp", "8080", "any"], ["2", "allow", "out", "udp", "53", "192.168.1.10"],
                         ["3", "deny", "out", "icmp", "-", "192.168.1.23"]]


def test_fw_del_removes_a_rule_and_the_ids_move_up(system):
    system.run("fw add deny in tcp 1", "fw add deny in tcp 2", "fw add deny in tcp 3")
    assert "Rule 2 removed." in system.run("fw del 2")
    assert [rule[3] for rule in system.rules()] == [1, 3]


def test_fw_warns_about_a_rule_that_can_never_apply(system):
    system.run("fw add deny out tcp 22")
    out = system.run("fw add allow out tcp 22 192.168.1.23")
    assert "Rule 2 added." in out and "Warning: rule 1 already decides this." in out
    assert "Warning" not in system.run("fw add allow in tcp 22")          # the other direction is its own


@pytest.mark.parametrize("line,message", [
    ("fw", "Usage: fw list"),
    ("fw show", "Usage: fw list"),
    ("fw add deny in tcp", "fw: a port is required"),
    ("fw add reject in tcp 22", "Usage: fw list"),
    ("fw add deny sideways tcp 22", "Usage: fw list"),
    ("fw add deny in tcp 22 10.0.0.1 more", "Usage: fw list"),
    ("fw add deny in icmp 10.0.0.1 more", "Usage: fw list"),
    ("fw add deny in tcp ssh", "fw: invalid port: ssh"),
    ("fw add deny in tcp 70000", "fw: port 70000 out of range"),
    ("fw add deny in gre 22", "fw: unknown protocol 'gre'"),
    ("fw add deny in tcp 22 nowhere.test", "fw: unknown host 'nowhere.test'"),
    ("fw add deny in icmp 8", "fw: unknown host '8'"),
    ("fw del 1", "No rule with id 1"),
    ("fw del x", "fw: invalid id: x"),
])
def test_fw_refuses_bad_input_and_changes_nothing(system, line, message):
    out = system.run(line)
    assert message in out and "internal error" not in out
    assert system.netd.firewall.rules == ()


@pytest.mark.parametrize("user,allowed", [("root", True), ("admin", True), ("user1", False), ("nobody", False)])
def test_only_admins_change_the_firewall(user, allowed):
    system = System(user)
    system.netd.add_firewall_rule(FirewallRule("tcp", 1, "deny"))
    out = system.run("fw add deny in tcp 22")
    assert ("permission denied" not in out) is allowed
    assert len(system.rules()) == (2 if allowed else 1)
    assert ("permission denied" in system.run("fw del 1")) is not allowed
    assert "Default policy: allow" in system.run("fw list")               # reading is for everyone


def test_fw_without_netd_lists_but_does_not_change(system):
    system.stop_netd()
    assert "No firewall rules." in system.run("fw list")
    assert "netd is not running" in system.run("fw add deny in tcp 22")
    assert system.rules() == []


def test_fw_does_not_touch_the_firewalls_of_other_hosts(system):
    before = {host.name: host.firewall for host in system.hosts.list_hosts()}
    system.run("fw add deny out tcp 22 server.local", "fw server.local policy deny")
    assert {host.name: host.firewall for host in system.hosts.list_hosts()} == before


# --- outbound: ping, scan, connect ---

def test_a_denied_ping_times_out_like_a_lost_packet(system):
    system.run("fw add deny out icmp")
    out = system.run("ping server.local 3")
    assert out.count("Request timed out.") == 3 and replies(out) == 0
    assert "Sent = 3, Received = 0, Lost = 3 (100% loss)" in out


def test_a_ping_rule_for_one_host_leaves_the_others_alone(system):
    system.run("fw add deny out icmp server.local")
    assert replies(system.run("ping server.local 2")) == 0
    assert replies(system.run("ping gateway 2")) == 2


def test_the_first_matching_rule_wins(system):
    system.run("fw add allow out icmp server.local", "fw add deny out icmp")
    assert replies(system.run("ping server.local 2")) == 2
    assert replies(system.run("ping gateway 2")) == 0


def test_an_inbound_rule_does_not_stop_a_ping(system):
    system.run("fw add deny in icmp")
    assert replies(system.run("ping server.local 2")) == 2


@pytest.mark.parametrize("target", [OWN_IP, "127.0.0.1"])
def test_outbound_rules_do_not_apply_to_the_own_machine(system, target):
    system.run("fw add deny out icmp", "fw add deny out tcp 8080")
    assert replies(system.run(f"ping {target} 2")) == 2
    assert ["8080/tcp", "open", "web"] in port_rows(system.run(f"scan {target}"))


def test_scan_shows_a_port_our_rule_blocks_as_filtered(system):
    system.run("fw add deny out tcp 22")
    assert port_rows(system.run("scan server.local")) == [["22/tcp", "filtered", "unknown"], ["80/tcp", "open", "http"]]


def test_scan_shows_a_blocked_port_even_without_a_service_behind_it(system):
    system.run("fw add deny out tcp 25")
    assert ["25/tcp", "filtered", "unknown"] in port_rows(system.run("scan server.local"))


@pytest.mark.parametrize("line", ["connect admin@server.local", "connect admin@192.168.1.23 22"])
def test_connect_through_a_denying_rule_times_out_before_the_password(system, line):
    system.run("fw add deny out tcp 22")
    assert "timed out" in system.run(line)
    assert system.prompts == []


def test_connect_still_asks_for_the_password_without_a_matching_rule(system):
    system.run("fw add deny out tcp 23", "fw add deny in tcp 22")
    system.run("connect admin@server.local")
    assert len(system.prompts) == 1


# --- inbound: the local listeners ---

@pytest.mark.parametrize("target", [OWN_IP, "127.0.0.1"])
def test_a_scan_of_the_own_machine_lists_its_listeners(system, target):
    assert port_rows(system.run(f"scan {target}")) == [["53/udp", "open", "dns"], ["8080/tcp", "open", "web"]]


def test_an_inbound_rule_filters_a_local_listener(system):
    system.run("fw add deny in tcp 8080")
    assert port_rows(system.run(f"scan {OWN_IP}")) == [["53/udp", "open", "dns"], ["8080/tcp", "filtered", "unknown"]]
    iface = system.run(f"iface {system.iface.name}")
    states = {line.split()[1]: line.split()[2] for line in iface.splitlines() if line.startswith((" tcp", " udp"))}
    assert states == {"53": "-", "8080": "FILTERED"}


def test_an_inbound_rule_for_a_host_applies_only_to_it(system):
    system.run("fw add deny in tcp 8080 10.0.0.9")
    assert ["8080/tcp", "open", "web"] in port_rows(system.run(f"scan {OWN_IP}"))
    system.run(f"fw add deny in tcp 8080 {OWN_IP}")
    assert ["8080/tcp", "filtered", "unknown"] in port_rows(system.run(f"scan {OWN_IP}"))


def test_an_inbound_rule_does_not_filter_other_hosts(system):
    system.run("fw add deny in tcp 80")
    assert ["80/tcp", "open", "http"] in port_rows(system.run("scan server.local"))


def test_a_deny_policy_from_the_save_filters_everything(system):
    system.netd._firewall = Firewall(policy="deny")
    assert "All ports are filtered." in system.run(f"scan {OWN_IP}")
    assert "All ports are filtered." in system.run("scan server.local")
