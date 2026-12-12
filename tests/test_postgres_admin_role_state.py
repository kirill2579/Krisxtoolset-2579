"""Pure contract/planning tests; these do not execute PostgreSQL SQL."""
import pytest
import yaml
from ansible.errors import AnsibleFilterError
from postgres_admin_support import ROOT, f


def contract(users=None, memberships=None, databases=None, schemas=None, grants=None, defaults=None):
    return f.postgres_admin_contract(users or [], memberships or [], databases or [],
                                    schemas or [], grants or [], defaults or [])


def plan(users=None, databases=None, memberships=None, roles=None, dbs=None, superuser=False):
    contract(users, memberships, databases)
    return f.postgres_admin_plan(users or [], databases or [], memberships or [],
                                 roles or [], dbs or [], superuser)


@pytest.mark.parametrize('state', [None, '', 'purge', True, [], {}])
@pytest.mark.parametrize('kind', ['users', 'databases', 'memberships'])
def test_reject_invalid_states(kind, state):
    item = {'name': 'example', 'state': state}
    if kind == 'memberships':
        item = dict(groups=['group_role'], members=['example'], state=state)
    with pytest.raises(AnsibleFilterError):
        contract(**{kind: [item]})


@pytest.mark.parametrize('kind', ['users', 'databases', 'memberships'])
@pytest.mark.parametrize('second_state', ['present', 'absent'])
def test_reject_duplicate_names_and_edges(kind, second_state):
    item = dict(name='example')
    if kind == 'databases':
        item['owner'] = 'owner_role'
    elif kind == 'memberships':
        item = dict(groups=['group_role'], members=['example'])
    with pytest.raises(AnsibleFilterError, match='Duplicate'):
        contract(**{kind: [item, dict(item, state=second_state)]})


@pytest.mark.parametrize('name', ['postgres', 'pds_replication', 'pg_monitor', 'pg_read_all_data'])
def test_absent_roles_have_no_bespoke_system_name_blacklist(name):
    result = plan(users=[dict(name=name, state='absent')], roles=[name])
    assert result['drop_users'] == [dict(name=name, state='absent')]
    assert result['create_users'] == []


@pytest.mark.parametrize('flags,password', [
    ('LOGIN,SUPERUSER', None), ('LOGIN,NOSUPERUSER', 'unused'),
    ('NOLOGIN', None), ('not-a-creation-flag', None)])
def test_present_existing_roles_are_not_changed_or_creation_validated(flags, password):
    user = dict(name='existing_role', flags=flags)
    if password is not None:
        user['password'] = password
    result = plan(users=[user], roles=['existing_role'], superuser=False)
    assert result['create_users'] == result['drop_users'] == []


def test_default_present_and_new_nologin_need_no_password():
    user = dict(name='owner_role')
    assert plan(users=[user])['create_users'] == [dict(user, _expiry={'kind': 'none'})]
    assert plan(users=[dict(name='owner_role', flags='NOLOGIN')])['create_users']


@pytest.mark.parametrize('password', [None, '', 'short', 'x' * 20 + '\n', 'x' * 20 + '\x00'])
def test_new_login_requires_safe_password(password):
    user = dict(name='new_login', flags='LOGIN')
    if password is not None:
        user['password'] = password
    with pytest.raises(AnsibleFilterError, match='password'):
        plan(users=[user])


def test_superuser_creation_is_explicit_opt_in():
    user = dict(name='new_admin', flags='LOGIN,SUPERUSER', password='x' * 24)
    with pytest.raises(AnsibleFilterError, match='SUPERUSER'):
        plan(users=[user])
    assert plan(users=[user], superuser=True)['create_users'] == [dict(user, _expiry={'kind': 'none'})]


@pytest.mark.parametrize('value', ['true', 1, None])
def test_superuser_opt_in_must_be_boolean(value):
    with pytest.raises(AnsibleFilterError, match='boolean'):
        plan(superuser=value)


@pytest.mark.parametrize('flags', ['LOGIN,NOLOGIN', 'LOGIN,LOGIN', 'SUPERUSER,NOSUPERUSER', 'INHERIT,NOINHERIT'])
def test_creation_rejects_contradictory_or_duplicate_flags(flags):
    with pytest.raises(AnsibleFilterError, match='contradictory'):
        plan(users=[dict(name='new_role', flags=flags, password='x' * 24)], superuser=True)


def test_present_database_existing_owner_or_encoding_drift_is_not_applied():
    declaration = dict(name='existing_db', owner='different_owner', encoding='LATIN1')
    assert plan(databases=[declaration], dbs=['existing_db'])['create_databases'] == []
    assert plan(databases=[declaration])['create_databases'] == [declaration]


def test_absent_database_needs_no_owner_and_missing_absent_objects_are_noops():
    db = dict(name='old_db', state='absent')
    role = dict(name='old_owner', state='absent')
    result = plan(users=[role], databases=[db], roles=['old_owner'], dbs=['old_db'])
    assert result['drop_databases'] == [db]
    assert result['drop_users'] == [role]
    missing = plan(users=[role], databases=[db])
    assert missing['drop_databases'] == missing['drop_users'] == []


