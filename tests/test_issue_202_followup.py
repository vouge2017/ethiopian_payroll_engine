"""Issue #202 follow-up: Use Last Payroll refuses worksheet facts and stale figures.

Regression coverage:
- preview, validate and approval refuse a Use Last Payroll run when the pay
  month has a saved worksheet bonus, saved worksheet absence days, or
  overtime entries, naming the employee and pointing to the monthly worksheet;
- zero worksheet values never refuse;
- approval refuses a Use Last Payroll run whose recalculated gross/tax/pension
  or net differs from the reviewed figures (for example after a pay item or a
  loan was added after validate), writing no payslips;
- the issue #201 late-leave approval guard still works.

All people, companies and amounts in this file are synthetic test data.
"""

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
    EmployeeDeduction,
    Leave,
    OvertimeEntry,
    PayrollDraft,
    PayrollPreview,
    PayrollRun,
    Payslip,
    SpreadsheetInput,
    TaxRule,
    User,
    UserCompany,
)
from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment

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
FROZEN_TODAY = date(2026, 12, 28)
JSON_HEADERS = {'X-Approval-Outcome': 'json'}
WORKSHEET_FACTS = [('bonus', 'bonus'), ('absence', 'absence'), ('overtime', 'overtime')]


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
    return FROZEN_TODAY


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path))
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
                version_name='issue-202-followup-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture
def company_user(app):
    with app.app_context():
        company = Company(name='Issue 202 Followup Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue202-followup-owner@example.invalid', role='owner')
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


def _client(app, company_id, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return client


def _previous_run_with_employee(app, company_id, code='EMP-A', basic='10000'):
    """Create one active employee and a completed previous run with a payslip."""
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id=code,
            name=f'Synthetic {code}',
            start_date=date(2026, 10, 1),
            basic_salary=Decimal(basic),
            allowances=Decimal('0'),
            employee_type='monthly',
            tin='1234567890',
            bank_or_telebirr='cbe:1000123456789',
        )
        db.session.add(employee)
        db.session.flush()
        run = PayrollRun(
            company_id=company_id,
            run_date=date(2026, 11, 1),
            status='completed',
            source='upload',
            period='SYN-202F-OLD',
        )
        db.session.add(run)
        db.session.flush()
        run.generate_reference()
        db.session.add(
            Payslip(
                company_id=company_id,
                payroll_run_id=run.id,
                employee_id=employee.id,
                gross_salary=Decimal(basic),
                tax=Decimal('1000'),
                employee_pension=Decimal('700'),
                employer_pension=Decimal('1100'),
                net_pay=Decimal('8300'),
            )
        )
        db.session.commit()
        return employee.id


def _save_worksheet_input(app, company_id, employee_pk, *, bonus='0', absence_days=0):
    with app.app_context():
        db.session.add(
            SpreadsheetInput(
                company_id=company_id,
                employee_id=employee_pk,
                period_start=date(2026, 12, 1),
                bonus=Decimal(bonus),
                absence_days=absence_days,
            )
        )
        db.session.commit()


def _add_overtime(app, company_id, employee_pk, *, hours='2'):
    with app.app_context():
        db.session.add(
            OvertimeEntry(
                company_id=company_id,
                employee_id=employee_pk,
                date=date(2026, 12, 10),
                hours=Decimal(hours),
                overtime_type='day',
            )
        )
        db.session.commit()


def _apply_worksheet_fact(app, company_id, employee_pk, kind):
    if kind == 'bonus':
        _save_worksheet_input(app, company_id, employee_pk, bonus='500')
    elif kind == 'absence':
        _save_worksheet_input(app, company_id, employee_pk, absence_days=2)
    elif kind == 'overtime':
        _add_overtime(app, company_id, employee_pk)
    else:  # pragma: no cover - guards the parametrization
        raise AssertionError(kind)


# ----------------------------------------------------------------------
# Worksheet facts: preview, validate and approval refusal
# ----------------------------------------------------------------------


@pytest.mark.parametrize(('kind', 'fragment'), WORKSHEET_FACTS)
def test_preview_refuses_worksheet_fact(app, company_user, frozen_today, kind, fragment):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    _apply_worksheet_fact(app, company_id, employee_pk, kind)

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 400
    data = response.get_json()
    assert data['ok'] is False
    message = data['error']
    assert 'EMP-A' in message
    assert fragment in message.lower()
    assert 'monthly worksheet review' in message
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize(('kind', 'fragment'), WORKSHEET_FACTS)
def test_validate_refuses_worksheet_fact_saved_after_preview(app, company_user, frozen_today, kind, fragment):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    assert preview.status_code == 200
    token = preview.get_json()['preview_token']

    _apply_worksheet_fact(app, company_id, employee_pk, kind)

    validated = client.post('/payroll/api/validate', data={'preview_token': token})
    assert validated.status_code == 400
    data = validated.get_json()
    assert data['ok'] is False
    message = data['error']
    assert 'EMP-A' in message
    assert fragment in message.lower()
    assert 'monthly worksheet review' in message
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0
        assert PayrollRun.query.filter_by(company_id=company_id, status='review').count() == 0


