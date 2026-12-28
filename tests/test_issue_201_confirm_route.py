"""Issue #201: approval route rejected-payload target and process_payroll worksheet_url."""

import os
import sys
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import (
    Company,
    Employee,
    Leave,
    PayrollDraft,
    PayrollRun,
    Payslip,
    TaxRule,
    TenantQuery,
    User,
    UserCompany,
)
from payroll_engine.services.payroll_service import ApprovalResult, process_payroll

PASSWORD = 'Test1234!'
FROZEN_TODAY = date(2026, 9, 15)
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


class _FrozenDate(date):
    @classmethod
    def today(cls):
        return FROZEN_TODAY


@pytest.fixture
def frozen_today(monkeypatch):
    for target in (
        'payroll_engine.payroll_bp.date',
        'payroll_engine.services.payroll_workflow.date',
        'payroll_engine.services.payroll_service.date',
        'payroll_engine.validation.date',
    ):
        monkeypatch.setattr(target, _FrozenDate)


@pytest.fixture
def app(tmp_path):
    application = create_app()
    application.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
        UPLOAD_FOLDER=str(tmp_path / 'uploads'),
    )
    os.makedirs(application.config['UPLOAD_FOLDER'], exist_ok=True)
    with application.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='issue-201-route-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        TenantQuery.register_model(Employee)
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture
def company_user(app):
    with app.app_context():
        company = Company(name='Issue 201 Route PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue201-route@example.invalid', role='owner')
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


@pytest.fixture
def client(app, company_user):
    company_id, user_id = company_user
    test_client = app.test_client()
    with test_client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return test_client


def _seed_employee_and_run(company_id):
    employee = Employee(
        company_id=company_id,
        employee_id='SICK-001',
        name='Synthetic Sick Leave Person',
        start_date=date(2020, 1, 1),
        basic_salary=Decimal('9000'),
        allowances=Decimal('0'),
        employee_type='monthly',
        tin='1234567890',
        bank_or_telebirr='cbe:1000123456789',
    )
    db.session.add(employee)
    db.session.flush()
    run = PayrollRun(company_id=company_id, run_date=FROZEN_TODAY, status='review', source='upload')
    db.session.add(run)
    db.session.flush()
    db.session.add(
        PayrollDraft(
            company_id=company_id,
            payroll_run_id=run.id,
            employee_data=[
                {
                    'id': 'SICK-001',
                    'name': 'Synthetic Sick Leave Person',
                    'tin': '1234567890',
                    'basic': 9000,
                    'allowances': 0,
                    'gross': 9000,
                    'tax': 900,
                    'pension_employee': 630,
                    'pension_employer': 990,
                    'net': 7470,
                    'tax_breakdown': [],
                }
            ],
        )
    )
    db.session.commit()
    return employee.id, run.id


def test_result_rejected_leave_route_sends_worksheet_url(app, client, company_user, frozen_today, monkeypatch):
    company_id, _user_id = company_user
    with app.app_context():
        _seed_employee_and_run(company_id)

    def refused(*args, **kwargs):
        return ApprovalResult(
            success=False,
            message='CSV payroll approval is refused: approved sick leave for SICK-001 was approved after the payroll file was uploaded.',
            redirect_to='confirm',
            rejected=True,
            worksheet_url='/payroll/spreadsheet',
        )

    monkeypatch.setattr('payroll_engine.services.payroll_service.process_payroll', refused)
    monkeypatch.setattr(
        'payroll_engine.exceptions.classify_exceptions', lambda *a, **k: type('R', (), {'has_blocking': False})()
    )
    response = client.post(
        '/payroll/approve',
        data={'run_id': 1, 'password': PASSWORD},
        headers={'X-Approval-Outcome': 'json'},
    )
    assert response.status_code == 422, response.get_json()
    payload = response.get_json()
    assert payload['ok'] is False
    assert payload['rejected'] is True
    assert payload['worksheet_url'] == '/payroll/spreadsheet'
    assert 'upload_url' not in payload


def test_result_rejected_eligibility_route_keeps_upload_url(app, client, company_user, frozen_today, monkeypatch):
    company_id, _user_id = company_user
    with app.app_context():
        _seed_employee_and_run(company_id)

    def refused(*args, **kwargs):
        return ApprovalResult(
            success=False,
            message='Payroll approval is blocked because an employee is no longer eligible. This payroll run was rejected.',
            redirect_to='confirm',
            rejected=True,
        )

    monkeypatch.setattr('payroll_engine.services.payroll_service.process_payroll', refused)
    monkeypatch.setattr(
        'payroll_engine.exceptions.classify_exceptions', lambda *a, **k: type('R', (), {'has_blocking': False})()
    )
    response = client.post(
        '/payroll/approve',
        data={'run_id': 1, 'password': PASSWORD},
        headers={'X-Approval-Outcome': 'json'},
    )
    assert response.status_code == 422
    payload = response.get_json()
    assert payload['ok'] is False
    assert payload['rejected'] is True
    assert payload['upload_url'] == '/payroll'
    assert 'worksheet_url' not in payload


def test_process_payroll_late_leave_result_carries_worksheet_url(app, company_user, frozen_today):
    company_id, user_id = company_user
    with app.app_context():
        emp_id, run_id = _seed_employee_and_run(company_id)
        run = db.session.get(PayrollRun, run_id)
        approved_at = datetime.now(UTC).replace(tzinfo=None)
        db.session.add(
            Leave(
                company_id=company_id,
                employee_id=emp_id,
                leave_type='sick',
                start_date=date(2026, 9, 20),
                end_date=date(2026, 9, 25),
                days_requested=6,
                status='approved',
                approved_by=user_id,
                approved_at=approved_at,
            )
        )
        db.session.commit()

        result = process_payroll(
            run=run,
            company_id=company_id,
            user_id=user_id,
            user_email='issue201-route@example.invalid',
            request_ip='127.0.0.1',
        )
        assert result.success is False
        assert result.rejected is True
        assert result.worksheet_url == '/payroll/spreadsheet'
        assert db.session.get(PayrollRun, run_id).status == 'rejected'
        assert Payslip.query.filter_by(payroll_run_id=run_id, company_id=company_id).count() == 0