@pytest.mark.parametrize('reference', ['membership_group', 'membership_member', 'db_owner', 'schema_owner', 'grant_role', 'default_creator'])
def test_present_references_to_absent_role_fail_before_mutation(reference):
    args = dict(users=[dict(name='deleted_role', state='absent')])
    if reference.startswith('membership'):
        args['memberships'] = [dict(groups=['deleted_role' if reference.endswith('group') else 'other_role'],
                                    members=['deleted_role' if reference.endswith('member') else 'other_role'])]
    elif reference == 'db_owner':
        args['databases'] = [dict(name='db', owner='deleted_role')]
    elif reference == 'schema_owner':
        args['schemas'] = [dict(database='db', name='schema', owner='deleted_role')]
    elif reference == 'grant_role':
        args['grants'] = [dict(database='db', type='database', objects='db', roles='deleted_role', privileges='CONNECT')]
    else:
        args['defaults'] = [dict(database='db', objects='TABLES', roles='reader', privileges='SELECT',
                                 schema='public', creator_roles='deleted_role')]
    with pytest.raises(AnsibleFilterError, match='absent'):
        contract(**args)


@pytest.mark.parametrize('kind', ['schemas', 'grants', 'defaults'])
def test_present_references_to_absent_database_fail(kind):
    args = dict(databases=[dict(name='old_db', state='absent')])
    if kind == 'schemas':
        args[kind] = [dict(database='old_db', name='schema', owner='owner_role')]
    elif kind == 'grants':
        args[kind] = [dict(database='old_db', type='database', objects='old_db', roles='reader', privileges='CONNECT')]
    else:
        args[kind] = [dict(database='old_db', objects='TABLES', roles='reader', privileges='SELECT',
                          schema='public', creator_roles='owner_role')]
    with pytest.raises(AnsibleFilterError, match='absent'):
        contract(**args)


def test_revoke_only_existing_named_edges_and_no_empty_list_purge():
    membership = dict(groups=['group_role', 'missing_group'], members=['member_role', 'missing_member'], state='absent')
    result = plan(memberships=[membership], roles=['group_role', 'member_role'])
    assert result['revoke_memberships'] == [dict(groups=['group_role'], members=['member_role'])]
    assert plan(roles=['group_role', 'member_role'])['revoke_memberships'] == []
    # Explicit revoke remains valid when the role is also explicitly dropped.
    assert plan(users=[dict(name='member_role', state='absent')], memberships=[membership],
                roles=['group_role', 'member_role'])['revoke_memberships']


@pytest.mark.parametrize('dependency', ['auth_role', 'gate_role', 'owner_role', 'lookup_db'])
def test_enabled_lookup_rejects_explicit_absent_dependencies(dependency):
    users = [] if dependency == 'lookup_db' else [dict(name=dependency, state='absent')]
    databases = [dict(name='lookup_db', state='absent')] if dependency == 'lookup_db' else []
    with pytest.raises(AnsibleFilterError, match='Enabled lookup depends'):
        f.postgres_admin_lookup_dependencies(users, databases, True, 'lookup_db', 'auth_role', 'gate_role', 'owner_role')
    assert f.postgres_admin_lookup_dependencies(users, databases, False, 'lookup_db', 'auth_role', 'gate_role', 'owner_role')


def test_runtime_has_guarded_create_only_and_native_drop_order():
    tasks = yaml.safe_load((ROOT / 'roles/postgres_admin/tasks/admin_primary.yml').read_text())
    assert tasks[0]['ansible.builtin.import_tasks'] == 'validate.yml'
    queries = [(i, task['community.postgresql.postgresql_query']) for i, task in enumerate(tasks)
               if 'community.postgresql.postgresql_query' in task]
    create_role = next(i for i, task in enumerate(tasks)
                       if task.get('ansible.builtin.include_tasks') == 'create_user.yml')
    drop_db = next((i, q) for i, q in queries if q['query'].startswith('DROP DATABASE'))
    drop_role = next((i, q) for i, q in queries if q['query'].startswith('DROP ROLE'))
    create_db = next((i, q) for i, q in queries if q['query'].startswith('CREATE DATABASE'))
    revoke = next(i for i, task in enumerate(tasks) if task.get('community.postgresql.postgresql_membership', {}).get('state') == 'absent')
    assert create_role < create_db[0]
    assert revoke < drop_db[0] < drop_role[0]
    assert drop_db[1]['autocommit'] is True
    for _, query in queries:
        assert not any(word in query['query'].upper() for word in ['CASCADE', 'FORCE', 'ALTER DATABASE', 'DROP OWNED', 'REASSIGN OWNED', 'PG_TERMINATE_BACKEND'])


def test_drop_role_plan_never_carries_unused_password_to_visible_task():
    result = plan(users=[{'name': 'old', 'state': 'absent', 'password': 'unused-secret'}], roles=['old'])
    assert result['drop_users'] == [{'name': 'old', 'state': 'absent'}]


def test_database_grant_target_cannot_be_explicitly_absent():
    with pytest.raises(AnsibleFilterError):
        f.postgres_admin_contract([], [], [{'name': 'gone', 'state': 'absent'}], [],
            [{'database': 'postgres', 'type': 'database', 'objects': 'gone',
              'roles': 'app', 'privileges': 'CONNECT'}], [])

