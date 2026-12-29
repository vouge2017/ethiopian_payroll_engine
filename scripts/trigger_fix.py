"""Trigger the local fix route with a CSRF token.

Write-capable: requires a controlled scripts/local_e2e_server.py launcher lease
bound to an explicitly disposable, verified local E2E_DATABASE_URL. Refuses
remote targets, arbitrary localhost servers, production databases and
cross-origin redirects before any write leaves the verified target.
"""

import http.cookiejar
import re
import sys
import urllib.error
import urllib.request

try:
    from .target_safety import TargetSafetyError, build_same_origin_opener, resolve_launcher_target
except ImportError:  # running as `python scripts/trigger_fix.py`
    from target_safety import TargetSafetyError, build_same_origin_opener, resolve_launcher_target


def main():
    target = resolve_launcher_target()
    base_url = target.base_url

    # Use cookie jar
    jar = http.cookiejar.CookieJar()
    opener = build_same_origin_opener(base_url, cookie_jar=jar)

    # GET first to get CSRF token
    with opener.open(f'{base_url}/admin/fix-user-columns', timeout=30) as r:
        body = r.read().decode('utf-8-sig', errors='ignore')
    m = re.search(r'name="csrf-token" content="([^"]+)"', body)
    if not m:
        print('No CSRF token found')
        print(body[:2000])
        return 1
    csrf = m.group(1)
    print(f'CSRF: {csrf[:30]}...')

    # POST with CSRF
    data = f'csrf_token={csrf}'.encode()
    req = urllib.request.Request(
        f'{base_url}/admin/fix-user-columns',
        data=data,
        method='POST',
        headers={
            'Content-Type': 'application/x-www-form-urlencoded',
            'X-CSRFToken': csrf,
            'Referer': f'{base_url}/admin/fix-user-columns',
        },
    )
    try:
        with opener.open(req, timeout=60) as r:
            body = r.read().decode('utf-8-sig', errors='ignore')
            print(f'POST status: {r.status}')
            print(f'Response: {body[:1000]}')
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8-sig', errors='ignore')
        print(f'POST error: {e.code}')
        print(f'Response: {body[:1000]}')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except TargetSafetyError as exc:
        print(f'Refusing unsafe write-capable repair trigger: {exc}', file=sys.stderr)
        raise SystemExit(2) from None
