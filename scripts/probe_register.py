"""Probe local register endpoint with full response analysis.

Write-capable: requires a controlled scripts/local_e2e_server.py launcher lease
bound to an explicitly disposable, verified local E2E_DATABASE_URL. Refuses
remote targets, arbitrary localhost servers, production databases and
cross-origin redirects before any write leaves the verified target.
"""

import random
import re
import sys
import urllib.error
import urllib.request

try:
    from .target_safety import TargetSafetyError, build_same_origin_opener, resolve_launcher_target
except ImportError:  # running as `python scripts/probe_register.py`
    from target_safety import TargetSafetyError, build_same_origin_opener, resolve_launcher_target


def main():
    target = resolve_launcher_target()
    base_url = target.base_url

    # Use a fresh phone
    phone = '9' + ''.join(random.choices('0123456789', k=8))
    email = f'e2e.probe{random.randint(1000, 9999)}@ethiopayroll-test.com'

    data = f'phone={phone}&email={email}&password=TestPass1%21Secure&password2=TestPass1%21Secure'
    print(f'Testing with phone={phone}, email={email}')

    req = urllib.request.Request(
        f'{base_url}/auth/register',
        data=data.encode(),
        method='POST',
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
    )
    opener = build_same_origin_opener(base_url)
    try:
        with opener.open(req, timeout=30) as r:
            print(f'Status: {r.status}')
            body = r.read().decode('utf-8-sig', errors='ignore')
            # Find flash messages
            flashes = re.findall(r'class="alert alert-(\w+)[^>]*>([^<]+)', body)
            if flashes:
                for cat, msg in flashes[:5]:
                    print(f'  [{cat}] {msg.strip()[:200]}')
            else:
                # Check for errors in body
                if 'Account creation' in body or 'notnull' in body or 'failed' in body:
                    idx = body.find('Account')
                    if idx == -1:
                        idx = body.find('notnull')
                    if idx >= 0:
                        print(f'Found error: {body[max(0, idx - 50) : idx + 200]}')
                else:
                    print('No flash and no error text found')
                    # Check if form was re-rendered (with value)
                    if f'value="{phone}"' in body:
                        print('Form re-rendered with phone value preserved')
                    else:
                        print(f'Body length: {len(body)}')
                        print(f'Body first 500: {body[:500]}')
    except urllib.error.HTTPError as e:
        print(f'HTTP Error: {e.code}')
        body = e.read().decode('utf-8-sig', errors='ignore')
        flashes = re.findall(r'class="alert alert-(\w+)[^>]*>([^<]+)', body)
        for cat, msg in flashes[:5]:
            print(f'  [{cat}] {msg.strip()[:200]}')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except TargetSafetyError as exc:
        print(f'Refusing unsafe write-capable probe: {exc}', file=sys.stderr)
        raise SystemExit(2) from None
