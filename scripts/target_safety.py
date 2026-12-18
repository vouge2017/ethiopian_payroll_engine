"""Single fail-closed safety policy for write-capable tests and their targets.

Write-capable scripts must target the controlled local launcher
(``scripts/local_e2e_server.py``) and the disposable SQLite database that
launcher verified.  An arbitrary process listening on localhost is not
accepted, and PostgreSQL and other non-SQLite targets are refused.  All other
safety rules live here too: loopback-only application URLs, explicit targets
(no localhost default), disposable-database parsing/verification, rejection
of production runtime settings and inherited database mismatches, clean
server environments, credential-free launcher leases/identity, and
same-origin redirect enforcement.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_APP_URL = 'http://127.0.0.1:5000'
LAUNCHER_IDENTITY_PATH = '/__e2e/launcher-identity'
LAUNCHER_IDENTITY_TABLE = 'e2e_launcher_identity'
LAUNCHER_IDENTITY_TABLE_SQL = (
    f'CREATE TABLE IF NOT EXISTS {LAUNCHER_IDENTITY_TABLE} ('
    'id INTEGER PRIMARY KEY, '
    'token VARCHAR(128) NOT NULL, '
    'nonce VARCHAR(128) NOT NULL, '
    'created_at VARCHAR(64) NOT NULL)'
)
LAUNCHER_LEASE_ENV = 'E2E_LAUNCHER_LEASE'
LAUNCHER_LEASE_VERSION = 2

_MISSING = object()
_DISPOSABLE_TOKEN_RE = re.compile(
    r'(^|[^a-z])(e2e|test|tests|synthetic|disposable|scratch|tmp|temp|milestone)([^a-z]|$)'
)
_NONCE_RE = re.compile(r'^[A-Za-z0-9_-]{16,128}$')
_FINGERPRINT_RE = re.compile(r'^[0-9a-f]{64}$')
_DEFAULT_DB_NAMES = frozenset(
    {
        'app.db',
        'payroll.db',
        'payroll_engine.db',
        'dev.db',
        'development.db',
        'instance.db',
    }
)
_PRODUCTION_DB_NAMES = frozenset(
    {
        'ethiopayroll',
        'ethiopayroll_prod',
        'ethiopayroll_production',
        'neondb',
        'production',
        'prod',
    }
)
_LOOPBACK_APP_RE = re.compile(r'(?i)^(https?)://(localhost|127\.0\.0\.1|\[::1\])(?::(\d{1,5}))?/?$')
_SQLITE_PREFIXES = (
    ('sqlite+pysqlite:///', 'sqlite+pysqlite'),
    ('sqlite:///', 'sqlite'),
)
_SAFE_INHERITED_ENV_KEYS = (
    'PATH',
    'Path',
    'SYSTEMROOT',
    'SystemRoot',
    'SYSTEMDRIVE',
    'SystemDrive',
    'WINDIR',
    'windir',
    'COMSPEC',
    'ComSpec',
    'PATHEXT',
    'Pathext',
    'TEMP',
    'TMP',
    'TMPDIR',
    'HOME',
    'USERPROFILE',
    'APPDATA',
    'LOCALAPPDATA',
    'ProgramFiles',
    'ProgramFiles(x86)',
    'ProgramData',
    'NUMBER_OF_PROCESSORS',
    'PROCESSOR_ARCHITECTURE',
    'OS',
    'LANG',
    'LC_ALL',
)


class TargetSafetyError(RuntimeError):
    """Raised when a test target or its database is not provably safe."""


@dataclass(frozen=True)
class LauncherTarget:
    """A target proven to be the controlled launcher for its verified DB."""

    base_url: str
    database_url: str
    token: str
    lease_file: Path
    nonce: str = ''


@dataclass(frozen=True)
class _DatabaseTarget:
    normalized_url: str
    sqlite_path: Path

    def identity(self) -> tuple[object, ...]:
        return ('sqlite', os.path.normcase(str(self.sqlite_path)))


def _require_clean_text(raw: str, label: str) -> str:
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise TargetSafetyError(f'{label} must be a non-empty value without surrounding whitespace')
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise TargetSafetyError(f'{label} must not contain whitespace or control characters')
    return raw


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    port = parts.port or (443 if scheme == 'https' else 80)
    return scheme, host, port


def validate_local_app_url(raw: str, *, env_name: str = 'E2E_BASE_URL', require_http: bool = False) -> str:
    """Return a normalized loopback URL or raise TargetSafetyError."""
    _require_clean_text(raw, env_name)
    match = _LOOPBACK_APP_RE.fullmatch(raw)
    if not match:
        raise TargetSafetyError(
            f'{env_name} must be an http(s) loopback URL such as {EXAMPLE_APP_URL}; refusing {raw!r}'
        )
    scheme, host, port_text = match.group(1).lower(), match.group(2).lower(), match.group(3)
    if require_http and scheme != 'http':
        raise TargetSafetyError(f'{env_name} must use http:// for the local synthetic server; refusing {raw!r}')
    netloc = host
    if port_text is not None:
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise TargetSafetyError(f'{env_name} port must be between 1 and 65535')
        netloc = f'{host}:{port}'
    return f'{scheme}://{netloc}'


def resolve_explicit_local_app_url(
    env: Mapping[str, str], env_name: str = 'E2E_BASE_URL', *, require_http: bool = False
) -> str:
    """Require an explicit loopback target; never default to localhost."""
    raw = env.get(env_name, _MISSING)
    if raw is _MISSING:
        raise TargetSafetyError(f'{env_name} is required; refusing to default to a localhost target')
    return validate_local_app_url(raw, env_name=env_name, require_http=require_http)  # type: ignore[arg-type]


def validate_same_origin_url(base_url: str, candidate: str) -> str:
    """Return ``candidate`` only when it stays on the verified base origin."""
    base = validate_local_app_url(base_url, env_name='base_url')
    _require_clean_text(candidate, 'redirect target')
    parts = urlsplit(candidate)
    if parts.username is not None or parts.password is not None or not parts.hostname:
        raise TargetSafetyError(f'Refusing a redirect target with credentials or no host: {candidate!r}')
    if _origin(base) != _origin(candidate):
        raise TargetSafetyError(f'Refusing redirect outside the verified local target {base!r}: {candidate!r}')
    return candidate


def _validate_disposable_name(label: str, name: str) -> None:
    lowered = name.lower()
    stem = Path(lowered).stem
    if lowered in _PRODUCTION_DB_NAMES or stem in _PRODUCTION_DB_NAMES:
        raise TargetSafetyError(f'{label} {name!r} looks like a production database; refusing')
    if not _DISPOSABLE_TOKEN_RE.search(lowered):
        raise TargetSafetyError(f'{label} {name!r} must include a disposable marker such as test, e2e or synthetic')


def assert_safe_runtime_env(env: Mapping[str, str]) -> None:
    flask_env = str(env.get('FLASK_ENV', '')).strip().lower()
    if flask_env in ('production', 'staging'):
        raise TargetSafetyError(f'FLASK_ENV={flask_env} is not allowed for write-capable tests')
    render = str(env.get('RENDER', '')).strip().lower()
    if render not in ('', '0', 'false', 'no', 'off'):
        raise TargetSafetyError('RENDER is set; refusing write-capable tests in a hosted environment')


def _parse_sqlite_url(raw: str) -> _DatabaseTarget:
    remainder = None
    for prefix, _scheme in _SQLITE_PREFIXES:
        if raw.lower().startswith(prefix):
            remainder = raw[len(prefix) :]
            break
    if remainder is None:
        raise TargetSafetyError('Only SQLAlchemy sqlite:/// URLs are allowed for SQLite test databases')
    if not remainder or remainder.startswith(':memory:') or remainder.startswith('file:'):
        raise TargetSafetyError(
            'SQLite test database must be an on-disk file (not :memory:, not file: URI); '
            'use sqlite:///<path>/<name>_e2e_test.db'
        )
    if '?' in remainder or '#' in remainder or remainder.startswith('//') or remainder.startswith('~'):
        raise TargetSafetyError('SQLite test database URL must be a plain file path without query/fragment tricks')
    if os.name == 'nt' and re.match(r'^/[A-Za-z]:[\\/]', remainder):
        remainder = remainder[1:]
    resolved = Path(remainder).expanduser().resolve()
    if resolved.name.lower() in _DEFAULT_DB_NAMES or resolved == (REPO_ROOT / 'app.db'):
        raise TargetSafetyError(
            f'SQLite database {resolved.name!r} looks like the normal development database; refusing'
        )
    _validate_disposable_name('SQLite database filename', resolved.name)
    normalized = f'sqlite:///{resolved.as_posix()}'
    return _DatabaseTarget(normalized_url=normalized, sqlite_path=resolved)


def _parse_database_url(raw: str) -> _DatabaseTarget:
    _require_clean_text(raw, 'E2E_DATABASE_URL')
    lowered = raw.lower()
    if lowered.startswith('postgres'):
        raise TargetSafetyError(
            'PostgreSQL test databases are refused in this safety slice; '
            'only verified disposable SQLite databases are accepted'
        )
    if lowered.startswith('sqlite'):
        return _parse_sqlite_url(raw)
    raise TargetSafetyError(
        'E2E_DATABASE_URL must be a verified disposable SQLite sqlite:/// file URL; '
        'PostgreSQL and other database schemes are refused'
    )


def validate_disposable_database_url(raw: str) -> str:
    """Validate SQLite URL shape and disposable filename without connecting."""
    return _parse_database_url(raw).normalized_url


def _sqlite_file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open('rb') as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b''):
                digest.update(chunk)
    except OSError as exc:
        raise TargetSafetyError(f'Could not read SQLite test database {path.name!r} for verification') from exc
    return digest.hexdigest()


def _quote_sqlite_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _verify_sqlite_database(path: Path) -> None:
    if not path.parent.is_dir():
        raise TargetSafetyError(f'SQLite test database directory does not exist: {path.parent}')
    if not path.exists():
        # The path is explicitly named as disposable and contains no data yet.
        return
    if not path.is_file():
        raise TargetSafetyError(f'SQLite test database path is not a regular file: {path}')
    if path.stat().st_size == 0:
        return

    before_digest = _sqlite_file_digest(path)
    try:
        try:
            connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)
        except (OSError, sqlite3.Error) as exc:
            raise TargetSafetyError(f'Could not open SQLite test database {path.name} read-only') from exc

        try:
            with contextlib.closing(connection):
                connection.execute('PRAGMA schema_version').fetchone()
                rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
                for row in rows:
                    if not isinstance(row, tuple) or len(row) != 1 or not isinstance(row[0], str) or not row[0]:
                        raise TargetSafetyError(
                            f'SQLite database {path.name!r} has an unreadable table definition; refusing'
                        )
                    table = row[0]
                    has_rows = (
                        connection.execute(f'SELECT 1 FROM {_quote_sqlite_identifier(table)} LIMIT 1').fetchone()
                        is not None
                    )
                    if has_rows and table.lower() != LAUNCHER_IDENTITY_TABLE:
                        raise TargetSafetyError(
                            f'SQLite database {path.name!r} already contains rows in {table!r}; '
                            'use a fresh empty disposable database'
                        )
        except TargetSafetyError:
            raise
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise TargetSafetyError(
                f'SQLite file {path.name!r} could not be inspected for an empty disposable database'
            ) from exc
    finally:
        after_digest = _sqlite_file_digest(path)
        if before_digest != after_digest:
            raise TargetSafetyError(f'SQLite database {path.name!r} changed during verification; refusing') from None


def verify_disposable_database_url(raw: str) -> str:
    """Validate and open read-only to confirm an empty disposable SQLite database."""
    target = _parse_database_url(raw)
    _verify_sqlite_database(target.sqlite_path)
    return target.normalized_url


def _assert_inherited_database_matches(env: Mapping[str, str], database_target: _DatabaseTarget) -> None:
    inherited = env.get('DATABASE_URL', _MISSING)
    if inherited is _MISSING:
        return
    if not isinstance(inherited, str) or not inherited.strip():
        raise TargetSafetyError(
            'DATABASE_URL is set but empty; unset it or point it at the same disposable test database'
        )
    inherited_target = _parse_database_url(inherited)
    if inherited_target.identity() != database_target.identity():
        raise TargetSafetyError(
            'DATABASE_URL is set and does not match the verified E2E_DATABASE_URL; '
            'refusing an inherited non-test database'
        )


def _require_database_target(env: Mapping[str, str]) -> _DatabaseTarget:
    raw_database = env.get('E2E_DATABASE_URL', _MISSING)
    if raw_database is _MISSING:
        raise TargetSafetyError(
            'E2E_DATABASE_URL is required for write-capable tests; '
            'point it at a verified, empty, local disposable test database'
        )
    if not isinstance(raw_database, str) or not raw_database.strip():
        raise TargetSafetyError('E2E_DATABASE_URL must be set to a verified, empty, local disposable test database')
    return _parse_database_url(raw_database)


def resolve_e2e_environment(
    environ: Mapping[str, str] | None = None,
    *,
    app_env_name: str = 'E2E_BASE_URL',
    require_http: bool = False,
) -> tuple[str, str]:
    """Resolve and verify an explicit loopback target and disposable database.

    Returns ``(base_url, database_url)``.  The target is never defaulted to
    localhost, the database is required and verified empty, and an inherited
    ``DATABASE_URL`` must identify the same disposable database.
    """
    env = os.environ if environ is None else environ
    assert_safe_runtime_env(env)
    base_url = resolve_explicit_local_app_url(env, app_env_name, require_http=require_http)
    database_target = _require_database_target(env)
    _verify_sqlite_database(database_target.sqlite_path)
    _assert_inherited_database_matches(env, database_target)
    return base_url, database_target.normalized_url


def resolve_launcher_startup(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Validate everything the launcher needs before importing the app."""
    env = os.environ if environ is None else environ
    return resolve_e2e_environment(env, app_env_name='E2E_BASE_URL', require_http=True)


