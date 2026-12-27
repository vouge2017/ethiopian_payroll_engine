"""Issue #197: uploaded-run Review page approval action and accountant view.

All people, companies, credentials and amounts in this file are synthetic.
"""

import os
import re
import sys
from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, PayrollRun, TaxRule, User, UserCompany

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
                version_name='issue-197-synthetic-rule',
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
        company = Company(name='Issue 197 Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue197-owner@example.invalid', role='owner')
        owner.set_password(PASSWORD)
        accountant = User(company_id=company.id, email='issue197-accountant@example.invalid', role='accountant')
        accountant.set_password(PASSWORD)
        db.session.add_all([owner, accountant])
        db.session.flush()
        db.session.add_all(
            [
                UserCompany(user_id=owner.id, company_id=company.id, role='owner'),
                UserCompany(user_id=accountant.id, company_id=company.id, role='accountant'),
            ]
        )
        db.session.commit()
        return company.id, owner.id, accountant.id


def _add_employee(app, company_id):
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id='REV-197',
            name='Synthetic Review Person',
            start_date=date(2026, 12, 1),
            basic_salary=Decimal('10000'),
            allowances=Decimal('0'),
            employee_type='monthly',
            tin='1234567890',
            bank_or_telebirr='cbe:1000123456789',
        )
        db.session.add(employee)
        db.session.commit()


def _client(app, company_id, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return client


def _uploaded_run(app, client, company_id):
    _add_employee(app, company_id)
    payload = (
        b'employee_id,name,basic_salary,allowances,tin,bank_or_telebirr,start_date\n'
        b'REV-197,Synthetic Review Person,10000,0,1234567890,cbe:1000123456789,\n'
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
        assert run.source == 'upload'
        assert run.status == 'review'
        return run.id


def test_uploaded_review_owner_approve_action_opens_approval_page(app, frozen_dec_26):
    company_id, owner_id, _accountant_id = _seed_company(app)
    client = _client(app, company_id, owner_id)
    run_id = _uploaded_run(app, client, company_id)

    review = client.get(f'/payroll/runs/{run_id}/review')
    assert review.status_code == 200
    html = review.get_data(as_text=True)
    assert f'/payroll/runs/{run_id}/approve' not in html

    match = re.search(r'<a[^>]+href="([^"]+)"[^>]*>\s*Continue to approval\s*</a>', html)
    assert match is not None
    approval_url = match.group(1)
    assert approval_url == f'/payroll/{run_id}/confirm'

    approval = client.get(approval_url)
    assert approval.status_code == 200
    approval_html = approval.get_data(as_text=True)
    assert 'id="approve-form"' in approval_html
    assert 'action="/payroll/approve"' in approval_html


def test_uploaded_review_accountant_not_offered_owner_approval_action(app, frozen_dec_26):
    company_id, _owner_id, accountant_id = _seed_company(app)
    owner_client = _client(app, company_id, _owner_id)
    run_id = _uploaded_run(app, owner_client, company_id)

    accountant = _client(app, company_id, accountant_id)
    with app.app_context():
        review = accountant.get(f'/payroll/runs/{run_id}/review')
    assert review.status_code == 200
    html = review.get_data(as_text=True)
    assert f'/payroll/runs/{run_id}/approve' not in html
    assert f'/payroll/{run_id}/confirm' not in html
    assert 'Continue to approval' not in html
    assert 'id="approve-form"' not in html
    assert 'Only the owner can approve this payroll.' in html
