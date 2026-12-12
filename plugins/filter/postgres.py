"""Strict PostgreSQL role contracts and format-specific escaping."""
import ipaddress
import math
import re
from ansible.errors import AnsibleFilterError


def fail(message):
    raise AnsibleFilterError(message)


def text(value):
    if not isinstance(value, str) or not value or any(c in value for c in '\x00\r\n'):
        fail('Expected a nonempty single-line string')
    return value


def postgres_conf(value):
    if isinstance(value, bool):
        return 'on' if value else 'off'
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            fail('Configuration numbers must be finite')
        return str(value)
    if value == "":
        return "''"
    return "'" + text(value).replace('\\', '\\\\').replace("'", "''") + "'"


def postgres_conninfo(value):
    return "'" + text(value).replace('\\', '\\\\').replace("'", "\\'") + "'"


def postgres_pgpass(value):
    return text(value).replace('\\', '\\\\').replace(':', '\\:')


def postgres_hba(value):
    return '"' + text(value).replace('"', '""') + '"'


def postgres_contract(topology, config, hba, inventory, hostname, tls=False):
    if not isinstance(topology, dict) or set(topology) != {'primary', 'primary_address', 'replicas'}:
        fail('postgres_topology requires primary, primary_address and replicas')
    primary = text(topology['primary'])
    address = text(topology['primary_address'])
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', address):
        fail('primary_address must be a hostname or IP address')
    replicas = topology['replicas']
    if not isinstance(replicas, list):
        fail('replicas must be a list')
    hosts, slots = [primary], []
    for replica in replicas:
        if not isinstance(replica, dict) or set(replica) != {'host', 'slot'}:
            fail('Each replica requires exactly host and slot')
        hosts.append(text(replica['host']))
        slot = text(replica['slot'])
        if not re.fullmatch(r'[a-z0-9_]{1,63}', slot):
            fail('Replication slots require 1-63 lowercase letters, digits or underscores')
        slots.append(slot)
    if len(hosts) != len(set(hosts)) or len(slots) != len(set(slots)):
        fail('Topology hosts and replica slots must be unique')
    if any(host not in inventory for host in hosts) or hostname not in hosts:
        fail('Every member must exist in inventory; this host must be a member')
    if not isinstance(config, dict):
        fail('postgres_config must be a mapping')
    protected = {'data_directory', 'hba_file', 'ident_file', 'external_pid_file', 'unix_socket_directories', 'port', 'ssl', 'ssl_cert_file', 'ssl_key_file', 'ssl_ca_file', 'primary_conninfo', 'primary_slot_name', 'restore_command', 'recovery_target', 'recovery_target_action', 'include', 'include_dir', 'include_if_exists'}
    for key, value in config.items():
        if not re.fullmatch(r'[a-z][a-z0-9_]*', key) or key in protected or key.startswith('recovery_'):
            fail('Unsafe or role-managed configuration key: ' + str(key))
        postgres_conf(value)
    if config.get('wal_level') != 'replica' or config.get('hot_standby') is not True:
        fail('wal_level=replica and hot_standby=true are required')
    if config.get('password_encryption') != 'scram-sha-256':
        fail('SCRAM password encryption is required')
    for key, minimum in [('max_wal_senders', len(replicas) + 2), ('max_replication_slots', len(replicas))]:
        value = config.get(key)
        if (not isinstance(value, int) or isinstance(value, bool)) or not minimum <= value <= 100:
            fail(key + ' must be an integer between required capacity and 100')
    if not re.fullmatch(r'[1-9][0-9]*(MB|GB)', str(config.get('max_slot_wal_keep_size', ''))):
        fail('Set a finite positive max_slot_wal_keep_size with MB or GB units')
    if config.get('synchronous_standby_names', '') != '':
        fail('This version supports asynchronous replication only')
    if not isinstance(hba, list):
        fail('postgres_hba must be an ordered list')
    for rule in hba:
        if (not isinstance(rule, dict) or not {'database', 'user', 'address'} <= set(rule)
                or set(rule) - {'database', 'user', 'address', 'standby'}):
            fail('Each HBA rule requires database, user and address; only optional standby is allowed')
        if 'standby' in rule and not isinstance(rule['standby'], bool):
            fail('HBA standby must be a boolean')
        for key in ['database', 'user']:
            text(rule[key])
        try:
            ipaddress.ip_network(rule['address'], strict=True)
        except ValueError:
            fail('HBA addresses must be explicit canonical CIDR networks')
    return {'role': 'primary' if hostname == primary else 'replica', 'primary': primary, 'members': hosts,
            'slot': next((r['slot'] for r in replicas if r['host'] == hostname), ''), 'tls': bool(tls)}


class FilterModule:
    def filters(self):
        return {name: value for name, value in globals().items() if name.startswith('postgres_') and callable(value)}


def postgres_admin_contract(users, memberships, databases, schemas, grants, defaults):
    def entries(values, required, optional=()):
        if not isinstance(values, list):
            fail('Administration inputs must be lists')
        for item in values:
            if not isinstance(item, dict) or not set(required) <= set(item) or set(item) - set(required) - set(optional):
                fail('Invalid administration entry keys')
            if item.get('state', 'present') != 'present':
                fail('Deletion and revocation are not implemented')
    def identifier(value):
        if not isinstance(value, str) or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', value):
            fail('Administration names require lowercase SQL identifiers (maximum 63 characters)')
    entries(users, ['name'], ['password', 'flags', 'state'])
    for user in users:
        identifier(user['name'])
    if len({user['name'] for user in users}) != len(users):
        fail('Duplicate administration user')
    entries(memberships, ['groups', 'members'])
    for item in memberships:
        for key in ['groups', 'members']:
            if not isinstance(item[key], list) or not item[key]:
                fail('Membership lists cannot be empty')
            for name in item[key]:
                identifier(name)
    entries(databases, ['name', 'owner'], ['encoding'])
    entries(schemas, ['database', 'name', 'owner'])
    for item in databases + schemas:
        for key in ['name', 'owner', 'database']:
            if key in item:
                identifier(item[key])
    entries(grants, ['database', 'type', 'objects', 'roles', 'privileges'], ['schema'])
    entries(defaults, ['database', 'objects', 'roles', 'privileges', 'schema', 'creator_roles'])
    if any(item['type'] == 'default_privs' for item in grants):
        fail('Use postgres_default_privileges for additive default privileges')
    for item in grants + defaults:
        identifier(item['database'])
        if 'schema' in item:
            identifier(item['schema'])
        if item.get('type', 'default_privs') not in ['database', 'schema', 'table', 'sequence', 'function', 'default_privs']:
            fail('Unsupported grant object type')
        for key in ['objects', 'roles', 'privileges', 'creator_roles']:
            if key in item:
                text(item[key])
    for item in defaults:
        allowed = {'TABLES': {'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN'},
                   'SEQUENCES': {'USAGE', 'SELECT', 'UPDATE'}, 'FUNCTIONS': {'EXECUTE'}}
        if item['objects'] not in allowed:
            fail('Default privileges support one of TABLES, SEQUENCES or FUNCTIONS')
        if not set(item['privileges'].split(',')) <= allowed[item['objects']]:
            fail('Default privileges require explicit allowed privilege names, not ALL')
        for key in ['roles', 'creator_roles']:
            for name in item[key].split(','):
                identifier(name)
    return True

