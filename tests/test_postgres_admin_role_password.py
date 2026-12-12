"""Password update planning, SCRAM compatibility and secret-free SQL rendering."""
import base64
import hashlib
import hmac
from pathlib import Path
import pytest
import yaml
from ansible.errors import AnsibleFilterError
from postgres_admin_support import f, ROOT
from test_postgres_admin_role_state import plan
from test_postgres_admin_role_expiry import update_sql

PASSWORD = "fixture-only-long-'%\\$krisx_update$-password"


def verifier(password, salt=b'fixed-test-salt!', iterations=8192):
    salted = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations)
    stored = hashlib.sha256(hmac.digest(salted, b'Client Key', 'sha256')).digest()
    server = hmac.digest(salted, b'Server Key', 'sha256')
    salt, stored, server = [base64.b64encode(x).decode() for x in (salt, stored, server)]
    return f'SCRAM-SHA-256${iterations}:{salt}${stored}:{server}'


def test_password_only_update_is_existing_only_without_flags_or_expiry_defaults():
    user = dict(name='app', state='update', password=PASSWORD)
    result = plan(users=[user], roles=['app'])
    assert result['update_users'] == [dict(user, _expiry={'kind':'none'})]
    assert result['create_users'] == []
    with pytest.raises(AnsibleFilterError, match='existing role'):
        plan(users=[user])
    assert plan(users=[dict(user, state='present')], roles=['app'])['update_users'] == []


def test_same_scram_password_retains_verifier_and_does_not_draw_random_salt(monkeypatch):
    current = verifier(PASSWORD)
    def no_random(*args):
        pytest.fail('matching password must not generate random salt')
    monkeypatch.setattr(f.os, 'urandom', no_random)
    assert f.postgres_admin_password_update(PASSWORD, [{'rolpassword':current}]) == {
        'expected_verifier':current, 'desired_verifier':''}


@pytest.mark.parametrize('current', [None, 'md5' + 'a' * 32, verifier('different-long-fixture-password')])
def test_new_password_generates_scram_once_and_returns_no_plaintext(current):
    parameters = f.postgres_admin_password_update(PASSWORD, [{'rolpassword':current}])
    assert PASSWORD not in repr(parameters)
    desired = parameters['desired_verifier']
    assert desired.startswith('SCRAM-SHA-256$4096:')
    assert f.postgres_admin_password_update(PASSWORD, [{'rolpassword':desired}])['desired_verifier'] == ''


@pytest.mark.parametrize('password,normalized', [
    ('x' * 20 + '\u00ady', 'x' * 20 + 'y'),
    ('x' * 20 + '\u00a0', 'x' * 20 + ' '),
    ('x' * 20 + '\u2168', 'x' * 20 + 'IX'),
    ('x' * 20 + '\u0007', 'x' * 20 + '\u0007'),
    ('x' * 20 + '\ue000', 'x' * 20 + '\ue000'),
    ('x' * 20 + '\u0627', 'x' * 20 + '\u0627'),
    ('\u0627' + '1' * 20, '\u0627' + '1' * 20),
    ('\u0627' + '1' * 20 + '\u0627', '\u0627' + '1' * 20 + '\u0627'),
    ('x' * 20 + '\u0221', 'x' * 20 + '\u0221'),
    ('x' * 20 + '\u200b', 'x' * 20 + ' '),
    ('\u00ad' * 20, '\u00ad' * 20),
    ('x' * 20 + '\u0340', 'x' * 20 + '\u0340'),
    ('x' * 20 + '\U0002f868', 'x' * 20 + '\u36fc'),
])
def test_postgres_saslprep_normalization_and_original_byte_fallback(password, normalized):
    assert f._postgres_password_bytes(password) == normalized.encode()
    assert f.postgres_admin_password_update(password, [{'rolpassword':verifier(normalized)}])['desired_verifier'] == ''


@pytest.mark.parametrize('rows', [[], [{}, {}], [{}]])
def test_missing_role_or_missing_credential_field_fails_closed(rows):
    with pytest.raises(AnsibleFilterError, match='exactly one existing role'):
        f.postgres_admin_password_update(PASSWORD, rows)


@pytest.mark.parametrize('current', ['SCRAM-SHA-256$bad', 'SCRAM-SHA-256$0:xx$xx:xx',
    'SCRAM-SHA-256$1000001:xx$xx:xx', 'SCRAM-SHA-256$4096:!!!$xx:xx'])
def test_malformed_scram_is_not_silently_overwritten(current):
    with pytest.raises(AnsibleFilterError, match='Stored SCRAM') as error:
        f.postgres_admin_password_update(PASSWORD, [{'rolpassword':current}])
    assert PASSWORD not in str(error.value) and current not in str(error.value)


def test_password_is_never_rendered_in_sql_and_parameters_are_outside_do_body():
    sql = update_sql(dict(name='app', state='update', password=PASSWORD, flags='LOGIN', valid='+36h'))
    assert PASSWORD not in sql
    assert '%(desired_verifier)s' in sql and '%(expected_verifier)s' in sql
    assert '%(desired_verifier)s' not in sql.split('DO $krisx_update$')[1]
    assert 'PASSWORD %%L' in sql and 'ALTER ROLE %%I WITH %%s' in sql
    assert 'IS DISTINCT FROM NULLIF' in sql
    assert 'CREATE ROLE' not in sql
    assert 'make_interval(secs => 129600)' in sql
    assert 'rolsuper' not in sql


def test_secret_steps_and_parent_include_are_no_log_and_no_remote_secret_files():
    tasks = yaml.safe_load((ROOT/'roles/postgres_admin/tasks/update_user.yml').read_text())
    assert all(task.get('no_log') is True for task in tasks)
    assert tasks[-1]['community.postgresql.postgresql_query']['autocommit'] is False
    assert tasks[-1]['changed_when'] == '_postgres_role_update.query_result[0].changed | bool'
    assert all(not any(k in task for k in ['ansible.builtin.copy','ansible.builtin.template','ansible.builtin.command','ansible.builtin.shell']) for task in tasks)
    assert all('item.password' not in str(t.get('community.postgresql.postgresql_query', {}).get('named_args', {}))
               or 'else omit' in str(t['community.postgresql.postgresql_query']['named_args']) for t in tasks)
    primary = yaml.safe_load((ROOT/'roles/postgres_admin/tasks/admin_primary.yml').read_text())
    include = next(t for t in primary if t.get('ansible.builtin.include_tasks') == 'update_user.yml')
    assert include['no_log'] is True


@pytest.mark.parametrize('iterations', [1, 8192, 16384])
def test_new_verifier_honors_server_iteration_setting(iterations):
    result = f.postgres_admin_password_update(PASSWORD, [{'rolpassword':None, 'iterations':iterations}])
    assert result['desired_verifier'].startswith(f'SCRAM-SHA-256${iterations}:')
    assert f.postgres_admin_password_update(PASSWORD, [{'rolpassword':result['desired_verifier'], 'iterations':iterations}])['desired_verifier'] == ''


@pytest.mark.parametrize('iterations', [0, -1, True, '8192', 1000001])
def test_unsafe_server_iteration_setting_fails_closed(iterations):
    with pytest.raises(AnsibleFilterError, match='Server SCRAM'):
        f.postgres_admin_password_update(PASSWORD, [{'rolpassword':None, 'iterations':iterations}])

