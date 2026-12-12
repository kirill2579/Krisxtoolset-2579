"""Standalone administration contracts, adapted from the existing postgres role."""
import base64
import hashlib
import hmac
import os
import stringprep
import unicodedata
import ipaddress
import re
from datetime import datetime, timezone
from ansible.errors import AnsibleFilterError


def fail(message):
    raise AnsibleFilterError(message)

def text(value):
    if not isinstance(value, str) or not value or any(c in value for c in '\x00\r\n'):
        fail('Expected a nonempty single-line string')
    return value

def postgres_admin_hba_quote(value):
    return '"' + text(value).replace('"', '""') + '"'

def postgres_admin_local_hba_contract(rules):
    if not isinstance(rules, list):
        fail('postgres_local_hba must be an ordered list')
    seen = set()
    for rule in rules:
        if (not isinstance(rule, dict) or not {'database', 'user'} <= set(rule)
                or set(rule) - {'database', 'user', 'standby', 'state'}):
            fail('Each local HBA rule requires database and user; only optional standby and state are allowed')
        for key in ['database', 'user']:
            text(rule[key])
        if 'standby' in rule and not isinstance(rule['standby'], bool):
            fail('Local HBA standby must be a boolean')
        if rule.get('state', 'present') not in ['present', 'absent']:
            fail('Local HBA state must be present or absent')
        identity = (rule['database'], rule['user'], rule.get('standby', False))
        if identity in seen:
            fail('Duplicate or contradictory local HBA rule')
        seen.add(identity)
    return True

def postgres_admin_contract(users, memberships, databases, schemas, grants, defaults):
    def entries(values, required, optional=(), states=False):
        if not isinstance(values, list):
            fail('Administration inputs must be lists')
        for item in values:
            if not isinstance(item, dict) or not set(required) <= set(item) or set(item) - set(required) - set(optional):
                fail('Invalid administration entry keys')
            if states and item.get('state', 'present') not in (states if isinstance(states, tuple) else ('present', 'absent')):
                fail('Administration state must be present or absent')
    def identifier(value):
        if not isinstance(value, str) or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', value):
            fail('Administration names require lowercase SQL identifiers (maximum 63 characters)')
    def unique_names(values):
        if len({item['name'] for item in values}) != len(values):
            fail('Duplicate administration name, including conflicting states')
    entries(users, ['name'], ['password', 'flags', 'state', 'valid', 'valid_until', 'connection_limit'], ('present', 'absent', 'update'))
    for user in users:
        identifier(user['name'])
        postgres_admin_user_expiry(user)
        if 'connection_limit' in user:
            limit = user['connection_limit']
            if isinstance(limit, bool) or not isinstance(limit, int) or not -1 <= limit <= 2147483647:
                fail('connection_limit must be an integer from -1 through 2147483647')
            if user.get('state') == 'absent':
                fail('connection_limit cannot be combined with state=absent')
        if user.get('state') == 'update':
            if not {'password', 'flags', 'valid', 'valid_until', 'connection_limit'} & set(user):
                fail('state=update requires explicit password, flags, expiry or connection_limit')
            if 'password' in user:
                postgres_admin_update_password_contract(user['password'])
        if user.get('state') == 'absent' and {'valid', 'valid_until'} & set(user):
            fail('Expiry cannot be combined with state=absent')
    unique_names(users)
    absent_users = {x['name'] for x in users if x.get('state', 'present') == 'absent'}
    entries(memberships, ['groups', 'members'], ['state'], True)
    edges = set()
    for item in memberships:
        for key in ['groups', 'members']:
            if not isinstance(item[key], list) or not item[key]:
                fail('Membership lists cannot be empty')
            for name in item[key]:
                identifier(name)
        for group in item['groups']:
            for member in item['members']:
                if (group, member) in edges:
                    fail('Duplicate membership edge, including conflicting states')
                edges.add((group, member))
                if item.get('state', 'present') == 'present' and {group, member} & absent_users:
                    fail('Present membership references an explicitly absent role')
    entries(databases, ['name'], ['owner', 'encoding', 'state'], True)
    unique_names(databases)
    absent_dbs = {x['name'] for x in databases if x.get('state', 'present') == 'absent'}
    for item in databases:
        identifier(item['name'])
        if item.get('state', 'present') == 'present' and 'owner' not in item:
            fail('Present database requires its creation owner')
        if 'owner' in item:
            identifier(item['owner'])
        if item.get('state', 'present') == 'present' and item['owner'] in absent_users:
            fail('Present database references an explicitly absent owner')
        if 'encoding' in item:
            text(item['encoding'])
    entries(schemas, ['database', 'name', 'owner'])
    for item in schemas:
        for key in ['database', 'name', 'owner']:
            identifier(item[key])
        if item['database'] in absent_dbs or item['owner'] in absent_users:
            fail('Present schema references an explicitly absent database or owner')
    entries(grants, ['database', 'type', 'objects', 'roles', 'privileges'], ['schema'])
    entries(defaults, ['database', 'objects', 'roles', 'privileges', 'schema', 'creator_roles'])
    if any(item['type'] == 'default_privs' for item in grants):
        fail('Use postgres_default_privileges for additive default privileges')
    for item in grants + defaults:
        identifier(item['database'])
        if item['database'] in absent_dbs:
            fail('Grant references an explicitly absent database')
        if 'schema' in item:
            identifier(item['schema'])
        if item.get('type', 'default_privs') not in ['database', 'schema', 'table', 'sequence', 'function', 'default_privs']:
            fail('Unsupported grant object type')
        for key in ['objects', 'roles', 'privileges', 'creator_roles']:
            if key in item:
                text(item[key])
        if item.get('type') == 'database' and {s.strip().strip(chr(34)) for s in item['objects'].split(',')} & absent_dbs:
            fail('Database grant references an explicitly absent database object')
        for key in ['roles', 'creator_roles']:
            if key in item and {s.strip().strip(chr(34)) for s in item[key].split(',')} & absent_users:
                fail('Grant references an explicitly absent role')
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