def python_command(env: Mapping[str, str]) -> str:
    for key in ('PAYROLL_PYTHON', 'PYTHON'):
        value = env.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return 'python' if os.name == 'nt' else 'python3'


def build_clean_server_environment(
    base_env: Mapping[str, str],
    *,
    base_url: str,
    database_url: str,
    upload_folder: str | None = None,
) -> dict[str, str]:
    """Build the only environment the local synthetic server may inherit.

    The allowlist deliberately drops inherited Redis/RQ/Celery, WhatsApp,
    Sentry, database, rate-limit and other external-service settings.
    """
    normalized_base = validate_local_app_url(base_url, env_name='base_url', require_http=True)
    normalized_db = validate_disposable_database_url(database_url)
    env = {
        key: str(base_env[key])
        for key in _SAFE_INHERITED_ENV_KEYS
        if key in base_env and isinstance(base_env[key], str)
    }
    env.update(
        {
            'FLASK_ENV': 'development',
            # Flask-Talisman forces HTTPS outside debug/testing. The app's
            # development debug flag allows loopback HTTP; the launcher calls
            # app.run(debug=False) so the Werkzeug debugger/reloader never run,
            # and CSRF/authentication controls remain enabled.
            'FLASK_DEBUG': '1',
            'ENABLE_DEMO_MODE': 'false',
            'ENABLE_SYNTHETIC_PREVIEW': 'false',
            'WEBHOOKS_ENABLED': 'false',
            'E2E_BASE_URL': normalized_base,
            'E2E_DATABASE_URL': normalized_db,
            'DATABASE_URL': normalized_db,
            'SECRET_KEY': 'synthetic-e2e-test-secret-not-for-production',
            'DB_ENCRYPTION_KEY': '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
            'UPLOAD_FOLDER': upload_folder
            or str(Path(tempfile.gettempdir()) / f'ep-e2e-uploads-{os.getpid()}-{secrets.token_hex(4)}'),
            'PYTHONPATH': str(REPO_ROOT),
            'PYTHONUTF8': '1',
            'PYTHONIOENCODING': 'utf-8',
            'PYTHONUNBUFFERED': '1',
        }
    )
    return env


