"""Normalize an explicit list of UFW allow rules before changes."""

import ipaddress
from collections.abc import Mapping

from ansible.errors import AnsibleFilterError


def _address(value, field, index):
    if not isinstance(value, str):
        raise AnsibleFilterError(f"ufw_rules[{index}].{field} must be IP/CIDR text")
    try:
        # UFW expects a plain IP for one host, or a canonical IP network.
        if "%" in value:
            raise ValueError("IPv6 zone identifiers are not supported")
        if "/" in value:
            if not value.rsplit("/", 1)[1].isascii() or not value.rsplit("/", 1)[1].isdecimal():
                raise ValueError("use a numeric CIDR prefix")
            return ipaddress.ip_network(value, strict=True)
        ip = ipaddress.ip_address(value)
        return ipaddress.ip_network(f"{ip}/{ip.max_prefixlen}")
    except ValueError as exc:
        raise AnsibleFilterError(f"ufw_rules[{index}].{field} must be a host IP or a canonical CIDR") from exc


def _render(network):
    if network.prefixlen == network.max_prefixlen:
        return str(network.network_address)
    return str(network)


def ufw_inbound_rules(rules, allow_any_source):
    if not isinstance(rules, list) or not isinstance(allow_any_source, bool):
        raise AnsibleFilterError("ufw_rules must be a list and ufw_allow_any_source must be a boolean")
    normalized, seen = [], {}
    for i, rule in enumerate(rules):
        if not isinstance(rule, Mapping) or not {"from", "port"} <= rule.keys() or rule.keys() - {"from", "to", "port", "proto", "state"}:
            raise AnsibleFilterError(f"ufw_rules[{i}] requires from and port; only to, proto and state are optional")
        port = rule["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise AnsibleFilterError(f"ufw_rules[{i}].port must be an integer in 1..65535")
        proto = rule.get("proto", "tcp")
        if proto not in ("tcp", "udp"):
            raise AnsibleFilterError(f"ufw_rules[{i}].proto must be tcp or udp")
        source = _address(rule["from"], "from", i)
        dest = _address(rule["to"], "to", i) if "to" in rule else None
        state = rule.get("state", "present")
        if state not in ("present", "absent"):
            raise AnsibleFilterError(f"ufw_rules[{i}].state must be present or absent")
        if state == "absent" and proto == "tcp" and port == 22:
            raise AnsibleFilterError("ufw does not remove TCP/22 rules; revoke access separately with console access")
        if state == "present" and not source.prefixlen and not allow_any_source:
            raise AnsibleFilterError(f"ufw_rules[{i}] opens access from all addresses; set ufw_allow_any_source explicitly")
        if dest is not None and source.version != dest.version:
            raise AnsibleFilterError(f"ufw_rules[{i}] source and destination IP families differ")
        key = (_render(source), _render(dest) if dest is not None else "any", port, proto)
        if key in seen and seen[key] != state:
            raise AnsibleFilterError(f"ufw_rules[{i}] requests both presence and absence of the same rule")
        if key not in seen:
            seen[key] = state
            normalized.append({
                "from": key[0], "to": key[1], "port": port, "proto": proto,
                "family": source.version, "state": state,
            })
    # Install replacements before removing old access.
    return sorted(normalized, key=lambda rule: rule["state"] == "absent")


class FilterModule:
    def filters(self):
        return {"ufw_inbound_rules": ufw_inbound_rules}
