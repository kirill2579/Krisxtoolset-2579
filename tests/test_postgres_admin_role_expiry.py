"""Expiry/state-update validation and planning, without live PostgreSQL."""
import pytest
from ansible.errors import AnsibleFilterError
from postgres_admin_support import f, DEFAULTS
from test_postgres_admin_role_state import contract, plan


@pytest.mark.parametrize('value,expected', [
    ('2028-02-29T12:34:56Z', '2028-02-29T12:34:56.000000+00:00'),
    ('2028-02-29 17:34:56+05', '2028-02-29T12:34:56.000000+00:00'),
    ('2028-02-29T07:04:56-05:30', '2028-02-29T12:34:56.000000+00:00'),
    ('2028-03-01T00:00:00.1+01:00', '2028-02-29T23:00:00.100000+00:00'),
    ('2028-02-29T12:34:56.123456+00:00', '2028-02-29T12:34:56.123456+00:00'),
])
def test_absolute_expiry_normalizes_equivalent_instants_and_fraction(value, expected):
    assert f.postgres_admin_user_expiry({'valid_until': value}) == {'kind': 'absolute', 'value': expected}


@pytest.mark.parametrize('value', [None, True, 123, {}, [], '', 'infinity', 'tomorrow',
    '2028-02-29', '2028-02-29T12:34:56', '2028-02-29T12:34:56 UTC',
    '2027-02-29T00:00:00Z', '2028-13-01T00:00:00Z', '2028-01-32T00:00:00Z',
    '2028-02-29T24:00:00Z', '2028-02-29T12:34:60Z', '2028-02-29T12:34:56+24:00',
    '2028-02-29T12:34:56+01:60', '2028-02-29T12:34:56+0500',
    '2028-02-29T12:34:56.1234567Z', '2028-02-29T12:34:56Z\n',
    '2028-02-29T12:34:56Z\x00', "2028-02-29T12:34:56Z'; DROP ROLE x; --",
    '0001-01-01T00:00:00+01:00', '9999-12-31T23:59:59-01:00'])
def test_absolute_expiry_rejects_naive_malformed_calendar_offsets_and_injection(value):
    with pytest.raises(AnsibleFilterError):
        f.postgres_admin_user_expiry({'valid_until': value})


@pytest.mark.parametrize('value,seconds', [('+1s', 1), ('+2m', 120), ('+3h', 10800),
    ('+4d', 345600), ('+2147483647s', 2147483647)])
def test_relative_expiry_units_and_upper_bound(value, seconds):
    assert f.postgres_admin_user_expiry({'valid': value}) == {'kind': 'relative', 'seconds': seconds}


@pytest.mark.parametrize('value', [None, True, 1, [], {}, '', '1d', '+0s', '-1s', '+01s',
    '+1.5h', '+1w', '+1H', '+1 h', '+1h ', '+1h\n', '+1h\x00', '+1h; SELECT 1',
    '+2147483648s', '+24856d', '+99999999999s'])
def test_relative_expiry_rejects_nonpositive_ambiguous_overflow_and_injection(value):
    with pytest.raises(AnsibleFilterError):
        f.postgres_admin_user_expiry({'valid': value})


def test_expiry_fields_are_mutually_exclusive_and_absent_has_no_expiry():
    with pytest.raises(AnsibleFilterError, match='not both'):
        contract(users=[dict(name='example', valid='+1h', valid_until='2028-01-01T00:00:00Z')])
    for field, value in [('valid', '+1h'), ('valid_until', '2028-01-01T00:00:00Z')]:
        with pytest.raises(AnsibleFilterError, match='absent'):
            contract(users=[dict(name='example', state='absent', **{field: value})])


def test_existing_present_ignores_expiry_application_flags_and_password_but_checks_expiry_syntax():
    user = dict(name='existing', flags='SUPERUSER', password='unused', valid='+1h')
    result = plan(users=[user], roles=['existing'])
    assert result['create_users'] == result['update_users'] == []
    with pytest.raises(AnsibleFilterError):
        plan(users=[dict(user, valid='tomorrow')], roles=['existing'])


@pytest.mark.parametrize('field,value,expected', [
    ('valid', '+2h', {'kind': 'relative', 'seconds': 7200}),
    ('valid_until', '2028-01-01T05:00:00+05', {'kind': 'absolute', 'value': '2028-01-01T00:00:00.000000+00:00'})])