@pytest.mark.parametrize(('kind', 'fragment'), WORKSHEET_FACTS)
def test_approval_refuses_worksheet_fact_saved_after_validate_and_unblocks_month(
    app, company_user, frozen_today, kind, fragment
):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    assert preview.status_code == 200
    validated = client.post('/payroll/api/validate', data={'preview_token': preview.get_json()['preview_token']})
    assert validated.status_code == 200
    run_id = validated.get_json()['run_id']

    _apply_worksheet_fact(app, company_id, employee_pk, kind)

    refused = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert refused.status_code == 409
    payload = refused.get_json()
    assert payload['ok'] is False
    assert payload.get('rejected') is True
    assert payload.get('worksheet_url') == '/payroll/spreadsheet'
    message = payload['message']
    assert 'EMP-A' in message
    assert fragment in message.lower()
    assert 'monthly worksheet review' in message

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'rejected'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0
        # A rejected run no longer blocks preparing the same month.
        from payroll_engine.services.payroll_workflow import check_duplicate_period

        assert check_duplicate_period(company_id, run.period) is None

    page = client.get(f'/payroll/{run_id}/confirm')
    html = page.get_data(as_text=True)
    assert 'id="approve-form"' not in html
    assert 'id="approval-rejected-banner"' in html
    assert 'id="approval-worksheet-link"' in html
    assert fragment in html.lower()


def test_zero_worksheet_values_do_not_refuse_preview_validate_or_approval(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    _save_worksheet_input(app, company_id, employee_pk, bonus='0', absence_days=0)
    _add_overtime(app, company_id, employee_pk, hours='0')

    client = _client(app, company_id, user_id)
    preview = client.get('/payroll/api/last-run')
    assert preview.status_code == 200
    token = preview.get_json()['preview_token']

    validated = client.post('/payroll/api/validate', data={'preview_token': token})
    assert validated.status_code == 200
    run_id = validated.get_json()['run_id']

    approved = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert approved.status_code == 200
    assert approved.get_json()['ok'] is True
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 1


# ----------------------------------------------------------------------
# Approval refused when reviewed figures no longer match the recalculation
# ----------------------------------------------------------------------


def test_approval_refuses_use_last_run_when_pay_item_added_after_validate(app, company_user, frozen_today):
    from payroll_engine.catalog import seed_company_catalog

    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    assert preview.status_code == 200
    validated = client.post('/payroll/api/validate', data={'preview_token': preview.get_json()['preview_token']})
    assert validated.status_code == 200
    run_id = validated.get_json()['run_id']

    with app.app_context():
        seed_company_catalog(company_id)
        transport = PayItemType.query.filter_by(company_id=company_id, key='transport').one()
        db.session.add(
            PayrollItemAssignment(
                company_id=company_id,
                employee_id=employee_pk,
                pay_item_type_id=transport.id,
                fixed_amount=Decimal('2000'),
                is_active=True,
            )
        )
        db.session.commit()

    refused = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert refused.status_code == 422
    payload = refused.get_json()
    assert payload['ok'] is False
    message = payload['message'].lower()
    assert 'does not match the reviewed amount' in message
    assert 'no changes were saved' in message
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'review'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0


def test_approval_refuses_use_last_run_when_loan_added_after_validate(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    assert preview.status_code == 200
    validated = client.post('/payroll/api/validate', data={'preview_token': preview.get_json()['preview_token']})
    assert validated.status_code == 200
    run_id = validated.get_json()['run_id']

    with app.app_context():
        db.session.add(
            EmployeeDeduction(
                company_id=company_id,
                employee_id=employee_pk,
                deduction_type='loan',
                label='Synthetic Staff Loan',
                amount_mode='fixed',
                amount=Decimal('500'),
                tracking_mode='declining',
                total_to_recover=Decimal('6000'),
                remaining_balance=Decimal('6000'),
                start_date=date(2026, 12, 1),
                is_active=True,
            )
        )
        db.session.commit()

    refused = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert refused.status_code == 422
    payload = refused.get_json()
    assert payload['ok'] is False
    message = payload['message'].lower()
    assert 'does not match the reviewed amount' in message
    assert 'net' in message
    assert 'no changes were saved' in message
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'review'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0
        loan = EmployeeDeduction.query.filter_by(company_id=company_id, employee_id=employee_pk).one()
        assert loan.remaining_balance == Decimal('6000')


# ----------------------------------------------------------------------
# Issue #201 late-leave approval guard still works with Use Last rows
# ----------------------------------------------------------------------


def test_use_last_approval_still_refuses_late_sick_leave(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    assert preview.status_code == 200
    validated = client.post('/payroll/api/validate', data={'preview_token': preview.get_json()['preview_token']})
    assert validated.status_code == 200
    run_id = validated.get_json()['run_id']

    with app.app_context():
        db.session.add(
            Leave(
                company_id=company_id,
                employee_id=employee_pk,
                leave_type='sick',
                start_date=date(2026, 12, 10),
                end_date=date(2026, 12, 12),
                days_requested=3,
                status='approved',
                approved_by=user_id,
                approved_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        db.session.commit()

    refused = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert refused.status_code == 409
    payload = refused.get_json()
    assert payload.get('rejected') is True
    assert payload.get('worksheet_url') == '/payroll/spreadsheet'
    assert 'approved sick leave' in payload['message']
    assert 'EMP-A' in payload['message']
    assert 'monthly worksheet review' in payload['message']
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'rejected'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0
        assert PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 1
