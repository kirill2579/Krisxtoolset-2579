# KrisX Ops Ansible Collection

A selected set of Ansible roles for explicit Linux host configuration. The
collection requires **ansible-core 2.19 or newer** on the controller and
managed Linux hosts with Python and the privileges needed by each role.

| Role | Purpose and scope |
| --- | --- |
| `krisx.ops.system_update` | Package upgrades and timezone on Debian/Ubuntu (APT) and Red Hat-family targets (DNF). Defaults to UTC; reboot is opt-in and platform-dependent. |
| `krisx.ops.users` | Local users, groups, public SSH keys, SSH principals and explicit sudo rules on Debian/Red Hat families. Install `sudo` before managing sudo rules. Optional deployment files must be supplied by the caller. |
| `krisx.ops.sshd` | Validate and manage an explicitly supplied OpenSSH server configuration, including optional Match blocks and SSH CA public keys. Keep console access and confirm a fresh login before closing the existing connection. |
| `krisx.ops.php` | Versioned PHP CLI and FPM on Ubuntu 22.04/24.04. Set the desired versions and package source; disable `php_manage_repository` if using the OS repositories or your own managed source. |
| `krisx.ops.phpfpm_exporter` | Metrics for existing PHP-FPM pools on Debian/Ubuntu with systemd. Defaults to loopback. See the [role guide](roles/phpfpm_exporter/README.md). |
| `krisx.ops.nginx` | Install and configure nginx on APT-based Linux. Supply `nginx_vhost_file` and `nginx_conf` explicitly. |
| `krisx.ops.nginx_proxy` | Dedicated HTTP reverse proxy on Ubuntu 24.04 with named upstreams, optional TLS, and proxy error pages. See the [role guide](roles/nginx_proxy/README.md). |
| `krisx.ops.nginx_proxy_acme` | Issue and renew Let's Encrypt certificates for a dedicated Nginx proxy using HTTP-01. See the [role guide](roles/nginx_proxy_acme/README.md). |
| `krisx.ops.haproxy_proxy` | Dedicated HAProxy on Ubuntu 24.04 with active HTTP upstream checks, per-vhost maintenance and optional TLS. See the [role guide](roles/haproxy_proxy/README.md). |
| `krisx.ops.postgres` | Explicit PostgreSQL 18 lifecycle on Ubuntu 24.04 with systemd. Default action validates without changes. See the [role guide](roles/postgres/README.md). |
| `krisx.ops.postgres_config` | Tune an existing distro PostgreSQL cluster. Reload by default; does not install, initialize or start PostgreSQL. See the [role guide](roles/postgres_config/README.md). |
| `krisx.ops.postgres_admin` | SQL administration for an existing PostgreSQL cluster, including distro `18/main`. Does not install, bootstrap or manage replication. See the [role guide](roles/postgres_admin/README.md). |
| `krisx.ops.redis` | Configure standalone distro Redis on Ubuntu 24.04 with systemd; loopback by default, explicit authenticated private listener supported. See the [role guide](roles/redis/README.md) and [standalone example](examples/redis.yml). |
| `krisx.ops.mongodb` | **Experimental:** MongoDB 7.0, exactly three Ubuntu 22.04 amd64 nodes with AVX and caller-supplied TLS and secrets. Not a single-node installer and not for Ubuntu 24.04. |
| `krisx.ops.fluent_bit` | Ship file logs matched by glob directly to private S3 with a bounded disk spool and tunable upload interval. See the [role guide](roles/fluent_bit/README.md). |
| `krisx.ops.pkg_repo` | Manage explicit APT repositories with scoped signing keys and required key checksums. |
| `krisx.ops.pkg_install` | Install explicitly listed packages; an empty list makes no package changes. |
| `krisx.ops.ufw` | Manage explicit inbound UFW allow rules on Ubuntu, with opt-in disable and no reset. See the [role guide](roles/ufw/README.md). |

## Install from a checkout

Run these commands from the repository root:

```sh
ansible-galaxy collection build
ansible-galaxy collection install ./krisx-ops-0.1.10.tar.gz
```

Ansible installs the declared `ansible.posix`, `community.general` and
`community.postgresql` dependencies. If the controller is offline, make both available locally.
Use fully qualified role names as in the table above.

## Before applying

- Supply your own inventory and variables. The playbook in
  [examples/web.yml](examples/web.yml) is an Ubuntu 24.04 smoke test with a
  reserved example hostname. It installs PHP 8.3, a loopback Redis service for
  the sample pool, and nginx with a static response. It does not include a PHP
  application, accounts, or certificates.
- Start with a disposable host. Run
  `ansible-playbook -i inventory.yml examples/web.yml --syntax-check`,
  then target a single test host before a broader rollout.
- Run `pkg_repo` before `pkg_install` when the packages come from an
  additional repository. Verify the repository signing key fingerprint and
  the checksum of its exact key file independently before setting `key_checksum`.
- `users` and `sshd` are not coupled. Verify the new account and SSH login
  before switching authentication in `sshd`. Supply deployment scripts only
  via your own `users_deploy_files` directory if you opt in to that feature.
- The bundled PHP pool template uses Redis sessions. Supply a reachable Redis
  endpoint and the matching PHP Redis extension, or provide your own pool template.
- For `mongodb`, start with its read-only `mongodb_action: validate` on
  the intended three hosts. The role rejects Ansible check mode. Set
  `mongodb_members`, `mongodb_replica_set`, `mongodb_bind_ip`, TLS file
  paths, and the shared keyfile and admin credentials using your own
  secured variables. Do not run install on an existing MongoDB host.

Each role's `roles/<role>/defaults/main.yml` lists its defaults. Keep actual
inventory, credentials, hostnames, and private keys in your own project.
