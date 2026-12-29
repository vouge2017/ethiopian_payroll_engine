"""Regression tests for issue #212: daily cron endpoint, reminders, retention, and script.

Verifies:
- POST /internal/cron/daily succeeds with CSRF enabled (only cron_bp is exempt)
- X-Cron-Secret is still enforced, and CSRF stays enabled on other blueprints
- scheduled.py queries real columns / UserCompany (no join on User.companies property)
- Multi-company owners receive reminders with the right company_id, isolated per company
- Second run on the same day sends no duplicate reminders (both deadline and 20th ERCA)
- Retention purges work with real expired rows (PDFs, drafts, previews, uploads, login attempts)
- worker_heartbeat step is removed
- Any failing task returns HTTP 500 with ok: false
- TenantQuery guard remains active and is not weakened
- scripts/cron_daily.py posts without redirects, checks 200 + ok:true, pings healthcheck, never leaks secrets
- render.yaml declares valid Docker cron service and fromService references
"""

import io
import os
import urllib.error
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from payroll_engine import create_app, db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    LoginAttempt,
    Notification,
    PayrollDraft,
    PayrollPreview,
    PayrollRun,
    Payslip,
    TenantQuery,
    User,
    UserCompany,
)

CRON_SECRET = 'fake-cron-secret-for-tests-only-32b'


def _make_fake_date(frozen: date):
    class _FakeDate(date):
        @classmethod
        def today(cls):
            return frozen

    return _FakeDate


def _make_fake_datetime(frozen_dt: datetime):
    class _FakeDateTime(datetime):
        @classmethod
        def utcnow(cls):
            return frozen_dt.replace(tzinfo=None)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen_dt.replace(tzinfo=None)
            return frozen_dt.replace(tzinfo=UTC).astimezone(tz)

    return _FakeDateTime


@pytest.fixture
def cron_app(monkeypatch, tmp_path):
    monkeypatch.setenv('CRON_SECRET', CRON_SECRET)
    monkeypatch.setenv('SECRET_KEY', 'fake-flask-secret-key-for-tests-only')
    monkeypatch.setenv('DB_ENCRYPTION_KEY', 'fake-encryption-key-for-tests-32b')
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path / 'uploads'))

    app = create_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = True
    app.config['SECRET_KEY'] = 'fake-flask-secret-key-for-tests-only'
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['UPLOAD_FOLDER'] = str(tmp_path / 'uploads')
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    os.makedirs(tmp_path / 'pdfs', exist_ok=True)

    with app.app_context():
        db.create_all()
        yield app, tmp_path
        TenantQuery.clear_tenant_context()
        db.session.remove()
        db.drop_all()


def _seed_user(email, company_id, role='owner', memberships=None):
    user = User(email=email, role=role, company_id=company_id)
    user.set_password('FakePass123!')
    db.session.add(user)
    db.session.flush()
    for m_company_id, m_role in memberships or []:
        db.session.add(UserCompany(user_id=user.id, company_id=m_company_id, role=m_role))
    return user


def _freeze(frozen: date):
    frozen_dt = datetime(frozen.year, frozen.month, frozen.day, 6, 0, 0)
    fake_date = _make_fake_date(frozen)
    fake_dt = _make_fake_datetime(frozen_dt)
    return (
        patch('payroll_engine.compliance.date', fake_date),
        patch('payroll_engine.scheduled.date', fake_date),
        patch('payroll_engine.cron_bp.datetime', fake_dt),
    )


