# postgres_admin

Explicit SQL administration and optional HBA for an already running PostgreSQL
cluster (default version 18, instance label `main`). Put settings in the target group's `group_vars`; list this role
explicitly in a playbook. There are no role dependencies, inventory discovery,
installer calls, topology orchestration or automatic application to any group.

```yaml
# A playbook contains only its target and ordered roles.
- hosts: database_group
  roles:
    - krisx.ops.postgres_admin
```

See the [playbook example](../../examples/postgres_admin.yml) and
[example group variables](examples/group_vars.yml). On Ubuntu 24.04 with the
PGDG packages already installed, install `python3-psycopg2` separately and
verify the existing `18/main` instance with `pg_lsclusters`. The default
connection uses local peer authentication as the OS user `postgres`. Do not
include the collection lifecycle role `krisx.ops.postgres` in this play.
Install `community.postgresql` as declared in the collection metadata on the controller and psycopg on the managed host. The role connects locally as
the configured OS/database account (default `postgres`) using existing local authentication; it does not install
packages, start/restart PostgreSQL or create a cluster. Run as root or with become.

Run only the intended host with your own inventory and Vault file:

```sh
ansible-playbook -i inventory.yml examples/postgres_admin.yml \
  --limit db-01 -e @secrets/vault.yml --ask-vault-pass
```

This is a separate management play, not a provisioning step. Make sure the
inventory assigns the intended host to `postgres_hosts` and that no package,
replication or lifecycle tasks are included in the same play.

## Cluster selection

Shared settings are `postgres_version` (`'18'`), `postgres_cluster` (`main`),
`postgres_port` (`5432`), `postgres_socket_dir` (`/var/run/postgresql`),
`postgres_data_dir` and `postgres_config_dir`. The directory defaults derive from
the version and cluster name on Linux. FreeBSD requires explicit data/config/socket directories.
`postgres_config_file` and `postgres_hba_file` default to `postgresql.conf` and
`pg_hba.conf` under `postgres_config_dir`; set them explicitly for a different layout.
`postgres_os_user` chooses the existing OS account for become, and
`postgres_admin_login_user` chooses the existing DB administrator (defaults to the OS
account). `postgres_admin_become_method: null` inherits the play/inventory method;
set it explicitly only when another already-authorized become method is needed
for the SQL OS account. Before changes, live major version, config file,
data directory, current administrator and SCRAM encryption must match. HBA
management also checks the active HBA path and TLS availability when enabled.
SQL changes are skipped on a live standby; requested HBA changes remain local.
Check mode is rejected rather than pretending SQL or reloads were verified.

## SQL declarations

These retain the existing `postgres` administration format:

- `postgres_users`: `name`, optional `flags`, `password`, `valid` / `valid_until`,
  `connection_limit`,
  and `state: present|update|absent`. Default `present` creates a missing role only.
  It **does not reset an existing role's password, flags, expiry or connection limit**. `update`
  requires an existing role and changes only explicit fields. Matching SCRAM
  passwords retain their verifier. `valid: '+1h'` renews relative to the database
  clock on each update; an absolute zoned `valid_until` is idempotent.
  `connection_limit` accepts a YAML integer from `-1` to `2147483647`.
  It limits the login role's concurrent PostgreSQL connections across databases on
  this instance. `-1` removes the limit, `0` prevents new connections for a
  non-superuser, and omitting the field leaves the limit untouched. Existing
  sessions are not terminated; superusers are exempt. This is not a PgBouncer
  client limit.

  To set only the limit on an existing role:

  ```yaml
  postgres_users:
    - name: app_login
      state: update
      connection_limit: 5
  ```

- `postgres_databases`: `name`, `owner`, optional `encoding` and
  `state: present|absent`. Existing `present` databases keep their owner/encoding.
- `postgres_memberships`: explicit `groups` and `members` lists, optional
  `state: present|absent`. Unlisted memberships are not purged.
