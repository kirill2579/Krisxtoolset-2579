"""Standalone HBA contracts/rendering, without importing the legacy postgres role."""
import copy
import pytest
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from ansible.errors import AnsibleFilterError
from postgres_admin_support import ROOT, DEFAULTS, f


def render(standby=False, tls=False, hba=None, local=None):
    env=Environment(loader=FileSystemLoader(ROOT/'roles/postgres_admin/templates'),undefined=StrictUndefined)
    env.filters.update({f"krisx.ops.{name}": value for name, value in f.FilterModule().filters().items()})
    values=dict(DEFAULTS,postgres_tls_enabled=tls,postgres_hba=hba or [],postgres_local_hba=local or [],
                _postgres_admin_live={'query_result':[{'in_recovery':standby}]})
    return env.get_template('pg_hba_block.conf.j2').render(**values)


@pytest.mark.parametrize('value',[None,{},'all',True])
def test_hba_must_be_a_list(value):
    with pytest.raises(AnsibleFilterError):f.postgres_admin_hba_contract(value)


@pytest.mark.parametrize('rule',[
    {'database':'all','user':'app','address':'0.0.0.1/0'},
    {'database':'all','user':'app','address':'example.test'},
    {'database':'all','user':'app','address':'192.0.2.3/32','standby':'true'},
    {'database':'all','user':'app','address':'192.0.2.3/32','state':'update'},
    {'database':'all','user':'app\nlocal all all trust','address':'192.0.2.3/32'},
    {'database':'all','user':'app','address':'192.0.2.3/32','method':'trust'},
])
def test_reject_unsafe_or_ambiguous_hba(rule):
    with pytest.raises(AnsibleFilterError):f.postgres_admin_hba_contract([rule])


def test_reject_conflicting_hba_duplicates():
    rule=dict(database='all',user='app',address='192.0.2.3/32')
    with pytest.raises(AnsibleFilterError):f.postgres_admin_hba_contract([rule,dict(rule,state='absent')])


def test_primary_standby_absent_tls_and_local_rules():
    network=[dict(database='replication',user='repl',address='192.0.2.3/32'),
             dict(database='app',user='reader',address='192.0.2.4/32',standby=True),
             dict(database='app',user='removed',address='192.0.2.5/32',state='absent')]
    local=[dict(database='app',user='login'),dict(database='app',user='replica',standby=True)]
    assert f.postgres_admin_hba_contract(network) and f.postgres_admin_local_hba_contract(local)
    primary=render(hba=network,local=local);replica=render(True,True,network,local)
    assert 'local all postgres peer' in primary and 'local "app" "login" scram-sha-256' in primary
    assert 'host replication "repl" 192.0.2.3/32 scram-sha-256' in primary
    assert 'reader' not in primary and '"replica"' not in primary and 'removed' not in primary
    assert 'hostssl "app" "reader" 192.0.2.4/32 scram-sha-256' in replica and 'local "app" "replica"' in replica
    assert 'local all all' not in primary and 'trust' not in primary


def test_hba_and_sql_order_and_no_implicit_lifecycle_operations():
    role=ROOT/'roles/postgres_admin'
    assert yaml.safe_load((role/'meta/main.yml').read_text())=={'dependencies':[]}
    default=yaml.safe_load((role/'defaults/main.yml').read_text())
    assert default['postgres_admin_manage_hba'] is False
    assert default['postgres_cluster']=='main'
    all_tasks='\n'.join(p.read_text() for p in (role/'tasks').glob('*.yml'))
    for forbidden in ['ansible.builtin.service:', 'ansible.builtin.systemd:', 'ansible.builtin.apt:',
                      'ansible.builtin.include_role:', 'delegate_to:', 'run_once:', 'pg_basebackup', 'pg_dropcluster']:
        assert forbidden not in all_tasks
    queries=yaml.safe_load((role/'tasks/admin_primary.yml').read_text())
    lookup=next(i for i,t in enumerate(queries) if t.get('ansible.builtin.include_tasks')=='pgbouncer_lookup.yml')
    membership=next(i for i,t in enumerate(queries) if t.get('community.postgresql.postgresql_membership',{}).get('state')=='present')
    database=next(i for i,t in enumerate(queries) if t.get('community.postgresql.postgresql_query',{}).get('query','').startswith('CREATE DATABASE'))
    assert database<lookup<membership



def test_platform_defaults_require_explicit_freebsd_paths_keep_linux_values():
    env=Environment(undefined=StrictUndefined)
    defaults=yaml.safe_load((ROOT/'roles/postgres_admin/defaults/main.yml').read_text())
    def value(key,family):
        return env.from_string(defaults[key]).render(ansible_facts={'os_family':family},
            postgres_version='18',postgres_cluster='main')
    assert value('postgres_data_dir','Debian')=='/var/lib/postgresql/18/main'
    assert value('postgres_config_dir','Debian')=='/etc/postgresql/18/main'
    assert value('postgres_socket_dir','Debian')=='/var/run/postgresql'
    for key in ('postgres_data_dir','postgres_config_dir','postgres_socket_dir'):
        assert value(key,'FreeBSD')==''
