"""Issue #109: the Free-plan employee cap must hold on every creation path.

Four paths could create employees: the Add Employee form, ``POST
/api/v1/employees``, the Quick Start wizard import and the spreadsheet-payroll
auto-create. Each must refuse when the Free plan is full, allow one more when
one slot remains, and follow the single ``FREE_PLAN_MAX_EMPLOYEES`` setting.
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from helpers import salary_change_credentials, seed_synthetic_payroll_rule

from payroll_engine import billing, create_app, db
from payroll_engine.billing import FREE_PLAN_MAX_EMPLOYEES
from payroll_engine.models import Company, Employee, PayrollDraft, PayrollRun, User

PASSWORD = 'Test1234!'


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        seed_synthetic_payroll_rule()
        yield app
        db.drop_all()


def _company(plan_code='free'):
    company = Company(name=f'Cap {plan_code}', plan_code=plan_code)
    db.session.add(company)
    db.session.commit()
    return company


def _owner(company_id):
    owner = User(phone='0911000001', company_id=company_id, role='owner')
    owner.set_password(PASSWORD)
    db.session.add(owner)
    db.session.commit()
    return owner


def _add_employees(company, count):
    for i in range(count):
        db.session.add(
            Employee(
                company_id=company.id,
                name=f'Existing {i}',
                employee_id=f'EMP{i:03d}',
                basic_salary=1000,
            )
        )
    db.session.commit()


def _login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
        sess['active_company_id'] = user.company_id


def _post_form(client, employee_id):
    return client.post(
        '/employees/add',
        data={
            'employee_id': employee_id,
            'name': 'Form Hire',
            'basic_salary': '5000',
            'salary_reason': 'new_hire',
        },
        follow_redirects=False,
    )


def _post_api(client, employee_id):
    return client.post(
        '/api/v1/employees',
        json={
            'employee_id': employee_id,
            'name': 'API Hire',
            'basic_salary': 5000,
            'salary_reason': 'new_hire',
        },
    )


def _post_quick_import(client, rows):
    return client.post(
        '/quick-start/import',
        json={**salary_change_credentials(PASSWORD), 'employees': rows},
        headers={'Content-Type': 'application/json'},
    )


def _payroll_draft(company_id, employee_id):
    run = PayrollRun(company_id=company_id, run_date=date.today(), status='draft')
    run.generate_period()
    db.session.add(run)
    db.session.flush()
    db.session.add(
        PayrollDraft(
            payroll_run_id=run.id,
            company_id=company_id,
            employee_data=[
                {
                    'id': employee_id,
                    'name': 'Payroll Hire',
                    'basic': 8000,
                    'allowances': 1500,
                    'gross': 9500,
                    'taxable': 8800,
                    'tax': 1350,
                    'pension_employee': 700,
                    'pension_employer': 1100,
                    'net': 7450,
                    'bank': 'cbe:1000123456789',
                }
            ],
        )
    )
    db.session.commit()
    return run


def _process_payroll(run, company, owner):
    from payroll_engine.services.payroll_service import process_payroll

    return process_payroll(
        run,
        company.id,
        owner.id,
        'owner@example.test',
        '127.0.0.1',
        salary_credentials=salary_change_credentials(PASSWORD),
    )


# ---------------------------------------------------------------------------
# At the cap: all four paths refuse
# ---------------------------------------------------------------------------


def test_free_company_at_cap_cannot_add_via_form(app):
    client = app.test_client()
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_form(client, 'FORM-NEW')
    assert response.status_code == 400
    assert f'Free plan limit reached: {FREE_PLAN_MAX_EMPLOYEES} of {FREE_PLAN_MAX_EMPLOYEES} employees.' in (
        response.get_data(as_text=True)
    )
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES


def test_free_company_at_cap_cannot_add_via_single_create_api(app):
    client = app.test_client()
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_api(client, 'API-NEW')
    assert response.status_code == 402
    assert (
        f'Free plan limit reached: {FREE_PLAN_MAX_EMPLOYEES} of {FREE_PLAN_MAX_EMPLOYEES} employees.'
        in (response.get_json()['error'])
    )
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES


def test_free_company_at_cap_cannot_add_via_quick_import(app):
    client = app.test_client()
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_quick_import(client, [{'name': 'Quick Hire', 'salary': 5000}])
    assert response.status_code == 402
    body = response.get_json()
    assert body['imported'] == 0
    assert (
        f'Free plan limit reached: {FREE_PLAN_MAX_EMPLOYEES} of {FREE_PLAN_MAX_EMPLOYEES} employees.' in body['message']
    )
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES


def test_free_company_at_cap_cannot_add_via_payroll_auto_create(app):
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES)
    owner = _owner(company.id)
    run = _payroll_draft(company.id, 'PAYROLL-NEW')

    result = _process_payroll(run, company, owner)
    assert result.success is False
    assert (
        f'Free plan limit reached: {FREE_PLAN_MAX_EMPLOYEES} of {FREE_PLAN_MAX_EMPLOYEES} employees.' in result.message
    )
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES
    assert db.session.get(PayrollRun, run.id).status != 'completed'


# ---------------------------------------------------------------------------
# One slot left: all four paths allow exactly one
# ---------------------------------------------------------------------------


def test_free_company_with_one_slot_adds_via_form(app):
    client = app.test_client()
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES - 1)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_form(client, 'FORM-NEW')
    assert response.status_code == 302
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES


def test_free_company_with_one_slot_adds_via_single_create_api(app):
    client = app.test_client()
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES - 1)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_api(client, 'API-NEW')
    assert response.status_code == 201
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES


def test_free_company_with_one_slot_adds_via_quick_import(app):
    client = app.test_client()
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES - 1)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_quick_import(client, [{'name': 'Quick Hire', 'salary': 5000}])
    assert response.status_code == 200
    assert response.get_json()['imported'] == 1
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES


def test_free_company_with_one_slot_adds_via_payroll_auto_create(app):
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES - 1)
    owner = _owner(company.id)
    run = _payroll_draft(company.id, 'PAYROLL-NEW')

    result = _process_payroll(run, company, owner)
    assert result.success is True, result.message
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES


# ---------------------------------------------------------------------------
# A batch crossing the boundary is refused whole, never truncated
# ---------------------------------------------------------------------------


def test_quick_import_batch_crossing_cap_is_refused_whole(app):
    client = app.test_client()
    company = _company()
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES - 1)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_quick_import(
        client,
        [
            {'name': 'Batch One', 'salary': 5000},
            {'name': 'Batch Two', 'salary': 6000},
        ],
    )
    assert response.status_code == 402
    body = response.get_json()
    assert body['imported'] == 0
    assert body['total_basic_salary'] == '0.00'
    assert f'{FREE_PLAN_MAX_EMPLOYEES - 1} of {FREE_PLAN_MAX_EMPLOYEES} employees' in body['message']
    assert 'adds 2 employee(s)' in body['message']
    assert 'only 1 slot(s) remain' in body['message']
    assert 'Nothing was imported.' in body['message']

    names = {e.name for e in Employee.query.filter_by(company_id=company.id).all()}
    assert 'Batch One' not in names
    assert 'Batch Two' not in names
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES - 1


# ---------------------------------------------------------------------------
# Paid plans keep their existing caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(('plan_code', 'cap'), [('standard', 25), ('pro', 100)])
def test_paid_plans_keep_their_caps(app, plan_code, cap):
    company = _company(plan_code)
    assert billing.get_plan(company)['max_employees'] == cap


@pytest.mark.parametrize('plan_code', ['standard', 'pro'])
def test_paid_plan_can_still_add_at_free_cap(app, plan_code):
    client = app.test_client()
    company = _company(plan_code)
    _add_employees(company, FREE_PLAN_MAX_EMPLOYEES)
    owner = _owner(company.id)
    _login(client, owner)

    response = _post_api(client, 'PAID-NEW')
    assert response.status_code == 201
    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == FREE_PLAN_MAX_EMPLOYEES + 1


# ---------------------------------------------------------------------------
# One named setting controls every path
# ---------------------------------------------------------------------------


def test_every_path_follows_the_named_free_plan_setting(app, monkeypatch):
    monkeypatch.setattr(billing, 'FREE_PLAN_MAX_EMPLOYEES', 2)

    client = app.test_client()
    company = _company()
    _add_employees(company, 2)
    owner = _owner(company.id)
    _login(client, owner)

    assert billing.get_plan(company)['max_employees'] == 2
    assert billing.employee_cap_status(company)['max'] == 2

    form = _post_form(client, 'FORM-NEW')
    assert form.status_code == 400
    assert 'Free plan limit reached: 2 of 2 employees.' in form.get_data(as_text=True)

    api = _post_api(client, 'API-NEW')
    assert api.status_code == 402
    assert 'Free plan limit reached: 2 of 2 employees.' in api.get_json()['error']

    quick = _post_quick_import(client, [{'name': 'Quick Hire', 'salary': 5000}])
    assert quick.status_code == 402
    assert 'Free plan limit reached: 2 of 2 employees.' in quick.get_json()['message']

    bulk = client.post(
        '/api/v1/employees/bulk',
        json={'employees': [{'name': 'Bulk Hire', 'basic_salary': 5000}]},
    )
    assert bulk.status_code == 402
    assert 'Free plan allows 0 more employee(s)' in bulk.get_json()['error']

    run = _payroll_draft(company.id, 'PAYROLL-NEW')
    payroll = _process_payroll(run, company, owner)
    assert payroll.success is False
    assert 'Free plan limit reached: 2 of 2 employees.' in payroll.message

    assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == 2