- `postgres_schemas`: `database`, `name`, `owner`. Existing schema ownership may
  change to the explicitly requested owner, matching the existing role.
- `postgres_grants`: `database`, `type`, `objects`, `roles`, `privileges`, optional
  `schema`. Grants are additive; no global revoke or object cleanup.
- `postgres_default_privileges`: `database`, `schema`, `creator_roles`, `roles`,
  `objects: TABLES|SEQUENCES|FUNCTIONS`, and explicit `privileges`. Additive only.

New login passwords must be stable Vault values of at least 20 characters.
`postgres_allow_superuser_management: true` is required for explicit superuser
creation/update. Replication logins are configured separately by `postgres_replica`;
application declarations do not gain the `REPLICATION` flag.

**Deletion is destructive and only occurs for explicitly named `state: absent`
users/databases.** Missing declarations never imply deletion. No `FORCE`,
`CASCADE`, connection termination, `DROP OWNED` or `REASSIGN OWNED` is used.
Native PostgreSQL dependency/active-session errors stop the play. SQL operations
across multiple objects are not one transaction; earlier successful changes are
not rolled back if a later operation fails. Review deletion declarations first.

## HBA ownership

`postgres_admin_manage_hba` is **false by default**, even when HBA lists exist.
Enable it explicitly and declare ordered `postgres_hba` / `postgres_local_hba`
entries. Their format is unchanged: `database`, `user`, network `address` for
host rules, optional `state: present|absent` and `standby: true`.

The role places one `KRISX POSTGRES_ADMIN` block at the beginning of the current
HBA file. It preserves all lines and file permissions outside that block. The
block always starts with `local all <postgres_os_user> peer`; managed peer HBA
requires identical OS and DB administrator names. The default remains
`local all postgres peer`. Requested application rules
use SCRAM. Network rules use `hostssl` when `postgres_tls_enabled: true`, otherwise
`host`. Canonical explicit CIDR networks are required. `standby: true` entries
appear only on servers currently in recovery.

The managed block has precedence over later unmanaged rules. Removing an entry
or setting it absent removes it **only from this block**; it does not revoke any
equivalent rule elsewhere. Disabling management leaves the existing block alone.
This deliberately does not adopt, erase or rewrite a pre-existing HBA policy.

Candidate syntax is checked using `pg_hba_file_rules` before reload. Explicit HBA
management reloads on every invocation, even when file content is unchanged, so a
retry after an interrupted write applies the on-disk policy. The same postmaster
must remain running; no restart is used. Parse/reload failures
restore the original bytes and mode; recovery reload is attempted only after a
candidate reload was attempted. Recovery signaling is not a guarantee of client
access: inspect PostgreSQL logs after a failure. No restart is issued.

## Optional PgBouncer lookup

Existing `postgres_pgbouncer_lookup_*` fields remain supported and disabled by
default. When explicitly enabled, create the dedicated auth login and database
first; the role then provisions the marked lookup owner, gate, schema and function
**before granting application membership in the gate**. Do not separately create
the lookup owner/gate as unmarked `postgres_users` entries. Existing marked lookup
objects retain compatibility and unowned/unsafe objects are rejected. This option
does not configure or restart PgBouncer.

## Compatibility and verification

This role is an additive extraction, not a replacement of the legacy `postgres`
role. Existing playbooks, inventories and lifecycle role files are unchanged. Moving an
existing cluster to it is a separate reviewed migration; do not silently swap its
playbook role. All lists default to empty and an empty role invocation performs no
SQL or HBA changes.

Tests `tests/test_postgres_admin_role_*.py` exercise contracts, password/expiry
behavior, real Ansible dispatch with synthetic SQL transport, HBA preservation,
reload/rollback and new lookup-before-membership ordering. Optional native PG18
tests use disposable local data directories only; they require
`POSTGRES_TEST_BINDIR`. They never connect to inventory or a supplied DSN.


## FreeBSD 15+ management-only profile

