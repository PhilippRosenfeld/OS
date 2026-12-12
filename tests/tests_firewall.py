import json

import pytest

from horus.network.hosts import Firewall, FirewallRule, HostEntry, HostTable, Service
from horus.network.persistence import load_network, save_network


def rule(action="allow", port=22, protocol="tcp", host=None, direction="in"):
    return FirewallRule(protocol=protocol, port=port, action=action, host=host, direction=direction)


# --- FirewallRule ---

@pytest.mark.parametrize("kwargs", [
    {"protocol": "icmp"}, {"protocol": "TCP"}, {"port": -1}, {"port": 65536}, {"action": "drop"}, {"action": ""},
    {"port": None}, {"protocol": "icmp", "port": 8}, {"direction": "both"}, {"host": "nowhere"},
])
def test_a_rule_refuses_what_makes_no_sense(kwargs):
    with pytest.raises(ValueError):
        rule(**kwargs)


def test_a_rule_cannot_be_changed_once_created():
    with pytest.raises(AttributeError):
        rule().action = "deny"


def test_a_rule_survives_a_round_trip():
    original = rule("reject", 53, "udp", host="192.168.1.2")
    assert FirewallRule.from_dict(original.to_dict()) == original


# --- check ---

def test_the_first_rule_that_fits_decides():
    firewall = Firewall(rules=(rule("deny"), rule("allow")), policy="allow")
    assert firewall.check("tcp", 22) == "deny"
    assert Firewall(rules=(rule("allow"), rule("deny")), policy="deny").check("tcp", 22) == "allow"


def test_a_narrow_rule_before_a_wide_one_makes_an_exception():
    firewall = Firewall(rules=(rule("allow", host="192.168.1.2"), rule("deny")), policy="allow")
    assert firewall.check("tcp", 22, "192.168.1.2") == "allow"
    assert firewall.check("tcp", 22, "10.0.0.9") == "deny"


def test_without_a_matching_rule_the_policy_decides():
    assert Firewall(rules=(rule("allow", 22),), policy="deny").check("tcp", 80) == "deny"
    assert Firewall(rules=(rule("deny", 22),), policy="allow").check("tcp", 80) == "allow"
    assert Firewall(policy="reject").check("tcp", 80) == "reject"


def test_check_tells_deny_from_reject():
    firewall = Firewall(rules=(rule("deny", 22), rule("reject", 23)), policy="allow")
    assert (firewall.check("tcp", 22), firewall.check("tcp", 23)) == ("deny", "reject")


def test_protocol_and_port_both_have_to_fit():
    firewall = Firewall(rules=(rule("allow", 53, "udp"),), policy="deny")
    assert firewall.check("udp", 53) == "allow"
    assert firewall.check("tcp", 53) == "deny" and firewall.check("udp", 54) == "deny"


def test_a_rule_with_a_host_only_fits_that_host():
    firewall = Firewall(rules=(rule("allow", host="192.168.1.2"),), policy="deny")
    assert firewall.check("tcp", 22, "192.168.1.2") == "allow"
    assert firewall.check("tcp", 22, "192.168.1.3") == "deny"
    assert firewall.check("tcp", 22) == "deny"                    # no known other end


def test_a_new_firewall_allows_everything():
    assert Firewall().check("tcp", 22) == "allow" and Firewall.from_dict({}).policy == "allow"


def test_a_rule_only_fits_its_own_direction():
    firewall = Firewall(rules=(rule("deny", direction="out"),))
    assert firewall.check("tcp", 22, direction="out") == "deny"
    assert firewall.check("tcp", 22) == firewall.check("tcp", 22, direction="in") == "allow"


def test_an_icmp_rule_has_no_port():
    ping = FirewallRule("icmp", None, "deny", direction="out")
    assert Firewall(rules=(ping,)).check("icmp", None, direction="out") == "deny"
    assert FirewallRule.from_dict(ping.to_dict()) == ping


def test_a_rule_saved_with_a_source_loads_as_its_host():
    saved = {"protocol": "tcp", "port": 22, "action": "allow", "source": "192.168.1.2"}
    assert FirewallRule.from_dict(saved) == rule("allow", host="192.168.1.2")


def test_the_policy_has_to_be_an_action():
    with pytest.raises(ValueError):
        Firewall(policy="alow")


# --- changing a firewall ---

def test_with_rule_returns_a_copy_and_leaves_the_original_alone():
    original = Firewall(rules=(rule("allow", 22),))
    changed = original.with_rule(rule("deny", 80))
    assert original.rules == (rule("allow", 22),)
    assert changed.rules == (rule("allow", 22), rule("deny", 80)) and changed.policy == original.policy


def test_with_rule_can_put_a_rule_first():
    firewall = Firewall(rules=(rule("deny"),), policy="allow").with_rule(rule("allow"), position=0)
    assert firewall.rules[0].action == "allow" and firewall.check("tcp", 22) == "allow"


def test_without_rule_removes_by_index():
    firewall = Firewall(rules=(rule(port=1), rule(port=2), rule(port=3))).without_rule(1)
    assert [r.port for r in firewall.rules] == [1, 3]