def _read_sqlite_launcher_identity(path: Path) -> tuple[str, str]:
    if not path.is_file():
        raise TargetSafetyError(f'SQLite launcher database does not exist: {path.name}')
    connection = None
    try:
        connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)
        row = connection.execute(
            f'SELECT token, nonce FROM {LAUNCHER_IDENTITY_TABLE} ORDER BY id DESC LIMIT 1'
        ).fetchone()
    except sqlite3.Error as exc:
        raise TargetSafetyError(
            f'SQLite database {path.name!r} is not a launcher-prepared disposable test database'
        ) from exc
    finally:
        if connection is not None:
            connection.close()
    if (
        not row
        or len(row) != 2
        or not isinstance(row[0], str)
        or not row[0]
        or not isinstance(row[1], str)
        or not row[1]
    ):
        raise TargetSafetyError(f'SQLite database {path.name!r} has no launcher identity token')
    return row[0], row[1]


def read_launcher_identity(raw_database_url: str) -> tuple[str, str]:
    """Read ``(token, nonce)`` from a verified local disposable SQLite launcher DB."""
    target = _parse_database_url(raw_database_url)
    return _read_sqlite_launcher_identity(target.sqlite_path)


def _database_fingerprint(target: _DatabaseTarget) -> str:
    """Return a non-reversible binding for the verified database identity."""
    canonical = json.dumps(target.identity(), separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def new_launcher_nonce() -> str:
    return secrets.token_urlsafe(32)


def write_launcher_lease(
    path: str | Path,
    *,
    base_url: str,
    database_url: str,
    port: int,
    nonce: str,
    pid: int | None = None,
) -> Path:
    """Atomically write a credential-free launcher lease after validating all fields."""
    normalized_base = validate_local_app_url(base_url, env_name='launcher lease base_url', require_http=True)
    database_target = _parse_database_url(database_url)
    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        raise TargetSafetyError('Launcher nonce must be 16-128 URL-safe characters')
    actual_port = urlsplit(normalized_base).port or 80
    if not isinstance(port, int) or isinstance(port, bool) or port != actual_port:
        raise TargetSafetyError('Launcher lease port does not match its base URL')
    actual_pid = os.getpid() if pid is None else pid
    if not isinstance(actual_pid, int) or isinstance(actual_pid, bool) or actual_pid <= 0:
        raise TargetSafetyError('Launcher lease requires a valid launcher pid')
    target_path = Path(path).expanduser().resolve()
    if not target_path.parent.is_dir():
        raise TargetSafetyError(f'Launcher lease directory does not exist: {target_path.parent}')
    payload = {
        'version': LAUNCHER_LEASE_VERSION,
        'base_url': normalized_base,
        'database_fingerprint': _database_fingerprint(database_target),
        'pid': actual_pid,
        'port': actual_port,
        'nonce': nonce,
    }
    temporary = target_path.with_name(f'{target_path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}')
    try:
        temporary.write_text(json.dumps(payload), encoding='utf-8')
        with contextlib.suppress(OSError):
            os.chmod(temporary, 0o600)
        os.replace(temporary, target_path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise TargetSafetyError(f'Could not write launcher lease file {target_path}: {exc}') from exc
    return target_path


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only when they stay on the verified local origin."""

    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = validate_local_app_url(base_url, env_name='base_url')

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        validate_same_origin_url(self.base_url, target)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_same_origin_opener(base_url: str, *, cookie_jar=None) -> urllib.request.OpenerDirector:
    """Build an opener with proxies disabled and same-origin redirects only."""
    validate_local_app_url(base_url, env_name='base_url')
    handlers: list[object] = [
        urllib.request.ProxyHandler({}),
        SameOriginRedirectHandler(base_url),
    ]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    return urllib.request.build_opener(*handlers)


def fetch_launcher_identity(base_url: str, *, timeout: float = 5) -> dict[str, object]:
    """Fetch the launcher identity endpoint without proxies or redirects."""
    normalized = validate_local_app_url(base_url, env_name='base_url', require_http=True)
    request = urllib.request.Request(
        f'{normalized}{LAUNCHER_IDENTITY_PATH}',
        headers={'Accept': 'application/json', 'Cache-Control': 'no-store'},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise TargetSafetyError(f'Launcher identity endpoint returned HTTP {response.status}')
            payload = json.loads(response.read().decode('utf-8'))
    except TargetSafetyError:
        raise
    except (HTTPError, URLError, OSError, ValueError, UnicodeError) as exc:
        raise TargetSafetyError(
            f'Could not verify the controlled launcher at {normalized}; refusing an arbitrary localhost server'
        ) from exc
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get('token'), str)
        or not payload['token']
        or not isinstance(payload.get('nonce'), str)
        or not payload['nonce']
    ):
        raise TargetSafetyError(f'Invalid launcher identity response from {normalized}')
    return payload


def _load_launcher_lease(raw_path: str) -> dict[str, Any]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise TargetSafetyError(f'{LAUNCHER_LEASE_ENV} must point to a launcher lease file')
    path = Path(raw_path).expanduser()
    if not path.is_file():
        raise TargetSafetyError(f'Launcher lease file does not exist: {path}')
    try:
        if path.stat().st_size > 65536:
            raise TargetSafetyError('Launcher lease file is unexpectedly large')
        data = json.loads(path.read_text(encoding='utf-8'))
    except TargetSafetyError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise TargetSafetyError(f'Launcher lease file is unreadable or malformed: {path}') from exc
    if (
        not isinstance(data, dict)
        or type(data.get('version')) is not int
        or data.get('version') != LAUNCHER_LEASE_VERSION
    ):
        raise TargetSafetyError('Launcher lease file has an unsupported format')
    base_url = validate_local_app_url(
        data.get('base_url'),  # type: ignore[arg-type]
        env_name='launcher lease base_url',
        require_http=True,
    )
    database_fingerprint = data.get('database_fingerprint')
    if not isinstance(database_fingerprint, str) or not _FINGERPRINT_RE.fullmatch(database_fingerprint):
        raise TargetSafetyError('Launcher lease database fingerprint is malformed')
    if 'database_url' in data or 'token' in data:
        raise TargetSafetyError('Launcher lease must not contain database URLs, credentials or tokens')
    pid = data.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise TargetSafetyError('Launcher lease file is missing a valid launcher pid')
    port = data.get('port')
    parsed_port = urlsplit(base_url).port or 80
    if not isinstance(port, int) or isinstance(port, bool) or port != parsed_port:
        raise TargetSafetyError('Launcher lease port does not match its base URL')
    nonce = data.get('nonce')
    if not isinstance(nonce, str) or not _NONCE_RE.fullmatch(nonce):
        raise TargetSafetyError('Launcher lease nonce is malformed')
    return {
        'base_url': base_url,
        'database_fingerprint': database_fingerprint,
        'pid': pid,
        'port': port,
        'nonce': nonce,
    }


def resolve_launcher_target(environ: Mapping[str, str] | None = None) -> LauncherTarget:
    """Require a launcher lease whose server proves it owns the verified DB."""
    env = os.environ if environ is None else environ
    assert_safe_runtime_env(env)
    raw_lease = env.get(LAUNCHER_LEASE_ENV, _MISSING)
    if raw_lease is _MISSING:
        raise TargetSafetyError(
            f'{LAUNCHER_LEASE_ENV} is required for standalone write-capable scripts; '
            'start scripts/local_e2e_server.py and use the lease file it prints; '
            'refusing an arbitrary localhost server'
        )
    lease = _load_launcher_lease(raw_lease)  # type: ignore[arg-type]
    lease_base = str(lease['base_url'])

    raw_base = env.get('E2E_BASE_URL', _MISSING)
    if raw_base is not _MISSING:
        env_base = validate_local_app_url(raw_base, env_name='E2E_BASE_URL', require_http=True)  # type: ignore[arg-type]
        if env_base != lease_base:
            raise TargetSafetyError(
                f'E2E_BASE_URL {env_base!r} does not match the launcher lease {lease_base!r}; refusing'
            )

    database_target = _require_database_target(env)
    if not secrets.compare_digest(_database_fingerprint(database_target), str(lease['database_fingerprint'])):
        raise TargetSafetyError('E2E_DATABASE_URL does not match the launcher lease database; refusing')
    _assert_inherited_database_matches(env, database_target)

    token, database_nonce = read_launcher_identity(database_target.normalized_url)
    if not secrets.compare_digest(database_nonce, str(lease['nonce'])):
        raise TargetSafetyError('Launcher lease nonce does not match the verified disposable database; refusing')
    identity = fetch_launcher_identity(lease_base)
    server_token = identity.get('token')
    server_nonce = identity.get('nonce')
    if (
        not isinstance(server_token, str)
        or not isinstance(server_nonce, str)
        or not secrets.compare_digest(server_token, token)
        or not secrets.compare_digest(server_nonce, database_nonce)
    ):
        raise TargetSafetyError(
            f'Local server at {lease_base} is not the controlled launcher for the verified disposable database; '
            'refusing an arbitrary localhost server'
        )
    return LauncherTarget(
        base_url=lease_base,
        database_url=database_target.normalized_url,
        token=token,
        lease_file=Path(str(raw_lease)).expanduser(),
        nonce=database_nonce,
    )


def _json_request() -> int:
    try:
        try:
            payload = json.loads(sys.stdin.read())
        except ValueError as exc:
            raise TargetSafetyError(f'Malformed policy request: {exc}') from exc
        if not isinstance(payload, dict):
            raise TargetSafetyError('Policy request must be an object')
        action = payload.get('action')
        if action not in ('resolve_e2e_target', 'resolve_launcher_target'):
            raise TargetSafetyError('Unsupported policy request')
        raw_env = payload.get('env')
        if not isinstance(raw_env, dict):
            raise TargetSafetyError('Policy request env must be an object')
        env: dict[str, str] = {}
        for key, value in raw_env.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise TargetSafetyError('Policy request env keys and values must be strings')
            env[key] = value
        if action == 'resolve_launcher_target':
            target = resolve_launcher_target(env)
            result = {
                'ok': True,
                'baseURL': target.base_url,
                'databaseUrl': target.database_url,
                'leaseFile': str(target.lease_file),
            }
            print(json.dumps(result))
            return 0

        app_env_name = payload.get('app_env_name', 'E2E_BASE_URL')
        if app_env_name not in ('BASE_URL', 'E2E_BASE_URL'):
            raise TargetSafetyError('Unsupported application environment variable name')
        require_http = payload.get('require_http', True)
        if not isinstance(require_http, bool):
            raise TargetSafetyError('require_http must be a boolean')
        base_url, database_url = resolve_e2e_environment(
            env,
            app_env_name=app_env_name,
            require_http=require_http,
        )
        server_env = build_clean_server_environment(env, base_url=base_url, database_url=database_url)
        parsed = urlsplit(base_url)
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        result = {
            'ok': True,
            'baseURL': base_url,
            'databaseUrl': database_url,
            'protocol': f'{parsed.scheme}:',
            'port': port,
            'python': python_command(env),
            'repoRoot': str(REPO_ROOT),
            'serverEnv': server_env,
        }
        print(json.dumps(result))
        return 0
    except TargetSafetyError as exc:
        print(json.dumps({'ok': False, 'error_type': 'TargetSafetyError', 'message': str(exc)}))
        return 2
    except Exception as exc:  # defensive: Node adapter still gets a structured error
        print(json.dumps({'ok': False, 'error_type': type(exc).__name__, 'message': str(exc)}))
        return 3


def _cli() -> int:
    if len(sys.argv) == 2 and sys.argv[1] == '--json-request':
        return _json_request()
    print('Usage: python scripts/target_safety.py --json-request', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(_cli())