def test_new_present_and_expiry_only_update_are_planned(field, value, expected):
    create = dict(name='new_owner', flags='NOLOGIN', **{field: value})
    assert plan(users=[create])['create_users'] == [dict(create, _expiry=expected)]
    update = dict(name='existing', state='update', **{field: value})
    result = plan(users=[update], roles=['existing'])
    assert result['update_users'] == [dict(update, _expiry=expected)]
    assert result['create_users'] == []


def test_update_requires_existing_role_and_never_creates_or_demands_password():
    user = dict(name='example', state='update', flags='LOGIN')
    with pytest.raises(AnsibleFilterError, match='existing role'):
        plan(users=[user])
    result = plan(users=[user], roles=['example'])
    assert result['create_users'] == []
    assert result['update_users'] == [dict(user, _expiry={'kind': 'none'})]


@pytest.mark.parametrize('password', [None, '', 'short', 123, True, {}, [], 'x' * 20 + '\n', 'x' * 20 + '\x00'])
def test_update_rejects_invalid_explicit_password(password):
    with pytest.raises(AnsibleFilterError, match='Update password'):
        plan(users=[dict(name='example', state='update', flags='LOGIN', password=password)], roles=['example'])


def test_update_requires_explicit_flags_or_expiry_and_gates_superuser():
    with pytest.raises(AnsibleFilterError, match='explicit password, flags, expiry or connection_limit'):
        plan(users=[dict(name='example', state='update')], roles=['example'])
    user = dict(name='example', state='update', flags='SUPERUSER')
    with pytest.raises(AnsibleFilterError, match='SUPERUSER'):
        plan(users=[user], roles=['example'])
    assert plan(users=[user], roles=['example'], superuser=True)['update_users']


@pytest.mark.parametrize('flags', ['', 'SUPERUSER,NOSUPERUSER', 'LOGIN,NOLOGIN', 'LOGIN,LOGIN', 'LOGIN; SELECT 1'])
def test_update_flags_are_validated(flags):
    with pytest.raises(AnsibleFilterError):
        plan(users=[dict(name='example', state='update', flags=flags)], roles=['example'], superuser=True)


@pytest.mark.parametrize('kind', ['databases', 'memberships', 'local_hba', 'hba'])
def test_update_is_not_supported_for_other_state_lists(kind):
    with pytest.raises(AnsibleFilterError):
        if kind == 'databases':
            contract(databases=[dict(name='db', owner='owner', state='update')])
        elif kind == 'memberships':
            contract(memberships=[dict(groups=['group_role'], members=['member_role'], state='update')])
        elif kind == 'local_hba':
            f.postgres_admin_local_hba_contract([dict(database='db', user='user', state='update')])
        else:
            f.postgres_admin_hba_contract([dict(database='db', user='user', address='192.0.2.1/32', state='update')])


def update_sql(user):
    from jinja2 import Environment, FileSystemLoader, StrictUndefined
    from postgres_admin_support import ROOT
    env = Environment(loader=FileSystemLoader(ROOT / 'roles/postgres_admin/templates'), undefined=StrictUndefined)
    item = dict(user, _expiry=f.postgres_admin_user_expiry(user))
    return env.get_template('update_user.sql.j2').render(item=item)


def test_update_sql_has_explicit_only_flags_and_no_password_or_create():
    sql = update_sql({'name':'app','state':'update','valid':'+1h'})
    assert 'clock_timestamp()' in sql and 'make_interval(secs => 3600)' in sql
    assert 'ALTER ROLE %I WITH %s' in sql and 'SELECT * INTO STRICT' in sql
    assert 'CREATE ROLE' not in sql and 'PASSWORD' not in sql and 'rolcanlogin' not in sql
    assert sql.startswith('SET LOCAL search_path TO pg_catalog, pg_temp;')
    assert 'IS DISTINCT FROM desired_until' in sql
    flags = update_sql({'name':'app','state':'update','flags':'NOCREATEDB'})
    assert 'existing.rolcreatedb IS DISTINCT FROM false' in flags
    assert 'rolcanlogin' not in flags and 'desired_until' not in flags

