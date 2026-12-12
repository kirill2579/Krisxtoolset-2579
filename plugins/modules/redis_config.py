#!/usr/bin/python
"""Structural native Redis config writer; no candidate processes or service management."""
import grp
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile

DOCUMENTATION = r'''
---
module: redis_config
short_description: Validate and write a standalone Redis configuration
version_added: '0.1.1'
description:
  - Updates the distro Redis configuration atomically and backs up the previous file.
  - Does not start Redis; the calling role handles service activation and recovery.
options:
  settings:
    description: Mapping with bind addresses, port, native directives and optional private plaintext opt-in.
    type: dict
    required: true
  adopt_existing_config:
    description: Allow replacing an existing configuration not owned by the role.
    type: bool
    default: false
author:
  - KrisX
'''

MARKER = '# Managed by Krisxtoolset redis role\n'
CONFIG = '/etc/redis/redis.conf'


OWNED_DIRECTIVES = frozenset("""
bind port daemonize supervised pidfile logfile dir dbfilename appendfilename
appenddirname unixsocket unixsocketperm
""".split())


def quote(value):
    """Encode one Redis argument, never an executable configuration line."""
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def arguments(name, value):
    if name.lower() == 'requirepass' and not isinstance(value, str):
        raise ValueError('redis_config requirepass must be a literal string')
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('redis_config values must be strings or integers (quote yes/no)')
    value = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError('redis_config values must not contain control characters or newlines')
    # Passwords are literal strings, not native argument expressions.
    if name.lower() == 'requirepass' or value == '':
        return [value]
    try:
        tokens = shlex.split(value, comments=False, posix=True)
    except ValueError:
        raise ValueError('redis_config contains invalid argument quoting') from None
    if not tokens or any(any(ord(c) < 32 or ord(c) == 127 for c in token) for token in tokens):
        raise ValueError('redis_config contains an empty or invalid argument expression')
    return tokens


LOOPBACK_BINDS = frozenset(('127.0.0.1', '::1'))
PRIVATE_IPV4 = tuple(ipaddress.IPv4Network(cidr) for cidr in
                     ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def private_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, TypeError):
        return False
    return any(address in network for network in PRIVATE_IPV4)


def validate_private_acl(config):
    """Keep plaintext listeners explicitly authenticated and protected."""
    normalized = {key.lower(): value for key, value in config.items()}
    if len(normalized) != len(config):
        raise ValueError('Private Redis bind requires unique directive names regardless of case')
    if {'aclfile', 'requirepass'} & normalized.keys():
        raise ValueError('Private Redis bind requires inline named ACL users, not aclfile or requirepass')
    if arguments('protected-mode', normalized.get('protected-mode', 'yes')) != ['yes']:
        raise ValueError('Private Redis bind requires protected-mode yes')
    users = normalized.get('user')
    if not isinstance(users, list) or not users:
        raise ValueError('Private Redis bind requires redis_config.user with default off and a password hash')
    seen = set()
    enabled = 0
    for entry in users:
        tokens = arguments('user', entry)
        if len(tokens) < 2 or tokens[0] in seen:
            raise ValueError('Private Redis bind requires unique inline ACL usernames')
        name, rules = tokens[0], tokens[1:]
        seen.add(name)
        if name == 'default':
            if rules != ['off']:
                raise ValueError('Private Redis bind requires an exact default off ACL entry')
            continue
        if (rules[0] not in ('on', 'off')
                or any(rule.lower() in ('on', 'off', 'nopass', 'resetpass', 'reset') for rule in rules[1:])
                or any(rule.startswith(('>', '<', '!')) for rule in rules)):
            raise ValueError('Private Redis bind ACL entries require explicit on/off and hashed passwords only')
        if rules[0] == 'on':
            if not any(re.fullmatch(r'#[0-9a-f]{64}', rule) for rule in rules[1:]):
                raise ValueError('Every enabled private Redis ACL user needs a SHA-256 password hash')
            enabled += 1
    if 'default' not in seen or not enabled:
        raise ValueError('Private Redis bind requires default off and at least one enabled named ACL user')
    return normalized


