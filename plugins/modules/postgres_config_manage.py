#!/usr/bin/python
"""Configure one existing distro PostgreSQL cluster; no initdb, start or adoption."""
import json
import math
import os
from pathlib import Path
import pwd
import re
import stat
import platform
import subprocess
import tempfile
import time

BEGIN = '# BEGIN KRISXTOOLSET POSTGRES_CONFIG\n'
END = '# END KRISXTOOLSET POSTGRES_CONFIG\n'
KEY = re.compile(r'[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?\Z')
# Cluster identity, connection relocation and replication belong to explicit stages.
RESERVED = {'config_file', 'data_directory', 'hba_file', 'ident_file',
            'external_pid_file', 'port', 'unix_socket_directories',
            'include', 'include_dir', 'include_if_exists', 'primary_conninfo',
            'primary_slot_name', 'restore_command', 'recovery_target',
            'recovery_target_action'}


class ConfigError(ValueError):
    pass


def quote(value):
    if isinstance(value, bool):
        return 'on' if value else 'off'
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ConfigError('Configuration numbers must be finite')
        return str(value)
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ConfigError('Configuration values must be single-line scalar values')
    return "'" + value.replace('\\', '\\\\').replace("'", "''") + "'"


def render(original, settings):
    if not isinstance(settings, dict):
        raise ConfigError('postgres_config must be a mapping')
    for name, value in settings.items():
        if not isinstance(name, str) or not KEY.fullmatch(name) or name in RESERVED or name.startswith('recovery_'):
            raise ConfigError('Unsupported configuration key: %s' % name)
        quote(value)
    text = original.decode('utf-8')
    old_names = set()
    starts, ends = text.count(BEGIN), text.count(END)
    if starts or ends:
        if starts != 1 or ends != 1 or text.index(BEGIN) >= text.index(END):
            raise ConfigError('Malformed or duplicate postgres_config ownership block')
        start, end = text.index(BEGIN), text.index(END) + len(END)
        block = text[start:end]
        old_names = set(re.findall(r'^([a-z][a-z0-9_.]*)\s*=', block, re.M))
        text = text[:start] + text[end:]
    # Append after all preexisting includes/assignments; never rewrite those lines.
    if settings:
        separator = '' if not text or text.endswith('\n') else '\n'
        first_line = (text + separator).count('\n') + 2
        block = BEGIN + ''.join('%s = %s\n' % (name, quote(value))
                                for name, value in sorted(settings.items())) + END
        result = (text + separator + block).encode('utf-8')
        lines = (first_line, first_line + len(settings) - 1)
    else:
        result, lines = text.encode('utf-8'), (0, -1)
    return result, old_names | set(settings), lines


def sql_string(value):
    return "'" + str(value).replace("'", "''") + "'"


def run(command, postgres=False, check=True):
    if postgres:
        uid = pwd.getpwnam('postgres').pw_uid
        if os.geteuid() != uid:
            if os.geteuid() != 0:
                raise ConfigError('Run this role with become: true')
            command = ['runuser', '-u', 'postgres', '--'] + command
    env = dict(os.environ, LC_ALL='C')
    for key in ['PGHOST', 'PGPORT', 'PGUSER', 'PGDATABASE', 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS', 'PGPASSFILE', 'PGPASSWORD']:
        env.pop(key, None)
    result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=90)
    if check and result.returncode:
        # Do not echo settings or credentials from native diagnostics.
        raise ConfigError('%s failed (exit %s); no native diagnostic values are logged' % (Path(command[0]).name, result.returncode))
    return result


