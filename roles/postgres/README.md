# postgres

Explicit PostgreSQL 18 lifecycle role for Ubuntu 24.04 LTS with systemd.
It owns one standalone cluster at `/var/lib/postgresql/18/krisx`,
configures it under `/etc/postgresql/18/krisx`, and manages it with
`postgres-krisx.service`. Do not use the distribution cluster service
to operate this cluster. Ansible Core 2.19+ and the collection's declared
`community.postgresql` dependency are required.

The default `postgres_action: validate` is non-mutating. See
[the standalone example](../../examples/postgres.yml). Choose the inventory
hostname explicitly and set `postgres_topology.replicas: []` for one VM.
The default listener is loopback and no network HBA entries are enabled.

| Action | Purpose |
| --- | --- |
| `validate` | Validate the Ubuntu platform, declared topology and configuration. |
| `install` | Install PostgreSQL 18, client, ACL and psycopg2. Requires a verified PGDG candidate and disabled automatic Debian main cluster creation. On a dedicated clean VM, the opt-in `postgres_manage_pgdg: true` prepares these prerequisites. |
| `bootstrap` | Initialize an empty primary or clone an empty replica. Refuses existing or partial data. Requires Vault-backed `postgres_superuser_password` and `postgres_replication_password` (each at least 20 characters). |
| `status` | Verify the live major version, system identifier and recovery state. |
| `configure` | Apply the main configuration (may restart). Requires an independently verified `postgres_expected_system_identifier`. |
| `configure_hba` | Validate, load, and check only the HBA configuration, with rollback on error. Requires the same verified identifier. |
| `admin` | Add declared roles, memberships, databases, schemas and grants on the verified primary. No DROP or revoke operations. |

For a fresh host, run `validate`, then `install`, then `bootstrap`
with encrypted Vault variables, then `status`. Limit each invocation to
the intended inventory member. Do not enable PostgreSQL access from the
web or proxy by default; configure the listener, narrow HBA rules and host
firewall deliberately for the intended clients. SCRAM authentication does
not encrypt application traffic: use configured TLS when required.

This is a collection port of the [upstream role and full reference](https://github.com/kirill2579/Krisxtoolset/tree/ec1d1559ae2302e151841c1b056d78fd757f461b/roles/postgres).
It does not manage failover, major migrations, or backups.