def render(settings):
    """Validate the standalone contract before rendering a complete config."""
    if set(settings) - {'bind', 'port', 'config', 'allow_plaintext_private_bind'}:
        raise ValueError('Removed Redis settings: use the native redis_config dictionary')
    allow_private = settings.get('allow_plaintext_private_bind', False)
    if not isinstance(allow_private, bool):
        raise ValueError('redis_allow_plaintext_private_bind must be boolean')
    binds = settings['bind']
    if (not isinstance(binds, list) or not binds or not all(isinstance(value, str) for value in binds)
            or len(set(binds)) != len(binds)):
        raise ValueError('redis_bind must be a nonempty unique list of addresses')
    private_binds = [value for value in binds if value not in LOOPBACK_BINDS]
    if private_binds and (not allow_private or not all(private_ipv4(value) for value in private_binds)):
        raise ValueError('redis_bind permits only loopback or explicit RFC1918 IPv4 with private plaintext opt-in')
    port = settings['port']
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError('redis_port must be an integer from 1 to 65535')
    config = settings['config']
    if not isinstance(config, dict):
        raise ValueError('redis_config must be a dictionary of native directives')
    for name in config:
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]*', name):
            raise ValueError('redis_config directive names must be single native names (letters, digits, dots, underscores or hyphens)')
        if name.lower() in OWNED_DIRECTIVES:
            raise ValueError('redis_config directive ' + name + ' is role-owned; use redis_bind/redis_port for networking')
        if name.lower() == 'include':
            raise ValueError('redis_config include is unsupported because imported files can override role-owned settings; put directives directly in redis_config')
    private_config = validate_private_acl(config) if private_binds else {}
    lines = [MARKER.rstrip(), 'bind ' + ' '.join(binds), f'port {port}',
             'daemonize no', 'supervised systemd', 'pidfile /run/redis/redis-server.pid',
             'logfile /var/log/redis/redis-server.log', 'dir /var/lib/redis',
             'dbfilename dump.rdb', 'appendfilename "appendonly.aof"',
             'appenddirname "appendonlydir"']
    if private_binds and 'protected-mode' not in private_config:
        lines.append('protected-mode yes')
    for name, value in config.items():
        values = value if isinstance(value, list) else [value]
        if not values or (name.lower() == 'requirepass' and isinstance(value, list)):
            raise ValueError('redis_config lists must be nonempty; requirepass must be a scalar')
        for item in values:
            lines.append(name + ' ' + ' '.join(quote(token) for token in arguments(name, item)))
    return '\n'.join(lines) + '\n'


def inspect_existing(path, adopt):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected an existing regular distro redis.conf; install redis-server first')
    content = path.read_text()
    if not content.startswith(MARKER) and not adopt:
        raise ValueError('Unmanaged redis.conf: review/back up configuration and data, then set redis_adopt_existing_config=true')
    return content


def main():
    from ansible.module_utils.basic import AnsibleModule
    module = AnsibleModule(argument_spec={
        'settings': {'type': 'dict', 'required': True, 'no_log': True},
        'adopt_existing_config': {'type': 'bool', 'default': False},
    }, supports_check_mode=True)
    try:
        content = render(module.params['settings'])
        previous = inspect_existing(CONFIG, module.params['adopt_existing_config'])
        group = grp.getgrnam('redis')
        metadata = os.stat(CONFIG)
        changed = (previous != content or metadata.st_uid != 0 or metadata.st_gid != group.gr_gid
                   or stat.S_IMODE(metadata.st_mode) != 0o640)
        result = {'changed': changed, 'checksum': hashlib.sha256(content.encode()).hexdigest()}
        if changed and not module.check_mode:
            result['backup_file'] = module.backup_local(CONFIG)
            os.chmod(result['backup_file'], 0o600)
            fd, candidate = tempfile.mkstemp(dir=module.tmpdir)
            try:
                with os.fdopen(fd, 'w') as stream:
                    stream.write(content)
                os.chown(candidate, 0, group.gr_gid)
                os.chmod(candidate, 0o640)
                module.atomic_move(candidate, CONFIG, keep_dest_attrs=False)
            finally:
                if os.path.exists(candidate):
                    os.unlink(candidate)
        module.exit_json(**result)
    except ValueError as exc:
        # Our validation errors never interpolate directive values or native logs.
        module.fail_json(msg='Redis configuration validation failed', safe_error=str(exc))
    except (KeyError, OSError):
        module.fail_json(msg='Redis configuration failed; inspect package files and permissions')


if __name__ == '__main__':
    main()
