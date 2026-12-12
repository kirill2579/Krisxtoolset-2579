"""Run the actual role/module protocol; only host commands and paths are fixtures."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from test_postgres_config_role import FakeSystem, ROLE


def save_state(system, path):
    data = dict(system.__dict__)
    for key in ['root', 'path', 'data']: data[key] = str(data[key])
    data['original'] = data['original'].hex()
    path.write_text(json.dumps(data))


@pytest.mark.parametrize('active,allow,settings,check', [
    (True, False, {'work_mem': '8MB'}, False),
    (True, True, {'shared_buffers': '128MB'}, False),
    (False, True, {'shared_buffers': '128MB'}, False),
    (True, False, {'work_mem': '8MB'}, True),
])
def test_real_ansible_role_and_module_protocol(tmp_path, active, allow, settings, check):
    ansible = Path(sys.executable).parent / 'ansible-playbook'
    if not ansible.exists(): pytest.skip('ansible-core unavailable')
    system = FakeSystem(tmp_path, active)
    state = tmp_path / 'state.json'; save_state(system, state)
    collection = tmp_path / 'collections/ansible_collections/krisx/ops'
    role = collection / 'roles/postgres_config'; shutil.copytree(ROLE, role)
    (collection / 'plugins/modules').mkdir(parents=True)
    binary_root = tmp_path / 'bin'; (binary_root / '18/bin').mkdir(parents=True)
    for relative, label in [('systemctl', 'systemctl'), ('pg_ctlcluster', 'pg_ctlcluster'),
                            ('18/bin/postgres', '/usr/lib/postgresql/18/bin/postgres'),
                            ('18/bin/psql', '/usr/lib/postgresql/18/bin/psql')]:
        binary = binary_root / relative
        binary.write_text('#!' + sys.executable + '\n' + '''
import json, sys
from pathlib import Path
sys.path.insert(0, %r)
from test_postgres_config_role import FakeSystem
state = Path(%r)
data = json.loads(state.read_text())
for key in ['root', 'path', 'data']: data[key] = Path(data[key])
data['original'] = bytes.fromhex(data['original'])
system = FakeSystem.__new__(FakeSystem); system.__dict__.update(data)
try:
    result = system.run([%r] + sys.argv[1:], postgres=True)
    output, code = result.stdout, result.returncode
except Exception as error:
    output, code = str(error), 1
saved = dict(system.__dict__)
for key in ['root', 'path', 'data']: saved[key] = str(saved[key])
saved['original'] = saved['original'].hex()
state.write_text(json.dumps(saved))
sys.stdout.write(output)
sys.exit(code)
''' % (str(Path(__file__).parent), str(state), label))
        binary.chmod(0o755)
    module = collection / 'plugins/modules/postgres_config_manage.py'
    source = (ROLE.parents[1] / 'plugins/modules/postgres_config_manage.py').read_text().replace("config_root='/etc/postgresql'", 'config_root=%r' % str(system.root))
    source = source.replace("'/usr/lib/postgresql/", repr(str(binary_root) + '/')[:-1])
    # A disposable test account owns all fixture files/processes. Production code
    # still requires the installed postgres account and become: true.
    source = source.replace("uid = pwd.getpwnam('postgres').pw_uid", 'uid = os.geteuid()')
    module.write_text(source)
    play = tmp_path / 'play.yml'
    play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
        'vars': {'ansible_facts': {'os_family': 'Debian', 'service_mgr': 'systemd'},
                 'postgres_config': settings, 'postgres_config_allow_restart': allow},
        'roles': ['krisx.ops.postgres_config']}]))
    env = dict(os.environ, PATH=str(binary_root) + os.pathsep + os.environ['PATH'],
               ANSIBLE_HOME=str(tmp_path / 'ansible'), ANSIBLE_COLLECTIONS_PATH=str(tmp_path / 'collections'),
               ANSIBLE_REMOTE_TMP=str(tmp_path / 'remote'))
    result = subprocess.run([str(ansible), '-i', 'localhost,', '-c', 'local', str(play)] + (['--check'] if check else []),
                            env=env, text=True, capture_output=True)
    if check:
        assert result.returncode != 0 and 'Check mode is unsupported' in result.stdout
        assert json.loads(state.read_text())['calls'] == []
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        observed = json.loads(state.read_text())
        assert observed['active'] is active
        assert observed['restarts'] == int(active and allow)
        assert observed['reloads'] == int(active)
        assert 'pending_restart' in result.stdout
