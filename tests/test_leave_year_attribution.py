"""Regression tests: leave taken in year X is booked to year X, not to the
calendar year in which the request is filed or approved.

Bug: approving a leave taken in August 2026 while the clock is already in
January 2027 booked the days to the 2027 LeaveBalance. The 2026 balance then
read as fully unused, so a final settlement keyed on the termination year
(``settlement_service.recorded_unused_leave_days``) showed leave owed that had
already been taken — paying the same days twice.

The balance year for a leave is always ``leave.start_date.year``, the same
convention ``leave_service.get_leave_taken`` uses.
"""

import os
import sys
from datetime import date
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')

import pytest

from payroll_engine import db
from payroll_engine.leave import LeaveType
from payroll_engine.models import Company, Employee, Leave, LeaveBalance, User
from payroll_engine.services.leave_service import approve_leave, get_leave_balance, request_leave
from payroll_engine.services.settlement_service import recorded_unused_leave_days, resolve_unused_leave_days

# The leave was taken in a year that is NOT the year the code runs in, so the
# bug reproduces regardless of the wall-clock date the suite runs on.
PRIOR_YEAR = date.today().year - 1
LEAVE_START = date(PRIOR_YEAR, 8, 1)
LEAVE_END = date(PRIOR_YEAR, 8, 5)  # 5 days


@pytest.fixture
def app():
    from payroll_engine import create_app

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def ctx(app):
    with app.app_context():
        yield


def _seed():
    company = Company(name='Leave Year Co')
    db.session.add(company)
    db.session.flush()

    user = User(email='owner@leaveyear.test', role='owner', company_id=company.id)
    user.set_password('TestPass1!')
    db.session.add(user)
    db.session.flush()

    emp = Employee(
        employee_id='EMP-YR-1',
        name='Synthetic Worker',
        basic_salary=10000,
        allowances=2000,
        company_id=company.id,
        start_date=date(PRIOR_YEAR - 2, 1, 1),
    )
    db.session.add(emp)
    db.session.flush()

    # Annual balance for the PRIOR year only; no row exists for today's year.
    balance = LeaveBalance(
        company_id=company.id,
        employee_id=emp.id,
        leave_type=LeaveType.ANNUAL,
        year=PRIOR_YEAR,
        entitled=16,
        taken=0,
        last_accrual_date=date(PRIOR_YEAR, 1, 1),
    )
    db.session.add(balance)
    db.session.commit()
    return company, user, emp


def _pending_leave(company, emp, start=LEAVE_START, end=LEAVE_END):
    leave = Leave(
        company_id=company.id,
        employee_id=emp.id,
        leave_type=LeaveType.ANNUAL,
        start_date=start,
        end_date=end,
        days_requested=(end - start).days + 1,
        reason='Family visit',
        status='pending',
    )
    db.session.add(leave)
    db.session.commit()
    return leave


def _login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def _annual_balance(company, emp, year):
    return LeaveBalance.query.filter_by(
        company_id=company.id, employee_id=emp.id, leave_type=LeaveType.ANNUAL, year=year
    ).first()


def test_service_approval_books_to_leave_year_not_current_year(ctx):
    """Service-level approval must update the balance of leave.start_date.year."""
    company, user, emp = _seed()
    leave = _pending_leave(company, emp)

    result = approve_leave(leave, approved_by=user.id, db_session=db.session)
    db.session.commit()
    assert result['success'], result['message']

    prior = _annual_balance(company, emp, PRIOR_YEAR)
    assert prior is not None
    assert prior.taken == 5, f'leave taken in {PRIOR_YEAR} must be booked to {PRIOR_YEAR}, got taken={prior.taken}'

    current = _annual_balance(company, emp, date.today().year)
    assert current is None or current.taken == 0, 'approval must not touch the current-year balance'


def test_route_approval_books_to_leave_year_not_current_year(app, ctx):
    """POST /leave/<id>/approve must credit the year the leave was taken in."""
    company, user, emp = _seed()
    leave = _pending_leave(company, emp)

    client = app.test_client()
    _login(client, user)
    resp = client.post(f'/leave/{leave.id}/approve')
    assert resp.status_code in (200, 302), resp.status_code

    db.session.expire_all()
    prior = _annual_balance(company, emp, PRIOR_YEAR)
    assert prior.taken == 5, f'route approval booked to wrong year: prior taken={prior.taken}'

    current = _annual_balance(company, emp, date.today().year)
    assert current is None or current.taken == 0, 'route approval must not touch the current-year balance'


def test_settlement_leave_owed_reflects_prior_year_leave_after_late_approval(ctx):
    """A settlement ending in the leave year must not pay out leave already taken."""
    company, user, emp = _seed()
    leave = _pending_leave(company, emp)
    approve_leave(leave, approved_by=user.id, db_session=db.session)
    db.session.commit()

    # 5 of 16 days were taken in PRIOR_YEAR -> 11 unused days remain.
    recorded = recorded_unused_leave_days(emp, date(PRIOR_YEAR, 12, 31), company.id, db.session)
    assert recorded == Decimal('11'), f'settlement saw {recorded} unused days, expected 11'

    resolved = resolve_unused_leave_days(emp, date(PRIOR_YEAR, 12, 31), company.id, db.session)
    assert resolved['source'] == 'leave_record'
    assert resolved['days'] == Decimal('11')


def test_service_request_checks_balance_of_the_leave_year(ctx):
    """Request validation must read the balance of the year the leave is in."""
    company, _user, emp = _seed()

    # Leave almost all of the prior year's entitlement (14 of 16 days).
    first = request_leave(
        employee=emp,
        company_id=company.id,
        leave_type=LeaveType.ANNUAL,
        start_date=date(PRIOR_YEAR, 3, 1),
        end_date=date(PRIOR_YEAR, 3, 14),
        reason='Long break',
        db_session=db.session,
    )
    assert first['success'], first['errors']
    approve_leave(first['leave'], approved_by=1, db_session=db.session)
    db.session.commit()

    # Only 2 days remain in PRIOR_YEAR; a 5-day request must be refused even
    # though the current-year balance (if accrued) looks untouched.
    second = request_leave(
        employee=emp,
        company_id=company.id,
        leave_type=LeaveType.ANNUAL,
        start_date=LEAVE_START,
        end_date=LEAVE_END,
        reason='More time off',
        db_session=db.session,
    )
    assert not second['success'], 'a request exceeding the leave year balance must be rejected'

    balance = get_leave_balance(emp, company.id, LeaveType.ANNUAL, PRIOR_YEAR, db.session)
    assert balance['taken'] == 14
    assert balance['remaining'] == 2