class Manager:
    def __init__(self, version, cluster, settings, allow_restart=False, runner=run,
                 config_root='/etc/postgresql', timeout=10):
        if not re.fullmatch(r'[1-9][0-9]*', version) or int(version) < 10:
            raise ConfigError('postgres_version must be an installed PostgreSQL major version >= 10')
        if not re.fullmatch(r'[A-Za-z0-9_]+', cluster):
            raise ConfigError('postgres_cluster must contain only letters, digits and underscores')
        self.version, self.cluster, self.settings = version, cluster, settings
        self.allow_restart, self.run, self.timeout = allow_restart, runner, timeout
        self.path = Path(config_root) / version / cluster / 'postgresql.conf'
        self.binary = '/usr/lib/postgresql/%s/bin/postgres' % version
        self.psql = '/usr/lib/postgresql/%s/bin/psql' % version
        self.unit = 'postgresql@%s-%s.service' % (version, cluster)
        self.endpoint = None
        self.data = None

    def regular(self, path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError('Refusing a missing, symlink or non-regular configuration/identity file: %s' % path)
        return info

    def native(self, path, setting):
        return self.run([self.binary, '-D', str(self.data or self.path.parent),
                         '-c', 'config_file=' + str(path), '-C', setting], postgres=True).stdout.strip()

    def service_state(self):
        state = self.run(['systemctl', 'show', self.unit, '--property=ActiveState', '--value']).stdout.strip()
        if state not in ['active', 'inactive', 'failed']:
            raise ConfigError('The selected cluster service is missing or busy; retry only after inspection')
        status = self.run(['pg_ctlcluster', '--skip-systemctl-redirect', self.version, self.cluster, 'status'], check=False)
        if status.returncode not in [0, 3]:
            raise ConfigError('Cannot establish the selected cluster process status')
        if (state == 'active') != (status.returncode == 0):
            raise ConfigError('Cluster process and its exact systemd unit disagree; refusing service adoption')
        return 'running' if state == 'active' else 'stopped'

    def read_endpoint(self):
        pid = self.data / 'postmaster.pid'
        self.regular(pid)
        lines = pid.read_text().splitlines()
        if len(lines) < 5 or not lines[3].isdigit() or not 1 <= int(lines[3]) <= 65535 or not lines[4].startswith('/'):
            raise ConfigError('The running cluster must expose its existing local Unix socket')
        if Path(lines[1]).resolve() != self.data.resolve():
            raise ConfigError('postmaster.pid belongs to another data directory')
        self.endpoint = (lines[4], lines[3])

    def query(self, sql):
        result = self.run([self.psql, '-X', '-q', '-t', '-A', '-w', '-h', self.endpoint[0],
                           '-p', self.endpoint[1], '-U', 'postgres', '-d', 'postgres', '-c', sql], postgres=True)
        try:
            return json.loads(result.stdout)
        except (ValueError, TypeError):
            raise ConfigError('The selected server returned invalid inspection results') from None

    def snapshot(self):
        # Exact epoch text is independent of TimeZone/DateStyle and avoids JSON float rounding.
        names = ','.join(sql_string(k) for k in sorted(self.settings)) or 'NULL'
        result = self.query("""SELECT json_build_object(
          'config_file', current_setting('config_file'),
          'data_directory', current_setting('data_directory'),
          'version_num', current_setting('server_version_num')::int,
          'start_time', extract(epoch from pg_postmaster_start_time())::text,
          'load_time', extract(epoch from pg_conf_load_time())::text,
          'pending_restart', (SELECT coalesce(json_agg(name ORDER BY name), '[]'::json) FROM pg_settings WHERE pending_restart),
          'errors', (SELECT coalesce(json_agg(f.name), '[]'::json) FROM pg_file_settings f LEFT JOIN pg_settings s USING(name)
                     WHERE f.error IS NOT NULL AND NOT (f.error = 'setting could not be applied' AND coalesce(s.context, '') = 'postmaster')),
          'command_line_overrides', (SELECT coalesce(json_agg(name), '[]'::json) FROM pg_settings WHERE name IN (%s) AND source = 'command line'),
          'file_settings', (SELECT coalesce(json_agg(row_to_json(x)), '[]'::json) FROM
              (SELECT DISTINCT ON(name) name, sourcefile, sourceline FROM pg_file_settings WHERE name IN (%s) ORDER BY name, seqno DESC) x)
        )""" % (names, names))
        if (Path(result['config_file']).resolve() != self.path.resolve()
                or Path(result['data_directory']).resolve() != self.data.resolve()
                or int(result['version_num']) // 10000 != int(self.version)):
            raise ConfigError('The contacted server does not match the selected cluster configuration/data/version')
        return result

    def verify_snapshot(self, result, lines, start_time=None):
        if result['errors']:
            raise ConfigError('PostgreSQL reports configuration-file errors')
        if result.get('command_line_overrides'):
            raise ConfigError('Server command-line options override requested settings; reconcile them explicitly')
        if start_time is not None and result['start_time'] != start_time:
            raise ConfigError('The server restarted unexpectedly during a reload-only operation')
        indexed = {row['name']: row for row in result['file_settings']}
        for name in self.settings:
            row = indexed.get(name)
            if (not row or Path(row['sourcefile']).resolve() != self.path.resolve()
                    or not lines[0] <= row['sourceline'] <= lines[1]):
                raise ConfigError('A setting is overridden outside the managed block: %s' % name)

    def reload(self, before, lines):
        # Check identity in the same SQL statement as the signal; never use systemd
        # state:reloaded, which is allowed to start an inactive service.
        result = self.query("SELECT to_json(CASE WHEN current_setting('config_file') = %s AND current_setting('data_directory') = %s THEN pg_reload_conf() ELSE false END)" %
                            (sql_string(str(self.path)), sql_string(str(self.data))))
        if result is not True:
            raise ConfigError('The selected server refused the reload signal')
        deadline = time.monotonic() + self.timeout
        while True:
            after = self.snapshot()
            self.verify_snapshot(after, lines, before['start_time'])
            if after['load_time'] != before['load_time']:
                return after
            if time.monotonic() >= deadline:
                raise ConfigError('Timed out waiting for PostgreSQL to process the reload')
            time.sleep(0.2)

    def restart(self):
        self.run(['systemctl', 'restart', self.unit])

    def recover_restart(self):
        try:
            unit_state = self.run(['systemctl', 'show', self.unit, '--property=ActiveState', '--value']).stdout.strip()
            if unit_state not in ['active', 'inactive', 'failed']:
                return ' Restart outcome is uncertain; no second restart was attempted while the unit was busy.'
            self.run(['systemctl', 'restart', self.unit])
            return ' One recovery restart was attempted under the same explicit permission.'
        except Exception:
            return ' Recovery restart failed; inspect the cluster before retrying.'

    def stage(self, content, metadata):
        fd, filename = tempfile.mkstemp(prefix='.krisxtoolset-config-', suffix='.conf', dir=self.path.parent)
        staged = Path(filename)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content); stream.flush(); os.fsync(stream.fileno())
            os.chmod(staged, stat.S_IMODE(metadata.st_mode))
            if os.geteuid() == 0:
                os.chown(staged, metadata.st_uid, metadata.st_gid)
            return staged
        except Exception:
            staged.unlink(missing_ok=True)
            raise

    def apply(self):
        metadata = self.regular(self.path)
        original = self.path.read_bytes()
        candidate, affected, lines = render(original, self.settings)
        self.data = Path(self.native(self.path, 'data_directory'))
        if not self.data.is_absolute() or not self.data.is_dir():
            raise ConfigError('The selected existing data directory is unavailable')
        self.regular(self.data / 'PG_VERSION')
        if (self.data / 'PG_VERSION').read_text().strip() != self.version:
            raise ConfigError('The data directory major version differs from postgres_version')
        auto = self.data / 'postgresql.auto.conf'
        if auto.exists():
            self.regular(auto)
            overrides = {name.lower() for name in re.findall(r'^\s*([a-z][a-z0-9_.]*)\s*=', auto.read_text(), re.M | re.I)} & set(self.settings)
            if overrides:
                raise ConfigError('ALTER SYSTEM overrides requested settings; reconcile explicitly: %s' % ', '.join(sorted(overrides)))
        state = self.service_state()
        before = None
        if state == 'running':
            self.read_endpoint(); before = self.snapshot()
            if before['errors']:
                raise ConfigError('Existing configuration-file errors must be resolved before this role')
            if before.get('command_line_overrides'):
                raise ConfigError('Server command-line options override requested settings; reconcile them explicitly')
        staged = self.stage(candidate, metadata)
        changed = candidate != original
        replaced = reload_attempted = restart_attempted = restarted = False
        try:
            # Same-directory candidate preserves relative include semantics.
            self.native(staged, 'port')
            if self.path.read_bytes() != original:
                raise ConfigError('Configuration changed concurrently; refusing to overwrite it')
            if changed:
                os.replace(staged, self.path); replaced = True
            if state == 'stopped':
                return dict(changed=changed, file_changed=changed, service_state=state,
                            reloaded=False, restarted=False, pending_restart=None,
                            message='Configuration validated and saved. Cluster remains stopped; first start is manual.')
            self.verify_snapshot(self.snapshot(), lines, before['start_time'])
            # Reconcile even an unchanged file after a previously interrupted reload.
            reload_attempted = True
            after = self.reload(before, lines)
            pending = after['pending_restart']
            # A restart applies ALL pending settings of this explicitly selected cluster.
            # This also covers a setting removed from our block on an earlier run.
            if pending and self.allow_restart:
                if self.service_state() != 'running':
                    raise ConfigError('Cluster stopped before the authorized restart; refusing to start it')
                restart_attempted = True
                self.restart()
                self.read_endpoint()
                after = self.snapshot()
                self.verify_snapshot(after, lines)
                if after['start_time'] == before['start_time'] or after['pending_restart']:
                    raise ConfigError('Authorized restart did not apply the requested configuration')
                restarted = True
            return dict(changed=changed or restarted, file_changed=changed, service_state=state,
                        reloaded=True, restarted=restarted, pending_restart=after['pending_restart'],
                        message=('Reload completed; restart remains required. Set postgres_config_allow_restart: true only when approved.'
                                 if after['pending_restart'] else 'Configuration verified.'))
        except Exception as error:
            recovery = 'No file replacement or service recovery was needed.'
            if replaced:
                if self.path.read_bytes() != candidate:
                    raise ConfigError('Operation failed and configuration changed concurrently; no rollback overwrote it') from error
                rollback = self.stage(original, metadata)
                os.replace(rollback, self.path)
                recovery = 'Original configuration bytes and metadata were restored.'
            if restart_attempted:
                recovery += self.recover_restart()
            elif reload_attempted:
                try:
                    signaled = self.query("SELECT to_json(CASE WHEN current_setting('config_file') = %s AND current_setting('data_directory') = %s THEN pg_reload_conf() ELSE false END)" %
                               (sql_string(str(self.path)), sql_string(str(self.data))))
                    if signaled is not True:
                        raise ConfigError('Recovery reload was refused')
                    recovery += ' A recovery reload was signaled; no restart/start was attempted.'
                except Exception:
                    recovery += ' Recovery reload failed; no restart/start was attempted.'
            raise ConfigError('%s. %s' % (error, recovery)) from error
        finally:
            staged.unlink(missing_ok=True)


def bsd_runner(os_user):
    """Run native tools under the installed service account, without Linux runuser."""
    try:
        account = pwd.getpwnam(os_user)
    except KeyError:
        raise ConfigError('The selected FreeBSD PostgreSQL OS account must already exist') from None
    def execute(command, postgres=False, check=True):
        identity = {}
        if postgres and os.geteuid() != account.pw_uid:
            if os.geteuid() != 0:
                raise ConfigError('Run this role with become: true')
            identity = dict(user=account.pw_uid, group=account.pw_gid,
                            extra_groups=os.getgrouplist(os_user, account.pw_gid))
        env = {key: value for key, value in os.environ.items() if not key.startswith('PG')}
        env['LC_ALL'] = 'C'
        result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=90, **identity)
        if check and result.returncode:
            raise ConfigError('%s failed (exit %s); no native diagnostic values are logged' %
                              (Path(command[0]).name, result.returncode))
        return result
    return execute


