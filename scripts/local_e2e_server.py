"""Start a controlled loopback app instance for write-capable E2E tests.

Validates the environment and disposable test database via target_safety before
importing the application, applies a clean synthetic environment, prepares that
database (real Alembic migrations on PostgreSQL; direct model schema on
disposable SQLite, which is not migration proof), stores a per-launch identity
token/nonce in the database, and serves the app over plain HTTP on 127.0.0.1
with CSRF and authentication controls intact.  A loopback-only identity
endpoint lets write-capable scripts verify that this exact launcher is serving
the verified disposable database; arbitrary localhost servers are refused.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from .target_safety import (
        LAUNCHER_IDENTITY_PATH,
        LAUNCHER_IDENTITY_TABLE,
        LAUNCHER_IDENTITY_TABLE_SQL,
        LAUNCHER_LEASE_ENV,
        TargetSafetyError,
        build_clean_server_environment,
        new_launcher_nonce,
        read_launcher_identity,
        resolve_launcher_startup,
        write_launcher_lease,
    )
except ImportError:  # running as `python scripts/local_e2e_server.py`
    from target_safety import (
        LAUNCHER_IDENTITY_PATH,
        LAUNCHER_IDENTITY_TABLE,
        LAUNCHER_IDENTITY_TABLE_SQL,
        LAUNCHER_LEASE_ENV,
        TargetSafetyError,
        build_clean_server_environment,
        new_launcher_nonce,
        read_launcher_identity,
        resolve_launcher_startup,
        write_launcher_lease,
    )


class LauncherIdentityMiddleware:
    """Answer the launcher identity check from this server's actual database."""

    def __init__(self, wsgi_app, database_url: str):
        self.wsgi_app = wsgi_app
        self.database_url = database_url

    def __call__(self, environ, start_response):
        if environ.get('PATH_INFO') != LAUNCHER_IDENTITY_PATH:
            return self.wsgi_app(environ, start_response)
        if environ.get('REQUEST_METHOD', 'GET').upper() != 'GET':
            payload = json.dumps({'ok': False, 'error': 'method not allowed'}).encode('utf-8')
            start_response(
                '405 Method Not Allowed',
                [
                    ('Content-Type', 'application/json'),
                    ('Content-Length', str(len(payload))),
                    ('Allow', 'GET'),
                    ('Cache-Control', 'no-store'),
                ],
            )
            return [payload]
        try:
            token, nonce = read_launcher_identity(self.database_url)
        except TargetSafetyError:
            payload = json.dumps({'ok': False, 'error': 'launcher identity unavailable'}).encode('utf-8')
            start_response(
                '503 Service Unavailable',
                [
                    ('Content-Type', 'application/json'),
                    ('Content-Length', str(len(payload))),
                    ('Cache-Control', 'no-store'),
                ],
            )
            return [payload]
        payload = json.dumps({'ok': True, 'token': token, 'nonce': nonce}).encode('utf-8')
        start_response(
            '200 OK',
            [
                ('Content-Type', 'application/json'),
                ('Content-Length', str(len(payload))),
                ('Cache-Control', 'no-store'),
            ],
        )
        return [payload]


def _remove_own_lease(path: Path, nonce: str) -> None:
    try:
        if not path.is_file():
            return
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict) and data.get('nonce') == nonce:
            path.unlink(missing_ok=True)
    except (OSError, ValueError, UnicodeError):
        pass


def _serve(base_url: str, database_url: str, port: int, lease_path: Path) -> int:
    # Build the only environment this server may inherit, then replace the
    # process environment before importing payroll_engine (limiter/model setup
    # reads external-service settings at import time).
    clean_env = build_clean_server_environment(
        dict(os.environ),
        base_url=base_url,
        database_url=database_url,
    )
    os.environ.clear()
    os.environ.update(clean_env)
    os.chdir(REPO_ROOT)

    from flask_migrate import upgrade
    from sqlalchemy import text

    from payroll_engine import create_app, db

    app = create_app()
    if app.config.get('WTF_CSRF_ENABLED') is False:
        raise TargetSafetyError('Refusing to run with CSRF disabled')
    if app.config.get('SQLALCHEMY_DATABASE_URI') != database_url:
        raise TargetSafetyError('Refusing to run: app database does not match verified E2E database')
    # The app sets Secure cookies outside debug/testing. This server is
    # loopback-only and disposable, so guarantee the session cookie can work
    # over plain HTTP; CSRF stays enabled and app.run(debug=False) keeps the
    # Werkzeug debugger and reloader off.
    app.config['SESSION_COOKIE_SECURE'] = False

    token = secrets.token_urlsafe(32)
    nonce = new_launcher_nonce()
    with app.app_context():
        if db.engine.dialect.name == 'sqlite':
            # The project's Alembic chain uses PostgreSQL constraint changes
            # that SQLite cannot apply. For this disposable, synthetic-only
            # server, build the same model schema directly. PostgreSQL runs the
            # real migration chain below; SQLite is not schema/migration proof.
            db.create_all()
        else:
            upgrade()
        with db.engine.begin() as connection:
            connection.execute(text(LAUNCHER_IDENTITY_TABLE_SQL))
            connection.execute(text(f'DELETE FROM {LAUNCHER_IDENTITY_TABLE}'))
            connection.execute(
                text(
                    f'INSERT INTO {LAUNCHER_IDENTITY_TABLE} (id, token, nonce, created_at) '
                    'VALUES (1, :token, :nonce, :created_at)'
                ),
                {'token': token, 'nonce': nonce, 'created_at': datetime.now(UTC).isoformat()},
            )

    app.wsgi_app = LauncherIdentityMiddleware(app.wsgi_app, database_url)
    write_launcher_lease(lease_path, base_url=base_url, database_url=database_url, port=port, nonce=nonce)
    print(f'Controlled local E2E server listening on {base_url}', flush=True)
    print(f'{LAUNCHER_LEASE_ENV}={lease_path}', flush=True)
    try:
        app.run(
            host='127.0.0.1',
            port=port,
            debug=False,
            use_reloader=False,
            load_dotenv=False,
            threaded=True,
        )
    finally:
        _remove_own_lease(lease_path, nonce)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=None)
    parser.add_argument('--lease-file', default=None)
    args = parser.parse_args(argv)
    if args.port is not None and not 1 <= args.port <= 65535:
        print('port must be between 1 and 65535', file=sys.stderr)
        return 2

    try:
        base_url, database_url = resolve_launcher_startup()
        parsed = urlsplit(base_url)
        if parsed.hostname != '127.0.0.1':
            raise TargetSafetyError('E2E_BASE_URL must use host 127.0.0.1 for the controlled local E2E launcher')
        url_port = parsed.port or 80
        if args.port is not None and args.port != url_port:
            raise TargetSafetyError(f'--port {args.port} does not match E2E_BASE_URL port {url_port}')
        port = url_port
        raw_lease_path = args.lease_file or os.environ.get(LAUNCHER_LEASE_ENV) or ''
        if raw_lease_path.strip():
            lease_path = Path(raw_lease_path).expanduser().resolve()
        else:
            lease_path = (
                Path(tempfile.gettempdir()) / f'ep-e2e-lease-{os.getpid()}-{secrets.token_hex(4)}.json'
            ).resolve()
        return _serve(base_url, database_url, port, lease_path)
    except TargetSafetyError as exc:
        print(f'Refusing unsafe local E2E server configuration: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
