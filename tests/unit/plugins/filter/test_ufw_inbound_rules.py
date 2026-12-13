import unittest
from ansible.errors import AnsibleFilterError
from ansible_collections.krisx.ops.plugins.filter.ufw_inbound_rules import ufw_inbound_rules


class UfwRuleTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(ufw_inbound_rules([], False), [])

    def test_normalize_and_dedupe(self):
        rules = [{"from": "192.0.2.10/32", "port": 5432}, {"from": "192.0.2.10", "port": 5432}]
        self.assertEqual(ufw_inbound_rules(rules, False), [
            {"from": "192.0.2.10", "to": "any", "port": 5432, "proto": "tcp", "family": 4, "state": "present"}
        ])

    def test_ipv6_udp(self):
        result = ufw_inbound_rules([{"from": "2001:db8:1::/64", "to": "2001:db8:2::1", "port": 123, "proto": "udp"}], False)
        self.assertEqual(result[0], {"from": "2001:db8:1::/64", "to": "2001:db8:2::1", "port": 123, "proto": "udp", "family": 6, "state": "present"})

    def test_public_requires_opt_in(self):
        for source in ("0.0.0.0/0", "::/0"):
            rules = [{"from": source, "port": 443}]
            with self.assertRaises(AnsibleFilterError):
                ufw_inbound_rules(rules, False)
            self.assertEqual(ufw_inbound_rules(rules, True)[0]["from"], source)

    def test_invalid_contract(self):
        base = {"from": "192.0.2.10", "port": 5432}
        for updates in (
            {"port": True}, {"port": 0}, {"port": 65536}, {"port": "22"},
            {"from": "192.0.2.10/24"}, {"from": "any"}, {"from": "fe80::1%eth0"},
            {"from": "192.0.2.0/255.255.255.0"}, {"to": "::1"},
            {"to": "localhost"}, {"proto": "any"}, {"delete": True},
        ):
            with self.subTest(updates=updates), self.assertRaises(AnsibleFilterError):
                ufw_inbound_rules([base, {**base, **updates}], False)
        for rules, opt_in in (({}, False), ([], "false"), ([None], False), ([{}], False)):
            with self.subTest(rules=rules, opt_in=opt_in), self.assertRaises(AnsibleFilterError):
                ufw_inbound_rules(rules, opt_in)

    def test_add_before_exact_removal(self):
        old = {"from": "0.0.0.0/0", "to": "198.51.100.21", "port": 5432, "state": "absent"}
        new = {"from": "192.0.2.10/32", "to": "198.51.100.21", "port": 5432}
        actual = ufw_inbound_rules([old, new, old], False)
        self.assertEqual([(x["from"], x["to"], x["state"]) for x in actual], [
            ("192.0.2.10", "198.51.100.21", "present"), ("0.0.0.0/0", "198.51.100.21", "absent")
        ])

    def test_conflicting_rules_are_rejected(self):
        present = {"from": "192.0.2.10", "port": 5432}
        absent = {"from": "192.0.2.10/32", "port": 5432, "state": "absent"}
        with self.assertRaisesRegex(AnsibleFilterError, "both presence and absence"):
            ufw_inbound_rules([present, absent], False)

    def test_invalid_state_and_ssh_removal_are_rejected(self):
        with self.assertRaisesRegex(AnsibleFilterError, "must be present or absent"):
            ufw_inbound_rules([{"from": "192.0.2.1", "port": 123, "state": "reset"}], False)
        with self.assertRaisesRegex(AnsibleFilterError, "does not remove TCP/22"):
            ufw_inbound_rules([{"from": "192.0.2.1", "port": 22, "state": "absent"}], False)