class FreeBSDManager(Manager):
    """Manage a pre-existing rc instance; service state and exact cluster must agree."""
    def __init__(self, version, cluster, settings, allow_restart=False, *,
                 config_file, data_dir, bin_dir, socket_dir, port, service_name,
                 os_user='postgres', login_user='postgres', service_profile='',
                 runner=None, timeout=10):
        for name, value in [('config_file', config_file), ('data_dir', data_dir),
                            ('bin_dir', bin_dir), ('socket_dir', socket_dir)]:
            if (not isinstance(value, str) or not value.startswith('/') or value == '/'
                    or '..' in value.split('/') or any(ord(c) < 32 for c in value)):
                raise ConfigError('FreeBSD requires an explicit absolute ' + name)
        for value in [service_name, os_user, login_user]:
            if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', value):
                raise ConfigError('FreeBSD requires explicit safe service and account names')
        if service_profile and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', service_profile):
            raise ConfigError('Invalid FreeBSD service profile')
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise ConfigError('FreeBSD requires an explicit valid port')
        if os_user != login_user:
            raise ConfigError('FreeBSD configuration uses local peer authentication with matching OS/DB administrator names')
        super().__init__(version, cluster, settings, allow_restart,
                         runner=runner or bsd_runner(os_user), timeout=timeout)
        self.path = Path(config_file)
        self.data = self.expected_data = Path(data_dir)
        self.binary = str(Path(bin_dir) / 'postgres')
        self.psql = str(Path(bin_dir) / 'psql')
        self.pg_ctl = str(Path(bin_dir) / 'pg_ctl')
        self.expected_socket, self.expected_port = socket_dir, str(port)
        self.os_user, self.login_user = os_user, login_user
        self.service_name, self.service_profile = service_name, service_profile

    def native(self, path, setting):
        value = super().native(path, setting)
        if setting == 'data_directory' and Path(value).resolve() != self.expected_data.resolve():
            raise ConfigError('Native configuration data_directory differs from the explicit FreeBSD instance')
        return value

    def rc(self, action, check=True):
        command = ['/usr/sbin/service', self.service_name, action]
        if self.service_profile:
            command.append(self.service_profile)
        return self.run(command, check=check)

    def service_state(self):
        # pg_ctl status returns 3 for an existing stopped cluster. Unknown rc errors
        # are not interpreted as stopped. Matching PID also excludes multi-profile
        # status output and a running rc service pointing to another cluster.
        control = self.run([self.pg_ctl, '-D', str(self.data), 'status'], postgres=True, check=False)
        service = self.rc('onestatus', check=False)
        if control.returncode not in (0, 3) or service.returncode not in (0, 3):
            raise ConfigError('Cannot establish FreeBSD rc and selected PostgreSQL process status')
        if control.returncode != service.returncode:
            raise ConfigError('FreeBSD rc and selected PostgreSQL cluster disagree; refusing adoption')
        if control.returncode == 0:
            pids = lambda result: re.findall(r'server is running \(PID: ([0-9]+)\)', result.stdout)
            cpids, spids = pids(control), pids(service)
            pid_file = self.data / 'postmaster.pid'
            self.regular(pid_file)
            if len(cpids) != 1 or cpids != spids or cpids[0] != pid_file.read_text().splitlines()[0]:
                raise ConfigError('FreeBSD rc status does not identify the selected single PostgreSQL instance')
            return 'running'
        return 'stopped'

    def read_endpoint(self):
        super().read_endpoint()
        if self.endpoint != (self.expected_socket, self.expected_port):
            raise ConfigError('The running socket/port differs from the explicit FreeBSD instance')

    def query(self, sql):
        result = self.run([self.psql, '-X', '-q', '-t', '-A', '-w', '-h', self.endpoint[0],
                           '-p', self.endpoint[1], '-U', self.login_user, '-d', 'postgres', '-c', sql], postgres=True)
        try:
            return json.loads(result.stdout)
        except (ValueError, TypeError):
            raise ConfigError('The selected server returned invalid inspection results') from None

    def snapshot(self):
        result = super().snapshot()
        identity = self.query("SELECT json_build_object('user', current_user, 'superuser', "
                              "(SELECT rolsuper FROM pg_roles WHERE rolname=current_user))")
        if identity != {'user': self.login_user, 'superuser': True}:
            raise ConfigError('FreeBSD local PostgreSQL administrator identity/superuser does not match')
        return result

    def restart(self):
        raise ConfigError('FreeBSD restart is unsupported: rc launch identity has not been verified')

    def recover_restart(self):
        # Never run rc restart against a service that failed/stopped during restart.
        # Restore files, report failure, leave any manual start to the operator.
        return ' No recovery restart/start was attempted on FreeBSD; inspect the instance before manual recovery.'

    def apply(self, inspect_only=False):
        # PID/status proves current identity, not the next rc launch binary/flags.
        # Refuse even inspect-only before TLS delivery or any configuration write.
        if self.allow_restart:
            raise ConfigError('FreeBSD restart is unsupported: keep postgres_config_allow_restart=false and restart manually after reviewing rc launch configuration')
        for binary in (self.binary, self.psql, self.pg_ctl):
            if not Path(binary).is_file() or not os.access(binary, os.X_OK):
                raise ConfigError('Required installed FreeBSD PostgreSQL binary missing: ' + binary)
        # Parsing identities before stage prevents saving a config for a different
        # stopped instance. This includes the configured PostgreSQL major version.
        version = self.run([self.binary, '--version'], postgres=True).stdout
        if not re.search(r'PostgreSQL\) ' + re.escape(self.version) + r'(?:\.|\s|$)', version):
            raise ConfigError('Installed PostgreSQL binary major version does not match')
        if self.native(self.path, 'port') != self.expected_port:
            raise ConfigError('Native port differs from the explicit FreeBSD instance')
        sockets = self.native(self.path, 'unix_socket_directories').split(',')
        if self.expected_socket not in [item.strip() for item in sockets]:
            raise ConfigError('Native Unix socket differs from the explicit FreeBSD instance')
        if inspect_only:
            self.regular(self.path)
            render(self.path.read_bytes(), self.settings)
            self.native(self.path, 'data_directory')
            self.regular(self.data / 'PG_VERSION')
            if (self.data / 'PG_VERSION').read_text().strip() != self.version:
                raise ConfigError('The data directory major version differs from postgres_version')
            state = self.service_state()
            if state == 'running':
                self.read_endpoint()
                self.snapshot()
            return dict(changed=False, service_state=state)
        result = super().apply()
        if result.get('pending_restart'):
            result['message'] = 'Reload completed; restart remains required. Review rc launch configuration and restart manually on FreeBSD.'
        return result


