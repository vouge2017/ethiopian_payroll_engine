"""Issue #194: polish after #192 (approval page, excluded names, wording, race).

All people, companies, credentials and amounts in this file are synthetic.
"""

import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy import update

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    PayrollRun,
    TaxRule,
    User,
    UserCompany,
)
from payroll_engine.services.payroll_service import process_payroll

RULES = {
    'brackets': [
        {'max': 2000, 'rate': '0'},
        {'max': 4000, 'rate': '0.15'},
        {'max': 7000, 'rate': '0.20'},
        {'max': 10000, 'rate': '0.25'},
        {'max': 14000, 'rate': '0.30'},
        {'max': None, 'rate': '0.35'},
    ],
    'personal_relief': 0,
    'pension': {'employee_rate': '0.07', 'employer_rate': '0.11'},
}
PASSWORD = 'Test1234!'
FROZEN_TODAY = date(2026, 12, 26)
REPO_ROOT = Path(__file__).resolve().parents[1]
NODE_TEST = REPO_ROOT / 'tests' / 'js' / 'issue_194_post_192_polish.test.mjs'


class _Dec26Date(date):
    @classmethod
    def today(cls):
        return FROZEN_TODAY


@pytest.fixture
def frozen_dec_26(monkeypatch):
    for target in (
        'payroll_engine.payroll_bp.date',
        'payroll_engine.services.payroll_workflow.date',
        'payroll_engine.services.payroll_service.date',
        'payroll_engine.services.proactive.date',
        'payroll_engine.validation.date',
    ):
        monkeypatch.setattr(target, _Dec26Date)
    return FROZEN_TODAY


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr('payroll_engine.services.proactive.send_compliance_nudges', lambda *a, **k: [])
    application = create_app()
    application.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
        UPLOAD_FOLDER=str(tmp_path),
    )
    with application.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='issue-194-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        yield application
        db.session.remove()
        db.drop_all()


def _seed_company(app):
    with app.app_context():
        company = Company(name='Issue 194 Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(
            company_id=company.id,
            email=f'issue194-owner-{uuid.uuid4().hex[:8]}@example.invalid',
            role='owner',
        )
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


def _add_employee(
    app,
    company_id,
    employee_id='POL-194',
    name='Synthetic Meron Person',
    *,
    start_date=date(2026, 12, 1),
    tin='1234567890',
):
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id=employee_id,
            name=name,
            start_date=start_date,
            basic_salary=Decimal('10000'),
            allowances=Decimal('0'),
            employee_type='monthly',
            tin=tin,
            bank_or_telebirr='cbe:1000123456789',
        )
        db.session.add(employee)
        db.session.commit()
        return employee.id