def test_cron_daily_csrf_enabled_full_seeded_run_and_idempotency(cron_app):
    """With CSRF enabled and full seeded data, daily cron succeeds once and does not duplicate."""
    app, tmp_path = cron_app
    frozen = date(2026, 12, 13)  # NOT the 20th; pension override due 2026-12-15 (2 days left <= 3)

    with app.app_context():
        comp_a = Company(
            name='Alpha Co',
            compliance_deadlines={
                'pension': {'day': 15, 'enabled': True, 'label': 'Pension Remittance'},
                'reminder_days_before': 3,
            },
        )
        comp_b = Company(
            name='Beta Co',
            compliance_deadlines={},  # statutory default only — no binding reminder
        )
        db.session.add_all([comp_a, comp_b])
        db.session.flush()

        owner_a = _seed_user('owner-a@example.test', comp_a.id, 'owner', [(comp_a.id, 'owner')])
        owner_b = _seed_user('owner-b@example.test', comp_b.id, 'owner', [(comp_b.id, 'owner')])
        # Multi-company owner whose primary User.company_id is Beta Co, also owner of Alpha Co
        multi_owner = _seed_user(
            'multi@example.test',
            comp_b.id,
            'owner',
            [(comp_b.id, 'owner'), (comp_a.id, 'owner')],
        )
        # Accountant in Alpha Co — must NOT receive owner deadline reminders
        accountant_a = _seed_user('acct-a@example.test', comp_a.id, 'accountant', [(comp_a.id, 'accountant')])

        run_a = PayrollRun(company_id=comp_a.id, run_date=date(2026, 11, 30), status='completed')
        run_b = PayrollRun(company_id=comp_b.id, run_date=date(2026, 11, 30), status='completed')
        db.session.add_all([run_a, run_b])
        db.session.flush()

        emp_a = Employee(
            company_id=comp_a.id,
            employee_id='EMP-001',
            name='Test Employee',
            basic_salary=Decimal('5000.00'),
        )
        db.session.add(emp_a)
        db.session.flush()

        # Expired retention row 1: Payslip PDF older than 3650 days
        old_pdf_path = tmp_path / 'pdfs' / 'old_payslip.pdf'
        old_pdf_path.write_bytes(b'%PDF-1.4 fake old pdf')
        old_payslip = Payslip(
            payroll_run_id=run_a.id,
            employee_id=emp_a.id,
            company_id=comp_a.id,
            gross_salary=Decimal('5000.00'),
            taxable_income=Decimal('5000.00'),
            tax=Decimal('0.00'),
            employee_pension=Decimal('350.00'),
            employer_pension=Decimal('550.00'),
            net_pay=Decimal('4650.00'),
            pdf_file_path=str(old_pdf_path),
            pdf_status='generated',
            generated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=3700),
        )
        db.session.add(old_payslip)

        # Expired retention row 2: PayrollDraft older than 90 days
        old_draft = PayrollDraft(
            payroll_run_id=run_a.id,
            company_id=comp_a.id,
            employee_data={},
            created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=120),
        )
        fresh_draft = PayrollDraft(
            payroll_run_id=run_b.id,
            company_id=comp_b.id,
            employee_data={},
            created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=5),
        )
        db.session.add_all([old_draft, fresh_draft])

        # Expired retention row 3: PayrollPreview past expires_at
        old_preview = PayrollPreview(
            token='expired-preview-token-001',
            company_id=comp_a.id,
            user_id=owner_a.id,
            employee_data={},
            expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2),
        )
        fresh_preview = PayrollPreview(
            token='fresh-preview-token-001',
            company_id=comp_a.id,
            user_id=owner_a.id,
            employee_data={},
            expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=2),
        )
        db.session.add_all([old_preview, fresh_preview])

        # Expired retention row 4: Uploaded file older than 180 days
        old_upload = Path(app.config['UPLOAD_FOLDER']) / 'expired.xlsx'
        fresh_upload = Path(app.config['UPLOAD_FOLDER']) / 'fresh.xlsx'
        old_upload.write_text('old', encoding='utf-8')
        fresh_upload.write_text('fresh', encoding='utf-8')
        old_ts = (datetime.now() - timedelta(days=200)).timestamp()
        os.utime(old_upload, (old_ts, old_ts))

        # Expired retention row 5: LoginAttempt older than 7 days
        old_attempt = LoginAttempt(
            identifier='old-user@example.test',
            success=False,
            created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=10),
        )
        fresh_attempt = LoginAttempt(
            identifier='fresh-user@example.test',
            success=False,
            created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1),
        )
        db.session.add_all([old_attempt, fresh_attempt])
        db.session.commit()

        comp_a_id = comp_a.id
        comp_b_id = comp_b.id
        owner_a_id = owner_a.id
        owner_b_id = owner_b.id
        multi_owner_id = multi_owner.id
        accountant_a_id = accountant_a.id
        old_draft_id = old_draft.id
        fresh_draft_id = fresh_draft.id
        old_payslip_id = old_payslip.id
        old_attempt_id = old_attempt.id
        fresh_attempt_id = fresh_attempt.id

    client = app.test_client()
    headers = {'X-Cron-Secret': CRON_SECRET}
    p1, p2, p3 = _freeze(frozen)
    with p1, p2, p3:
        r1 = client.post('/internal/cron/daily', headers=headers, follow_redirects=False)
        r2 = client.post('/internal/cron/daily', headers=headers, follow_redirects=False)

    assert r1.status_code == 200, f'Expected 200, got {r1.status_code} body={r1.get_data(as_text=True)}'
    data1 = r1.get_json()
    assert data1['ok'] is True, f'Expected ok=True, got {data1}'
    assert 'worker_heartbeat' not in data1['tasks']
    for name, task_report in data1['tasks'].items():
        assert 'error' not in task_report, f'Task {name} failed: {task_report}'

    assert data1['tasks']['retention'] == {
        'payslip_pdfs': 1,
        'drafts': 1,
        'previews': 1,
        'uploads': 1,
        'login_attempts': 1,
    }
    assert data1['tasks']['erca_reminder'].get('skipped') is True

    assert r2.status_code == 200
    assert r2.get_json()['ok'] is True

    with app.app_context():
        # Files & rows actually purged and fresh rows preserved
        assert not old_pdf_path.exists()
        assert not old_upload.exists()
        assert fresh_upload.exists()

        with TenantQuery.tenant_context(comp_a_id):
            ps = Payslip.query.filter_by(id=old_payslip_id, company_id=comp_a_id).first()
            assert ps.pdf_file_path is None
            assert ps.pdf_status == 'not_generated'
            assert PayrollDraft.query.filter_by(id=old_draft_id, company_id=comp_a_id).first() is None
            assert (
                PayrollPreview.query.filter_by(token='expired-preview-token-001', company_id=comp_a_id).first() is None
            )
            assert (
                PayrollPreview.query.filter_by(token='fresh-preview-token-001', company_id=comp_a_id).first()
                is not None
            )
            # Audit logs attributed to real company_id (no bogus company_id=0 FK violation on PG)
            audit_actions = {a.action for a in AuditLog.query.filter_by(company_id=comp_a_id).all()}
            assert 'retention_purge_pdfs' in audit_actions
            assert 'retention_purge_drafts' in audit_actions

        with TenantQuery.tenant_context(comp_b_id):
            assert PayrollDraft.query.filter_by(id=fresh_draft_id, company_id=comp_b_id).first() is not None
        with TenantQuery.tenant_context(0):
            assert AuditLog.query.filter_by(company_id=0).count() == 0

        assert db.session.get(LoginAttempt, old_attempt_id) is None
        assert db.session.get(LoginAttempt, fresh_attempt_id) is not None

        # Notifications: only Alpha Co owners, right company_id, NO duplicates after 2nd run
        with TenantQuery.tenant_context(0):
            all_notifs = Notification.query.all()

        assert len(all_notifs) == 2, (
            f'Expected exactly 2 notifications (no duplicates), got {[(n.company_id, n.user_id, n.message) for n in all_notifs]}'
        )
        by_user = {n.user_id: n for n in all_notifs}
        assert set(by_user.keys()) == {owner_a_id, multi_owner_id}
        assert owner_b_id not in by_user
        assert accountant_a_id not in by_user
        assert by_user[owner_a_id].company_id == comp_a_id
        assert by_user[multi_owner_id].company_id == comp_a_id


