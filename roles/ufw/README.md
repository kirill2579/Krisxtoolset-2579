# krisx.ops.ufw

Manages explicit inbound TCP/UDP allow rules on Ubuntu with UFW installed.
Run as root or with become. Do not edit the same firewall concurrently.

```yaml
ufw_state: keep
ufw_rules:
  - { from: '192.0.2.10/32', to: '198.51.100.21', port: 5432 }
  - { from: '192.0.2.11/32', to: '198.51.100.21', port: 5432, state: absent }
```

In the default `keep` mode, an empty list does nothing. A nonempty list
requires active UFW. Each rule needs a source IP or canonical CIDR and
an integer destination port. The destination defaults to any local address
of the source address family, protocol defaults to TCP, and rule state to
`present`. IPv6 rules require IPv6 enabled in the UFW configuration.
A new allow from `0.0.0.0/0` or `::/0` requires the explicit opt-in
`ufw_allow_any_source: true`.

The role adds before deleting. A rule is removed only by an exact
`state: absent` entry matching the original source, destination, port and
protocol. Omitting an entry does not remove it. No policy or forwarding
changes, no reset, and no rule deletion by number. Revoking TCP/22 is not
supported; for nonstandard SSH ports, leave the management path open and
keep console access. UFW still uses its normal rule order.

`ufw_state: disabled` explicitly disables UFW now and on boot. This may
expose every listening service reachable through the network. It preserves
stored rules, ignores `ufw_rules` for that run, and does not change any
cloud firewall or application authentication. Returning to `keep` does
**not** re-enable UFW. Before restoring it with `sudo ufw enable`, use
console access and verify the stored rules allow management access; then
test a fresh SSH connection.

Start with one host. Use Ansible check mode first, inspect
`sudo ufw status numbered`, then test access from the intended source.
Replace the documentation addresses with the actual addresses; if NAT
is in use, specify the source IP seen by the destination.