FreeBSD **hosts** running version 15 or later are supported by this management
path. Packages, Python, its psycopg driver, the OS account, PostgreSQL and the
initialized cluster must already exist. The controller also needs the declared
`community.postgresql` collection. This role does not use `pkg`, ports, pip,
`initdb`, rc.conf, service enable/start/restart or create a cluster. The first SQL
probe runs with the selected local Python/account and must succeed **before any
SQL mutation or HBA write**; missing drivers, authentication failures and a stopped
server are errors, never reasons to install or start anything. SQL administration
requires a running selected instance; a stopped instance stays stopped.

Example **operator configuration**, not an installer or inferred layout:

```yaml
ansible_python_interpreter: /usr/local/bin/python3.11  # Installed beforehand.
postgres_version: '18'
postgres_os_user: postgres                         # Existing OS service account.
postgres_admin_login_user: postgres                # Existing DB administrator.
postgres_data_dir: /var/db/postgres/data18
postgres_config_dir: /usr/local/etc/postgresql18
postgres_config_file: /usr/local/etc/postgresql18/postgresql.conf
postgres_hba_file: /usr/local/etc/postgresql18/pg_hba.conf
postgres_socket_dir: /tmp
postgres_port: 5432
```

Use the actual values from the host; no FreeBSD data/config/socket layout is
assumed. Set different socket/port/paths in each invocation for multiple existing
instances. The role does not discover or reconfigure the rc service. Ensure become
to `postgres_os_user` is possible with the playbook's selected method; it is
independent of the SSH login user. **SSH `admin` plus `become_method: su` and only
the root password does not automatically provide this:** Ansible su targets the
configured DB OS account directly. Use an already-authorized way to become that
account (for example root SSH, or explicitly configured sudo access with
`postgres_admin_become_method: sudo`), or a manually
provisioned local DB administrator matching the chosen OS account. Do not unlock
the service account or add temporary trust rules merely to make automation work. No password or temporary `trust` HBA is created for bootstrap.
If a separate DB login requires an existing `pg_ident` mapping, leave HBA management
disabled: this role intentionally does not invent or manage identity mappings.

Offline tests cover the FreeBSD branch, configurable accounts and file paths,
unsupported versions, stopped-server failure, default Linux behavior and the HBA
rollback flow using synthetic SQL transport. **These are not a native FreeBSD
acceptance result.** On a disposable FreeBSD host verify the real Python driver,
local authentication, custom paths, primary/standby checks, a repeated run and
HBA reload while preserving the postmaster PID. Keep a working administrative
connection while testing HBA. TLS issuance remains a separate controller-only
stage; this role only checks the live `ssl` setting when managed TLS HBA is requested.


### SSH admin to PostgreSQL on FreeBSD: use sudo with pipelining

For the tested SSH `admin` deployment, scope these variables to the FreeBSD
administration play (not to all Linux hosts):

```yaml
ansible_pipelining: true
postgres_admin_become_method: sudo
```

Keep `ANSIBLE_KEEP_REMOTE_FILES=false` (the default) and use synchronous Python
modules over SSH. `su` does not support pipelining in Ansible; changing only the
become method to `sudo` without enabling pipelining does not fix temporary-module
ACL failures. The existing sudo policy must already permit running as the selected
`postgres_os_user`; this role does not grant sudo permissions. Do not enable
world-readable temporary files, add shared-group access, change filesystem ACLs,
unlock the database OS account, or add temporary HBA trust as a workaround.

The role's first SQL probe must pass before SQL mutation or HBA replacement. A
successful native sudo/pipelining read-only test was reported on the pilot on
November 18, 2026; this confirms transport for that host, not acceptance of all
administration or HBA operations. If pipelining is disabled by controller settings
or the connection plugin, stop and fix that transport rather than weakening access.
These settings are deliberately not imposed globally by the role. Native HBA,
rollback and repeat-run acceptance remain required before production use.