def test_cron_daily_on_20th_erca_reminder_tenant_scoped_and_idempotent(cron_app):
    """On the 20th, ERCA reminder fires once per eligible company owner with the right company_id."""
    app, _ = cron_app
    frozen = date(2026, 12, 20)

    with app.app_context():
        comp_a = Company(
            name='ERCA Override No Run',
            compliance_deadlines={'erca': {'day': 25, 'enabled': True}},
        )
        comp_b = Company(
            name='ERCA Override With Run',
            compliance_deadlines={'erca': {'day': 25, 'enabled': True}},
        )
        comp_c = Company(
            name='No Override Co',
            compliance_deadlines={},
        )
        db.session.add_all([comp_a, comp_b, comp_c])
        db.session.flush()

        # Comp B already has a completed run in Dec 2026 -> no ERCA reminder
        db.session.add(PayrollRun(company_id=comp_b.id, run_date=date(2026, 12, 15), status='completed'))

        owner_a = _seed_user('erca-a@example.test', comp_a.id, 'owner', [(comp_a.id, 'owner')])
        legacy_owner_a = _seed_user('erca-legacy@example.test', comp_a.id, 'owner', [])
        demoted_a = _seed_user('erca-demoted@example.test', comp_a.id, 'owner', [(comp_a.id, 'employee')])
        multi_owner = _seed_user(
            'erca-multi@example.test',
            comp_b.id,
            'owner',
            [(comp_b.id, 'owner'), (comp_a.id, 'owner'), (comp_c.id, 'employee')],
        )
        owner_b = _seed_user('erca-b@example.test', comp_b.id, 'owner', [(comp_b.id, 'owner')])
        owner_c = _seed_user('erca-c@example.test', comp_c.id, 'owner', [(comp_c.id, 'owner')])
        db.session.commit()

        comp_a_id = comp_a.id
        expected_ids = {owner_a.id, legacy_owner_a.id, multi_owner.id}
        excluded_ids = {demoted_a.id, owner_b.id, owner_c.id}

    client = app.test_client()
    headers = {'X-Cron-Secret': CRON_SECRET}
    p1, p2, p3 = _freeze(frozen)
    with p1, p2, p3:
        r1 = client.post('/internal/cron/daily', headers=headers, follow_redirects=False)
        r2 = client.post('/internal/cron/daily', headers=headers, follow_redirects=False)

    assert r1.status_code == 200, f'Expected 200, got {r1.status_code} body={r1.get_data(as_text=True)}'
    data1 = r1.get_json()
    assert data1['ok'] is True
    assert data1['tasks']['erca_reminder'] == {'ok': True, 'day': 20}
    assert 'worker_heartbeat' not in data1['tasks']
    assert r2.status_code == 200
    assert r2.get_json()['ok'] is True

    with app.app_context():
        with TenantQuery.tenant_context(0):
            notifs = Notification.query.all()
        assert len(notifs) == 3, (
            f'Expected 3 ERCA notifications, got {[(n.company_id, n.user_id, n.message) for n in notifs]}'
        )
        assert {n.user_id for n in notifs} == expected_ids
        assert not ({n.user_id for n in notifs} & excluded_ids)
        assert all(n.company_id == comp_a_id for n in notifs)
        assert all('ERCA Filing Due' in n.message for n in notifs)