def _client(app, company_id, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return client


def _csv(rows, *, header=None, include_start_date=True):
    header = header or [
        'employee_id',
        'name',
        'basic_salary',
        'allowances',
        'tin',
        'bank_or_telebirr',
        *(['start_date'] if include_start_date else []),
    ]
    lines = [','.join(header)]
    for row in rows:
        lines.append(','.join(str(row.get(column, '')) for column in header))
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _upload_run(
    app, client, company_id, *, employee_id='POL-194', name='Synthetic Meron Person', start_date=date(2026, 12, 1)
):
    _add_employee(app, company_id, employee_id, name, start_date=start_date)
    payload = _csv(
        [
            {
                'employee_id': employee_id,
                'name': name,
                'basic_salary': '10000',
                'allowances': '0',
                'tin': '1234567890',
                'bank_or_telebirr': 'cbe:1000123456789',
                'start_date': '',
            }
        ]
    )
    uploaded = client.post(
        '/payroll',
        data={'file': (BytesIO(payload), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200, uploaded.get_data(as_text=True)[:500]
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).order_by(PayrollRun.id.desc()).first()
        assert run is not None
        assert run.status == 'review'
        return run.id


def _make_employee_future(app, company_id, employee_id='POL-194', start=date(2027, 1, 10)):
    with app.app_context():
        employee = Employee.query.filter_by(company_id=company_id, employee_id=employee_id).one()
        employee.start_date = start
        db.session.commit()


# ── 1. Approval page after an eligibility block ───────────────────────────────


def test_json_eligibility_rejection_marks_rejected_and_returns_upload_target(app, frozen_dec_26):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    run_id = _upload_run(app, client, company_id)
    _make_employee_future(app, company_id)

    response = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers={'X-Approval-Outcome': 'json'},
    )

    assert response.status_code == 422
    payload = response.get_json()
    assert payload['ok'] is False
    assert payload['outcome'] == 'failed'
    assert payload.get('rejected') is True
    assert payload.get('upload_url') == '/payroll'
    assert 'upload the payroll again' in payload['message'].lower()
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'rejected'


def test_no_js_eligibility_rejection_renders_no_form_and_upload_link(app, frozen_dec_26):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    run_id = _upload_run(app, client, company_id)
    _make_employee_future(app, company_id)

    response = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        follow_redirects=True,
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'id="approve-form"' not in html
    assert 'id="approval-rejected-banner"' in html
    assert 'id="approval-upload-link"' in html
    assert 'href="/payroll"' in html
    assert 'upload the payroll again' in html.lower()
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'rejected'
        audits = AuditLog.query.filter_by(company_id=company_id, action='payroll_rejected').all()
        assert len(audits) == 1


def test_rejected_confirm_page_hides_form_and_links_upload(app, frozen_dec_26):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    run_id = _upload_run(app, client, company_id)
    _make_employee_future(app, company_id)
    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        run.status = 'rejected'
        db.session.commit()

    response = client.get(f'/payroll/{run_id}/confirm')

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'id="approve-form"' not in html
    assert 'id="approval-rejected-banner"' in html
    assert 'href="/payroll"' in html


def test_wrong_password_keeps_approval_form(app, frozen_dec_26):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    run_id = _upload_run(app, client, company_id)

    wrong = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': 'wrong-synthetic-password'},
        headers={'X-Approval-Outcome': 'json'},
    )
    assert wrong.status_code == 401
    payload = wrong.get_json()
    assert payload['outcome'] == 'failed'
    assert not payload.get('rejected')
    html = client.get(f'/payroll/{run_id}/confirm').get_data(as_text=True)
    assert 'id="approve-form"' in html
    assert 'id="approval-rejected-banner"' not in html


def test_missing_confirmation_keeps_approval_form(app, frozen_dec_26):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    _add_employee(app, company_id, 'NOTIN-194', 'Synthetic No Tin Person', tin='')
    payload_csv = _csv(
        [
            {
                'employee_id': 'NOTIN-194',
                'name': 'Synthetic No Tin Person',
                'basic_salary': '10000',
                'allowances': '0',
                'tin': '',
                'bank_or_telebirr': 'cbe:1000123456789',
                'start_date': '',
            }
        ]
    )
    upload = client.post(
        '/payroll',
        data={'file': (BytesIO(payload_csv), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert upload.status_code == 200, upload.get_data(as_text=True)[:400]
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).order_by(PayrollRun.id.desc()).first()
        assert run is not None
        run_id = run.id
    missing = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers={'X-Approval-Outcome': 'json'},
    )
    assert missing.status_code == 409
    missing_payload = missing.get_json()
    assert missing_payload['outcome'] == 'failed'
    assert not missing_payload.get('rejected')
    html = client.get(f'/payroll/{run_id}/confirm').get_data(as_text=True)
    assert 'id="approve-form"' in html
    assert 'id="approval-rejected-banner"' not in html


# ── 2. Excluded names appear once ─────────────────────────────────────────────


def _excluded_items(html, reason_fragment):
    items = re.findall(r'<li[^>]*>(.*?)</li>', html, re.S)
    return [item for item in items if reason_fragment in item]


def test_excluded_person_appears_once_in_review_workspace(app):
    company_id, user_id = _seed_company(app)
    _add_employee(
        app,
        company_id,
        'XREV-194',
        'Synthetic Meron Review',
        start_date=date(2026, 12, 15),
    )
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=date(2026, 11, 1),
            status='review',
            source='upload',
            period='2099-05',
            reference='SYN-194-REVIEW',
        )
        db.session.add(run)
        db.session.commit()
        run_id = run.id
    client = _client(app, company_id, user_id)

    html = client.get(f'/payroll/runs/{run_id}/review').get_data(as_text=True)

    items = _excluded_items(html, 'starts 2026-12-15')
    assert len(items) == 1
    assert items[0].count('Synthetic Meron Review') == 1
    assert items[0].count('XREV-194') == 1


def test_excluded_person_appears_once_in_spreadsheet(app):
    company_id, user_id = _seed_company(app)
    _add_employee(
        app,
        company_id,
        'XSHEET-194',
        'Synthetic Meron Sheet',
        start_date=date(2026, 12, 15),
    )
    client = _client(app, company_id, user_id)

    html = client.get(
        '/payroll/spreadsheet',
        query_string={'period_start': date(2026, 11, 1).isoformat()},
    ).get_data(as_text=True)

    items = _excluded_items(html, 'starts 2026-12-15')
    assert len(items) == 1
    assert items[0].count('Synthetic Meron Sheet') == 1
    assert items[0].count('XSHEET-194') == 1


def test_excluded_person_appears_once_in_validation_results(app, frozen_dec_26):
    company_id, user_id = _seed_company(app)
    _add_employee(app, company_id, 'XOK-194', 'Synthetic Eligible Person', start_date=date(2026, 12, 1))
    _add_employee(
        app,
        company_id,
        'XVAL-194',
        'Synthetic Meron Validation',
        start_date=date(2027, 1, 10),
    )
    client = _client(app, company_id, user_id)
    payload = _csv(
        [
            {
                'employee_id': 'XOK-194',
                'name': 'Synthetic Eligible Person',
                'basic_salary': '10000',
                'allowances': '0',
                'tin': '1234567890',
                'bank_or_telebirr': 'cbe:1000123456789',
                'start_date': '',
            },
            {
                'employee_id': 'XVAL-194',
                'name': 'Synthetic Meron Validation',
                'basic_salary': '9000',
                'allowances': '0',
                'tin': '1234567890',
                'bank_or_telebirr': 'cbe:1000123456789',
                'start_date': '',
            },
        ]
    )

    response = client.post(
        '/payroll',
        data={'file': (BytesIO(payload), 'synthetic.csv')},
        content_type='multipart/form-data',
    )

    assert response.status_code == 200, response.get_data(as_text=True)[:500]
    html = response.get_data(as_text=True)
    items = _excluded_items(html, 'starts 2027-01-10')
    assert len(items) == 1
    assert items[0].count('Synthetic Meron Validation') == 1
    assert items[0].count('XVAL-194') == 1


# ── 3. Preview row-error wording ──────────────────────────────────────────────


def test_preview_row_error_wording_covers_non_numeric_date_error(app):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _csv(
        [
            {
                'employee_id': 'DATE-194',
                'name': 'Synthetic Bad Date Person',
                'basic_salary': '10000',
                'allowances': '0',
                'tin': '1234567890',
                'bank_or_telebirr': 'cbe:1000123456789',
                'start_date': '15/01/2024',
            }
        ]
    )

    response = client.post(
        '/payroll/api/preview',
        data={'file': (BytesIO(payload), 'synthetic.csv')},
    )

    assert response.status_code == 400
    data = response.get_json()
    assert data['ok'] is False
    assert 'row errors' in data['error']
    assert 'numeric row errors' not in data['error']
    assert data.get('row_errors')


# ── 4. Rejection race after rollback ──────────────────────────────────────────


@pytest.mark.parametrize('target_status', ['completed', 'locked', 'processing', 'rejected'])
def test_rejection_race_skips_newer_status_and_writes_no_audit(app, frozen_dec_26, monkeypatch, target_status):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    run_id = _upload_run(app, client, company_id)
    _make_employee_future(app, company_id)

    app_ctx = app.app_context()
    app_ctx.push()
    try:
        run = db.session.get(PayrollRun, run_id)
        owner = db.session.get(User, user_id)
        original_rollback = db.session.rollback
        changed = {'done': False}

        def rollback_then_status_change():
            original_rollback()
            if not changed['done']:
                changed['done'] = True
                db.session.execute(update(PayrollRun).where(PayrollRun.id == run_id).values(status=target_status))
                db.session.commit()

        monkeypatch.setattr(db.session, 'rollback', rollback_then_status_change)
        result = process_payroll(
            run=run,
            company_id=company_id,
            user_id=user_id,
            user_email=owner.email,
            request_ip='127.0.0.1',
        )

        db.session.expire_all()
        stored = db.session.get(PayrollRun, run_id)
        assert stored.status == target_status
        audits = AuditLog.query.filter_by(company_id=company_id, action='payroll_rejected').all()
        assert audits == []
        assert result.success is False
        assert 'rejected' not in (result.message or '').lower()
        assert 'not changed' in (result.message or '').lower()
    finally:
        app_ctx.pop()


# ── Real template JavaScript executes in Node (never skipped) ─────────────────


def test_issue_194_template_scripts_execute_in_node():
    node = shutil.which('node')
    assert node is not None, 'Node.js is required to execute the real template scripts for issue #194'
    result = subprocess.run(
dependabot/npm_and_yarn/qa/source-map-js-1.3.0

        # Force the TAP reporter: Node 22+ defaults to the spec reporter when
        # output is not a TTY ("ℹ pass 3"), which broke the "# pass" assertions
        # below on newer CI runners. The TAP output is stable across versions.
main
        [node, '--test', '--test-reporter=tap', str(NODE_TEST)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )
    assert result.returncode == 0, (
        f'Node template tests failed for {NODE_TEST}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}'
    )
    assert re.search(r'# pass \d+', result.stdout)
    assert '# fail 0' in result.stdout
