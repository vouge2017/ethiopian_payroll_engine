"""Safety guards for write-capable scripts and their controlled local target."""

import contextlib
import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import e2e_test, local_e2e_server, probe_register, target_safety, trigger_fix

HAS_PLAYWRIGHT = importlib.util.find_spec('playwright') is not None


def sqlite_url(path: Path) -> str:
    return f'sqlite:///{path.as_posix()}'


def empty_disposable_db(tmp_path: Path, name: str = 'payroll_e2e_test.db') -> tuple[Path, str]:
    path = tmp_path / name
    return path, sqlite_url(path)


def insert_identity(path: Path, token: str, nonce: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(target_safety.LAUNCHER_IDENTITY_TABLE_SQL)
        connection.execute(f'DELETE FROM {target_safety.LAUNCHER_IDENTITY_TABLE}')
        connection.execute(
            f'INSERT INTO {target_safety.LAUNCHER_IDENTITY_TABLE} (id, token, nonce, created_at) VALUES (1, ?, ?, ?)',
            (token, nonce, '2026-01-01T00:00:00+00:00'),
        )
        connection.commit()
    finally:
        connection.close()


def launcher_env(lease: Path, base_url: str, database_url: str) -> dict[str, str]:
    return {
        'E2E_LAUNCHER_LEASE': str(lease),
        'E2E_BASE_URL': base_url,
        'E2E_DATABASE_URL': database_url,
    }


class _IdentityHandler(BaseHTTPRequestHandler):
    database_url = ''

    def do_GET(self):
        if self.path.split('?', 1)[0] != target_safety.LAUNCHER_IDENTITY_PATH:
            self.send_error(404)
            return
        try:
            token, nonce = target_safety.read_launcher_identity(self.database_url)
        except target_safety.TargetSafetyError:
            self.send_error(503)
            return
        payload = json.dumps({'ok': True, 'token': token, 'nonce': nonce}).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args, **kwargs):
        pass


def start_identity_server(database_url: str) -> tuple[ThreadingHTTPServer, str, threading.Thread]:
    handler = type('BoundIdentityHandler', (_IdentityHandler,), {'database_url': database_url})
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f'http://127.0.0.1:{server.server_address[1]}', thread