def postgres_admin_lookup_dependencies(users, databases, enabled, database, auth, gate, owner):
    """Reject contradictory declarations, not particular system role names."""
    if enabled:
        if any(x.get('state', 'present') == 'absent' and x['name'] in {auth, gate, owner} for x in users):
            fail('Enabled lookup depends on a role explicitly declared absent; disable lookup first')
        if any(x.get('state', 'present') == 'absent' and x['name'] == database for x in databases):
            fail('Enabled lookup depends on a database explicitly declared absent; disable lookup first')
    return True

def postgres_admin_user_expiry(user):
    """Parse a deliberately small unambiguous grammar, never SQL expressions."""
    if 'valid' in user and 'valid_until' in user:
        fail('Use either valid or valid_until, not both')
    if 'valid_until' in user:
        value = user['valid_until']
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}(?::\d{2})?)', value):
            fail('valid_until requires a quoted absolute timestamp with explicit timezone')
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            # datetime accepts some noncanonical offsets; require a civil offset.
            suffix = re.search(r'([+-])(\d{2})(?::(\d{2}))?$', value)
            if suffix and (int(suffix[2]) > 23 or int(suffix[3] or 0) > 59):
                raise ValueError('Invalid timezone offset')
            canonical = parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')
        except (ValueError, OverflowError):
            fail('Invalid absolute expiry timestamp')
        return {'kind': 'absolute', 'value': canonical}
    if 'valid' in user:
        value = user['valid']
        match = re.fullmatch(r'\+([1-9][0-9]{0,9})([smhd])', value) if isinstance(value, str) else None
        if not match:
            fail('valid requires +<positive integer><s|m|h|d>')
        seconds = int(match[1]) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[match[2]]
        if seconds > 2147483647:
            fail('Relative expiry cannot exceed 2147483647 seconds')
        return {'kind': 'relative', 'seconds': seconds}
    return {'kind': 'none'}