@pytest.mark.parametrize(
    'target,task_name',
    [
        ('payroll_engine.retention.purge_expired_drafts', 'retention'),
        ('payroll_engine.scheduled.check_deadlines_and_notify', 'compliance'),
        ('payroll_engine.scheduled.generate_monthly_erca_reminder', 'erca_reminder'),
    ],
)
def test_cron_daily_returns_500_ok_false_when_task_fails(cron_app, target, task_name):
    """If any cron task raises, endpoint must return HTTP 500 with ok: false."""
    app, _ = cron_app
    client = app.test_client()
    p1, p2, p3 = _freeze(date(2026, 12, 20))
    with p1, p2, p3, patch(target, side_effect=RuntimeError('synthetic task failure')):
        r = client.post('/internal/cron/daily', headers={'X-Cron-Secret': CRON_SECRET}, follow_redirects=False)

    assert r.status_code == 500, f'Expected 500 on {task_name} failure, got {r.status_code}'
    data = r.get_json()
    assert data['ok'] is False
    assert 'error' in data['tasks'][task_name]


def test_cron_csrf_exemption_scoped_only_to_cron_bp(cron_app):
    """X-Cron-Secret is still required on cron_bp, and CSRF remains enforced elsewhere."""
    app, _ = cron_app
    client = app.test_client()

    r_no_secret = client.post('/internal/cron/daily', follow_redirects=False)
    assert r_no_secret.status_code == 401

    r_wrong = client.post('/internal/cron/daily', headers={'X-Cron-Secret': 'wrong'}, follow_redirects=False)
    assert r_wrong.status_code == 401

    # Non-cron POST without CSRF token must still be rejected by Flask-WTF
    r_login = client.post('/auth/login', data={'login_id': '0911000000', 'password': 'x'}, follow_redirects=False)
    assert r_login.status_code in (302, 400)


