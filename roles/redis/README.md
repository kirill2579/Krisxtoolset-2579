# Standalone Redis

`krisx.ops.redis` configures and starts the Ubuntu 24.04 distro Redis 7.0
service under systemd. First install `redis-server` and `redis-tools`, for
example with `krisx.ops.pkg_install`. This role does not install packages or
manage HA, clients, repositories, data migration or firewall rules.

| Input | Default | Purpose |
| --- | --- | --- |
| `redis_bind` | `['127.0.0.1']` | Nonempty list of loopback addresses, or specific RFC1918 IPv4 addresses with explicit opt-in. |
| `redis_allow_plaintext_private_bind` | `false` | Opt in to authenticated plaintext on explicitly listed RFC1918 IPv4 addresses. |
| `redis_port` | `6379` | TCP port as an integer. |
| `redis_config` | `{}` | Explicit Redis directives. Quote YAML scalars such as `'yes'` and `'no'`; lists repeat a directive. |
| `redis_adopt_existing_config` | `false` | Explicit consent to replace an unmanaged configuration, including the package default. |
| `redis_service_enabled` | `true` | Start at boot; the role starts Redis even if boot enablement is off. |
| `redis_lxc_disable_private_users` | `false` | Explicit LXC compatibility exception. Leave off unless required by the target. |

The role writes a complete `redis.conf`, not a merge. Before opting in to
adoption, review and back up the existing configuration and data. Set memory
and persistence for the actual workload. Keep any required credentials in
your own encrypted variables, not in the playbook. A failed restart can
restore the previous configuration and retry once; this does not roll back
data or systemd drop-ins.

See [the standalone example](../../examples/redis.yml). It targets a dedicated
test group and leaves adoption disabled until you explicitly opt in.

## Private listener without TLS

Default behavior remains loopback-only. If you intend to use a trusted
private network, add the instance's exact RFC1918 address to `redis_bind` and
set `redis_allow_plaintext_private_bind: true`. Wildcard, public, link-local
and IPv6 non-loopback addresses are rejected. The role keeps protected mode
on and requires `user: ['default off', ...]` with an explicit on/off status
for each named user and a Redis SHA-256 password hash for every enabled user.
It does not accept an external ACL file or `requirepass` in this mode.

Authentication does not encrypt passwords or data on the wire. Configure the
host/network firewall before enabling this listener: allow only the required
application source addresses, and do not forward this port from a public IP.
Use separate least-privilege ACL users with explicit key prefixes and commands.
Keep each plaintext password in Vault (never substitute a sample password).

    redis_bind: ['127.0.0.1', '10.20.30.10']
    redis_allow_plaintext_private_bind: true
    redis_config:
      user:
        - 'default off'
        - 'monitor on #{{ vault_redis_monitor_password | hash("sha256") }} resetkeys resetchannels -@all +ping +info'

The example permits monitoring only; define your real application user's
permissions separately.
