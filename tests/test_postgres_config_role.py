"""Offline file/lifecycle contract. PostgreSQL/systemd calls are explicitly modeled."""
import importlib.util
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / 'roles/postgres_config'
spec = importlib.util.spec_from_file_location('postgres_config_manage', ROOT / 'plugins/modules/postgres_config_manage.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)


@pytest.mark.parametrize('value,expected', [(True, 'on'), (False, 'off'), (12, '12'),
    (0.9, '0.9'), ('', "''"), ("a'b\\c", "'a''b\\\\c'")])
def test_native_scalar_encoding(value, expected):
    assert m.quote(value) == expected


@pytest.mark.parametrize('value', [None, [], {}, float('nan'), float('inf'), 'a\nb', 'a\x00b'])
def test_unsafe_values_rejected(value):
    with pytest.raises(m.ConfigError): m.quote(value)


@pytest.mark.parametrize('key', ['port', 'data_directory', 'hba_file', 'ident_file',
    'unix_socket_directories', 'config_file', 'include', 'include_dir', 'primary_conninfo',
    'primary_slot_name', 'recovery_target_name', 'bad key', 'bad\nkey'])
def test_identity_endpoint_and_replication_are_not_tuning_keys(key):
    with pytest.raises(m.ConfigError): m.render(b'# original\n', {key: 'x'})


def test_only_owned_block_replaced_and_appended_after_existing_settings():
    prefix = b"# Preserve comments\ninclude_dir = 'conf.d'\nwork_mem = '4MB'\n"
    first, _, lines = m.render(prefix, {'work_mem': '8MB'})
    assert first.startswith(prefix) and lines == (5, 5)
    assert m.render(first, {'work_mem': '8MB'})[0] == first
    moved = first + b"# unrelated later line\nwork_mem = '2MB'\n"
    updated, affected, _ = m.render(moved, {'shared_buffers': '128MB'})
    assert updated.startswith(prefix + b"# unrelated later line\nwork_mem = '2MB'\n")
    assert affected == {'work_mem', 'shared_buffers'}
    assert m.render(first, {})[0] == prefix


@pytest.mark.parametrize('content', [m.BEGIN, m.END, m.END + m.BEGIN, m.BEGIN + m.END + m.BEGIN + m.END])
def test_malformed_ownership_markers_fail(content):
    with pytest.raises(m.ConfigError): m.render(content.encode(), {'work_mem': '8MB'})


class FakeSystem:
    POSTMASTER = {'shared_buffers', 'max_connections', 'listen_addresses'}
    def __init__(self, tmp_path, active=True):
        self.root = tmp_path / 'etc/postgresql'
        self.path = self.root / '18/main/postgresql.conf'; self.path.parent.mkdir(parents=True)
        self.original = b"# Existing distro config\ninclude_dir = 'conf.d'\nwork_mem = '4MB'\nshared_buffers = '64MB'\n"
        self.path.write_bytes(self.original); self.path.chmod(0o640)
        self.data = tmp_path / 'data'; self.data.mkdir()
        (self.data / 'PG_VERSION').write_text('18\n')
        (self.data / 'postmaster.pid').write_text('123\n%s\n1700000000\n5432\n/run/postgresql\n' % self.data)
        self.active = active; self.calls = []; self.pending = []; self.load = 1; self.start = 1
        self.running = self.values(); self.reloads = 0; self.restarts = 0; self.command_line_override = False
        self.invalid_native = self.reload_failure = self.stall = self.override = self.bad_identity = False
        self.restart_failures = 0; self.concurrent_edit = False; self.busy_after_failure = False; self.busy = False

    def values(self):
        values = {}
        for line in self.path.read_text().splitlines():
            match = re.match(r'^([a-z][a-z0-9_.]*)\s*=\s*(.*)$', line)
            if match: values[match[1]] = match[2]
        return values

    def manager(self, settings, allow=False):
        return m.Manager('18', 'main', settings, allow, runner=self.run, config_root=str(self.root), timeout=0)

    def snapshot(self):
        rows = {}
        for i, line in enumerate(self.path.read_text().splitlines(), 1):
            match = re.match(r'^([a-z][a-z0-9_.]*)\s*=', line)
            if match:
                rows[match[1]] = {'name': match[1], 'sourcefile': str(self.path), 'sourceline': i}
        if self.override and m.BEGIN in self.path.read_text():
            rows['work_mem'] = {'name': 'work_mem', 'sourcefile': str(self.data / 'postgresql.auto.conf'), 'sourceline': 3}
        return {'config_file': str(self.path) + ('.wrong' if self.bad_identity else ''),
                'data_directory': str(self.data), 'version_num': 180000,
                'start_time': str(self.start), 'load_time': str(self.load),
                'pending_restart': self.pending, 'errors': [], 'file_settings': list(rows.values()),
                'command_line_overrides': ['work_mem'] if self.command_line_override else []}

    def run(self, args, postgres=False, check=True):
        self.calls.append(args)
        out, rc = '', 0
        if args[0] == 'systemctl' and args[1] == 'show':
            assert args[2] == 'postgresql@18-main.service'
            out = 'activating' if self.busy else ('active' if self.active else 'inactive')
        elif args[0] == 'pg_ctlcluster':
            assert args[-1] == 'status'
            rc = 0 if self.active else 3
        elif args[0].endswith('/postgres'):
            path = Path(next(value.split('=', 1)[1] for value in args if value.startswith('config_file=')))
            assert path.parent == self.path.parent
            if path != self.path and self.invalid_native:
                raise m.ConfigError('Native parser rejected candidate')
            if path != self.path and self.concurrent_edit:
                self.path.write_bytes(self.original + b'# external edit\n')
            out = str(self.data) if args[-1] == 'data_directory' else '5432'
        elif args[0].endswith('/psql'):
            assert postgres
            assert args[args.index('-h') + 1] == '/run/postgresql'
            assert args[args.index('-p') + 1] == '5432'
            sql = args[-1]
            if 'json_build_object' in sql:
                out = json.dumps(self.snapshot())
            else:
                assert sql.startswith('SELECT to_json(CASE ') and sql.endswith('END)')
                self.reloads += 1
                if self.reload_failure:
                    self.reload_failure = False
                    raise m.ConfigError('Reload refused')
                if not self.stall: self.load += 1
                values = self.values()
                self.pending = sorted(key for key in self.POSTMASTER if values.get(key) != self.running.get(key))
                self.running.update({key: value for key, value in values.items() if key not in self.POSTMASTER})
                out = 'true'
        elif args[:2] == ['systemctl', 'restart']:
            self.restarts += 1
            if self.restart_failures:
                self.restart_failures -= 1; self.active = False; self.busy = self.busy_after_failure
                raise m.ConfigError('Restart failed')
            self.active = True; self.start += 1; self.load += 1
            self.running = self.values(); self.pending = []
        else:
            raise AssertionError(args)
        return SimpleNamespace(stdout=out, stderr='', returncode=rc)


def test_reload_default_is_repeatable_and_preserves_unrelated_file(tmp_path):
    system = FakeSystem(tmp_path)
    result = system.manager({'work_mem': '8MB'}).apply()
    assert result['file_changed'] and result['reloaded'] and not result['restarted']
    assert result['pending_restart'] == []
    assert system.path.read_bytes().startswith(system.original)
    assert system.path.stat().st_mode & 0o777 == 0o640
    second = system.manager({'work_mem': '8MB'}).apply()
    assert not second['changed'] and not second['file_changed'] and second['reloaded']
    assert system.restarts == 0 and system.start == 1


def test_pending_restart_needs_explicit_flag_even_on_unchanged_second_run(tmp_path):
    system = FakeSystem(tmp_path)
    first = system.manager({'shared_buffers': '128MB'}).apply()
    assert first['pending_restart'] == ['shared_buffers'] and not first['restarted']
    second = system.manager({'shared_buffers': '128MB'}, allow=True).apply()
    assert not second['file_changed'] and second['restarted']
    assert second['pending_restart'] == [] and system.restarts == 1


@pytest.mark.parametrize('allow', [False, True])
def test_stopped_cluster_is_saved_but_never_started(allow, tmp_path):
    system = FakeSystem(tmp_path, active=False)
    result = system.manager({'shared_buffers': '128MB'}, allow=allow).apply()
    assert result['file_changed'] and result['service_state'] == 'stopped'
    assert result['pending_restart'] is None and not result['reloaded'] and not result['restarted']
    assert system.restarts == system.reloads == 0 and not system.active


def test_invalid_native_candidate_never_replaces_original(tmp_path):
    system = FakeSystem(tmp_path); system.invalid_native = True
    with pytest.raises(m.ConfigError, match='Native parser'):
        system.manager({'work_mem': '8MB'}).apply()
    assert system.path.read_bytes() == system.original
    assert system.reloads == system.restarts == 0
    assert not list(system.path.parent.glob('.krisxtoolset-config-*'))


@pytest.mark.parametrize('failure', ['reload_failure', 'stall', 'override'])
def test_failed_reload_or_override_restores_original_without_restart(tmp_path, failure):
    system = FakeSystem(tmp_path); setattr(system, failure, True)
    with pytest.raises(m.ConfigError): system.manager({'work_mem': '8MB'}).apply()
    assert system.path.read_bytes() == system.original
    assert system.restarts == 0


def test_unauthorized_alter_system_override_fails_before_write(tmp_path):
    system = FakeSystem(tmp_path)
    (system.data / 'postgresql.auto.conf').write_text("work_mem = '16MB'\n")
    with pytest.raises(m.ConfigError, match='ALTER SYSTEM'): system.manager({'work_mem': '8MB'}).apply()
    assert system.path.read_bytes() == system.original and system.reloads == 0


def test_wrong_live_instance_rejected_before_write(tmp_path):
    system = FakeSystem(tmp_path); system.bad_identity = True
    with pytest.raises(m.ConfigError, match='does not match'): system.manager({'work_mem': '8MB'}).apply()
    assert system.path.read_bytes() == system.original and system.reloads == 0


def test_concurrent_external_edit_not_overwritten(tmp_path):
    system = FakeSystem(tmp_path); system.concurrent_edit = True
    with pytest.raises(m.ConfigError, match='concurrently'): system.manager({'work_mem': '8MB'}).apply()
    assert system.path.read_bytes().endswith(b'# external edit\n') and system.reloads == 0


def test_authorized_restart_failure_has_bounded_authorized_recovery(tmp_path):
    system = FakeSystem(tmp_path); system.restart_failures = 1
    with pytest.raises(m.ConfigError, match='recovery restart'): system.manager({'shared_buffers': '128MB'}, allow=True).apply()
    assert system.path.read_bytes() == system.original
    assert system.restarts == 2 and system.active


def test_role_defaults_and_no_package_bootstrap_or_hba_operations():
    defaults = yaml.safe_load((ROLE / 'defaults/main.yml').read_text())
    assert {k: defaults[k] for k in ['postgres_version', 'postgres_cluster', 'postgres_config', 'postgres_config_allow_restart']} == {'postgres_version': '18', 'postgres_cluster': 'main', 'postgres_config': {}, 'postgres_config_allow_restart': False}
    tasks = (ROLE / 'tasks/main.yml').read_text()
    assert 'krisx.ops.postgres_config_manage:' in tasks
    for forbidden in ['apt:', 'initdb', 'pg_basebackup', 'postgresql.service', 'state: reloaded', 'state: started']:
        assert forbidden not in tasks


def test_restart_authorization_applies_previously_removed_setting(tmp_path):
    system = FakeSystem(tmp_path)
    system.manager({'shared_buffers': '128MB'}, allow=True).apply()
    removed = system.manager({}).apply()
    assert removed['pending_restart'] == ['shared_buffers']
    applied = system.manager({}, allow=True).apply()
    assert not applied['file_changed'] and applied['restarted']
    assert applied['pending_restart'] == []


def test_busy_failed_restart_is_not_retried_blindly(tmp_path):
    system = FakeSystem(tmp_path); system.restart_failures = 1; system.busy_after_failure = True
    with pytest.raises(m.ConfigError, match='outcome is uncertain'):
        system.manager({'shared_buffers': '128MB'}, allow=True).apply()
    assert system.restarts == 1 and system.path.read_bytes() == system.original


def test_stopped_cluster_rejects_case_insensitive_alter_system_override(tmp_path):
    system = FakeSystem(tmp_path, active=False)
    (system.data / 'postgresql.auto.conf').write_text("WORK_MEM = '16MB'\n")
    with pytest.raises(m.ConfigError, match='ALTER SYSTEM'):
        system.manager({'work_mem': '8MB'}).apply()
    assert system.path.read_bytes() == system.original


def test_command_line_override_is_not_claimed_as_applied(tmp_path):
    system = FakeSystem(tmp_path); system.command_line_override = True
    with pytest.raises(m.ConfigError, match='command-line'):
        system.manager({'work_mem': '8MB'}).apply()
    assert system.path.read_bytes() == system.original and system.reloads == 0