def test_tenant_guard_remains_enforced_after_cron(cron_app):
    """TenantQuery must remain clear and enforce company_id after /internal/cron/daily runs."""
    app, _ = cron_app
    client = app.test_client()
    p1, p2, p3 = _freeze(date(2026, 12, 13))
    with p1, p2, p3:
        r = client.post('/internal/cron/daily', headers={'X-Cron-Secret': CRON_SECRET}, follow_redirects=False)
    assert r.status_code == 200
    with app.app_context():
        assert getattr(TenantQuery._thread_local, 'tenant_company_id', None) is None
        with pytest.raises(RuntimeError, match='TENANT ISOLATION VIOLATION'):
            Notification.query.all()


def test_cron_daily_does_not_call_worker_heartbeat(cron_app):
    """Web cron endpoint must not report the worker as alive."""
    app, _ = cron_app
    client = app.test_client()
    p1, p2, p3 = _freeze(date(2026, 12, 13))
    with (
        p1,
        p2,
        p3,
        patch('payroll_engine.worker_health.beat') as mock_beat,
    ):
        r = client.post('/internal/cron/daily', headers={'X-Cron-Secret': CRON_SECRET}, follow_redirects=False)
    assert r.status_code == 200
    assert 'worker_heartbeat' not in r.get_json()['tasks']
    mock_beat.assert_not_called()


def test_cron_script_normalizes_target_and_pings_on_success(monkeypatch, capsys):
    """scripts/cron_daily.py accepts host or https URL, sends POST, checks ok:true, pings healthcheck."""
    from scripts import cron_daily

    secret = 'super-secret-never-log-this'
    hc_url = 'https://hc-ping.com/secret-check-uuid-12345'
    seen = []

    class _FakeResp:
        def __init__(self, status, body):
            self.status = status
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=None):
            seen.append((req.get_method(), req.full_url, req.get_header('X-cron-secret')))
            if req.full_url.startswith('https://hc-ping.com/'):
                return _FakeResp(200, b'OK')
            return _FakeResp(200, b'{"ok": true, "tasks": {"retention": {"drafts": 0}}}')

    monkeypatch.setattr(cron_daily, '_build_opener', lambda: _FakeOpener())

    for raw in (
        'ethiopian-payroll-web.onrender.com',
        'https://ethiopian-payroll-web.onrender.com',
        'https://ethiopian-payroll-web.onrender.com/',
        'https://ethiopian-payroll-web.onrender.com/internal/cron/daily',
    ):
        seen.clear()
        code = cron_daily.main({'CRON_TARGET_URL': raw, 'CRON_SECRET': secret, 'HEALTHCHECK_URL': hc_url})
        assert code == 0
        assert seen[0] == ('POST', 'https://ethiopian-payroll-web.onrender.com/internal/cron/daily', secret)
        assert seen[1] == ('GET', hc_url, None)

    out = capsys.readouterr()
    combined = out.out + out.err
    assert secret not in combined
    assert hc_url not in combined
    assert 'secret-check-uuid-12345' not in combined


