"""Optional real PG18 SQL engine tests, socket-free and isolated.

Standalone mode exercises SQL/transactions/catalogs, NOT libpq authentication or
Ansible transport. It never accepts a DSN, inventory, or existing data directory.
Set POSTGRES_TEST_BINDIR to installed official PostgreSQL 18 binaries.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import pytest
from postgres_admin_support import f
from test_postgres_admin_role_expiry import update_sql
from test_postgres_admin_role_password import PASSWORD


@pytest.fixture
def standalone(tmp_path):
    bindir = os.environ.get('POSTGRES_TEST_BINDIR')
    if not bindir:
        pytest.skip('POSTGRES_TEST_BINDIR not supplied for isolated PG18 engine tests')
    binary = Path(bindir)/'postgres'
    if not binary.is_file() or ' 18.' not in subprocess.check_output([str(binary),'--version'], text=True):
        pytest.skip('PostgreSQL 18 binaries required')
    if os.geteuid() == 0:
        pytest.skip('initdb requires an unprivileged test user')
    data = tmp_path/'data'
    subprocess.run([str(Path(bindir)/'initdb'), '-D', str(data), '--no-locale', '--encoding=UTF8', '--auth=trust'],
                   check=True, capture_output=True)
    def query(sql, success=True):
        run = subprocess.run([str(binary), '--single', '-j', '-D', str(data), 'postgres'],
                             input='\n'.join(line for line in sql.splitlines() if line.strip())+'\n\n', capture_output=True, text=True)
        failed = run.returncode != 0 or bool(re.search(r'(ERROR|FATAL|PANIC):', run.stderr))
        assert failed != success, 'isolated PostgreSQL engine result differed from expectation'
        return dict(re.findall(r'\d+: ([a-z_]+) = "([^"\n]*)"', run.stdout))
    return query


def literal(value):
    # Synthetic fixture transport only. Production uses psycopg named_args.
    return "E'" + value.replace('\\', '\\\\').replace("'", "''") + "'"


def apply(query, user, parameters=None, success=True):
    sql = update_sql(user)
    if parameters is not None:
        sql = sql % {name:literal(value) for name,value in parameters.items()}
    return query('BEGIN;\n'+sql+'\nCOMMIT;', success=success).get('changed')


def credential(query, role='app'):
    return query("SELECT rolpassword AS verifier FROM pg_authid WHERE rolname="+literal(role))['verifier']


def prepare(query, password=PASSWORD):
    return f.postgres_admin_password_update(password, [{'rolpassword':credential(query)}])


def test_native_password_flags_expiry_atomic_idempotence_and_omission(standalone):
    q = standalone
    q("CREATE ROLE app LOGIN CREATEDB PASSWORD 'original-long-fixture-password' VALID UNTIL '2030-01-01';")
    original = credential(q)
    user = dict(name='app', state='update', password=PASSWORD)
    assert apply(q, user, prepare(q)) == 't'
    changed = credential(q)
    assert changed != original
    assert q("SELECT rolcanlogin AND rolcreatedb AND rolvaliduntil='2030-01-01'::timestamptz AS intact FROM pg_roles WHERE rolname='app'")['intact'] == 't'
    assert apply(q, user, prepare(q)) == 'f'
    assert credential(q) == changed
    user.update(flags='NOCREATEDB', valid_until='2032-01-01T00:00:00Z')
    assert apply(q, user, prepare(q)) == 't'
    assert apply(q, user, prepare(q)) == 'f'
    assert credential(q) == changed
    assert q("SELECT rolcanlogin AND NOT rolcreatedb AND NOT rolsuper AND rolvaliduntil='2032-01-01Z'::timestamptz AS intact FROM pg_roles WHERE rolname='app'")['intact'] == 't'
    assert apply(q, dict(name='app', state='update', flags='NOLOGIN')) == 't'
    assert credential(q) == changed


def test_native_relative_expiry_renews_with_same_password(standalone):
    q = standalone
    q('CREATE ROLE app LOGIN PASSWORD '+literal(PASSWORD))
    original = credential(q)
    user = dict(name='app', state='update', password=PASSWORD, valid='+36h')
    assert apply(q, user, prepare(q)) == 't'
    assert apply(q, user, prepare(q)) == 't'
    assert credential(q) == original
    assert q("SELECT rolvaliduntil BETWEEN clock_timestamp()+interval '129590 seconds' AND clock_timestamp()+interval '129601 seconds' AS deadline FROM pg_roles WHERE rolname='app'")['deadline'] == 't'


def test_native_missing_and_stale_credential_fail_without_partial_changes(standalone):
    q = standalone
    q("CREATE ROLE app LOGIN CREATEDB PASSWORD 'original-long-fixture-password'")
    params = prepare(q)
    q("ALTER ROLE app PASSWORD 'concurrent-long-fixture-password'")
    concurrent = credential(q)
    user = dict(name='app', state='update', password=PASSWORD, flags='NOLOGIN,NOCREATEDB', valid='+1h')
    apply(q, user, params, success=False)
    assert credential(q) == concurrent
    assert q("SELECT rolcanlogin AND rolcreatedb AND rolvaliduntil IS NULL AS intact FROM pg_roles WHERE rolname='app'")['intact'] == 't'
    q('DROP ROLE app')
    apply(q, user, params, success=False)
    assert q("SELECT count(*) AS roles FROM pg_roles WHERE rolname='app'")['roles'] == '0'


@pytest.mark.parametrize('password', [PASSWORD, 'x'*20+'\u00ad', 'x'*20+'\u00a0',
    'x'*20+'\u2168', 'x'*20+'\u0007', 'x'*20+'\ue000', 'x'*20+'\u0627',
    '\u0627'+'1'*20, '\u0627'+'1'*20+'\u0627', 'x'*20+'\u0221',
    'x'*20+'\u200b', '\u00ad'*20, 'x'*20+'\u0340', 'x'*20+'\U0002f868'])
def test_native_postgres_generated_scram_matches_controller(password, standalone):
    q = standalone
    q('CREATE ROLE app LOGIN PASSWORD '+literal(password))
    assert prepare(q, password)['desired_verifier'] == ''


def test_native_replacement_honors_server_scram_iteration_setting(standalone):
    q = standalone
    q("CREATE ROLE app LOGIN PASSWORD 'original-long-fixture-password'")
    row = q("SET scram_iterations=8192; SELECT rolpassword, current_setting('scram_iterations')::integer AS iterations FROM pg_catalog.pg_authid WHERE rolname='app'")
    row['iterations'] = int(row['iterations'])
    parameters = f.postgres_admin_password_update(PASSWORD, [row])
    assert parameters['desired_verifier'].startswith('SCRAM-SHA-256$8192:')
    assert apply(q, dict(name='app', state='update', password=PASSWORD), parameters) == 't'
    assert credential(q).startswith('SCRAM-SHA-256$8192:')
    assert prepare(q)['desired_verifier'] == ''

