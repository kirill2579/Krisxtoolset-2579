"""Offline FreeBSD backend contract; these tests do not replace native acceptance."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_postgres_config_role import FakeSystem, m


class BSDSystem(FakeSystem):
    def __init__(self, tmp_path, active=True):
        super().__init__(tmp_path, active)
        self.bin = tmp_path / 'bin'; self.bin.mkdir()
        for name in ['postgres', 'psql', 'pg_ctl']:
            binary = self.bin / name; binary.write_text('#!/bin/sh\n'); binary.chmod(0o755)
        self.rc_wrong_pid = self.rc_stopped = self.bad_admin = False

    def manager(self, settings, allow=False, **kwargs):
        options = dict(config_file=str(self.path), data_dir=str(self.data), bin_dir=str(self.bin),
                       socket_dir='/run/postgresql', port=5432, service_name='postgresql',
                       os_user='pgowner', login_user='pgowner', runner=self.run, timeout=0)
        options.update(kwargs)
        return m.FreeBSDManager('18', 'main', settings, allow, **options)

    def run(self, args, postgres=False, check=True):
        if args[-1] == '--version':
            self.calls.append(args)
            return SimpleNamespace(stdout='postgres (PostgreSQL) 18.1\n', returncode=0)
        if args[-1] == 'unix_socket_directories':
            self.calls.append(args)
            return SimpleNamespace(stdout='/run/postgresql\n', returncode=0)
        if Path(args[0]).name == 'pg_ctl' or args[0] == '/usr/sbin/service':
            self.calls.append(args)
            if 'onerestart' in args:
                self.restarts += 1
                if self.restart_failures:
                    self.restart_failures -= 1; self.active = False
                    raise m.ConfigError('Restart failed')
                self.start += 1; self.pending = []; self.running = self.values()
                return SimpleNamespace(stdout='', returncode=0)
            active = self.active and not (args[0] == '/usr/sbin/service' and self.rc_stopped)
            pid = '456' if args[0] == '/usr/sbin/service' and self.rc_wrong_pid else '123'
            return SimpleNamespace(stdout='pg_ctl: server is running (PID: %s)\n' % pid if active else 'pg_ctl: no server running\n', returncode=0 if active else 3)
        if args[0].endswith('/psql') and "'superuser'" in args[-1]:
            self.calls.append(args)
            return SimpleNamespace(stdout=json.dumps({'user': 'pgowner', 'superuser': not self.bad_admin}), returncode=0)
        return super().run(args, postgres, check)


def assert_no_start(system):
    assert not any(a[0] in ['systemctl', 'pg_ctlcluster', 'runuser', 'pkg', 'sysrc'] for a in system.calls)
    assert not any('onestart' in a or 'start' in a or 'enable' in a for a in system.calls)


def test_running_reload_is_guarded_sql_and_idempotent(tmp_path):
    s = BSDSystem(tmp_path)
    first = s.manager({'work_mem': '8MB'}).apply()
    second = s.manager({'work_mem': '8MB'}).apply()
    assert first['file_changed'] and not second['file_changed']
    assert s.active and s.reloads == 2 and s.restarts == 0
    assert_no_start(s)


def test_stopped_instance_stays_stopped(tmp_path):
    s = BSDSystem(tmp_path, False)
    r = s.manager({'shared_buffers': '128MB'}).apply()
    assert r['file_changed'] and r['service_state'] == 'stopped'
    assert s.reloads == s.restarts == 0 and not s.active
    assert_no_start(s)


@pytest.mark.parametrize('active', [True, False])
@pytest.mark.parametrize('inspect_only', [True, False])
def test_restart_opt_in_rejected_before_any_mutation(tmp_path, active, inspect_only):
    s = BSDSystem(tmp_path, active)
    with pytest.raises(m.ConfigError, match='FreeBSD restart is unsupported'):
        s.manager({'shared_buffers': '128MB'}, True).apply(inspect_only=inspect_only)
    assert s.path.read_bytes() == s.original and s.active == active
    assert s.reloads == s.restarts == 0 and not s.calls


@pytest.mark.parametrize('fault', ['rc_wrong_pid', 'rc_stopped', 'bad_admin'])
def test_identity_mismatch_prevents_changes(tmp_path, fault):
    s = BSDSystem(tmp_path); setattr(s, fault, True)
    with pytest.raises(m.ConfigError): s.manager({'work_mem': '8MB'}).apply()
    assert s.path.read_bytes() == s.original and s.reloads == s.restarts == 0
    assert_no_start(s)


def test_profile_only_selected_instance_status_and_reload(tmp_path):
    s = BSDSystem(tmp_path)
    s.manager({'work_mem': '8MB'}, service_profile='analytics').apply()
    rc = [x for x in s.calls if x[0] == '/usr/sbin/service']
    assert rc and all(x[-1] == 'analytics' for x in rc)
    assert_no_start(s)


def test_inspect_only_never_stages_or_reloads(tmp_path):
    s = BSDSystem(tmp_path)
    result = s.manager({'work_mem': '8MB'}).apply(inspect_only=True)
    assert not result['changed'] and s.path.read_bytes() == s.original
    assert not list(s.path.parent.glob('.krisxtoolset-*'))
    assert s.reloads == s.restarts == 0


@pytest.mark.parametrize('options', [dict(config_file=''), dict(data_dir='relative'),
    dict(service_name='postgresql;bad'), dict(service_profile='bad;cmd'),
    dict(port=0), dict(port=True), dict(login_user='other')])
def test_invalid_explicit_instance_is_rejected(tmp_path, options):
    s = BSDSystem(tmp_path)
    with pytest.raises(m.ConfigError): s.manager({}, **options)
    assert s.calls == []


def test_missing_binary_fails_before_change(tmp_path):
    s = BSDSystem(tmp_path); (s.bin / 'pg_ctl').unlink()
    with pytest.raises(m.ConfigError, match='binary missing'): s.manager({}).apply()
    assert s.path.read_bytes() == s.original and s.calls == []


def test_wrong_port_and_socket_rejected_for_stopped_instance(tmp_path):
    s = BSDSystem(tmp_path, False)
    for options in [dict(port=5433), dict(socket_dir='/tmp/other')]:
        with pytest.raises(m.ConfigError): s.manager({}, **options).apply()
    assert s.path.read_bytes() == s.original


def test_native_candidate_error_no_mutation(tmp_path):
    s = BSDSystem(tmp_path); s.invalid_native = True
    with pytest.raises(m.ConfigError): s.manager({'work_mem': '8MB'}).apply()
    assert s.path.read_bytes() == s.original and s.reloads == s.restarts == 0


def test_reload_failure_rollback_no_start(tmp_path):
    s = BSDSystem(tmp_path); s.reload_failure = True
    with pytest.raises(m.ConfigError): s.manager({'work_mem': '8MB'}).apply()
    assert s.path.read_bytes() == s.original and s.restarts == 0
    assert_no_start(s)


def test_bsd_runner_drops_identity_without_runuser(monkeypatch):
    calls = []
    monkeypatch.setattr(m.pwd, 'getpwnam', lambda name: SimpleNamespace(pw_uid=1234, pw_gid=5678))
    monkeypatch.setattr(m.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(m.os, 'getgrouplist', lambda user, group: [5678, 9012])
    monkeypatch.setenv('PGPASSWORD', 'must-not-leak')
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout='ok')
    monkeypatch.setattr(m.subprocess, 'run', run)
    m.bsd_runner('pgowner')(['/usr/local/bin/postgres', '--version'], postgres=True)
    args, kwargs = calls[0]
    assert args[0] == '/usr/local/bin/postgres'
    assert kwargs['user'] == 1234 and kwargs['group'] == 5678
    assert kwargs['extra_groups'] == [5678, 9012]
    assert 'PGPASSWORD' not in kwargs['env'] and kwargs['env']['LC_ALL'] == 'C'


def test_unknown_service_user_is_clear_preflight_failure(monkeypatch):
    def missing(name): raise KeyError(name)
    monkeypatch.setattr(m.pwd, 'getpwnam', missing)
    with pytest.raises(m.ConfigError, match='must already exist'):
        m.bsd_runner('nonexistent')


def test_pending_restart_requests_manual_action_not_unsupported_opt_in(tmp_path):
    s = BSDSystem(tmp_path)
    result = s.manager({'shared_buffers': '128MB'}).apply()
    assert result['pending_restart'] and not result['restarted']
    assert 'manually' in result['message'] and 'allow_restart: true' not in result['message']
    assert s.restarts == 0


def test_restart_permission_is_checked_before_tls_delivery():
    import yaml
    tasks = yaml.safe_load((Path(__file__).resolve().parents[1] / 'roles/postgres_config/tasks/main.yml').read_text())
    preflight = next(i for i, task in enumerate(tasks) if task.get('krisx.ops.postgres_config_manage', {}).get('inspect_only'))
    tls = next(i for i, task in enumerate(tasks) if task.get('ansible.builtin.include_tasks') == 'tls.yml')
    assert preflight < tls
    assert tasks[preflight]['krisx.ops.postgres_config_manage']['allow_restart'] == '{{ postgres_config_allow_restart }}'
    assert tasks[preflight]['when'] == "ansible_facts.os_family == 'FreeBSD'"



@pytest.mark.parametrize('real_restart', [False, True])
def test_reload_identity_uses_exact_epoch_not_display_timezone(tmp_path, real_restart):
    s = BSDSystem(tmp_path)
    original_run = s.run
    snapshots = []

    def run(args, postgres=False, check=True):
        result = original_run(args, postgres=postgres, check=check)
        if args[0].endswith('/psql') and 'pg_postmaster_start_time()' in args[-1]:
            sql = args[-1]
            snapshots.append(sql)
            state = json.loads(result.stdout)
            # Model PostgreSQL's same instant displayed differently after reload.
            # Exact epoch strings retain microseconds beyond floating point precision.
            if 'extract(epoch from pg_postmaster_start_time())::text' in sql:
                state['start_time'] = ('1795000000.123457' if real_restart and s.reloads
                                       else '1795000000.123456')
            else:
                state['start_time'] = ('2026-11-18 13:00:00+05' if s.reloads
                                       else '2026-11-18 08:00:00+00')
            assert 'extract(epoch from pg_conf_load_time())::text' in sql
            state['load_time'] = '1795000001.%06d' % s.load
            result.stdout = json.dumps(state)
        return result

    s.run = run
    manager = s.manager({'timezone': 'Asia/Almaty', 'datestyle': 'SQL, DMY'})
    if real_restart:
        with pytest.raises(m.ConfigError, match='restarted unexpectedly'):
            manager.apply()
        assert s.path.read_bytes() == s.original
    else:
        result = manager.apply()
        assert result['reloaded'] and not result['restarted']
        assert not result['pending_restart']
    assert snapshots and s.restarts == 0