@pytest.mark.parametrize(
    'scenario',
    ['redirect_302', 'http_500', 'ok_false', 'invalid_json', 'network_error', 'http_scheme_rejected'],
)
def test_cron_script_fails_and_pings_fail_without_leaking(monkeypatch, capsys, scenario):
    """Any non-200, redirect, ok!=true, invalid JSON, network error, or bad URL pings /fail and exits 1."""
    from scripts import cron_daily

    secret = 'super-secret-never-log-this'
    hc_url = 'https://hc-ping.com/secret-fail-uuid-67890'
    pinged = []

    class _FakeResp:
        def __init__(self, status, body):
            self.status = status
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=None):
            if req.full_url.startswith('https://hc-ping.com/'):
                pinged.append((req.get_method(), req.full_url))
                return _FakeResp(200, b'OK')
            if scenario == 'redirect_302':
                raise urllib.error.HTTPError(req.full_url, 302, 'Found', {}, io.BytesIO(b''))
            if scenario == 'http_500':
                raise urllib.error.HTTPError(req.full_url, 500, 'Server Error', {}, io.BytesIO(b''))
            if scenario == 'ok_false':
                return _FakeResp(200, b'{"ok": false}')
            if scenario == 'invalid_json':
                return _FakeResp(200, b'not json')
            if scenario == 'network_error':
                raise urllib.error.URLError('timed out')
            raise AssertionError(f'Unexpected scenario {scenario}')

    monkeypatch.setattr(cron_daily, '_build_opener', lambda: _FakeOpener())

    target = 'http://example.onrender.com' if scenario == 'http_scheme_rejected' else 'example.onrender.com'
    code = cron_daily.main({'CRON_TARGET_URL': target, 'CRON_SECRET': secret, 'HEALTHCHECK_URL': hc_url})
    assert code == 1
    assert pinged == [('GET', f'{hc_url}/fail')]

    out = capsys.readouterr()
    combined = out.out + out.err
    assert secret not in combined
    assert hc_url not in combined
    assert 'secret-fail-uuid-67890' not in combined


def test_cron_script_does_not_leak_healthcheck_url_on_ping_error(monkeypatch, capsys):
    """If the healthcheck ping itself raises an error containing the URL, never log it."""
    from scripts import cron_daily

    secret = 'super-secret-never-log-this'
    hc_url = 'https://hc-ping.com/ultra-private-token-xyz'

    class _FakeResp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=None):
            if req.full_url == hc_url:
                raise urllib.error.URLError(f'connection failed for {hc_url}')
            return _FakeResp()

    monkeypatch.setattr(cron_daily, '_build_opener', lambda: _FakeOpener())
    code = cron_daily.main(
        {'CRON_TARGET_URL': 'example.onrender.com', 'CRON_SECRET': secret, 'HEALTHCHECK_URL': hc_url}
    )
    assert code == 0
    out = capsys.readouterr()
    combined = out.out + out.err
    assert hc_url not in combined
    assert 'ultra-private-token-xyz' not in combined
    assert secret not in combined


def test_cron_script_no_redirect_handler_returns_none():
    """NoRedirect handler must refuse redirects."""
    from scripts.cron_daily import NoRedirect

    handler = NoRedirect()
    assert handler.redirect_request(MagicMock(), MagicMock(), 302, 'Found', {}, 'https://evil.test/') is None


@pytest.mark.parametrize(
    'bad_secret',
    [
        'secret with spaces',
        'secret\nX-Injected: true',
        'secret\r\ninjected',
        'secret\twith\ttab',
        ' leading-space-secret',
        'trailing-newline-secret\n',
    ],
)
def test_cron_script_rejects_malformed_secret_without_printing_it(monkeypatch, capsys, bad_secret):
    """Malformed CRON_SECRET (spaces, line breaks, control chars) is rejected with fixed message and never printed."""
    from scripts import cron_daily

    called = []
    monkeypatch.setattr(cron_daily, '_call_daily', lambda *a, **kw: called.append(a) or (True, 'ok'))
    monkeypatch.setattr(cron_daily, '_ping_healthcheck', lambda *a, **kw: None)

    code = cron_daily.main(
        {'CRON_TARGET_URL': 'example.onrender.com', 'CRON_SECRET': bad_secret, 'HEALTHCHECK_URL': ''}
    )
    assert code == 1
    assert called == []

    out = capsys.readouterr()
    combined = out.out + out.err
    assert 'CRON_SECRET is invalid' in combined
    for fragment in bad_secret.split():
        assert fragment not in combined
    assert bad_secret not in combined


