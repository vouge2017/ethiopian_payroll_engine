"""Daily cron caller for Render Cron Job (stdlib only; no curl in image).

Environment variables:
    CRON_TARGET_URL  Hostname or https:// URL of the web service.
    CRON_SECRET      Shared secret sent in X-Cron-Secret header.
    HEALTHCHECK_URL  Optional healthchecks.io ping URL (https://...).

Behaviour:
    - Sends POST <target>/internal/cron/daily without following redirects.
    - Succeeds only on HTTP 200 with JSON body containing `"ok": true`.
    - On success: pings HEALTHCHECK_URL (if set) and exits 0.
    - On any failure (including redirects, non-200, ok!=true, bad JSON,
      network/timeout error, or missing config): pings HEALTHCHECK_URL/fail
      (if set) and exits 1.
    - Never logs CRON_SECRET, HEALTHCHECK_URL, or raw exception strings
      that may contain URLs.
"""

import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

REQUEST_TIMEOUT_SECONDS = 60
HEALTHCHECK_TIMEOUT_SECONDS = 10
CRON_PATH = '/internal/cron/daily'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(NoRedirect())


def _has_unsafe_chars(value: str) -> bool:
    """Return True if value contains whitespace or ASCII control characters."""
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_cron_secret(raw: str | None) -> str:
    """Validate CRON_SECRET without ever echoing its value in errors."""
    if not raw:
        raise ValueError('CRON_SECRET is missing')
    if _has_unsafe_chars(raw):
        raise ValueError('CRON_SECRET is invalid')
    return raw


def build_target_url(raw: str) -> str:
    """Normalize a bare hostname or https URL to <origin>[<path>]/internal/cron/daily."""
    if not raw:
        raise ValueError('CRON_TARGET_URL is missing')
    if _has_unsafe_chars(raw):
        raise ValueError('CRON_TARGET_URL is invalid')
    value = raw
    if '://' not in value:
        value = f'https://{value}'
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != 'https' or not parsed.netloc:
        raise ValueError('CRON_TARGET_URL must be a hostname or https URL')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('CRON_TARGET_URL must not include credentials, query, or fragment')
    path = parsed.path.rstrip('/')
    if not path:
        path = CRON_PATH
    elif not path.endswith(CRON_PATH):
        path = f'{path}{CRON_PATH}'
    return urllib.parse.urlunsplit(('https', parsed.netloc, path, '', ''))


def build_healthcheck_url(raw: str, *, failed: bool = False) -> str | None:
    """Validate HEALTHCHECK_URL and optionally append /fail."""
    if not raw:
        return None
    if _has_unsafe_chars(raw):
        raise ValueError('HEALTHCHECK_URL is invalid')
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != 'https' or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError('HEALTHCHECK_URL is invalid')
    path = parsed.path.rstrip('/')
    if failed:
        path = f'{path}/fail'
    return urllib.parse.urlunsplit(('https', parsed.netloc, path, parsed.query, parsed.fragment))


def _ping_healthcheck(raw_healthcheck_url: str, *, failed: bool) -> None:
    """Best-effort ping to healthchecks.io without ever logging the ping URL."""
    try:
        ping_url = build_healthcheck_url(raw_healthcheck_url, failed=failed)
    except ValueError:
        print('Healthcheck ping skipped: HEALTHCHECK_URL is invalid', file=sys.stderr)
        return
    if ping_url is None:
        print('Warning: HEALTHCHECK_URL is missing; skipping healthcheck ping', file=sys.stderr)
        return
    req = urllib.request.Request(
        ping_url,
        method='GET',
        headers={'User-Agent': 'ethiopayroll-cron/1.0'},
    )
    try:
        with _build_opener().open(req, timeout=HEALTHCHECK_TIMEOUT_SECONDS) as resp:
            if resp.status != 200:
                print(f'Healthcheck ping returned HTTP {resp.status}', file=sys.stderr)
    except urllib.error.HTTPError as exc:
        print(f'Healthcheck ping failed with HTTP {exc.code}', file=sys.stderr)
    except (urllib.error.URLError, http.client.HTTPException, ValueError, OSError):
        print('Healthcheck ping failed due to network error', file=sys.stderr)


def _call_daily(target_url: str, secret: str) -> tuple[bool, str]:
    """POST to /internal/cron/daily without following redirects."""
    req = urllib.request.Request(
        target_url,
        data=b'',
        method='POST',
        headers={
            'X-Cron-Secret': secret,
            'Accept': 'application/json',
            'User-Agent': 'ethiopayroll-cron/1.0',
        },
    )
    try:
        with _build_opener().open(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
            status = resp.status
            body = resp.read()
    except urllib.error.HTTPError as exc:
        return False, f'HTTP {exc.code}'
    except (urllib.error.URLError, http.client.HTTPException, ValueError, OSError) as exc:
        return False, f'network error ({type(exc).__name__})'

    if status != 200:
        return False, f'HTTP {status}'

    try:
        payload = json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False, 'invalid JSON response'

    if not isinstance(payload, dict) or payload.get('ok') is not True:
        return False, 'response ok is not true'

    tasks = payload.get('tasks')
    if isinstance(tasks, dict):
        summary = ', '.join(
            f'{name}={"error" if isinstance(val, dict) and "error" in val else "ok"}'
            for name, val in sorted(tasks.items())
        )
        return True, f'HTTP 200 ok=true ({summary})'
    return True, 'HTTP 200 ok=true'


def main(env: dict[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    raw_target = source.get('CRON_TARGET_URL', '') or ''
    raw_secret = source.get('CRON_SECRET')
    raw_healthcheck = source.get('HEALTHCHECK_URL', '') or ''

    try:
        target_url = build_target_url(raw_target)
    except ValueError as exc:
        print(f'Daily cron failed: {exc}', file=sys.stderr)
        _ping_healthcheck(raw_healthcheck, failed=True)
        return 1

    try:
        secret = validate_cron_secret(raw_secret)
    except ValueError as exc:
        print(f'Daily cron failed: {exc}', file=sys.stderr)
        _ping_healthcheck(raw_healthcheck, failed=True)
        return 1

    ok, detail = _call_daily(target_url, secret)
    if ok:
        print(f'Daily cron succeeded: {detail}')
        _ping_healthcheck(raw_healthcheck, failed=False)
        return 0

    print(f'Daily cron failed: {detail}', file=sys.stderr)
    _ping_healthcheck(raw_healthcheck, failed=True)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
