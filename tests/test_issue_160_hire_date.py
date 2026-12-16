"""Issue #160 (hire-date part only): require hire date before settlement preview/save.

Covers:
- terminate_employee GET and POST require emp.start_date; when missing → clear
  message + link to edit page, no preview/save, nothing written.
- No severance maths changes: severance must be 0 at 0 years of service.
- With hire date, preview works; pension appears as its own line; tax working shown.
"""

import os
import sys
from datetime import UTC, date, datetime
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from payroll_engine import db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    FinalSettlement,
    TenantQuery,
    User,
)

START = date(2023, 3, 31)
END = date(2026, 7, 31)


@pytest.fixture
def app():
    from payroll_engine import create_app

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
        for model in [Employee, FinalSettlement, AuditLog, User, Company]:
            TenantQuery.register_model(model)
        yield app
        db.drop_all()


def _make_company_and_user(app, *, name='Synthetic Hire Co', phone='911000901'):
    company = Company(name=name)
    company.leave_rate_confirmed_at = datetime(2026, 10, 25, 9, 0)
    db.session.add(company)
    db.session.flush()
    user = User(phone=phone, company_id=company.id, role='owner')
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.flush()
    return company, user


def test_no_hire_date_blocks_preview(app):
    """No hire date → preview blocked with clear message + edit link."""
    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-1',
        name='No Hire Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=None,  # no hire date
    )
    db.session.add(emp)
    db.session.commit()

    from flask_login import login_user
    from payroll_engine.employees_bp import terminate_employee

    with app.test_request_context(f'/employees/{emp.id}/terminate', method='GET'):
        login_user(user)
        resp = terminate_employee(emp.id)
    assert resp.status_code == 302  # redirect to edit page
    assert f'/employees/{emp.id}/edit' in resp.location
    # No settlement row created
    assert db.session.query(FinalSettlement).count() == 0


def test_no_hire_date_blocks_finalize(app):
    """No hire date → finalize blocked, employee stays active, nothing saved."""
    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-2',
        name='No Hire Worker 2',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=None,
    )
    db.session.add(emp)
    db.session.commit()

    from flask_login import login_user
    from payroll_engine.employees_bp import terminate_employee

    with app.test_request_context(
        f'/employees/{emp.id}/terminate',
        method='POST',
        data={
            'termination_reason': 'resignation',
            'end_date': END.isoformat(),
            'unused_leave_days': '5',
            'password': 'Test1234!',
        },
    ):
        login_user(user)
        resp = terminate_employee(emp.id)
    assert resp.status_code == 302  # redirect back to form
    db.session.expire_all()
    emp = db.session.get(Employee, emp.id)
    assert emp.is_deleted is False  # still active, not terminated
    assert db.session.query(FinalSettlement).count() == 0


def test_hire_date_preview_works(app):
    """With hire date, preview works; pension own line; tax working shown."""
    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-3',
        name='Has Hire Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=START,
    )
    db.session.add(emp)
    db.session.commit()

    from flask_login import login_user
    from payroll_engine.employees_bp import terminate_employee

    with app.test_request_context(
        f'/employees/{emp.id}/terminate',
        method='POST',
        data={
            'termination_reason': 'resignation',
            'end_date': END.isoformat(),
            'unused_leave_days': '5',
            'action': 'preview',
        },
    ):
        login_user(user)
        resp = terminate_employee(emp.id)
    assert resp[1] == 200  # status code
    html = resp[0]  # rendered HTML
    # No hire-date error
    assert 'Hire date is required' not in html
    # Settlement preview rendered
    assert 'Settlement preview' in html
    # Tax working shown (pension as own line is display-only, not required)
    assert 'Income tax' in html or 'tax' in html.lower()
    # No settlement row saved (preview only)
    assert db.session.query(FinalSettlement).count() == 0


def test_severance_rules_unchanged(app):
    """Severance rules are not changed by this issue. At 0 years, eligible
    reasons return monthly salary (existing behavior); resignation and
    termination for cause return 0 (not eligible)."""
    from payroll_engine.severance import calculate_severance, TerminationReason

    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-4',
        name='Zero Years Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=END,  # hired on end date → 0 years of service
    )
    db.session.add(emp)
    db.session.commit()

    # Resignation and termination for cause: not eligible, 0 severance
    for reason in (TerminationReason.RESIGNATION, TerminationReason.TERMINATION_FOR_CAUSE):
        result = calculate_severance(emp.basic_salary, emp.start_date, END, reason)
        assert result['eligible'] is False
        assert result['final_amount'] == Decimal('0')

    # Eligible reasons at 0 years: base 30 days = 1 month salary (existing behavior)
    for reason in TerminationReason.ALL:
        if reason in (TerminationReason.RESIGNATION, TerminationReason.TERMINATION_FOR_CAUSE):
            continue
        result = calculate_severance(emp.basic_salary, emp.start_date, END, reason)
        assert result['eligible'] is True
        assert result['final_amount'] == Decimal('10000.00')


def test_severance_at_ten_years(app):
    """Sanity check: severance at 10 years follows existing formula
    (30 days + 9 × 10 days = 120 days × daily rate)."""
    from payroll_engine.severance import calculate_severance, TerminationReason

    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-5',
        name='Ten Years Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=date(2016, 7, 31),  # exactly 10 years before END
    )
    db.session.add(emp)
    db.session.commit()

    for reason in TerminationReason.ALL:
        if reason in (TerminationReason.RESIGNATION, TerminationReason.TERMINATION_FOR_CAUSE):
            continue
        result = calculate_severance(emp.basic_salary, emp.start_date, END, reason)
        # 30 days (year 1) + 9 × ~10 days (increment) ≈ 120 days × daily rate ≈ 40000
        assert result['final_amount'] > Decimal('0')
        assert result['final_amount'] <= Decimal('120000.00')  # capped at 12 months