@pytest.mark.parametrize("index", [-1, 1, 5])
def test_without_rule_refuses_an_index_with_no_rule(index):
    with pytest.raises(IndexError):
        Firewall(rules=(rule(),)).without_rule(index)


def test_a_firewall_cannot_be_changed_in_place():
    firewall = Firewall(rules=[rule()])                           # a list is fine as input ...
    assert isinstance(firewall.rules, tuple)                      # ... but is kept as a tuple
    with pytest.raises(AttributeError):
        firewall.policy = "allow"


def test_equal_firewalls_are_equal():
    assert Firewall(rules=(rule(),), policy="allow") == Firewall(rules=[rule()], policy="allow")
    assert Firewall(rules=(rule(),)) != Firewall(rules=(rule("deny"),))


# --- hosts and persistence ---

def test_a_firewall_survives_a_round_trip():
    original = Firewall(rules=(rule("allow", host="192.168.1.2"), rule("reject", 23)), policy="deny")
    assert Firewall.from_dict(original.to_dict()) == original


def test_a_host_gets_no_firewall_unless_it_is_given_one():
    assert HostEntry(name="a.test", ip="10.0.0.1").firewall is None


def test_hosts_do_not_share_the_firewall_of_the_standard_hosts():
    first, second = HostTable(), HostTable()
    host = first.get_host("server.local")
    host.firewall = host.firewall.with_rule(rule("deny", 80), position=0)
    assert second.get_host("server.local").firewall != host.firewall
    assert HostTable().get_host("server.local").firewall.check("tcp", 80) != "deny"


def test_the_host_table_with_its_firewalls_survives_a_save(tmp_path):
    path = tmp_path / "network.json"
    hosts = HostTable()
    hosts.add_host("pc.local", "192.168.1.50")
    hosts.get_host("pc.local").firewall = Firewall(rules=(rule("reject", 22, host="192.168.1.2"),), policy="allow")
    save_network(path, hosts, None)

    loaded, _, _, _ = load_network(path)

    assert loaded.list_hosts() == hosts.list_hosts()
    assert loaded.get_host("pc.local").firewall.check("tcp", 22, "192.168.1.2") == "reject"
    assert loaded.get_host("server.local").firewall == hosts.get_host("server.local").firewall


def test_a_host_saved_without_a_firewall_still_loads(tmp_path):
    path = tmp_path / "network.json"
    path.write_text(json.dumps({"hosts": {"old.test": {"name": "old.test", "ip": "10.0.0.1"}}}), encoding="utf-8")
    loaded, _, _, _ = load_network(path)
    assert loaded.get_host("old.test").firewall is None


@pytest.mark.parametrize("firewall", [
    {"policy": "alow"},
    {"rules": [{"protocol": "tcp", "port": 22, "action": "drop"}]},
    {"rules": [{"protocol": "tcp"}]},
])
def test_a_corrupt_firewall_in_the_save_falls_back_to_the_defaults(tmp_path, firewall):
    path = tmp_path / "network.json"
    path.write_text(json.dumps({"hosts": {"a.test": {"name": "a.test", "ip": "10.0.0.1", "firewall": firewall}}}),
                    encoding="utf-8")
    loaded, gateway, _, _ = load_network(path)
    assert loaded.list_hosts() == HostTable().list_hosts() and gateway is None


# --- matching_rule ---

def test_matching_rule_names_the_rule_that_decides():
    narrow, wide = rule("allow", host="192.168.1.2"), rule("deny")
    firewall = Firewall(rules=(narrow, wide), policy="allow")
    assert firewall.matching_rule("tcp", 22, "192.168.1.2") is narrow
    assert firewall.matching_rule("tcp", 22, "10.0.0.9") is wide
    assert firewall.matching_rule("tcp", 80) is None


# --- what a host shows on a port ---

def guarded(firewall):
    return HostEntry(name="a.test", ip="10.0.0.1", services=(Service("tcp", 22, "ssh"),), firewall=firewall)


@pytest.mark.parametrize("firewall,listening,silent", [
    (None, "open", "closed"),
    (Firewall(policy="allow"), "open", "closed"),
    (Firewall(policy="deny"), "filtered", "filtered"),
    (Firewall(policy="reject"), "closed", "closed"),
])
def test_the_port_state_follows_firewall_and_services(firewall, listening, silent):
    host = guarded(firewall)
    assert (host.port_state("tcp", 22), host.port_state("tcp", 80)) == (listening, silent)


def test_an_allow_rule_does_not_open_a_port_without_a_service():
    host = guarded(Firewall(rules=(rule("allow", 22), rule("allow", 80)), policy="deny"))
    assert (host.port_state("tcp", 22), host.port_state("tcp", 80)) == ("open", "closed")


def test_the_port_state_depends_on_the_source():
    host = guarded(Firewall(rules=(rule("allow", host="192.168.1.2"),), policy="deny"))
    assert host.port_state("tcp", 22, "192.168.1.2") == "open"
    assert host.port_state("tcp", 22, "192.168.1.3") == "filtered"