@pytest.mark.parametrize(
    'bad_hc',
    [
        'https://hc-ping.com/bad uuid with spaces',
        'https://hc-ping.com/bad-uuid\nnewline',
        'https://hc-ping.com/bad-uuid\r\ncrlf',
        'https://hc-ping.com/bad-uuid\ttab',
        ' https://hc-ping.com/leading-space',
        'http://hc-ping.com/not-https-secret',
    ],
)
def test_cron_script_rejects_malformed_healthcheck_url_without_printing_it(monkeypatch, capsys, bad_hc):
    """Malformed HEALTHCHECK_URL (spaces, line breaks, non-https) is rejected with fixed message and never printed."""
    from scripts import cron_daily

    class _FakeResp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=None):
            return _FakeResp()

    monkeypatch.setattr(cron_daily, '_build_opener', lambda: _FakeOpener())

    code = cron_daily.main(
        {'CRON_TARGET_URL': 'example.onrender.com', 'CRON_SECRET': 'valid-secret-no-spaces', 'HEALTHCHECK_URL': bad_hc}
    )
    assert code == 0

    out = capsys.readouterr()
    combined = out.out + out.err
    assert 'HEALTHCHECK_URL is invalid' in combined
    assert bad_hc not in combined
    assert bad_hc.strip() not in combined
    for token in ('bad-uuid', 'not-https-secret', 'leading-space'):
        assert token not in combined


def test_cron_script_warns_when_healthcheck_url_missing(monkeypatch, capsys):
    """Missing HEALTHCHECK_URL prints a warning to stderr."""
    from scripts import cron_daily

    class _FakeResp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=None):
            return _FakeResp()

    monkeypatch.setattr(cron_daily, '_build_opener', lambda: _FakeOpener())

    code = cron_daily.main(
        {'CRON_TARGET_URL': 'example.onrender.com', 'CRON_SECRET': 'valid-secret-no-spaces', 'HEALTHCHECK_URL': ''}
    )
    assert code == 0
    out = capsys.readouterr()
    assert 'warning' in out.err.lower()
    assert 'HEALTHCHECK_URL' in out.err


def test_render_yaml_cron_blueprint_spec():
    """render.yaml defines a valid Docker cron service with proper fromService refs and no DATABASE_URL."""
    blueprint = yaml.safe_load((Path(__file__).resolve().parents[1] / 'render.yaml').read_text(encoding='utf-8'))
    services = blueprint['services']
    web = next(s for s in services if s['type'] == 'web')
    cron = next(s for s in services if s['type'] == 'cron')

    assert web['autoDeploy'] is True
    assert cron['runtime'] == 'docker'
    assert cron['dockerfilePath'] == './Dockerfile'
    assert cron['dockerCommand'] == 'python scripts/cron_daily.py'
    assert cron['schedule'] == '0 6 * * *'

    web_env = {e['key']: e for e in web['envVars']}
    assert 'CRON_SECRET' in web_env

    cron_env = {e['key']: e for e in cron['envVars']}
    assert 'DATABASE_URL' not in cron_env
    assert cron_env['CRON_TARGET_URL'] == {
        'key': 'CRON_TARGET_URL',
        'fromService': {
            'name': web['name'],
            'type': 'web',
            'envVarKey': 'RENDER_EXTERNAL_HOSTNAME',
        },
    }
    assert cron_env['CRON_SECRET'] == {
        'key': 'CRON_SECRET',
        'fromService': {
            'name': web['name'],
            'type': 'web',
            'envVarKey': 'CRON_SECRET',
        },
    }
    assert cron_env['HEALTHCHECK_URL'] == {'key': 'HEALTHCHECK_URL', 'sync': False}
