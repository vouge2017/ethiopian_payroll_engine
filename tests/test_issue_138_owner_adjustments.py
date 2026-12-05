"""Issue #138: self-registered owners need an effective membership for corrections.

Page access falls back to the legacy ``User.role`` for the user's default
company, but the correction checks used to require a ``UserCompany`` row.
These tests use the real onboarding path and then remove the row to model an
owner registered before the row was created.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')

from datetime import date, datetime

import pytest
from helpers import register_company, seed_synthetic_payroll_rule

from payroll_engine import create_app, db
from payroll_engine.models import (
    Employee,
    PayrollCorrection,
    PayrollRun,
    Payslip,
    User,
    UserCompany,
)
from payroll_engine.services.correction_context import freeze_context

PASSWORD = 'SecurePass123!'
PERIOD_DATE = date(2026, 9, 1)
CALCULATION_DATE = date(2026, 9, 30)
EFFECTIVE_DATE = '2026-09-15'


@pytest.fixture
def app():
    app = create_app()
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        seed_synthetic_payroll_rule()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def _register_owner(client, phone, company_name):
    register_company(
        client,
        {
            'phone': phone,
            'password': PASSWORD,
            'password2': PASSWORD,
            'company_name': company_name,
        },
    )


def _login(client, phone):
    response = client.post(
        '/auth/login',
        data={'login_id': phone, 'password': PASSWORD},
        follow_redirects=True,
    )
    assert response.status_code == 200


def _completed_run(company_id, owner_id, employee_code='EMP138'):
    employee = Employee(
        company_id=company_id,
        employee_id=employee_code,
        name='Adjustment Worker',
        basic_salary=10000,
        allowances=0,
        bank_or_telebirr='cbe:1000123456789',
        tin='1234567890',
    )
    db.session.add(employee)
    db.session.flush()

    run = PayrollRun(
        company_id=company_id,
        run_date=PERIOD_DATE,
        period='2026-09',
        status='completed',
        approved_by=owner_id,
        approved_at=datetime(2026, 9, 28),
        disbursement_status='pending',
    )
    db.session.add(run)
    db.session.flush()

    payslip = Payslip(
        company_id=company_id,
        payroll_run_id=run.id,
        employee_id=employee.id,
        gross_salary=10000,
        tax=1475,
        employee_pension=700,
        employer_pension=1100,
        net_pay=7825,
        taxable_income=9300,
        payslip_type='regular',
        calculation_context=freeze_context(
            CALCULATION_DATE,
            employee_id=employee.employee_id,
            name=employee.name,
            bank=employee.bank_or_telebirr,
            tin=employee.tin,
        ),
    )
    db.session.add(payslip)
    db.session.commit()
    return run.id, employee.id


def _correction_form(employee_id, reference='OT-138'):
    return {
        'employee_id': str(employee_id),
        'amount': '2000',
        'reason': 'Approved overtime correction',
        'source': 'approved_overtime',
        'source_reference': reference,
        'effective_date': EFFECTIVE_DATE,
    }


def test_normal_registration_creates_owner_membership(app, client):
    """Completing the normal profile step creates the owner's membership row."""
    _register_owner(client, '0911222301', 'Registration Membership Co')

    with app.app_context():
        user = User.query.filter_by(phone='911222301').one()
        memberships = UserCompany.query.filter_by(user_id=user.id).all()
        assert len(memberships) == 1
        assert memberships[0].company_id == user.company_id
        assert memberships[0].role == 'owner'


def test_google_registration_creates_owner_membership(app, client):
    """The Google registration path creates the same owner membership row."""
    with client.session_transaction() as session:
        session['google_email'] = 'google-owner@example.invalid'
        session['google_name'] = 'Google Owner'

    response = client.post(
        '/auth/google/register',
        data={'phone': '911222310', 'company_name': 'Google Membership Co'},
    )
    assert response.status_code == 302

    with app.app_context():
        user = User.query.filter_by(email='google-owner@example.invalid').one()
        memberships = UserCompany.query.filter_by(user_id=user.id).all()
        assert len(memberships) == 1
        assert memberships[0].company_id == user.company_id
        assert memberships[0].role == 'owner'


def test_legacy_owner_can_view_create_and_approve(app, client):
    """An owner without a row keeps the legacy-default-company access."""
    _register_owner(client, '0911222302', 'Legacy Owner Co')

    with app.app_context():
        user = User.query.filter_by(phone='911222302').one()
        company_id, user_id = user.company_id, user.id
        UserCompany.query.filter_by(user_id=user_id, company_id=company_id).delete()
        db.session.commit()
        assert UserCompany.query.filter_by(user_id=user_id, company_id=company_id).count() == 0
        run_id, employee_id = _completed_run(company_id, user_id)

    _login(client, '0911222302')

    for _ in range(3):
        response = client.get(f'/payroll/{run_id}/adjustments')
        assert response.status_code == 200
        assert b'Adjustment Worker' in response.data

    with app.app_context():
        assert UserCompany.query.filter_by(user_id=user_id, company_id=company_id).count() == 1

    response = client.post(
        f'/payroll/{run_id}/adjustment',
        data=_correction_form(employee_id),
        follow_redirects=True,
    )
    assert response.status_code == 200

    with app.app_context():
        correction = PayrollCorrection.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        assert correction.status == 'draft'
        correction_id = correction.id

    response = client.post(
        f'/payroll/{run_id}/corrections/{correction_id}/approve',
        follow_redirects=True,
    )
    assert response.status_code == 200

    with app.app_context():
        correction = PayrollCorrection.query.filter_by(company_id=company_id, id=correction_id).one()
        assert correction.status == 'approved'
        assert correction.approved_payslip_id is not None
        assert UserCompany.query.filter_by(user_id=user_id, company_id=company_id).count() == 1