def main():
    from ansible.module_utils.basic import AnsibleModule
    module = AnsibleModule(argument_spec={
        'version': {'type': 'str', 'default': '18'},
        'cluster': {'type': 'str', 'default': 'main'},
        'settings': {'type': 'dict', 'default': {}, 'no_log': True},
        'allow_restart': {'type': 'bool', 'default': False},
        'inspect_only': {'type': 'bool', 'default': False},
        'backend': {'type': 'str', 'choices': ['linux', 'freebsd'], 'default': 'linux'},
        'config_file': {'type': 'str', 'default': ''},
        'data_dir': {'type': 'str', 'default': ''},
        'bin_dir': {'type': 'str', 'default': ''},
        'socket_dir': {'type': 'str', 'default': ''},
        'port': {'type': 'int', 'default': 5432},
        'service_name': {'type': 'str', 'default': ''},
        'service_profile': {'type': 'str', 'default': ''},
        'os_user': {'type': 'str', 'default': 'postgres'},
        'login_user': {'type': 'str', 'default': 'postgres'},
    }, supports_check_mode=False)
    try:
        params = module.params
        if params['backend'] == 'freebsd':
            if platform.system() != 'FreeBSD' or int(platform.release().split('.')[0]) < 15:
                raise ConfigError('The FreeBSD backend requires FreeBSD 15 or newer')
            result = FreeBSDManager(params['version'], params['cluster'], params['settings'], params['allow_restart'],
                **{key: params[key] for key in ['config_file', 'data_dir', 'bin_dir', 'socket_dir',
                    'port', 'service_name', 'service_profile', 'os_user', 'login_user']}).apply(inspect_only=params['inspect_only'])
        else:
            result = Manager(params['version'], params['cluster'], params['settings'], params['allow_restart']).apply()
    except (ConfigError, OSError, ValueError, subprocess.SubprocessError) as error:
        module.fail_json(msg=str(error))
    module.exit_json(**result)


if __name__ == '__main__':
    main()


