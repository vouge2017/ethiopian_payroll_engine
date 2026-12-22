"""Issue #88: Quick Start import stops on row errors and reconciles totals."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from helpers import salary_change_credentials

from payroll_engine import create_app, db
from payroll_engine.models import (
    Company,
    Employee,
    OvertimeEntry,
    TenantQuery,
    User,
    UserCompany,
)

PASSWORD = 'Test1234!'


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        TenantQuery.register_model(Employee)
        TenantQuery.register_model(OvertimeEntry)
        yield app
        db.drop_all()


def _add_user(company_id, phone, role):
    user = User(phone=phone, company_id=company_id, role=role)
    user.set_password(PASSWORD)
    db.session.add(user)
    db.session.commit()
    db.session.add(UserCompany(user_id=user.id, company_id=company_id, role=role))
    db.session.commit()
    return user.id


def _make_company(name, phone, role='owner'):
    company = Company(name=name)
    db.session.add(company)
    db.session.commit()
    return company.id, _add_user(company.id, phone, role)


@pytest.fixture
def company_user(app):
    with app.app_context():
        return _make_company('TestCo', '911000001')


@pytest.fixture
def second_company_user(app):
    with app.app_context():
        return _make_company('OtherCo', '911000002')


@pytest.fixture
def client(app):
    return app.test_client()


def login(client, phone='911000001'):
    client.post('/auth/login', data={'login_id': phone, 'password': PASSWORD}, follow_redirects=True)


def _import(client, rows, *, skip=False, password=PASSWORD):
    payload = {'employees': rows, **salary_change_credentials(password)}
    if skip:
        payload['skip_bad_rows'] = True
    return client.post(
        '/quick-start/import',
        json=payload,
        headers={'Content-Type': 'application/json'},
    )


def _employees(app, company_id):
    with app.app_context():
        return Employee.query.filter_by(company_id=company_id).order_by(Employee.id).all()


def test_row_errors_block_the_whole_import(app, company_user, client):
    """Three bad rows: 422, three row-specific errors, and nothing saved."""
    login(client)
    resp = _import(
        client,
        [
            {'name': '', 'phone': '911234567', 'salary': 8000},
            {'name': 'Text Salary', 'phone': '922345678', 'salary': 'abc'},
            {'name': 'Negative Salary', 'phone': '933456789', 'salary': -1000},
        ],
    )

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['status'] == 'error'
    assert data['imported'] == 0
    assert data['skipped'] == 0
    assert data['total_errors'] == 3
    assert len(data['errors']) == 3
    assert [error['row'] for error in data['row_errors']] == [1, 2, 3]
    assert [error['column'] for error in data['row_errors']] == ['name', 'salary', 'salary']
    assert 'name' in data['errors'][0].lower()
    assert 'abc' in data['errors'][1]
    assert 'not a number' in data['errors'][1].lower()
    assert 'negative' in data['errors'][2].lower()
    assert _employees(app, company_user[0]) == []


def test_non_object_row_blocks_the_whole_import(app, company_user, client):
    login(client)
    resp = _import(client, ['not-an-object', {'name': 'Valid Name', 'salary': 5000}])

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['imported'] == 0
    assert data['total_errors'] == 1
    assert data['row_errors'][0]['row'] == 1
    assert data['row_errors'][0]['column'] == 'row'
    assert _employees(app, company_user[0]) == []


def test_skip_bad_rows_imports_good_rows_and_reports_skipped(app, company_user, client):
    login(client)
    resp = _import(
        client,
        [
            {'name': 'Alice Good', 'phone': '911234567', 'salary': 12000.50},
            {'name': '', 'phone': '922345678', 'salary': 8000},
            {'name': 'Bob Good', 'phone': '933456789', 'salary': 8000.25},
            {'name': 'Text Salary', 'phone': '944567890', 'salary': 'abc'},
            {'name': 'Negative Salary', 'phone': '955678901', 'salary': -1000},
        ],
        skip=True,
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['status'] == 'ok'
    assert data['imported'] == 2
    assert data['skipped'] == 3
    assert data['total_errors'] == 3
    assert data['total_basic_salary'] == '20000.75'
    assert data['redirect_url'].startswith('/quick-start/check')
    assert [employee.name for employee in _employees(app, company_user[0])] == ['Alice Good', 'Bob Good']


def test_clean_import_and_check_page_totals(app, company_user, client):
    """Five clean rows; the check page totals match a hand-computed sum."""
    with app.app_context():
        deleted = Employee(
            employee_id='EMP000',
            name='Deleted Person',
            basic_salary=99999,
            company_id=company_user[0],
        )
        db.session.add(deleted)
        db.session.commit()
        deleted.is_deleted = True
        db.session.commit()

    login(client)
    resp = _import(
        client,
        [
            {'name': 'Aster One', 'phone': '911234567', 'salary': 12000.50},
            {'name': 'Bekele Two', 'phone': '922345678', 'salary': 8000.25},
            {'name': 'Chaltu Three', 'phone': '933456789', 'salary': 10000.00},
            {'name': 'Dawit Four', 'phone': '944567890', 'salary': 5000.75},
            {'name': 'Eyerus Five', 'phone': '955678901', 'salary': 2000.50},
        ],
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['status'] == 'ok'
    assert data['imported'] == 5
    assert data['skipped'] == 0
    assert data['total_basic_salary'] == '37002.00'

    check = client.get(data['redirect_url'])
    assert check.status_code == 200
    page = check.data
    assert b'data-testid="headcount">5<' in page
    assert b'data-testid="total-basic-salary">37002.00<' in page
    assert b'Compare these two numbers with your own list.' in page
    assert b'Net pay is calculated when you run payroll' in page
    for name in (b'Aster One', b'Bekele Two', b'Chaltu Three', b'Dawit Four', b'Eyerus Five'):
        assert name in page
    assert b'Deleted Person' not in page
    assert b'99999' not in page


def test_bad_phone_blocks_import_as_row_error(app, company_user, client):
    login(client)
    resp = _import(client, [{'name': 'Bad Phone', 'phone': '12345', 'salary': 8000}])

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['status'] == 'error'
    assert data['imported'] == 0
    assert data['total_errors'] == 1
    assert data['row_errors'][0]['column'] == 'phone'
    assert 'phone' in data['errors'][0].lower()
    assert _employees(app, company_user[0]) == []


def test_check_page_is_company_scoped(app, company_user, second_company_user, client):
    with app.app_context():
        foreign = Employee(
            employee_id='EMP001',
            name='Foreign Employee',
            basic_salary=77777.77,
            company_id=second_company_user[0],
        )
        db.session.add(foreign)
        db.session.commit()

    login(client)
    resp = _import(client, [{'name': 'Our Employee', 'salary': 12000.50}])
    assert resp.status_code == 200

    page = client.get(resp.get_json()['redirect_url']).data
    assert b'Our Employee' in page
    assert b'Foreign Employee' not in page
    assert b'77777.77' not in page
    assert b'data-testid="headcount">1<' in page
    assert b'data-testid="total-basic-salary">12000.50<' in page


@pytest.mark.parametrize('role', ['viewer', 'employee'])
def test_viewer_and_employee_cannot_open_check_page(app, company_user, role):
    with app.app_context():
        user_id = _add_user(company_user[0], f'9110000{len(role):02d}', role)
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(_user_id=str(user_id), _fresh=True, active_company_id=company_user[0])

    assert client.get('/quick-start/check').status_code == 403


def test_accountant_can_open_check_page(app, company_user):
    with app.app_context():
        accountant_id = _add_user(company_user[0], '911000003', 'accountant')
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(_user_id=str(accountant_id), _fresh=True, active_company_id=company_user[0])

    assert client.get('/quick-start/check').status_code == 200


def test_wrong_password_blocks_import(app, company_user, client):
    login(client)
    resp = _import(client, [{'name': 'Synthetic Hire', 'salary': 9000}], password='Wrong9!')

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['status'] == 'error'
    assert data['imported'] == 0
    assert 'password' in data['message'].lower()
    assert _employees(app, company_user[0]) == []


def test_all_bad_rows_with_skip_still_saves_nothing(app, company_user, client):
    login(client)
    resp = _import(
        client,
        [
            {'name': '', 'salary': 5000},
            {'name': 'Bad Salary', 'salary': 'abc'},
        ],
        skip=True,
    )

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['status'] == 'error'
    assert data['imported'] == 0
    assert data['skipped'] == 2
    assert _employees(app, company_user[0]) == []


def test_error_list_is_not_truncated(app, company_user, client):
    login(client)
    resp = _import(client, [{'name': '', 'salary': 5000} for _ in range(250)])

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['total_errors'] == 250
    assert len(data['errors']) == 250
    assert len(data['row_errors']) == 250
    assert data['errors_truncated'] is False
    assert data['errors_omitted'] == 0
    assert data['errors_note'] is None
    assert _employees(app, company_user[0]) == []
