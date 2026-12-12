"""Execute the real admin task graph with explicitly mocked SQL transport.

No PostgreSQL server or external host is contacted. The catalog model checks
skip/order/idempotence/error propagation, not PostgreSQL's SQL parser.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import pytest
import yaml
from postgres_admin_support import ROOT

MODULE = r'''
import json, os, re
from ansible.module_utils.basic import AnsibleModule
m=AnsibleModule(argument_spec={
 'login_unix_socket':dict(type='str'), 'login_port':dict(type='int'),
 'login_db':dict(type='str'), 'login_user':dict(type='str'), 'query':dict(type='raw'),
 'named_args':dict(type='dict',default={},no_log=True), 'autocommit':dict(type='bool'),
 'groups':dict(type='list'), 'target_roles':dict(type='list'),
 'state':dict(type='str'), 'trust_input':dict(type='bool')})
p=os.environ['CATALOG_FIXTURE'];s=json.load(open(p));q=m.params.get('query')
if s.get('connection_failure'): m.fail_json(msg='Connection refused fixture')
if m.params['login_user'] != s.get('expected_login_user','postgres'):
 m.fail_json(msg='Unexpected login account fixture')
if q and isinstance(q,str) and q.startswith("SELECT current_setting('data_directory')"):
 m.exit_json(changed=False,query_result=[s['server']])
if q and isinstance(q,str) and q.startswith("SELECT current_setting('hba_file')"):
 m.exit_json(changed=False,query_result=[{'hba_file':s['server']['hba_file'],'started_at':'2030-01-01','loaded_at':'2030-01-02'}])
if q and isinstance(q,str) and q.startswith('SELECT line_number'):
 m.exit_json(changed=False,query_result=[{'line_number':3,'error':'mock parse error'}] if s.get('hba_invalid') else [])
if q and isinstance(q,str) and q.startswith('SELECT pg_reload_conf'):
 s['events'].append('reload');s['pending_reload']=False;json.dump(s,open(p,'w'));m.exit_json(changed=True,query_result=[{'signaled':True}])
if q and isinstance(q,str) and q.startswith('SELECT pg_conf_load_time'):
 m.exit_json(changed=False,query_result=[{'reloaded':not s.get('reload_timeout',False) and not s.get('pending_reload',False),'same_postmaster':True,'hba_valid':True}])
if isinstance(q,list) and 'krisxtoolset.lookup_changed' in ' '.join(q):
 sql=' '.join(q)
 names=re.findall('CREATE ROLE "([a-z_][a-z0-9_]*)"',sql)
 for name in names:s['roles'].setdefault(name,{})
 s['events'].append('lookup');json.dump(s,open(p,'w'));m.exit_json(changed=True,query_result=[{'changed':True}])
if isinstance(q,list):
 sql=' '.join(q);name=re.search(r"WHERE rolname = '([a-z_][a-z0-9_]*)'",sql).group(1)
 if name not in s['roles']:m.fail_json(msg='no rows in STRICT update')
 params=m.params['named_args']
 if params:
  if (s['roles'][name].get('verifier') or '')!=params['expected_verifier']:m.fail_json(msg='credential changed fixture')
  password_changed=bool(params['desired_verifier'])
  if password_changed:s['roles'][name]['verifier']=params['desired_verifier']
 else:password_changed=False
 absolute=re.search(r"desired_until timestamptz := '([^']+)'",sql)
 relative=re.search(r'make_interval\(secs => ([0-9]+)\)',sql)
 target=absolute.group(1) if absolute else ('dbclock+'+relative.group(1)+':'+str(len(s['events'])) if relative else None)
 cap=re.search(r'existing\.rolconnlimit IS DISTINCT FROM (-?\d+)',sql)
 limit_changed=bool(cap and s['roles'][name].get('limit',-1)!=int(cap.group(1)))
 if limit_changed:s['roles'][name]['limit']=int(cap.group(1))
 changed=password_changed or limit_changed or (target is not None and s['roles'][name].get('expiry')!=target)
 if target is not None:s['roles'][name]['expiry']=target
 if changed:s['events'].append('update:'+name)
 json.dump(s,open(p,'w'));m.exit_json(changed=changed,query_result=[{'changed':changed}])
if q and q.startswith('SELECT (clock_timestamp()'):
 m.exit_json(changed=False,query_result=[{'valid_until':'2030-01-01 00:00:00+00'}])
if q and q.startswith('SELECT rolpassword'):
 name=m.params['named_args']['role_name']
 if name=='fail_read':m.fail_json(msg='credential read failure fixture')
 m.exit_json(changed=False,query_result=[{'rolpassword':s['roles'][name].get('verifier')}] if name in s['roles'] else [])
if q and q.startswith('SELECT rolname'):
 m.exit_json(changed=False,query_result=[{'rolname':n} for n in s['roles']])
if q and q.startswith('SELECT datname'):
 m.exit_json(changed=False,query_result=[{'datname':n} for n in s['databases']])
if q:
 name=re.search(r'"([a-z_][a-z0-9_]*)"',q).group(1)
 if name=='blocked': m.fail_json(msg='native dependency failure fixture')
 if q.startswith('CREATE ROLE'):
  if name in s['roles']: m.fail_json(msg='duplicate role')
  s['roles'][name]={'created':True}
  cap=re.search(r'CONNECTION LIMIT (-?\d+)',q)
  if cap:s['roles'][name]['limit']=int(cap.group(1))
  if 'role_expiry' in m.params['named_args']:s['roles'][name]['expiry']=m.params['named_args']['role_expiry']
 elif q.startswith('CREATE DATABASE'):
  if name in s['databases']: m.fail_json(msg='duplicate database')
  s['databases'][name]={'owner':re.findall(r'"([a-z_][a-z0-9_]*)"',q)[1]}
 elif q.startswith('DROP DATABASE'):
  assert 'FORCE' not in q; s['databases'].pop(name,None)
 elif q.startswith('DROP ROLE'):
  assert 'CASCADE' not in q; s['roles'].pop(name,None)
 else: m.fail_json(msg='unexpected SQL')
 s['events'].append(q.split('"')[0].strip()+':'+name);changed=True
else:
 changed=False
 for g in m.params['groups']:
  for u in m.params['target_roles']:
   if g not in s['roles'] or u not in s['roles']:m.fail_json(msg='membership endpoint missing')
   e=[g,u];present=e in s['edges']
   if m.params['state']=='present' and not present:s['edges'].append(e);changed=True
   if m.params['state']=='absent' and present:s['edges'].remove(e);changed=True
 s['events'].append('membership:'+m.params['state'])
json.dump(s,open(p,'w'));m.exit_json(changed=changed,query_result=[])
'''


def run_admin(tmp_path, variables=None, initial=None, check=False, verbose=False):
    binary=Path(sys.executable).parent/'ansible-playbook'
    if not binary.exists(): pytest.skip('ansible-core unavailable')
    collection=tmp_path/'collections/ansible_collections/krisx/ops'
    role=collection/'roles/postgres_admin'
    shutil.copytree(ROOT/'roles/postgres_admin',role)
    shutil.copytree(ROOT/'plugins/filter',collection/'plugins/filter')
    def unprivileged(tasks):
        for task in tasks:
            task.pop('become',None);task.pop('become_user',None);task.pop('become_method',None)
            for key in ['block','rescue','always']:
                if key in task:unprivileged(task[key])
            if 'retries' in task:task['retries']=1;task['delay']=0
    for path in (role/'tasks').glob('*.yml'):
        tasks=yaml.safe_load(path.read_text());unprivileged(tasks);path.write_text(yaml.safe_dump(tasks))
    modules=tmp_path/'collections/ansible_collections/community/postgresql/plugins/modules';modules.mkdir(parents=True)
    for name in ['postgresql_query','postgresql_membership','postgresql_schema','postgresql_privs']:
        (modules/(name+'.py')).write_text(MODULE)
    config=tmp_path/'config';config.mkdir();hba=config/'pg_hba.conf'
    hba.write_text('# Existing rules stay intact\nlocal all postgres peer\nhost all retained 192.0.2.1/32 scram-sha-256\n');hba.chmod(0o640)
    values=dict(postgres_data_dir=str(tmp_path/'data'),postgres_config_dir=str(config),postgres_socket_dir=str(tmp_path/'socket'))
    values.update(variables or {})
    if values.get('postgres_hba_file'):
        original=hba.read_bytes();hba=Path(values['postgres_hba_file']);hba.parent.mkdir(parents=True,exist_ok=True)
        hba.write_bytes(original);hba.chmod(0o640)
    initial=initial or dict(roles={},databases={},edges=[],events=[])
    initial.setdefault('server',dict(data_directory=values['postgres_data_dir'],config_file=values.get('postgres_config_file',str(config/'postgresql.conf')),
        hba_file=str(hba),password_encryption='scram-sha-256',ssl='off',in_recovery=False,current_user='postgres',server_major=18))
    initial['server'].update(initial.pop('server_overrides',{}))
    state=tmp_path/'catalog.json';state.write_text(json.dumps(initial))
    play=tmp_path/'play.yml';play.write_text(yaml.safe_dump([dict(hosts='localhost',gather_facts=False,vars=values,roles=['krisx.ops.postgres_admin'])]))
    env=dict(os.environ,ANSIBLE_HOME=str(tmp_path/'ansible'),ANSIBLE_ROLES_PATH=str(tmp_path/'roles'),
             ANSIBLE_COLLECTIONS_PATH=str(tmp_path/'collections'),ANSIBLE_REMOTE_TMP=str(tmp_path/'remote-tmp'),CATALOG_FIXTURE=str(state))
    command=[str(binary),'-i','localhost,','-c','local',str(play)]+(['--check'] if check else [])+(['-vvv'] if verbose else [])
    def run():
        result=subprocess.run(command,env=env,capture_output=True,text=True)
        return result,json.loads(state.read_text())
    return run,hba


def test_empty_role_is_a_noop(tmp_path):
    run,hba=run_admin(tmp_path);before=hba.read_text();r,s=run()
    assert r.returncode==0,r.stdout+r.stderr
    assert not s['events'] and hba.read_text()==before and 'changed=0' in r.stdout


def test_existing_objects_preserved_create_drop_order_and_second_run(tmp_path):
    variables={'postgres_users':[dict(name='existing',flags='LOGIN,SUPERUSER',password='ignored'),dict(name='new_owner'),dict(name='old_owner',state='absent')],
       'postgres_databases':[dict(name='existing_db',owner='new_owner',encoding='LATIN1'),dict(name='new_db',owner='new_owner'),dict(name='old_db',state='absent')],
       'postgres_memberships':[dict(groups=['old_owner'],members=['existing'],state='absent')]}
    initial=dict(roles=dict(existing={'password':'unchanged'},old_owner={}),databases=dict(existing_db={'owner':'actual_owner','encoding':'UTF8'},old_db={}),edges=[['old_owner','existing']],events=[])
    run,hba=run_admin(tmp_path,variables,initial);before=hba.read_text();r,s=run()
    assert r.returncode==0,r.stdout+r.stderr
    assert s['roles']['existing']==initial['roles']['existing'] and s['databases']['existing_db']==initial['databases']['existing_db']
    assert s['events']==['CREATE ROLE:new_owner','membership:absent','DROP DATABASE IF EXISTS:old_db','DROP ROLE IF EXISTS:old_owner','CREATE DATABASE:new_db']
    r,again=run();assert r.returncode==0,r.stdout+r.stderr
    assert again==s and hba.read_text()==before and 'changed=0' in r.stdout


@pytest.mark.parametrize('field,value',[('data_directory','/wrong'),('config_file','/wrong'),('server_major',17),('current_user','other'),('password_encryption','md5')])
def test_wrong_server_refused_before_any_mutation(tmp_path,field,value):
    run,hba=run_admin(tmp_path,{'postgres_users':[dict(name='new_owner')]},dict(roles={},databases={},edges=[],events=[],server_overrides={field:value}))
    before=hba.read_text();r,s=run();assert r.returncode!=0
    assert not s['events'] and hba.read_text()==before


def test_standby_skips_sql_but_applies_local_hba(tmp_path):
    run,hba=run_admin(tmp_path,{'postgres_users':[dict(name='new_owner')],'postgres_admin_manage_hba':True,
        'postgres_hba':[dict(database='app',user='app',address='192.0.2.3/32',standby=True)]},
        dict(roles={},databases={},edges=[],events=[],server_overrides={'in_recovery':True}))
    before=hba.read_text();r,s=run();assert r.returncode==0,r.stdout+r.stderr
    assert s['events']==['reload'] and not s['roles'] and before in hba.read_text()
    assert '192.0.2.3/32' in hba.read_text() and 'SQL administration is skipped' in r.stdout


def test_hba_preserves_unmanaged_lines_mode_and_reloads_on_retry(tmp_path):
    run,hba=run_admin(tmp_path,{'postgres_admin_manage_hba':True,'postgres_hba':[dict(database='app',user='app',address='192.0.2.2/32')]})
    before=hba.read_text();r,s=run();assert r.returncode==0,r.stdout+r.stderr
    assert s['events']==['reload'] and before in hba.read_text() and hba.stat().st_mode&0o777==0o640
    assert 'BEGIN KRISX POSTGRES_ADMIN' in hba.read_text() and '192.0.2.2/32' in hba.read_text()
    r,again=run();assert r.returncode==0,r.stdout+r.stderr
    assert again['events']==['reload','reload'] and hba.read_text().count('BEGIN KRISX POSTGRES_ADMIN')==1


@pytest.mark.parametrize('mode,events',[('hba_invalid',[]),('reload_timeout',['reload','reload'])])
def test_hba_failure_restores_original_bytes_without_restart(tmp_path,mode,events):
    initial=dict(roles={},databases={},edges=[],events=[],**{mode:True})
    run,hba=run_admin(tmp_path,{'postgres_admin_manage_hba':True},initial);before=hba.read_bytes()
    r,s=run();assert r.returncode!=0,r.stdout+r.stderr
    assert hba.read_bytes()==before and hba.stat().st_mode&0o777==0o640 and s['events']==events


def test_fresh_lookup_creates_gate_before_membership(tmp_path):
    variables=dict(postgres_users=[dict(name='application'),dict(name='lookup_login',flags='LOGIN',password='synthetic-fixture-password')],
        postgres_databases=[dict(name='appdb',owner='application')],
        postgres_memberships=[dict(groups=['connect_gate'],members=['application'])],
        postgres_pgbouncer_lookup_enabled=True,postgres_pgbouncer_lookup_database='appdb',postgres_pgbouncer_lookup_schema='pooler',
        postgres_pgbouncer_lookup_function='lookup',postgres_pgbouncer_lookup_auth_user='lookup_login',
        postgres_pgbouncer_lookup_gate_role='connect_gate',postgres_pgbouncer_lookup_owner_role='lookup_owner')
    run,_=run_admin(tmp_path,variables);r,s=run();assert r.returncode==0,r.stdout+r.stderr
    assert s['events'].index('CREATE DATABASE:appdb')<s['events'].index('lookup')<s['events'].index('membership:present')
    assert ['connect_gate','application'] in s['edges'] and 'synthetic-fixture-password' not in r.stdout+r.stderr


def test_check_mode_fails_without_mutation(tmp_path):
    run,hba=run_admin(tmp_path,{'postgres_users':[dict(name='postgres',state='absent')]},check=True)
    before=hba.read_bytes();r,s=run();assert r.returncode!=0
    assert not s['events'] and hba.read_bytes()==before


def test_native_dependency_failure_stops_before_role_deletion(tmp_path):
    run,_=run_admin(tmp_path,{'postgres_users':[dict(name='owner',state='absent')],'postgres_databases':[dict(name='blocked',state='absent')]},
        dict(roles={'owner':{}},databases={'blocked':{}},edges=[],events=[]))
    r,s=run();assert r.returncode!=0 and 'native dependency failure fixture' in r.stdout
    assert 'owner' in s['roles'] and 'blocked' in s['databases'] and not s['events']


def test_explicit_password_update_is_secret_free_and_idempotent(tmp_path):
    password="synthetic-new-password-'%$not-secret"
    run,_=run_admin(tmp_path,{'postgres_users':[dict(name='app',state='update',password=password)]},
        dict(roles={'app':{'verifier':None,'other':'retained'}},databases={},edges=[],events=[]),verbose=True)
    r,s=run();assert r.returncode==0,r.stdout+r.stderr
    assert password not in r.stdout+r.stderr and s['events']==['update:app']
    assert s['roles']['app']['verifier'].startswith('SCRAM-SHA-256$') and s['roles']['app']['other']=='retained'
    r,again=run();assert r.returncode==0,r.stdout+r.stderr
    assert password not in r.stdout+r.stderr and again==s and 'changed=0' in r.stdout


def test_absolute_expiry_updates_once_without_password_reset(tmp_path):
    run,_=run_admin(tmp_path,{'postgres_users':[dict(name='app',state='update',valid_until='2030-01-01T00:00:00Z')]},
        dict(roles={'app':{'password':'retained'}},databases={},edges=[],events=[]))
    r,s=run();assert r.returncode==0,r.stdout+r.stderr
    assert s['events']==['update:app'] and s['roles']['app']['password']=='retained'
    r,again=run();assert r.returncode==0,r.stdout+r.stderr
    assert again==s and 'changed=0' in r.stdout


def test_unchanged_but_unloaded_hba_is_applied_on_retry(tmp_path):
    run,hba=run_admin(tmp_path,{'postgres_admin_manage_hba':True})
    r,s=run();assert r.returncode==0,r.stdout+r.stderr
    # Model interruption after exactly these bytes were written but before reload.
    # The second invocation must not infer active policy from unchanged content.
    before=hba.read_bytes();s['events']=[];s['pending_reload']=True
    (tmp_path/'catalog.json').write_text(json.dumps(s))
    r,again=run();assert r.returncode==0,r.stdout+r.stderr
    assert hba.read_bytes()==before and again['events']==['reload'] and not again['pending_reload']



def test_freebsd_custom_account_paths_and_second_run(tmp_path):
    variables = dict(ansible_facts={'os_family':'FreeBSD','distribution_version':'15.1'},
        postgres_os_user='pgsql', postgres_admin_login_user='pgsql',
        postgres_config_file=str(tmp_path/'custom/server.conf'),
        postgres_hba_file=str(tmp_path/'custom/access.conf'),
        postgres_users=[dict(name='application')], postgres_admin_manage_hba=True)
    initial = dict(roles={},databases={},edges=[],events=[],expected_login_user='pgsql',
                   server_overrides={'current_user':'pgsql'})
    run,hba=run_admin(tmp_path,variables,initial)
    before=hba.read_text();r,s=run()
    assert r.returncode==0,r.stdout+r.stderr
    assert s['events']==['CREATE ROLE:application','reload']
    assert 'local all pgsql peer' in hba.read_text() and before in hba.read_text()
    r,again=run()
    assert r.returncode==0,r.stdout+r.stderr
    assert again['events']==s['events']+['reload']


def test_freebsd_old_release_refused_before_sql(tmp_path):
    run,hba=run_admin(tmp_path,dict(ansible_facts={'os_family':'FreeBSD','distribution_version':'14.3'},
                                  postgres_users=[dict(name='application')]))
    before=hba.read_bytes();r,s=run()
    assert r.returncode!=0 and not s['events'] and hba.read_bytes()==before
    assert 'FreeBSD 15 or later' in r.stdout


def test_freebsd_requires_explicit_paths_before_sql(tmp_path):
    run,hba=run_admin(tmp_path,dict(ansible_facts={'os_family':'FreeBSD','distribution_version':'15.0'},
                                  postgres_data_dir='',postgres_users=[dict(name='application')]))
    r,s=run()
    assert r.returncode!=0 and not s['events']


def test_freebsd_stopped_server_fails_without_start_or_changes(tmp_path):
    run,hba=run_admin(tmp_path,dict(ansible_facts={'os_family':'FreeBSD','distribution_version':'15.0'},
                                  postgres_admin_manage_hba=True,postgres_users=[dict(name='application')]),
                     dict(roles={},databases={},edges=[],events=[],connection_failure=True))
    before=hba.read_bytes();r,s=run()
    assert r.returncode!=0 and not s['events'] and hba.read_bytes()==before
    assert 'Connection refused fixture' in r.stdout


def test_custom_hba_peer_requires_matching_os_database_account(tmp_path):
    run,hba=run_admin(tmp_path,dict(postgres_os_user='pgsql',postgres_admin_login_user='administrator',
                                  postgres_admin_manage_hba=True))
    r,s=run()
    assert r.returncode!=0 and not s['events']


def test_all_sql_transports_use_selected_accounts():
    def walk(tasks):
        for task in tasks:
            yield task
            for key in ('block','rescue','always'):
                yield from walk(task.get(key,[]))
    for path in (ROOT/'roles/postgres_admin/tasks').glob('*.yml'):
        for task in walk(yaml.safe_load(path.read_text())):
            for key,params in task.items():
                if key.startswith('community.postgresql.'):
                    assert params['login_user']=="{{ postgres_admin_login_user }}"
                    assert task['become_user']=="{{ postgres_os_user }}"
                    assert task['become_method']=="{{ postgres_admin_become_method | default(omit, true) }}"


def test_freebsd_transport_guidance_is_scoped_and_no_global_privilege_workaround():
    text = (ROOT/'roles/postgres_admin/README.md').read_text()
    assert 'ansible_pipelining: true' in text
    assert 'postgres_admin_become_method: sudo' in text
    assert 'ANSIBLE_KEEP_REMOTE_FILES=false' in text
    defaults = yaml.safe_load((ROOT/'roles/postgres_admin/defaults/main.yml').read_text())
    assert defaults['postgres_admin_become_method'] is None
    assert 'ansible_pipelining' not in defaults


def test_role_connection_limits_on_existing_main(tmp_path):
    initial=dict(roles={'existing': {'limit': -1}}, databases={}, edges=[], events=[])
    values={'postgres_users': [dict(name='existing',state='update',connection_limit=5),
                               dict(name='new_owner',connection_limit=7)]}
    run,_=run_admin(tmp_path,values,initial)
    result,state=run()
    assert result.returncode==0,result.stdout+result.stderr
    assert state['roles']['existing']['limit']==5
    assert state['roles']['new_owner']['limit']==7
    result,repeated=run()
    assert result.returncode==0,result.stdout+result.stderr
    assert 'changed=0' in result.stdout and repeated==state