def postgres_admin_plan(users, databases, memberships, existing_roles, existing_databases, allow_superuser=False):
    """Creation-only snapshot plan; never return existing PRESENT roles to a mutating module."""
    if not isinstance(allow_superuser, bool):
        fail('postgres_allow_superuser_management must be a boolean')
    roles, dbs = set(existing_roles), set(existing_databases)
    create_users = [dict(x, _expiry=postgres_admin_user_expiry(x)) for x in users if x.get('state', 'present') == 'present' and x['name'] not in roles]
    update_users = [dict(x, _expiry=postgres_admin_user_expiry(x)) for x in users if x.get('state') == 'update']
    if any(x['name'] not in roles for x in update_users):
        fail('state=update requires an existing role; no role will be created')
    valid_flags = {'LOGIN', 'NOLOGIN', 'INHERIT', 'NOINHERIT', 'CREATEDB', 'NOCREATEDB',
                   'CREATEROLE', 'NOCREATEROLE', 'SUPERUSER', 'NOSUPERUSER', 'NOREPLICATION', 'NOBYPASSRLS'}
    for user in create_users + update_users:
        if user.get('state') == 'update' and 'flags' not in user:
            continue
        raw = user.get('flags', 'NOLOGIN')
        if not isinstance(raw, str) or not raw or not set(raw.split(',')) <= valid_flags:
            fail('Unsupported creation flags')
        flags = raw.split(',')
        if len(flags) != len(set(flags)) or any('NO'+flag in flags for flag in flags):
            fail('Duplicate or contradictory creation flags')
        if 'SUPERUSER' in flags and not allow_superuser:
            fail('Creating or updating explicit SUPERUSER requires postgres_allow_superuser_management=true')
        if user.get('state') == 'update':
            continue
        if 'password' in user and (not isinstance(user['password'], str) or any(c in user['password'] for c in '\x00\r\n')):
            fail('Creation password must be a single-line string')
        # Default NOLOGIN is explicit. PostgreSQL CREATE USER otherwise defaults LOGIN.
        if 'NOLOGIN' not in flags:
            password = user.get('password')
            if not isinstance(password, str) or len(password) < 20 or any(c in password for c in '\x00\r\n'):
                fail('New LOGIN requires a stable Vault password of at least 20 characters')
    available_roles = roles | {x['name'] for x in create_users}
    revoke = []
    for item in memberships:
        if item.get('state', 'present') == 'absent':
            # Missing endpoints already imply that the edge is absent.
            for group in item['groups']:
                for member in item['members']:
                    if group in available_roles and member in available_roles:
                        revoke.append({'groups': [group], 'members': [member]})
    return {
        'create_users': create_users,
        'update_users': update_users,
        'create_databases': [x for x in databases if x.get('state', 'present') == 'present' and x['name'] not in dbs],
        'drop_databases': [x for x in databases if x.get('state', 'present') == 'absent' and x['name'] in dbs],
        'drop_users': [{'name': x['name'], 'state': 'absent'} for x in users if x.get('state', 'present') == 'absent' and x['name'] in roles],
        'revoke_memberships': revoke,
        'grant_memberships': [x for x in memberships if x.get('state', 'present') == 'present'],
    }

def postgres_admin_lookup_contract(enabled, database, schema, function,
                                      auth_user, gate_role, owner_role, excluded_roles,
                                      replication_user):
    if not isinstance(enabled, bool):
        fail('postgres_pgbouncer_lookup_enabled must be a boolean')
    if not enabled:
        return True
    values = [database, schema, function, auth_user, gate_role, owner_role, replication_user]
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', value):
            fail('Lookup identifiers require simple lowercase SQL names (1-63 characters)')
    if schema in ['public', 'information_schema'] or schema.startswith('pg_'):
        fail('Lookup requires a dedicated non-system schema')
    roles = [auth_user, gate_role, owner_role]
    if len(set(roles)) != 3 or any(r == 'postgres' or r == replication_user or r.startswith('pg_') for r in roles):
        fail('Lookup auth, gate and owner roles must be distinct non-system non-replication identities')
    if not isinstance(excluded_roles, list):
        fail('Lookup excluded roles must be a list')
    for value in excluded_roles:
        if not isinstance(value, str) or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', value):
            fail('Lookup excluded roles require simple lowercase SQL names')
    if len(set(excluded_roles)) != len(excluded_roles):
        fail('Duplicate lookup excluded role')
    return True

def postgres_admin_update_password_contract(password):
    """Update accepts a Vault plaintext password, never a precomputed verifier."""
    if (not isinstance(password, str) or len(password) < 20
            or any(c in password for c in '\x00\r\n')):
        fail('Update password must be a single-line Vault string of at least 20 characters')
    try:
        password.encode('utf-8')
    except UnicodeError:
        fail('Update password must be valid UTF-8')
    return True