def test_accountant_can_create_but_not_approve(app, client):
    """Accountants create drafts; only an owner may decide them."""
    _register_owner(client, '0911222303', 'Accountant Correction Co')

    with app.app_context():
        owner = User.query.filter_by(phone='911222303').one()
        company_id = owner.company_id
        accountant = User(phone='911222304', company_id=company_id, role='accountant')
        accountant.set_password(PASSWORD)
        db.session.add(accountant)
        db.session.flush()
        db.session.add(UserCompany(user_id=accountant.id, company_id=company_id, role='accountant'))
        db.session.commit()
        run_id, employee_id = _completed_run(company_id, owner.id)
        accountant_id = accountant.id

    _login(client, '0911222304')

    assert client.get(f'/payroll/{run_id}/adjustments').status_code == 200
    response = client.post(
        f'/payroll/{run_id}/adjustment',
        data=_correction_form(employee_id),
        follow_redirects=True,
    )
    assert response.status_code == 200

    with app.app_context():
        correction = PayrollCorrection.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        assert correction.status == 'draft'
        assert correction.created_by == accountant_id
        correction_id = correction.id

    response = client.post(f'/payroll/{run_id}/corrections/{correction_id}/approve')
    assert response.status_code == 403

    with app.app_context():
        assert PayrollCorrection.query.filter_by(id=correction_id, company_id=company_id).one().status == 'draft'


def test_employee_is_refused(app, client):
    """Employee membership never opens corrections."""
    _register_owner(client, '0911222305', 'Employee Correction Co')

    with app.app_context():
        owner = User.query.filter_by(phone='911222305').one()
        company_id = owner.company_id
        employee_user = User(phone='911222306', company_id=company_id, role='employee')
        employee_user.set_password(PASSWORD)
        db.session.add(employee_user)
        db.session.flush()
        db.session.add(UserCompany(user_id=employee_user.id, company_id=company_id, role='employee'))
        db.session.commit()
        run_id, employee_id = _completed_run(company_id, owner.id)

    _login(client, '0911222306')

    assert client.get(f'/payroll/{run_id}/adjustments').status_code == 403
    assert client.post(f'/payroll/{run_id}/adjustment', data=_correction_form(employee_id)).status_code == 403


def test_owner_of_another_company_gets_no_access(app, client):
    """A company-A owner gets 404 on B's run and 403 on a stale B session."""
    _register_owner(client, '0911222307', 'Company A Corrections')
    _register_owner(client, '0911222308', 'Company B Corrections')

    with app.app_context():
        owner_a = User.query.filter_by(phone='911222307').one()
        owner_b = User.query.filter_by(phone='911222308').one()
        company_a, company_b = owner_a.company_id, owner_b.company_id
        run_b, _employee_b = _completed_run(company_b, owner_b.id, employee_code='EMP-B-138')
        owner_a_id = owner_a.id

    _login(client, '0911222307')

    # Without a membership row on main the page check stops first (403);
    # with the row the tenant-scoped run lookup stops it (404). Both deny.
    assert client.get(f'/payroll/{run_b}/adjustments').status_code in (403, 404)

    with client.session_transaction() as session:
        session['active_company_id'] = company_b

    assert client.get(f'/payroll/{run_b}/adjustments').status_code == 403

    with app.app_context():
        assert UserCompany.query.filter_by(user_id=owner_a_id, company_id=company_b).count() == 0
        assert UserCompany.query.filter_by(user_id=owner_a_id, company_id=company_a).count() == 1


def test_removed_member_is_refused_and_not_recreated(app, client):
    """Removal clears the default company, so no legacy fallback recreates access."""
    _register_owner(client, '0911222309', 'Removed Member Co')

    with app.app_context():
        user = User.query.filter_by(phone='911222309').one()
        company_id, user_id = user.company_id, user.id
        run_id, employee_id = _completed_run(company_id, user_id)
        user.company_id = None
        UserCompany.query.filter_by(user_id=user_id, company_id=company_id).delete()
        db.session.commit()

    _login(client, '0911222309')

    with client.session_transaction() as session:
        session['active_company_id'] = company_id

    assert client.get(f'/payroll/{run_id}/adjustments').status_code == 403
    assert client.post(f'/payroll/{run_id}/adjustment', data=_correction_form(employee_id)).status_code == 403

    with app.app_context():
        assert UserCompany.query.filter_by(user_id=user_id, company_id=company_id).count() == 0