def stop_server(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_loopback_application_urls_are_accepted():
    assert target_safety.validate_local_app_url('http://127.0.0.1:5000', require_http=True) == 'http://127.0.0.1:5000'
    assert target_safety.validate_local_app_url('http://localhost:5000') == 'http://localhost:5000'
    assert target_safety.validate_local_app_url('http://[::1]:5000') == 'http://[::1]:5000'


@pytest.mark.parametrize(
    'value',
    [
        'https://ethiopian-payroll-engine.onrender.com',
        'http://example.com',
        'http://127.0.0.1:5000/path',
        'http://127.0.0.1:5000?next=https://example.com',
        'http://user:pass@127.0.0.1:5000',
        'ftp://127.0.0.1:5000',
        'http://127.0.0.1:0',
        'http://127.0.0.1:99999',
        '',
        '  http://127.0.0.1:5000  ',
    ],
)
def test_remote_or_malformed_application_urls_are_rejected(value):
    with pytest.raises(target_safety.TargetSafetyError):
        target_safety.validate_local_app_url(value)


def test_https_is_rejected_when_the_local_launcher_requires_http():
    with pytest.raises(target_safety.TargetSafetyError, match='http://'):
        target_safety.validate_local_app_url('https://127.0.0.1:5000', require_http=True)


def test_missing_target_never_defaults_to_localhost(tmp_path):
    _path, url = empty_disposable_db(tmp_path)
    with pytest.raises(target_safety.TargetSafetyError, match='E2E_BASE_URL is required'):
        target_safety.resolve_e2e_environment({'E2E_DATABASE_URL': url})
    with pytest.raises(target_safety.TargetSafetyError, match='E2E_LAUNCHER_LEASE is required'):
        target_safety.resolve_launcher_target({'E2E_DATABASE_URL': url})


@pytest.mark.parametrize(
    'value',
    [
        'postgresql://user:pass@db.example.com:5432/ethiopayroll_test',
        'postgresql://user:pass@ep-cool-name.neon.tech:5432/ethiopayroll_test',
        'postgresql://user:pass@127.0.0.1:5432/ethiopayroll',
        'postgresql://user:pass@127.0.0.1:5432/neondb',
        'postgresql://user:pass@127.0.0.1:5432/postgres',
        'postgresql://user:pass@127.0.0.1:5432/payroll',
        'postgresql://user:pass@127.0.0.1:5432/payroll_e2e_test?sslmode=require',
        'sqlite:///:memory:',
        'sqlite:///app.db',
        'sqlite:///payroll.db',
        'sqlite:///tmp/payroll.db',
        'mysql://127.0.0.1:3306/payroll_e2e_test',
        'not-a-url',
        '',
    ],
)
def test_production_or_unsafe_database_urls_are_rejected(value):
    with pytest.raises(target_safety.TargetSafetyError):
        target_safety.validate_disposable_database_url(value)


@pytest.mark.parametrize(
    'url',
    [
        'postgresql://synthetic:fake@127.0.0.1:55434/payroll_e2e_test',
        'postgres://synthetic:fake@127.0.0.1:55434/payroll_e2e_test',
        'postgresql+psycopg2://synthetic:fake@127.0.0.1:55434/payroll_e2e_test',
    ],
)
def test_postgresql_urls_are_refused_with_a_sqlite_only_message(url):
    with pytest.raises(target_safety.TargetSafetyError, match='PostgreSQL') as excinfo:
        target_safety.validate_disposable_database_url(url)
    assert 'SQLite' in str(excinfo.value)


def test_postgresql_targets_are_refused_by_all_database_entry_points(tmp_path):
    url = 'postgresql://synthetic:fake@127.0.0.1:55434/payroll_e2e_test'
    lease = tmp_path / 'launcher-lease.json'
    env = {'E2E_BASE_URL': 'http://127.0.0.1:5000', 'E2E_DATABASE_URL': url}
    with pytest.raises(target_safety.TargetSafetyError, match='PostgreSQL'):
        target_safety.resolve_e2e_environment(env)
    with pytest.raises(target_safety.TargetSafetyError, match='PostgreSQL'):
        target_safety.verify_disposable_database_url(url)
    with pytest.raises(target_safety.TargetSafetyError, match='PostgreSQL'):
        target_safety.read_launcher_identity(url)
    with pytest.raises(target_safety.TargetSafetyError, match='PostgreSQL'):
        target_safety.write_launcher_lease(
            lease,
            base_url='http://127.0.0.1:5000',
            database_url=url,
            port=5000,
            nonce=target_safety.new_launcher_nonce(),
        )
    assert not lease.exists()


def test_disposable_sqlite_is_accepted_and_nonempty_sqlite_is_rejected(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    base = 'http://127.0.0.1:5000'
    assert target_safety.resolve_e2e_environment({'E2E_BASE_URL': base, 'E2E_DATABASE_URL': url}) == (base, url)
    assert target_safety.verify_disposable_database_url(url) == url

    # A schema with protected tables but zero rows is still a fresh database.
    connection = sqlite3.connect(path)
    connection.execute('CREATE TABLE user (id INTEGER PRIMARY KEY, name TEXT)')
    connection.commit()
    connection.close()
    assert target_safety.verify_disposable_database_url(url) == url

    connection = sqlite3.connect(path)
    connection.execute("INSERT INTO user (name) VALUES ('not synthetic')")
    connection.commit()
    connection.close()
    with pytest.raises(target_safety.TargetSafetyError, match='already contains rows'):
        target_safety.verify_disposable_database_url(url)


def test_disposable_sqlite_rejects_rows_in_an_unknown_table(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    insert_identity(path, 'synthetic-token', target_safety.new_launcher_nonce())
    connection = sqlite3.connect(path)
    try:
        connection.execute('CREATE TABLE unexpected_payload (id INTEGER PRIMARY KEY, value TEXT)')
        connection.execute("INSERT INTO unexpected_payload (value) VALUES ('not synthetic')")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(target_safety.TargetSafetyError, match="already contains rows in 'unexpected_payload'"):
        target_safety.verify_disposable_database_url(url)


def test_disposable_sqlite_rejects_rows_in_a_known_table(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    connection = sqlite3.connect(path)
    try:
        connection.execute('CREATE TABLE employee (id INTEGER PRIMARY KEY)')
        connection.execute('INSERT INTO employee (id) VALUES (1)')
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(target_safety.TargetSafetyError, match="already contains rows in 'employee'"):
        target_safety.verify_disposable_database_url(url)


def test_disposable_sqlite_allows_only_launcher_identity_rows(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    nonce = target_safety.new_launcher_nonce()
    insert_identity(path, 'synthetic-token', nonce)
    connection = sqlite3.connect(path)
    try:
        connection.execute('CREATE TABLE unrelated_empty_table (id INTEGER PRIMARY KEY)')
        connection.commit()
    finally:
        connection.close()

    assert target_safety.verify_disposable_database_url(url) == url
    assert target_safety.read_launcher_identity(url) == ('synthetic-token', nonce)


@pytest.mark.parametrize(
    'failure_prefix',
    ['SELECT name FROM sqlite_master', 'SELECT 1 FROM'],
    ids=['discovery', 'inspection'],
)
def test_disposable_sqlite_fails_closed_when_discovery_or_inspection_fails(monkeypatch, tmp_path, failure_prefix):
    path, url = empty_disposable_db(tmp_path)
    connection = sqlite3.connect(path)
    try:
        connection.execute('CREATE TABLE unreadable_table (id INTEGER PRIMARY KEY)')
        connection.commit()
    finally:
        connection.close()

    real_connect = sqlite3.connect

    class FailingConnection:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args):
            if sql.startswith(failure_prefix):
                raise sqlite3.OperationalError('simulated table discovery or inspection failure')
            return self._inner.execute(sql, *args)

        def close(self):
            self._inner.close()

    monkeypatch.setattr(
        target_safety.sqlite3,
        'connect',
        lambda *args, **kwargs: FailingConnection(real_connect(path)),
    )
    before = path.read_bytes()
    with pytest.raises(target_safety.TargetSafetyError, match='could not be inspected'):
        target_safety.verify_disposable_database_url(url)
    assert path.read_bytes() == before


def test_disposable_sqlite_verification_is_byte_identical(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    insert_identity(path, 'synthetic-token', target_safety.new_launcher_nonce())

    before = path.read_bytes()
    assert target_safety.verify_disposable_database_url(url) == url
    assert path.read_bytes() == before

    connection = sqlite3.connect(path)
    try:
        connection.execute('CREATE TABLE unexpected_payload (id INTEGER PRIMARY KEY)')
        connection.execute('INSERT INTO unexpected_payload (id) VALUES (1)')
        connection.commit()
    finally:
        connection.close()

    before = path.read_bytes()
    with pytest.raises(target_safety.TargetSafetyError, match='already contains rows'):
        target_safety.verify_disposable_database_url(url)
    assert path.read_bytes() == before


def test_inherited_database_url_must_match_the_verified_test_database(tmp_path):
    _path, url = empty_disposable_db(tmp_path)
    other = sqlite_url(tmp_path / 'other_e2e_test.db')
    base = 'http://127.0.0.1:5000'

    with pytest.raises(target_safety.TargetSafetyError, match='does not match'):
        target_safety.resolve_e2e_environment({'E2E_BASE_URL': base, 'E2E_DATABASE_URL': url, 'DATABASE_URL': other})

    with pytest.raises(target_safety.TargetSafetyError):
        target_safety.resolve_e2e_environment(
            {
                'E2E_BASE_URL': base,
                'E2E_DATABASE_URL': url,
                'DATABASE_URL': 'postgresql://u:p@db.onrender.com/ethiopayroll',
            }
        )

    assert target_safety.resolve_e2e_environment(
        {'E2E_BASE_URL': base, 'E2E_DATABASE_URL': url, 'DATABASE_URL': url}
    ) == (base, url)


@pytest.mark.parametrize(
    'extra',
    [
        {'FLASK_ENV': 'production'},
        {'FLASK_ENV': 'staging'},
        {'RENDER': '1'},
        {'RENDER': 'true'},
    ],
)
def test_hosted_runtime_environment_is_rejected(tmp_path, extra):
    _path, url = empty_disposable_db(tmp_path)
    env = {'E2E_BASE_URL': 'http://127.0.0.1:5000', 'E2E_DATABASE_URL': url, **extra}
    with pytest.raises(target_safety.TargetSafetyError):
        target_safety.resolve_e2e_environment(env)


def test_clean_server_environment_drops_inherited_external_services(tmp_path):
    _path, url = empty_disposable_db(tmp_path)
    base = 'http://127.0.0.1:5000'
    inherited = {
        'PATH': 'synthetic-path',
        'TEMP': str(tmp_path),
        'REDIS_URL': 'redis://real.example/0',
        'REDISTOGO_URL': 'redis://real.example/1',
        'RQ_REDIS_URL': 'redis://real.example/2',
        'CELERY_BROKER_URL': 'redis://real.example/3',
        'RATELIMIT_STORAGE_URI': 'redis://real.example/4',
        'RUN_INPROCESS_WORKER': '1',
        'WHATSAPP_API_URL': 'https://real.example/whatsapp',
        'WHATSAPP_API_TOKEN': 'real-token',
        'SENTRY_DSN': 'https://real.example/sentry',
        'SENTRY_RELEASE': 'real-release',
        'SENTRY_TRACES_SAMPLE_RATE': '1.0',
        'DATABASE_URL': 'postgresql://u:p@db.onrender.com/ethiopayroll',
        'SECRET_KEY': 'real-secret',
        'DB_ENCRYPTION_KEY': 'real-encryption-key',
        'GOOGLE_CLIENT_ID': 'real-google-client',
        'CORS_ALLOWED_ORIGINS': 'https://real.example',
        'TRUST_PROXY': '1',
        'RENDER': '1',
        'ENABLE_DEMO_MODE': 'true',
    }
    env = target_safety.build_clean_server_environment(inherited, base_url=base, database_url=url)

    for leaked in (
        'REDIS_URL',
        'REDISTOGO_URL',
        'RQ_REDIS_URL',
        'CELERY_BROKER_URL',
        'RATELIMIT_STORAGE_URI',
        'RUN_INPROCESS_WORKER',
        'WHATSAPP_API_URL',
        'WHATSAPP_API_TOKEN',
        'SENTRY_DSN',
        'SENTRY_RELEASE',
        'SENTRY_TRACES_SAMPLE_RATE',
        'GOOGLE_CLIENT_ID',
        'CORS_ALLOWED_ORIGINS',
        'TRUST_PROXY',
        'RENDER',
    ):
        assert leaked not in env
    assert env['PATH'] == 'synthetic-path'
    assert env['DATABASE_URL'] == url
    assert env['E2E_DATABASE_URL'] == url
    assert env['E2E_BASE_URL'] == base
    assert env['FLASK_ENV'] == 'development'
    assert env['FLASK_DEBUG'] == '1'
    assert env['ENABLE_DEMO_MODE'] == 'false'
    assert env['ENABLE_SYNTHETIC_PREVIEW'] == 'false'
    assert env['WEBHOOKS_ENABLED'] == 'false'
    assert env['SECRET_KEY'].startswith('synthetic-e2e')
    assert env['DB_ENCRYPTION_KEY'] != 'real-encryption-key'


def test_local_e2e_server_refuses_remote_target_before_starting_app(monkeypatch, capsys):
    started = []

    def fail_if_started(*args, **kwargs):
        started.append((args, kwargs))
        raise AssertionError('app server started before target validation')

    monkeypatch.setattr(local_e2e_server, '_serve', fail_if_started)
    monkeypatch.setattr(sys, 'argv', ['local_e2e_server.py'])
    monkeypatch.setenv('E2E_BASE_URL', 'https://ethiopian-payroll-engine.onrender.com')
    monkeypatch.delenv('E2E_DATABASE_URL', raising=False)
    assert local_e2e_server.main() == 2
    assert 'Refusing unsafe local E2E server configuration' in capsys.readouterr().err
    assert started == []


def test_local_e2e_server_refuses_missing_test_database_before_starting_app(monkeypatch, capsys):
    started = []

    def fail_if_started(*args, **kwargs):
        started.append((args, kwargs))
        raise AssertionError('app server started before database validation')

    monkeypatch.setattr(local_e2e_server, '_serve', fail_if_started)
    monkeypatch.setattr(sys, 'argv', ['local_e2e_server.py'])
    monkeypatch.setenv('E2E_BASE_URL', 'http://127.0.0.1:5000')
    monkeypatch.delenv('E2E_DATABASE_URL', raising=False)
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('RENDER', raising=False)
    monkeypatch.setenv('FLASK_ENV', 'development')
    assert local_e2e_server.main() == 2
    assert 'E2E_DATABASE_URL is required' in capsys.readouterr().err
    assert started == []


def test_local_e2e_server_refuses_nonempty_database_before_starting_app(monkeypatch, capsys, tmp_path):
    path, url = empty_disposable_db(tmp_path)
    connection = sqlite3.connect(path)
    connection.execute('CREATE TABLE employee (id INTEGER PRIMARY KEY)')
    connection.execute('INSERT INTO employee (id) VALUES (1)')
    connection.commit()
    connection.close()

    started = []

    def fail_if_started(*args, **kwargs):
        started.append((args, kwargs))
        raise AssertionError('app server started before database validation')

    monkeypatch.setattr(local_e2e_server, '_serve', fail_if_started)
    monkeypatch.setattr(sys, 'argv', ['local_e2e_server.py'])
    monkeypatch.setenv('E2E_BASE_URL', 'http://127.0.0.1:5000')
    monkeypatch.setenv('E2E_DATABASE_URL', url)
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('RENDER', raising=False)
    monkeypatch.setenv('FLASK_ENV', 'development')
    assert local_e2e_server.main() == 2
    assert 'already contains rows' in capsys.readouterr().err
    assert started == []


def test_local_e2e_server_requires_matching_loopback_ipv4_port(monkeypatch, capsys, tmp_path):
    _path, url = empty_disposable_db(tmp_path)
    started = []
    monkeypatch.setattr(local_e2e_server, '_serve', lambda *a, **k: started.append((a, k)))
    monkeypatch.setenv('E2E_BASE_URL', 'http://127.0.0.1:5000')
    monkeypatch.setenv('E2E_DATABASE_URL', url)
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('RENDER', raising=False)
    monkeypatch.setenv('FLASK_ENV', 'development')
    monkeypatch.setattr(sys, 'argv', ['local_e2e_server.py', '--port', '5001'])
    assert local_e2e_server.main() == 2
    assert 'does not match E2E_BASE_URL port' in capsys.readouterr().err
    assert started == []


def test_launcher_lease_is_atomic_and_contains_no_database_url_or_token(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    lease = tmp_path / 'launcher-lease.json'
    nonce = target_safety.new_launcher_nonce()
    written = target_safety.write_launcher_lease(
        lease,
        base_url='http://127.0.0.1:5000',
        database_url=url,
        port=5000,
        nonce=nonce,
    )
    assert written == lease.resolve()
    lease_text = lease.read_text(encoding='utf-8')
    data = json.loads(lease_text)
    assert set(data) == {'version', 'base_url', 'database_fingerprint', 'pid', 'port', 'nonce'}
    assert data['version'] == target_safety.LAUNCHER_LEASE_VERSION == 2
    assert data['base_url'] == 'http://127.0.0.1:5000'
    assert data['nonce'] == nonce
    assert data['database_fingerprint'] == data['database_fingerprint'].lower()
    assert len(data['database_fingerprint']) == 64
    int(data['database_fingerprint'], 16)
    assert 'database_url' not in data
    assert 'token' not in data
    assert url not in lease_text
    assert path.name not in lease_text
    assert not path.exists()


def test_legacy_or_url_bearing_launcher_leases_are_refused(tmp_path):
    _path, url = empty_disposable_db(tmp_path)
    lease = tmp_path / 'launcher-lease.json'
    nonce = target_safety.new_launcher_nonce()
    target_safety.write_launcher_lease(
        lease,
        base_url='http://127.0.0.1:5000',
        database_url=url,
        port=5000,
        nonce=nonce,
    )
    current = json.loads(lease.read_text(encoding='utf-8'))

    legacy = {
        'version': 1,
        'base_url': current['base_url'],
        'database_url': url,
        'pid': current['pid'],
        'port': current['port'],
        'nonce': current['nonce'],
    }
    lease.write_text(json.dumps(legacy), encoding='utf-8')
    with pytest.raises(target_safety.TargetSafetyError, match='unsupported format'):
        target_safety.resolve_launcher_target(launcher_env(lease, 'http://127.0.0.1:5000', url))

    url_bearing = dict(current)
    url_bearing['database_url'] = url
    lease.write_text(json.dumps(url_bearing), encoding='utf-8')
    with pytest.raises(target_safety.TargetSafetyError, match='must not contain database URLs'):
        target_safety.resolve_launcher_target(launcher_env(lease, 'http://127.0.0.1:5000', url))


def test_launcher_target_requires_matching_lease_base_and_database(tmp_path):
    _path, url = empty_disposable_db(tmp_path)
    other_url = sqlite_url(tmp_path / 'other_e2e_test.db')
    lease = tmp_path / 'launcher-lease.json'
    nonce = target_safety.new_launcher_nonce()
    target_safety.write_launcher_lease(
        lease,
        base_url='http://127.0.0.1:5000',
        database_url=url,
        port=5000,
        nonce=nonce,
    )

    with pytest.raises(target_safety.TargetSafetyError, match='does not match the launcher lease'):
        target_safety.resolve_launcher_target(launcher_env(lease, 'http://127.0.0.1:5001', url))
    with pytest.raises(target_safety.TargetSafetyError, match='does not match the launcher lease database'):
        target_safety.resolve_launcher_target(launcher_env(lease, 'http://127.0.0.1:5000', other_url))
    with pytest.raises(target_safety.TargetSafetyError, match='E2E_DATABASE_URL is required'):
        target_safety.resolve_launcher_target(
            {'E2E_LAUNCHER_LEASE': str(lease), 'E2E_BASE_URL': 'http://127.0.0.1:5000'}
        )


def test_launcher_target_accepts_only_identity_served_from_the_verified_database(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    token = 'token-from-verified-database'
    nonce = target_safety.new_launcher_nonce()
    insert_identity(path, token, nonce)
    lease = tmp_path / 'launcher-lease.json'

    server, base_url, thread = start_identity_server(url)
    try:
        target_safety.write_launcher_lease(
            lease,
            base_url=base_url,
            database_url=url,
            port=server.server_address[1],
            nonce=nonce,
        )
        target = target_safety.resolve_launcher_target(launcher_env(lease, base_url, url))
        assert target.base_url == base_url
        assert target.database_url == url
        assert target.token == token
        assert target.nonce == nonce
    finally:
        stop_server(server, thread)


def test_local_server_backed_by_a_different_database_is_refused(tmp_path):
    path_a, url_a = empty_disposable_db(tmp_path, 'launcher_a_e2e_test.db')
    path_b, url_b = empty_disposable_db(tmp_path, 'launcher_b_e2e_test.db')
    token_a = 'token-for-database-a'
    nonce_a = target_safety.new_launcher_nonce()
    insert_identity(path_a, token_a, nonce_a)
    insert_identity(path_b, 'token-for-database-b', target_safety.new_launcher_nonce())

    server, base_url, thread = start_identity_server(url_b)
    lease_a = tmp_path / 'launcher-a-lease.json'
    try:
        target_safety.write_launcher_lease(
            lease_a,
            base_url=base_url,
            database_url=url_a,
            port=server.server_address[1],
            nonce=nonce_a,
        )
        with pytest.raises(target_safety.TargetSafetyError, match='controlled launcher'):
            target_safety.resolve_launcher_target(launcher_env(lease_a, base_url, url_a))
    finally:
        stop_server(server, thread)


def test_standalone_scripts_refuse_missing_launcher_before_http_or_browser(tmp_path, monkeypatch):
    _path, url = empty_disposable_db(tmp_path)
    monkeypatch.setenv('E2E_BASE_URL', 'http://127.0.0.1:5000')
    monkeypatch.setenv('E2E_DATABASE_URL', url)
    monkeypatch.delenv('E2E_LAUNCHER_LEASE', raising=False)
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('RENDER', raising=False)

    probe_calls = []
    trigger_calls = []
    browser_calls = []

    def fail_if_called(*args, **kwargs):
        probe_calls.append((args, kwargs))
        raise AssertionError('HTTP request attempted before launcher validation')

    monkeypatch.setattr(probe_register, 'build_same_origin_opener', fail_if_called)
    monkeypatch.setattr(trigger_fix, 'build_same_origin_opener', fail_if_called)
    monkeypatch.setattr(e2e_test, 'sync_playwright', lambda *a, **k: browser_calls.append((a, k)))

    with pytest.raises(target_safety.TargetSafetyError, match='E2E_LAUNCHER_LEASE is required'):
        probe_register.main()
    with pytest.raises(target_safety.TargetSafetyError, match='E2E_LAUNCHER_LEASE is required'):
        trigger_fix.main()
    with pytest.raises(target_safety.TargetSafetyError, match='E2E_LAUNCHER_LEASE is required'):
        e2e_test.main()
    assert probe_calls == []
    assert trigger_calls == []
    assert browser_calls == []


def test_write_capable_scripts_have_no_production_default():
    for relative in (
        'scripts/e2e_test.py',
        'scripts/probe_register.py',
        'scripts/trigger_fix.py',
        'playwright/playwright.config.ts',
    ):
        text = (REPO_ROOT / relative).read_text(encoding='utf-8')
        assert 'onrender.com' not in text, relative
        assert 'ethiopian-payroll-engine.onrender.com' not in text, relative

    assert e2e_test.BASE_URL == ''
    for module, expected in (
        (probe_register, 'resolve_launcher_target'),
        (trigger_fix, 'resolve_launcher_target'),
        (e2e_test, 'resolve_launcher_target'),
    ):
        source = Path(module.__file__).read_text(encoding='utf-8')
        assert expected in source


def test_write_capable_http_scripts_use_same_origin_redirects():
    assert 'build_same_origin_opener' in Path(probe_register.__file__).read_text(encoding='utf-8')
    assert 'build_same_origin_opener' in Path(trigger_fix.__file__).read_text(encoding='utf-8')
    assert 'install_same_origin_guard' in Path(e2e_test.__file__).read_text(encoding='utf-8')


def test_same_origin_redirects_are_followed_and_cross_origin_redirects_are_refused():
    hits = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/same':
                self.send_response(302)
                self.send_header('Location', '/ok')
                self.end_headers()
            elif self.path == '/ok':
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'ok')
            elif self.path == '/external':
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{other_port}/evil')
                self.end_headers()
            else:
                self.send_error(404)

        def log_message(self, *args, **kwargs):
            pass

    class OtherHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args, **kwargs):
            pass

    other = ThreadingHTTPServer(('127.0.0.1', 0), OtherHandler)
    other_port = other.server_address[1]
    other_thread = threading.Thread(target=other.serve_forever, daemon=True)
    other_thread.start()
    target = ThreadingHTTPServer(('127.0.0.1', 0), TargetHandler)
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    base_url = f'http://127.0.0.1:{target.server_address[1]}'
    try:
        opener = target_safety.build_same_origin_opener(base_url)
        with opener.open(f'{base_url}/same', timeout=5) as response:
            assert response.status == 200
            assert response.read() == b'ok'
        with pytest.raises(target_safety.TargetSafetyError, match='outside the verified local target'):
            opener.open(f'{base_url}/external', timeout=5)
        assert hits == []
    finally:
        stop_server(target, target_thread)
        stop_server(other, other_thread)


def _node_adapter(mode: str, test_db_url: str = '', extra: dict | None = None) -> subprocess.CompletedProcess:
    node = shutil.which('node')
    if not node:
        pytest.skip('node is not installed')
    script = r"""
const g = require(process.env.GUARD_PATH);
const mode = process.env.MODE;
const targetEnv = { BASE_URL: 'http://127.0.0.1:5000' };
if (process.env.TEST_DB_URL) targetEnv.E2E_DATABASE_URL = process.env.TEST_DB_URL;
if (process.env.EXTRA_JSON) Object.assign(targetEnv, JSON.parse(process.env.EXTRA_JSON));
try {
  if (mode === 'remote') {
    g.resolveE2ETarget({ BASE_URL: 'https://ethiopian-payroll-engine.onrender.com' }, { appEnvName: 'BASE_URL' });
  } else if (mode === 'missing-base') {
    g.resolveE2ETarget({ E2E_DATABASE_URL: targetEnv.E2E_DATABASE_URL }, { appEnvName: 'BASE_URL' });
  } else if (mode === 'missing-db') {
    g.resolveE2ETarget({ BASE_URL: 'http://127.0.0.1:5000' }, { appEnvName: 'BASE_URL' });
  } else if (mode === 'prod-db') {
    g.resolveE2ETarget({ BASE_URL: 'http://127.0.0.1:5000', E2E_DATABASE_URL: 'postgresql://u:p@db.onrender.com:5432/ethiopayroll_test' }, { appEnvName: 'BASE_URL' });
  } else if (mode === 'valid') {
    const target = g.resolveE2ETarget(targetEnv, { appEnvName: 'BASE_URL' });
    console.log(JSON.stringify({
      baseURL: target.baseURL,
      databaseUrl: target.databaseUrl,
      protocol: target.protocol,
      serverEnv: target.serverEnv,
    }));
  } else if (mode === 'launcher-valid') {
    const target = g.resolveLauncherTarget(targetEnv);
    console.log(JSON.stringify({
      baseURL: target.baseURL,
      databaseUrl: target.databaseUrl,
      leaseFile: target.leaseFile,
    }));
  } else if (mode === 'launcher-invalid') {
    g.resolveLauncherTarget(targetEnv);
    console.log('NO_ERROR');
  } else {
    throw new Error('unknown mode');
  }
  console.log('NO_ERROR');
} catch (error) {
  console.log(`${error.name}: ${error.message}`);
  process.exit(3);
}
"""
    env = {
        key: os.environ[key]
        for key in (
            'PATH',
            'Path',
            'SYSTEMROOT',
            'SystemRoot',
            'TEMP',
            'TMP',
            'TMPDIR',
            'HOME',
            'USERPROFILE',
            'COMSPEC',
            'ComSpec',
            'PATHEXT',
            'Pathext',
            'WINDIR',
            'windir',
        )
        if key in os.environ
    }
    env.update(
        {
            'GUARD_PATH': str(REPO_ROOT / 'qa' / 'lib' / 'target-safety.cjs'),
            'MODE': mode,
            'TEST_DB_URL': test_db_url,
            'EXTRA_JSON': json.dumps(extra or {}),
            'PYTHON': sys.executable,
        }
    )
    return subprocess.run(
        [node, '-e', script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_node_adapter_refuses_remote_target_before_any_server():
    result = _node_adapter('remote')
    assert result.returncode == 3, result.stdout + result.stderr
    assert 'TargetSafetyError' in result.stdout
    assert 'loopback' in result.stdout


def test_node_adapter_requires_an_explicit_target_and_test_database():
    missing_base = _node_adapter('missing-base')
    assert missing_base.returncode == 3, missing_base.stdout + missing_base.stderr
    assert 'BASE_URL is required' in missing_base.stdout

    missing_db = _node_adapter('missing-db')
    assert missing_db.returncode == 3, missing_db.stdout + missing_db.stderr
    assert 'E2E_DATABASE_URL is required' in missing_db.stdout


def test_node_adapter_refuses_production_database_host():
    result = _node_adapter('prod-db')
    assert result.returncode == 3, result.stdout + result.stderr
    assert 'TargetSafetyError' in result.stdout


def test_node_adapter_launcher_identity_and_lease_are_verified(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    other_url = sqlite_url(tmp_path / 'other_e2e_test.db')
    token = 'node-fixture-token'
    nonce = target_safety.new_launcher_nonce()
    insert_identity(path, token, nonce)
    server, base_url, thread = start_identity_server(url)
    lease = tmp_path / 'launcher-lease.json'
    try:
        missing = _node_adapter(
            'launcher-invalid',
            test_db_url=url,
            extra={'BASE_URL': base_url, 'E2E_BASE_URL': base_url},
        )
        assert missing.returncode == 3, missing.stdout + missing.stderr
        assert 'E2E_LAUNCHER_LEASE is required' in missing.stdout

        target_safety.write_launcher_lease(
            lease,
            base_url=base_url,
            database_url=other_url,
            port=server.server_address[1],
            nonce=nonce,
        )
        mismatch = _node_adapter(
            'launcher-invalid',
            test_db_url=url,
            extra={
                'BASE_URL': base_url,
                'E2E_BASE_URL': base_url,
                'E2E_LAUNCHER_LEASE': str(lease),
            },
        )
        assert mismatch.returncode == 3, mismatch.stdout + mismatch.stderr
        assert 'does not match the launcher lease database' in mismatch.stdout

        target_safety.write_launcher_lease(
            lease,
            base_url=base_url,
            database_url=url,
            port=server.server_address[1],
            nonce=nonce,
        )
        valid = _node_adapter(
            'launcher-valid',
            test_db_url=url,
            extra={
                'BASE_URL': base_url,
                'E2E_BASE_URL': base_url,
                'E2E_LAUNCHER_LEASE': str(lease),
            },
        )
        assert valid.returncode == 0, valid.stdout + valid.stderr
        payload = json.loads(valid.stdout.splitlines()[0])
        assert payload['baseURL'] == base_url
        assert payload['databaseUrl'] == url
        assert payload['leaseFile'] == str(lease.resolve())
    finally:
        stop_server(server, thread)


def test_node_adapter_accepts_disposable_sqlite_and_returns_clean_server_env(tmp_path):
    path, url = empty_disposable_db(tmp_path)
    result = _node_adapter(
        'valid',
        test_db_url=url,
        extra={'REDIS_URL': 'redis://real.example', 'SENTRY_DSN': 'https://real.example'},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout.splitlines()[0])
    assert payload['baseURL'] == 'http://127.0.0.1:5000'
    assert payload['databaseUrl'] == url
    assert payload['protocol'] == 'http:'
    server_env = payload['serverEnv']
    assert server_env['FLASK_ENV'] == 'development'
    assert server_env['FLASK_DEBUG'] == '1'
    assert server_env['DATABASE_URL'] == url
    assert 'REDIS_URL' not in server_env
    assert 'SENTRY_DSN' not in server_env
    assert not path.exists()


def test_node_adapter_refuses_inherited_mismatched_database(tmp_path):
    _path, url = empty_disposable_db(tmp_path)
    result = _node_adapter(
        'valid',
        test_db_url=url,
        extra={'DATABASE_URL': sqlite_url(tmp_path / 'other_e2e_test.db')},
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert 'does not match' in result.stdout


def test_node_adapter_is_thin_and_delegates_to_the_python_policy():
    text = (REPO_ROOT / 'qa' / 'lib' / 'target-safety.cjs').read_text(encoding='utf-8')
    assert 'spawnSync' in text
    assert 'target_safety.py' in text
    assert 'PRODUCTION_DB_NAMES' not in text
    assert 'DISPOSABLE_TOKEN_RE' not in text


def test_playwright_config_validates_before_use_and_starts_the_controlled_launcher():
    text = (REPO_ROOT / 'playwright' / 'playwright.config.ts').read_text(encoding='utf-8')
    assert "targetSafety.resolveE2ETarget(process.env, { appEnvName: 'BASE_URL' })" in text
    assert 'scripts/local_e2e_server.py --port' in text
    assert '--lease-file' in text
    assert 'E2E_LAUNCHER_LEASE' in text
    assert "serviceWorkers: 'block'" in text
    assert 'reuseExistingServer: false' in text
    assert 'ignoreHTTPSErrors' not in text
    assert "FLASK_ENV = 'testing'" not in text
    assert 'onrender.com' not in text


def test_playwright_config_requires_explicit_base_url_and_disposable_database():
    text = (REPO_ROOT / 'playwright' / 'playwright.config.ts').read_text(encoding='utf-8')
    assert 'process.env.BASE_URL ||' not in text
    assert 'E2E_DATABASE_URL' in text


def test_playwright_config_generates_one_lease_path_per_run_and_reuses_it_across_loads():
    text = (REPO_ROOT / 'playwright' / 'playwright.config.ts').read_text(encoding='utf-8')
    assert 'const leasePath =\n  process.env.E2E_LAUNCHER_LEASE ||\n' in text
    assert "fs.mkdtempSync(path.join(os.tmpdir(), 'ep-e2e-launcher-'))" in text
    assert text.count('mkdtempSync') == 1
    assert 'process.env.E2E_LAUNCHER_LEASE = leasePath;' in text
    assert text.index('process.env.E2E_LAUNCHER_LEASE ||') < text.index('--lease-file')


def test_playwright_fixture_verifies_launcher_before_installing_the_guard():
    text = (REPO_ROOT / 'playwright' / 'tests' / 'fixtures.ts').read_text(encoding='utf-8')
    assert "import targetSafety from '../../qa/lib/target-safety.cjs'" in text
    assert 'targetSafety.resolveLauncherTarget(process.env)' in text
    assert 'await targetSafety.installSameOriginGuard(context, launcherTarget.baseURL)' in text
    assert "scope: 'worker'" in text
    assert '{ auto: true }' in text
    guard_position = text.index('await targetSafety.installSameOriginGuard')
    use_position = text.index('await use();', guard_position)
    assert guard_position < use_position
    assert 'launcherTarget: LauncherTarget' in text


def _chromium_executable() -> str | None:
    value = os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE', '').strip()
    return value or None


def _launch_playwright_chromium(playwright):
    options = {'headless': True, 'args': ['--no-sandbox']}
    executable = _chromium_executable()
    if executable:
        options['executable_path'] = executable
    return playwright.chromium.launch(**options)


def _playwright_core_path() -> Path | None:
    configured = os.environ.get('PLAYWRIGHT_CORE_PATH', '').strip()
    if configured:
        candidate = Path(configured)
        return candidate if candidate.exists() else None
    try:
        import playwright as playwright_package
    except ImportError:
        playwright_package = None
    if playwright_package is not None and getattr(playwright_package, '__file__', None):
        candidate = Path(playwright_package.__file__).resolve().parent / 'driver' / 'package'
        if (candidate / 'index.js').is_file():
            return candidate
    for relative in ('playwright/node_modules/playwright-core', 'qa/node_modules/playwright-core'):
        candidate = REPO_ROOT / relative
        if (candidate / 'index.js').is_file():
            return candidate
    return None


@pytest.mark.skipif(not HAS_PLAYWRIGHT, reason='Python Playwright is optional')
def test_python_browser_guard_follows_same_origin_and_blocks_cross_origin_redirects():
    hits = []

    class OtherHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args, **kwargs):
            pass

    other = ThreadingHTTPServer(('127.0.0.1', 0), OtherHandler)
    other_url = f'http://127.0.0.1:{other.server_address[1]}'
    other_thread = threading.Thread(target=other.serve_forever, daemon=True)
    other_thread.start()

    class PageHandler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, content_type: str, extra_headers=None):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path == '/same':
                self.send_response(302)
                self.send_header('Location', '/final')
                self.send_header('Set-Cookie', 'session=intermediate; Path=/')
                self.end_headers()
            elif path == '/final':
                cookie = self.headers.get('Cookie', '')
                self._send(200, f'same-origin final cookie={cookie}'.encode(), 'text/plain; charset=utf-8')
            elif path == '/cross':
                self.send_response(302)
                self.send_header('Location', f'{other_url}/evil')
                self.end_headers()
            elif path == '/page':
                self._send(
                    200,
                    b'<a id="cross" href="/cross">cross</a>',
                    'text/html; charset=utf-8',
                )
            elif path == '/sw.js':
                self._send(
                    200,
                    b"self.addEventListener('fetch', function () {});",
                    'application/javascript; charset=utf-8',
                )
            elif path == '/sw-test':
                body = (
                    b'<script>'
                    b'try {'
                    b"  if (!navigator.serviceWorker) { window.__sw = 'blocked'; }"
                    b"  else { navigator.serviceWorker.register('/sw.js').then("
                    b"    function () { window.__sw = 'registered'; },"
                    b"    function () { window.__sw = 'blocked'; }); }"
                    b"} catch (error) { window.__sw = 'blocked'; }"
                    b'</script>'
                )
                self._send(200, body, 'text/html; charset=utf-8')
            else:
                self.send_error(404)

        def log_message(self, *args, **kwargs):
            pass

    page_server = ThreadingHTTPServer(('127.0.0.1', 0), PageHandler)
    page_thread = threading.Thread(target=page_server.serve_forever, daemon=True)
    page_thread.start()
    base_url = f'http://127.0.0.1:{page_server.server_address[1]}'
    try:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            pytest.skip('Python Playwright is not installed')

        with sync_playwright() as p:
            try:
                browser = _launch_playwright_chromium(p)
            except Exception as exc:  # browser binaries may be absent in CI
                pytest.skip(f'Playwright browser is unavailable: {exc}')
            try:
                context = e2e_test.create_guarded_context(browser, base_url)
                page = context.new_page()
                response = page.goto(
                    f'{base_url}/same',
                    wait_until='domcontentloaded',
                    timeout=20000,
                )
                assert response is not None and response.status == 200
                assert page.url == f'{base_url}/final'
                assert 'session=intermediate' in page.inner_text('body')
                assert context.service_workers == []

                page.goto(f'{base_url}/sw-test', wait_until='domcontentloaded', timeout=20000)
                page.wait_for_function('window.__sw !== undefined', timeout=5000)
                page.wait_for_timeout(300)
                assert context.service_workers == []
                assert page.evaluate('navigator.serviceWorker.controller === null') is True

                with pytest.raises(Exception):
                    page.goto(
                        f'{base_url}/cross',
                        wait_until='domcontentloaded',
                        timeout=15000,
                    )
                page.wait_for_timeout(300)
                assert hits == []

                page.goto(f'{base_url}/page', wait_until='domcontentloaded', timeout=15000)
                with contextlib.suppress(Exception):
                    page.click('#cross', timeout=5000)
                page.wait_for_timeout(300)
                assert hits == []
            finally:
                browser.close()
    finally:
        stop_server(page_server, page_thread)
        stop_server(other, other_thread)


def test_node_browser_guard_blocks_cross_origin_redirects_and_service_workers():
    node = shutil.which('node')
    if not node:
        pytest.skip('node is not installed')
    core_path = _playwright_core_path()
    if core_path is None:
        pytest.skip('playwright-core is not available for Node')
    script = r"""
const g = require(process.env.GUARD_PATH);
const { chromium } = require(process.env.PLAYWRIGHT_CORE_PATH);
const http = require('node:http');

function listen(handler) {
  return new Promise((resolve, reject) => {
    const server = http.createServer(handler);
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => resolve(server));
  });
}

function close(server) {
  return new Promise((resolve) => {
    if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
    server.close(() => resolve());
  });
}

(async () => {
  const otherHits = [];
  let other;
  let base;
  try {
    other = await listen((req, res) => {
      otherHits.push(req.url);
      res.writeHead(200, { 'Content-Type': 'text/plain' });
      res.end('other');
    });
    const otherPort = other.address().port;
    base = await listen((req, res) => {
      const path = new URL(req.url, 'http://127.0.0.1').pathname;
      if (path === '/same') {
        res.writeHead(302, { Location: '/final', 'Set-Cookie': 'session=intermediate; Path=/' });
        res.end();
      } else if (path === '/final') {
        res.writeHead(200, { 'Content-Type': 'text/plain' });
        res.end('same-origin final cookie=' + (req.headers.cookie || ''));
      } else if (path === '/cross') {
        res.writeHead(302, { Location: 'http://127.0.0.1:' + otherPort + '/evil' });
        res.end();
      } else if (path === '/page') {
        res.writeHead(200, { 'Content-Type': 'text/html' });
        res.end('<a id="cross" href="/cross">cross</a>');
      } else if (path === '/sw.js') {
        res.writeHead(200, { 'Content-Type': 'application/javascript' });
        res.end("self.addEventListener('fetch', function () {});");
      } else if (path === '/sw-page') {
        res.writeHead(200, { 'Content-Type': 'text/html' });
        res.end(
          "<script>try { if (!navigator.serviceWorker) { window.__sw = 'blocked'; } " +
          "else { navigator.serviceWorker.register('/sw.js').then(" +
          "function () { window.__sw = 'registered'; }, function () { window.__sw = 'blocked'; }); } " +
          "} catch (error) { window.__sw = 'blocked'; }</script>",
        );
      } else {
        res.writeHead(404);
        res.end();
      }
    });
    const baseUrl = 'http://127.0.0.1:' + base.address().port;
    const launchOptions = { headless: true, args: ['--no-sandbox'] };
    if (process.env.CHROMIUM_EXECUTABLE) launchOptions.executablePath = process.env.CHROMIUM_EXECUTABLE;
    let browser;
    try {
      browser = await chromium.launch(launchOptions);
    } catch (error) {
      console.log(JSON.stringify({ ok: false, browserUnavailable: true, error: String(error && error.message || error) }));
      process.exitCode = 4;
      return;
    }
    try {
      const context = await browser.newContext({ serviceWorkers: 'block' });
      await g.installSameOriginGuard(context, baseUrl);
      const page = await context.newPage();
      const sameResponse = await page.goto(baseUrl + '/same', { waitUntil: 'domcontentloaded', timeout: 20000 });
      const sameUrl = page.url();
      const sameText = await page.locator('body').innerText();
      let crossFailed = false;
      try {
        await page.goto(baseUrl + '/cross', { waitUntil: 'domcontentloaded', timeout: 5000 });
      } catch (error) {
        crossFailed = true;
      }
      await page.waitForTimeout(300);
      await page.goto(baseUrl + '/sw-page', { waitUntil: 'domcontentloaded', timeout: 20000 });
      await page.waitForFunction(() => window.__sw !== undefined, null, { timeout: 5000 });
      await page.waitForTimeout(300);
      const serviceWorkerControllerNull = await page.evaluate(
        () => !navigator.serviceWorker || navigator.serviceWorker.controller === null,
      );
      const serviceWorkers = context.serviceWorkers().length;
      console.log(JSON.stringify({
        ok: true,
        sameStatus: sameResponse.status(),
        sameUrl,
        sameText,
        crossFailed,
        otherHits,
        serviceWorkerControllerNull,
        serviceWorkers,
      }));
    } finally {
      await browser.close();
    }
  } finally {
    if (base) await close(base);
    if (other) await close(other);
  }
})().catch((error) => {
  console.log(JSON.stringify({ ok: false, error: String(error && error.stack || error) }));
  process.exit(3);
});
"""
    env = {key: os.environ[key] for key in target_safety._SAFE_INHERITED_ENV_KEYS if key in os.environ}
    env.update(
        {
            'GUARD_PATH': str(REPO_ROOT / 'qa' / 'lib' / 'target-safety.cjs'),
            'PLAYWRIGHT_CORE_PATH': str(core_path),
            'CHROMIUM_EXECUTABLE': _chromium_executable() or '',
        }
    )
    result = subprocess.run(
        [node, '-e', script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode == 4:
        pytest.skip(f'Playwright Chromium is unavailable for Node: {result.stdout.strip()}')
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    payload = json.loads(lines[-1])
    assert payload['ok'] is True
    assert payload['sameStatus'] == 200
    assert payload['sameUrl'].endswith('/final')
    assert 'session=intermediate' in payload['sameText']
    assert payload['crossFailed'] is True
    assert payload['otherHits'] == []
    assert payload['serviceWorkerControllerNull'] is True
    assert payload['serviceWorkers'] == 0


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _launcher_subprocess_env(base_url: str, database_url: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in target_safety._SAFE_INHERITED_ENV_KEYS if key in os.environ}
    env.update(
        {
            'E2E_BASE_URL': base_url,
            'E2E_DATABASE_URL': database_url,
            'PYTHONUTF8': '1',
            'PYTHONIOENCODING': 'utf-8',
        }
    )
    return env


def test_real_launcher_binds_identity_to_its_own_database(tmp_path, monkeypatch):
    _path_b, url_b = empty_disposable_db(tmp_path, 'launcher_b_e2e_test.db')
    path_a, url_a = empty_disposable_db(tmp_path, 'launcher_a_e2e_test.db')
    port = _free_tcp_port()
    base_url = f'http://127.0.0.1:{port}'
    lease_b = tmp_path / 'lease-b.json'
    lease_a = tmp_path / 'lease-a.json'
    log_path = tmp_path / 'launcher.log'

    with log_path.open('w', encoding='utf-8') as log:
        process = subprocess.Popen(
            [
                sys.executable,
                str(REPO_ROOT / 'scripts' / 'local_e2e_server.py'),
                '--port',
                str(port),
                '--lease-file',
                str(lease_b),
            ],
            cwd=REPO_ROOT,
            env=_launcher_subprocess_env(base_url, url_b),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.time() + 90
        last_error = None
        while time.time() < deadline:
            if process.poll() is not None:
                pytest.fail(
                    'Controlled launcher exited before becoming ready:\n'
                    + log_path.read_text(encoding='utf-8', errors='replace')
                )
            if lease_b.is_file():
                try:
                    target_safety.fetch_launcher_identity(base_url)
                    break
                except target_safety.TargetSafetyError as exc:
                    last_error = exc
            time.sleep(0.2)
        else:
            pytest.fail(f'Controlled launcher did not become ready: {last_error}')

        target = target_safety.resolve_launcher_target(launcher_env(lease_b, base_url, url_b))
        assert target.base_url == base_url
        assert target.database_url == url_b
        assert target.token

        nonce_a = target_safety.new_launcher_nonce()
        insert_identity(path_a, 'token-for-database-a', nonce_a)
        target_safety.write_launcher_lease(
            lease_a,
            base_url=base_url,
            database_url=url_a,
            port=port,
            nonce=nonce_a,
        )
        with pytest.raises(target_safety.TargetSafetyError, match='controlled launcher'):
            target_safety.resolve_launcher_target(launcher_env(lease_a, base_url, url_a))

        monkeypatch.setenv('E2E_LAUNCHER_LEASE', str(lease_a))
        monkeypatch.setenv('E2E_BASE_URL', base_url)
        monkeypatch.setenv('E2E_DATABASE_URL', url_a)
        monkeypatch.delenv('DATABASE_URL', raising=False)
        calls = []

        def fail_if_called(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError('write request attempted before launcher identity validation')

        monkeypatch.setattr(probe_register, 'build_same_origin_opener', fail_if_called)
        with pytest.raises(target_safety.TargetSafetyError, match='controlled launcher'):
            probe_register.main()
        assert calls == []
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        lease_b.unlink(missing_ok=True)
        lease_a.unlink(missing_ok=True)
