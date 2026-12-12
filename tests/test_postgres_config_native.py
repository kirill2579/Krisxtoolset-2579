"""Optional native PostgreSQL parser/reload tests in a disposable private cluster.

No inventory/DSN is accepted, TCP is disabled, and systemd calls are replaced only
with pg_ctl against this freshly initialized directory. Requires native binaries.
"""
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from test_postgres_config_role import m

BINDIR = Path(os.environ.get('POSTGRES_TEST_BINDIR', '/usr/lib/postgresql/18/bin'))
pytestmark = pytest.mark.skipif(not (BINDIR / 'initdb').is_file(), reason='Native PostgreSQL binaries unavailable; set POSTGRES_TEST_BINDIR')


def test_native_parser_reload_pending_restart_and_stopped_policy(tmp_path):
    data, sockets = tmp_path / 'data', tmp_path / 'socket'
    sockets.mkdir()
    subprocess.run([str(BINDIR / 'initdb'), '-D', str(data), '--username=postgres',
                    '--auth-local=trust', '--auth-host=reject', '--no-locale'], check=True, capture_output=True)
    version = (data / 'PG_VERSION').read_text().strip()
    root = tmp_path / 'etc/postgresql'
    path = root / version / 'main/postgresql.conf'; path.parent.mkdir(parents=True)
    (path.parent / 'conf.d').mkdir()
    (path.parent / 'conf.d/10-existing.conf').write_text("work_mem = '2MB'\n")
    path.write_text("data_directory = '%s'\nhba_file = '%s'\nident_file = '%s'\n"
                    "unix_socket_directories = '%s'\nlisten_addresses = ''\nport = 55432\n"
                    "shared_buffers = '16MB'\ninclude_dir = 'conf.d'\n" %
                    (data, data / 'pg_hba.conf', data / 'pg_ident.conf', sockets))
    pgctl = [str(BINDIR / 'pg_ctl'), '-D', str(data), '-w']
    def native_run(args, postgres=False, check=True):
        if args[0] == 'systemctl' and args[1] == 'show':
            status = subprocess.run(pgctl + ['status'], capture_output=True)
            return SimpleNamespace(stdout='active' if status.returncode == 0 else 'inactive', returncode=0)
        if args[0] == 'systemctl' and args[1] == 'restart':
            args = pgctl + ['restart', '-o', '-c config_file=' + str(path)]
        elif args[0] == 'pg_ctlcluster':
            args = pgctl + ['status']
        result = subprocess.run(args, capture_output=True, text=True, timeout=30)
        if check and result.returncode:
            raise m.ConfigError('native fixture command failed: ' + result.stderr)
        return result
    def manager(settings, restart=False):
        result = m.Manager(version, 'main', settings, restart, native_run, str(root))
        result.binary, result.psql = str(BINDIR / 'postgres'), str(BINDIR / 'psql')
        return result
    try:
        subprocess.run(pgctl + ['start', '-l', str(tmp_path / 'postgres.log'), '-o', '-c config_file=' + str(path)], check=True, capture_output=True)
        result = manager({'work_mem': '8MB'}).apply()
        assert result['reloaded'] and not result['restarted'] and not result['pending_restart']
        result = manager({'work_mem': '8MB', 'shared_buffers': '32MB'}).apply()
        assert result['pending_restart'] == ['shared_buffers'] and not result['restarted']
        result = manager({'work_mem': '8MB', 'shared_buffers': '32MB'}, True).apply()
        assert not result['file_changed'] and result['restarted'] and not result['pending_restart']
        before = path.read_bytes()
        with pytest.raises(m.ConfigError): manager({'invalid_krisxtoolset_setting': True}).apply()
        assert path.read_bytes() == before
        subprocess.run(pgctl + ['stop', '-m', 'fast'], check=True, capture_output=True)
        result = manager({'work_mem': '16MB'}, True).apply()
        assert result['service_state'] == 'stopped' and result['pending_restart'] is None
        assert not result['restarted'] and not result['reloaded']
    finally:
        subprocess.run(pgctl + ['stop', '-m', 'fast'], capture_output=True)
