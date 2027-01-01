"""Employee self-service pages must scope the employee lookup to the user's company.

`Employee.query` is tenant-scoped: a query without a company_id filter raises
RuntimeError (500), and a lookup that ignores company_id could pick up an
employee row linked to the same user id in another company. The YTD page and
both tax-certificate routes therefore filter by current_user.company_id.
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
from payroll_engine.models import Company, Employee, TenantQuery, User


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
        for model in [Employee, User, Company]:
            TenantQuery.register_model(model)
        yield app
        db.session.remove()
        db.drop_all()


def _company(name):
    company = Company(name=name)
    db.session.add(company)
    db.session.flush()
    return company


def _employee_user(company, phone, *, linked_company=None, employee_name='Portal Worker'):
    user = User(phone=phone, company_id=company.id, role='employee')
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.flush()
    employee = Employee(
        company_id=(linked_company or company).id,
        employee_id=f'EMP-{phone}',
        name=employee_name,
        basic_salary=Decimal('10000.00'),
        start_date=date(2024, 1, 1),
        user_id=user.id,
    )
    db.session.add(employee)
    db.session.commit()
    return user, employee


def _client_for(app, user):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


SELF_SERVICE_URLS = ['/portal/ytd', '/portal/tax-certificate', '/portal/tax-certificate/download']


@pytest.mark.parametrize('url', SELF_SERVICE_URLS)
def test_self_service_page_finds_employee_in_own_company(app, url):
    company = _company('Own Company')
    user, employee = _employee_user(company, '0911000001', employee_name='Own Company Worker')

    response = _client_for(app, user).get(url)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'Own Company Worker' in body or employee.employee_id in body


@pytest.mark.parametrize('url', SELF_SERVICE_URLS)
def test_self_service_page_ignores_employee_linked_in_another_company(app, url):
    other_company = _company('Other Company')
    home_company = _company('Home Company')
    user, _other_employee = _employee_user(
        home_company,
        '0911000002',
        linked_company=other_company,
        employee_name='Other Company Worker',
    )

    response = _client_for(app, user).get(url)

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/dashboard')
    assert 'Other Company Worker' not in response.get_data(as_text=True)


def test_tax_certificate_download_guards_text_cells(app):
    from payroll_engine.models import PayrollRun, Payslip

    company = _company('=EvilCo')
    user, _employee = _employee_user(company, '0911000003', employee_name='=Evil Name')
    run = PayrollRun(
        company_id=company.id,
        reference='=CERT-RUN',
        period='=2026-10',
        run_date=date(2026, 10, 1),
        status='completed',
    )
    db.session.add(run)
    db.session.flush()
    db.session.add(
        Payslip(
            payroll_run_id=run.id,
            company_id=company.id,
            employee_id=_employee.id,
            gross_salary=Decimal('5000.00'),
            tax=Decimal('0.00'),
            employee_pension=Decimal('350.00'),
            employer_pension=Decimal('550.00'),
            net_pay=Decimal('4650.00'),
            taxable_income=Decimal('4650.00'),
        )
    )
    db.session.commit()

    response = _client_for(app, user).get('/portal/tax-certificate/download?year=2026')

    assert response.status_code == 200
    rows = list(csv.reader(io.StringIO(response.get_data(as_text=True), newline='')))
    assert rows[0] == ['Tax Certificate']
    assert rows[1] == ['Company: =EvilCo']
    assert rows[2] == ['Employee: =Evil Name']
    assert rows[3] == ['Employee ID: EMP-0911000003']
    assert rows[5] == ['Tax Year: 2026']
    period_row = next(row for row in rows if len(row) == 5 and row[0].startswith('\t'))
    assert period_row == ['\t=2026-10', '5000.00', '0.00', '350.00', '4650.00']
