"""Regression tests for /reports/export/leave-balances.

LeaveBalance has no `balance` attribute; remaining days come from the
`remaining` property (entitled + carried_forward - taken). The export used
`str(b.balance)` and raised AttributeError (HTTP 500) for any employee with
a leave balance row. Text cells are also passed through
prevent_csv_injection so names/leave types cannot become spreadsheet formulas.
"""

import csv
import io
import os
import sys
from datetime import date
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from payroll_engine import db
from payroll_engine.models import Company, Employee, LeaveBalance, TenantQuery, User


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
        for model in [Employee, User, Company, LeaveBalance]:
            TenantQuery.register_model(model)
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def leave_data(app):
    company = Company(name='Leave Export Co')
    db.session.add(company)
    db.session.flush()
    owner = User(phone='0911222001', company_id=company.id, role='owner')
    owner.set_password('Test1234!')
    db.session.add(owner)
    db.session.flush()

    bad_emp = Employee(
        company_id=company.id,
        employee_id='=EMP001',
        name='=Evil Name',
        basic_salary=Decimal('10000.00'),
        start_date=date(2025, 1, 1),
    )
    safe_emp = Employee(
        company_id=company.id,
        employee_id='EMP002',
        name='Safe Person',
        basic_salary=Decimal('12000.00'),
        start_date=date(2025, 1, 1),
    )
    db.session.add_all([bad_emp, safe_emp])
    db.session.flush()
    db.session.add(
        LeaveBalance(
            company_id=company.id,
            employee_id=bad_emp.id,
            leave_type='=annual',
            year=2026,
            entitled=14,
            taken=2,
            carried_forward=3,
        )
    )
    db.session.commit()
    return {'owner_id': owner.id, 'company_id': company.id}


def _rows(response):
    return list(csv.reader(io.StringIO(response.data.decode('utf-8'), newline='')))


def _get(app, leave_data):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(leave_data['owner_id'])
        sess['_fresh'] = True
    return client.get('/reports/export/leave-balances')


def test_leave_balances_export_uses_remaining_days(app, leave_data):
    response = _get(app, leave_data)

    assert response.status_code == 200
    rows = _rows(response)
    assert rows[0] == ['Employee ID', 'Name', 'Leave Type', 'Balance (days)']
    assert rows[1:] == [
        ['\t=EMP001', '\t=Evil Name', '\t=annual', '15'],
        ['EMP002', 'Safe Person', 'N/A', '0'],
    ]


def test_leave_balances_export_never_negative(app, leave_data):
    with app.app_context():
        balance = LeaveBalance.query.filter_by(company_id=leave_data['company_id'], leave_type='=annual').one()
        balance.taken = 30
        db.session.commit()

    response = _get(app, leave_data)

    assert response.status_code == 200
    rows = _rows(response)
    assert rows[1] == ['\t=EMP001', '\t=Evil Name', '\t=annual', '0']