def _postgres_password_bytes(password):
    """Match PostgreSQL 18 pg_saslprep, including its original-byte fallback."""
    # PostgreSQL maps spaces before B.1, and checks mapped input (not NFKC
    # output) for prohibited/unassigned/bidi characters. Empty mapping falls back.
    mapped = ''.join(' ' if stringprep.in_table_c12(c) else
                     '' if stringprep.in_table_b1(c) else c for c in password)
    prepared = unicodedata.normalize('NFKC', mapped)
    prohibited = [stringprep.in_table_a1, stringprep.in_table_c12,
                  stringprep.in_table_c21_c22, stringprep.in_table_c3,
                  stringprep.in_table_c4, stringprep.in_table_c5,
                  stringprep.in_table_c6, stringprep.in_table_c7,
                  stringprep.in_table_c8, stringprep.in_table_c9]
    invalid = not mapped or any(check(c) for c in mapped for check in prohibited)
    if any(stringprep.in_table_d1(c) for c in mapped):
        invalid = invalid or (not stringprep.in_table_d1(mapped[0])
                              or not stringprep.in_table_d1(mapped[-1])
                              or any(stringprep.in_table_d2(c) for c in mapped))
    return (password if invalid else prepared).encode('utf-8')

def _postgres_scram_keys(password_bytes, salt, iterations):
    salted = hashlib.pbkdf2_hmac('sha256', password_bytes, salt, iterations)
    client = hmac.digest(salted, b'Client Key', 'sha256')
    return hashlib.sha256(client).digest(), hmac.digest(salted, b'Server Key', 'sha256')

def postgres_admin_password_update(password, rows):
    """Prepare only verifier parameters; never return plaintext or generate on a no-op.

    A missing role fails, not upserts. Keep the old verifier for an SQL recheck.
    NULL/legacy credentials are replaced with SCRAM on an explicit update.
    """
    postgres_admin_update_password_contract(password)
    if len(rows) != 1 or 'rolpassword' not in rows[0]:
        fail('Password update requires exactly one existing role')
    current = rows[0]['rolpassword']
    iterations = rows[0].get('iterations', 4096)
    if type(iterations) is not int or not 1 <= iterations <= 1000000:
        fail('Server SCRAM iterations must be between 1 and 1000000; review it separately')
    password_bytes = _postgres_password_bytes(password)
    desired = ''
    matches = False
    if isinstance(current, str) and current.startswith('SCRAM-SHA-256$'):
        try:
            algorithm, work, keys = current.split('$')
            count, salt = work.split(':')
            stored, server = keys.split(':')
            # Refuse malformed/unusually costly credentials rather than guessing
            # a mismatch and silently overwriting them.
            if not re.fullmatch(r'[1-9][0-9]{0,6}', count) or int(count) > 1000000:
                raise ValueError()
            salt, stored, server = [base64.b64decode(x, validate=True) for x in (salt, stored, server)]
            if not salt or len(stored) != 32 or len(server) != 32:
                raise ValueError()
            candidate_stored, candidate_server = _postgres_scram_keys(password_bytes, salt, int(count))
            matches = (hmac.compare_digest(stored, candidate_stored)
                       and hmac.compare_digest(server, candidate_server))
        except (ValueError, TypeError):
            fail('Stored SCRAM verifier is malformed or exceeds 1000000 iterations; review it separately')
    if not matches:
        salt = os.urandom(16)
        stored, server = _postgres_scram_keys(password_bytes, salt, iterations)
        salt, stored, server = [base64.b64encode(x).decode('ascii') for x in (salt, stored, server)]
        desired = 'SCRAM-SHA-256$' + str(iterations) + ':' + salt + '$' + stored + ':' + server
    return {'expected_verifier': current or '', 'desired_verifier': desired}


class FilterModule:
    def filters(self):
        return {name.replace('postgres_admin_', 'postgres_admin_role_', 1): value
                for name, value in globals().items()
                if name.startswith('postgres_admin_') and callable(value)}


def postgres_admin_hba_contract(rules):
    if not isinstance(rules, list):
        fail('postgres_hba must be an ordered list')
    seen = set()
    for rule in rules:
        if (not isinstance(rule, dict) or not {'database', 'user', 'address'} <= set(rule)
                or set(rule) - {'database', 'user', 'address', 'standby', 'state'}):
            fail('HBA requires database, user and address, with optional standby and state')
        for key in ['database', 'user']:
            text(rule[key])
        if 'standby' in rule and not isinstance(rule['standby'], bool):
            fail('HBA standby must be a boolean')
        if rule.get('state', 'present') not in ['present', 'absent']:
            fail('HBA state must be present or absent')
        try:
            network = ipaddress.ip_network(text(rule['address']), strict=True)
        except ValueError:
            fail('HBA addresses must be explicit canonical CIDR networks')
        identity = (rule['database'], rule['user'], str(network), rule.get('standby', False))
        if identity in seen:
            fail('Duplicate or contradictory HBA rule')
        seen.add(identity)
    return True
