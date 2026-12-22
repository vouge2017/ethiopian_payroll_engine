"""Focused regression tests for Coding Pass 1B.

Covers:
- current-password verification for password changes
- session/remember-cookie invalidation after password changes and resets
- MFA enforcement during login
- local QR generation on the MFA setup page
- CSRF header and safe errors for the impact calculator API
"""

import base64
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', 'a-real-encryption-key-32-chars-minimum-here')

import pyotp
import pytest

from payroll_engine import create_app, db
from payroll_engine.models import Company, User


@pytest.fixture
def app():
    app = create_app()
    app.config.update(
        TESTING=True,
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    with app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def _create_user(
    app,
    *,
    phone='912345678',
    password='CurrentPass1!',
    must_change_password=False,
    mfa_enabled=False,
):
    with app.app_context():
        company = Company(name=f'Pass1BCo-{phone}')
        db.session.add(company)
        db.session.flush()
        user = User(
            phone=phone,
            role='owner',
            company_id=company.id,
            must_change_password=must_change_password,
        )
        user.set_password(password)
        if mfa_enabled:
            user.generate_totp_secret()
            user.enable_mfa()
        db.session.add(user)
        db.session.commit()
        return company.id, user.id, user.totp_secret


def _login(client, phone='912345678', password='CurrentPass1!', remember=False):
    data = {'login_id': phone, 'password': password}
    if remember:
        data['remember'] = 'on'
    return client.post('/auth/login', data=data, follow_redirects=False)


def _change_password(client, current, new):
    return client.post(
        '/auth/change-password',
        data={
            'current_password': current,
            'new_password': new,
            'new_password2': new,
        },
        follow_redirects=False,
    )


def _assert_login_required(response):
    assert response.status_code == 302
    assert '/auth/login' in response.headers.get('Location', '')


# --- Fix 1: current password + session invalidation ---


def test_change_password_requires_correct_current_password(app):
    _company_id, user_id, _secret = _create_user(app)
    client = app.test_client()
    assert _login(client).status_code == 302

    # Missing current password.
    resp = client.post(
        '/auth/change-password',
        data={
            'new_password': 'BrandNewPass2!',
            'new_password2': 'BrandNewPass2!',
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b'current password' in resp.data.lower()

    # Wrong current password.
    resp = client.post(
        '/auth/change-password',
        data={
            'current_password': 'WrongPass1!',
            'new_password': 'BrandNewPass2!',
            'new_password2': 'BrandNewPass2!',
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b'current password is incorrect' in resp.data.lower()

    with app.app_context():
        user = db.session.get(User, user_id)
        assert user.check_password('CurrentPass1!')
        assert not user.check_password('BrandNewPass2!')


def test_change_password_form_renders_current_password_field(app):
    _create_user(app)
    client = app.test_client()
    _login(client)
    resp = client.get('/auth/change-password')
    assert resp.status_code == 200
    assert b'name="current_password"' in resp.data


def test_change_password_invalidates_other_sessions(app):
    _company_id, user_id, _secret = _create_user(app)
    client_one = app.test_client()
    client_two = app.test_client()
    assert _login(client_one).status_code == 302
    assert _login(client_two).status_code == 302
    assert client_two.get('/auth/change-password').status_code == 200

    resp = _change_password(client_one, 'CurrentPass1!', 'BrandNewPass2!')
    assert resp.status_code == 302
    assert '/auth/login' in resp.headers.get('Location', '')

    # The other active session is rejected immediately.
    _assert_login_required(client_two.get('/auth/change-password'))

    # Old password no longer works; new password does.
    fresh = app.test_client()
    assert _login(fresh, password='CurrentPass1!').status_code == 302
    assert '/auth/login' in _login(fresh, password='CurrentPass1!').headers.get('Location', '')
    assert _login(fresh, password='BrandNewPass2!').status_code == 302
    assert fresh.get('/auth/change-password').status_code == 200
    with app.app_context():
        assert db.session.get(User, user_id).session_version == 2


def test_password_change_invalidates_remember_cookie(app):
    _create_user(app)
    cookie_name = app.config.get('REMEMBER_COOKIE_NAME', 'remember_token')

    remember_client = app.test_client()
    assert _login(remember_client, remember=True).status_code == 302
    remember_cookie = remember_client.get_cookie(cookie_name)
    assert remember_cookie is not None

    # A client with only the remember cookie is authenticated before the change.
    cookie_client = app.test_client()
    cookie_client.set_cookie(cookie_name, remember_cookie.value)
    assert cookie_client.get('/auth/change-password').status_code == 200

    changer = app.test_client()
    assert _login(changer).status_code == 302
    assert _change_password(changer, 'CurrentPass1!', 'BrandNewPass2!').status_code == 302

    # The old remember cookie can no longer establish a session.
    stale_client = app.test_client()
    stale_client.set_cookie(cookie_name, remember_cookie.value)
    _assert_login_required(stale_client.get('/auth/change-password'))


def test_password_reset_invalidates_existing_sessions(app):
    _company_id, user_id, _secret = _create_user(app)
    existing_client = app.test_client()
    assert _login(existing_client).status_code == 302
    assert existing_client.get('/auth/change-password').status_code == 200

    with app.app_context():
        user = db.session.get(User, user_id)
        token = user.generate_reset_token()
        db.session.commit()

    reset_client = app.test_client()
    with reset_client.session_transaction() as sess:
        sess['reset_identity'] = {
            'type': 'phone',
            'value': '912345678',
            'code_attempts': 0,
        }
    assert (
        reset_client.post(
            '/auth/reset-password/verify',
            data={'token': token},
            follow_redirects=False,
        ).status_code
        == 302
    )
    resp = reset_client.post(
        '/auth/reset-password/new',
        data={
            'password': 'BrandNewPass2!',
            'password2': 'BrandNewPass2!',
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    _assert_login_required(existing_client.get('/auth/change-password'))
    assert reset_client.get('/auth/change-password').status_code == 200
    with app.app_context():
        user = db.session.get(User, user_id)
        assert user.check_password('BrandNewPass2!')
        assert user.session_version == 2


# --- Fix 2: MFA enforcement during login ---


def test_mfa_enabled_login_requires_totp_before_session(app):
    _company_id, user_id, secret = _create_user(app, mfa_enabled=True)
    client = app.test_client()

    resp = _login(client)
    assert resp.status_code == 302
    assert '/auth/mfa/verify' in resp.headers.get('Location', '')
    with client.session_transaction() as sess:
        assert '_user_id' not in sess

    # No app access until the second factor is verified.
    _assert_login_required(client.get('/auth/change-password'))

    page = client.get('/auth/mfa/verify')
    assert page.status_code == 200
    assert b'Two-Factor Verification' in page.data

    invalid = client.post('/auth/mfa/verify', data={'code': '000000'}, follow_redirects=True)
    assert invalid.status_code == 200
    assert b'invalid authentication code' in invalid.data.lower()
    with client.session_transaction() as sess:
        assert '_user_id' not in sess

    valid = client.post(
        '/auth/mfa/verify',
        data={'code': pyotp.TOTP(secret).now()},
        follow_redirects=False,
    )
    assert valid.status_code == 302
    assert '/auth/mfa/verify' not in valid.headers.get('Location', '')
    with client.session_transaction() as sess:
        assert sess.get('_user_id') == str(user_id)
        assert sess.get('_session_version') == 1
        assert '_pending_mfa' not in sess
    assert client.get('/auth/change-password').status_code == 200


def test_mfa_disabled_login_is_unaffected(app):
    _company_id, user_id, _secret = _create_user(app, mfa_enabled=False)
    client = app.test_client()
    resp = _login(client)
    assert resp.status_code == 302
    assert '/auth/mfa/verify' not in resp.headers.get('Location', '')
    with client.session_transaction() as sess:
        assert sess.get('_user_id') == str(user_id)
        assert '_pending_mfa' not in sess
    assert client.get('/auth/change-password').status_code == 200


# --- Fix 3: local QR code generation ---


def test_mfa_setup_generates_local_qr_data_uri(app):
    _create_user(app)
    client = app.test_client()
    assert _login(client).status_code == 302
    resp = client.get('/auth/mfa/setup')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'api.qrserver.com' not in html
    match = re.search(r'src="data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)"', html)
    assert match is not None
    svg = base64.b64decode(match.group(1)).decode('utf-8')
    assert '<svg' in svg


# --- Fix 4: impact calculator CSRF + safe errors ---


def test_impact_calculator_script_sends_csrf_header(app):
    _create_user(app)
    client = app.test_client()
    assert _login(client).status_code == 302
    resp = client.get('/impact')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'X-CSRFToken' in html
    assert 'meta[name="csrf-token"]' in html


def test_impact_api_accepts_csrf_header_from_page(app):
    app.config['WTF_CSRF_ENABLED'] = True
    _create_user(app)
    client = app.test_client()

    login_page = client.get('/auth/login').get_data(as_text=True)
    token_match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', login_page)
    assert token_match is not None
    resp = client.post(
        '/auth/login',
        data={
            'csrf_token': token_match.group(1),
            'login_id': '912345678',
            'password': 'CurrentPass1!',
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    impact_page = client.get('/impact').get_data(as_text=True)
    csrf_match = re.search(r'<meta name="csrf-token" content="([^"]+)"', impact_page)
    assert csrf_match is not None
    csrf_token = csrf_match.group(1)

    payload = {
        'current_basic': 5000,
        'current_allowances': 1000,
        'new_basic': 6000,
        'new_allowances': 1200,
        'employee_name': 'CSRF Test',
    }
    missing = client.post('/api/v1/impact/salary-raise', json=payload)
    assert missing.status_code == 400

    accepted = client.post(
        '/api/v1/impact/salary-raise',
        json=payload,
        headers={'X-CSRFToken': csrf_token},
    )
    assert accepted.status_code == 200


@pytest.mark.parametrize(
    'endpoint,function_name,payload',
    [
        (
            'salary-raise',
            'preview_salary_raise',
            {'current_basic': 5000, 'current_allowances': 0, 'new_basic': 6000, 'new_allowances': 0},
        ),
        ('new-hire', 'preview_new_hire', {'basic_salary': 5000, 'allowances': 0}),
        (
            'termination',
            'preview_termination',
            {'basic_salary': 5000, 'start_date': '2020-01-01', 'end_date': '2026-01-01'},
        ),
        (
            'allowance-change',
            'preview_allowance_change',
            {'basic_salary': 5000, 'current_amount': 0, 'new_amount': 1000, 'allowance_type': 'transport'},
        ),
    ],
)
def test_impact_api_logs_and_hides_internal_exception(app, monkeypatch, caplog, endpoint, function_name, payload):
    _create_user(app)
    client = app.test_client()
    assert _login(client).status_code == 302

    secret_detail = 'sensitive-internal-detail=/srv/app/secret.db'

    def fail_preview(*args, **kwargs):
        raise RuntimeError(secret_detail)

    monkeypatch.setattr(f'payroll_engine.impact.{function_name}', fail_preview)

    with caplog.at_level('ERROR', logger='payroll_engine'):
        resp = client.post(f'/api/v1/impact/{endpoint}', json=payload)

    assert resp.status_code == 400
    body = resp.get_data(as_text=True)
    assert secret_detail not in body
    assert 'RuntimeError' not in body
    data = resp.get_json()
    assert data is not None
    assert 'error' in data
    assert 'Unable to calculate impact' in data['error']

    logged = [record for record in caplog.records if 'Impact' in record.getMessage()]
    assert logged
    assert logged[-1].exc_info is not None
    assert secret_detail in str(logged[-1].exc_info[1])
