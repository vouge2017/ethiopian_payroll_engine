"""Coding Pass 2: Employee CSV import integrity on the Quick Start wizard."""

import csv
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from helpers import salary_change_credentials

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, OvertimeEntry, TenantQuery, User, UserCompany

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


@pytest.fixture
def company_user(app):
    with app.app_context():
        company = Company(name='CSV Import Co')
        db.session.add(company)
        db.session.flush()
        user = User(phone='911000001', company_id=company.id, role='owner')
        user.set_password(PASSWORD)
        db.session.add(user)
        db.session.commit()
        db.session.add(UserCompany(user_id=user.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, user.id


@pytest.fixture
def client(app):
    return app.test_client()


def login(client):
    client.post('/auth/login', data={'login_id': '911000001', 'password': PASSWORD}, follow_redirects=True)


def _import(client, rows, *, skip=False):
    payload = {'employees': rows, **salary_change_credentials(PASSWORD)}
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


def test_employee_csv_template_download_and_page_button(app, company_user, client):
    login(client)
    page = client.get('/quick-start')
    assert page.status_code == 200
    assert b'/quick-start/import/template.csv' in page.data
    assert b'Download CSV template' in page.data

    resp = client.get('/quick-start/import/template.csv')
    assert resp.status_code == 200
    assert resp.content_type.startswith('text/csv')
    assert 'attachment' in resp.headers.get('Content-Disposition', '')
    assert 'employee_import_template.csv' in resp.headers.get('Content-Disposition', '')

    reader = csv.DictReader(io.StringIO(resp.data.decode('utf-8-sig')))
    assert reader.fieldnames == ['name', 'phone', 'salary']
    rows = list(reader)
    assert 2 <= len(rows) <= 3
    assert all(row['name'] and row['phone'] and row['salary'] for row in rows)


def test_clean_import_saves_name_phone_salary(app, company_user, client):
    login(client)
    resp = _import(
        client,
        [
            {
                'name': 'Aster One',
                'phone': '0911234567',
                'salary': '12000.50',
            },
            {
                'name': 'Bekele Two',
                'phone': '922345678',
                'salary': '8000',
            },
        ],
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['status'] == 'ok'
    assert data['imported'] == 2
    assert data['skipped'] == 0
    assert data['total_errors'] == 0
    assert data['message'] == '2 imported, 0 skipped.'
    assert data['total_basic_salary'] == '20000.50'

    employees = _employees(app, company_user[0])
    assert [emp.name for emp in employees] == ['Aster One', 'Bekele Two']
    assert employees[0].phone == '911234567'
    assert employees[1].phone == '922345678'


def test_mixed_rows_report_every_error_and_import_zero_by_default(app, company_user, client):
    login(client)
    resp = _import(
        client,
        [
            {'name': 'Valid Person', 'phone': '911234567', 'salary': 8000},
            {'name': 'Bad Phone', 'phone': '12345', 'salary': 7000},
            {'name': 'Bad Salary', 'phone': '933456789', 'salary': 'abc'},
            {'name': '', 'phone': '944567890', 'salary': 5000},
        ],
    )

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['status'] == 'error'
    assert data['imported'] == 0
    assert data['skipped'] == 0
    assert data['total_errors'] == 3
    assert len(data['errors']) == 3
    assert len(data['row_errors']) == 3
    assert [error['row'] for error in data['row_errors']] == [2, 3, 4]
    assert [error['column'] for error in data['row_errors']] == ['phone', 'salary', 'name']
    assert all(error['message'] for error in data['row_errors'])
    assert data['errors'][0].startswith('Row 2, phone:')
    assert 'not a valid phone' in data['errors'][0].lower()
    assert '0 imported' in data['message'].lower()
    assert 'nothing was imported' in data['message'].lower()
    assert data['errors_truncated'] is False
    assert _employees(app, company_user[0]) == []


def test_all_row_errors_returned_without_truncation(app, company_user, client):
    login(client)
    rows = [{'name': f'Bad Phone {i}', 'phone': 'not-a-phone', 'salary': 5000} for i in range(250)]
    resp = _import(client, rows)

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['imported'] == 0
    assert data['total_errors'] == 250
    assert len(data['errors']) == 250
    assert len(data['row_errors']) == 250
    assert data['row_errors'][-1]['row'] == 250
    assert data['errors_truncated'] is False
    assert data['errors_omitted'] == 0
    assert data['errors_note'] is None
    assert _employees(app, company_user[0]) == []


def test_duplicate_employees_are_rejected_not_silently_created(app, company_user, client):
    with app.app_context():
        existing = Employee(
            employee_id='EMP001',
            name='Existing Person',
            phone='911000099',
            basic_salary=5000,
            company_id=company_user[0],
        )
        db.session.add(existing)
        db.session.commit()

    login(client)
    resp = _import(
        client,
        [
            {'name': 'Existing Person', 'phone': '0911000099', 'salary': 5000},
            {'name': 'Batch Person', 'phone': '911111111', 'salary': 5000},
            {'name': 'Batch Person Again', 'phone': '911111111', 'salary': 6000},
        ],
    )

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['imported'] == 0
    assert data['total_errors'] == 2
    assert [error['row'] for error in data['row_errors']] == [1, 3]
    assert [error['column'] for error in data['row_errors']] == ['phone', 'phone']
    assert all('duplicate' in error['message'].lower() for error in data['row_errors'])
    assert [emp.name for emp in _employees(app, company_user[0])] == ['Existing Person']


def test_same_name_without_phone_is_not_a_duplicate(app, company_user, client):
    login(client)
    resp = _import(
        client,
        [
            {'name': 'Same Name', 'salary': 5000},
            {'name': 'Same Name', 'salary': 6000},
        ],
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['imported'] == 2
    assert data['total_errors'] == 0
    assert [emp.name for emp in _employees(app, company_user[0])] == ['Same Name', 'Same Name']


def test_explicit_skip_bad_rows_reports_exact_imported_and_skipped(app, company_user, client):
    login(client)
    resp = _import(
        client,
        [
            {'name': 'Valid One', 'phone': '911234567', 'salary': 8000},
            {'name': 'Bad Phone', 'phone': '12345', 'salary': 7000},
            {'name': 'Valid Two', 'phone': '922345678', 'salary': 6000},
            {'name': '', 'phone': '933456789', 'salary': 5000},
            {'name': 'Valid One', 'phone': '0911234567', 'salary': 8000},
            {'name': 'Bad Salary', 'phone': '944567890', 'salary': 'abc'},
        ],
        skip=True,
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['status'] == 'ok'
    assert data['imported'] == 2
    assert data['skipped'] == 4
    assert data['total_errors'] == 4
    assert data['message'] == '2 imported, 4 skipped.'
    assert data['total_basic_salary'] == '14000.00'
    assert data['redirect_url'].startswith('/quick-start/check')
    assert [error['row'] for error in data['row_errors']] == [2, 4, 5, 6]
    assert [error['column'] for error in data['row_errors']] == ['phone', 'name', 'phone', 'salary']
    assert all(error['message'] for error in data['row_errors'])
    assert data['errors_truncated'] is False

    employees = _employees(app, company_user[0])
    assert [emp.name for emp in employees] == ['Valid One', 'Valid Two']
    assert [emp.phone for emp in employees] == ['911234567', '922345678']


def test_comma_formatted_salaries_are_accepted(app, company_user, client):
    login(client)
    resp = _import(
        client,
        [
            {'name': 'Comma Whole', 'phone': '911234567', 'salary': '12,000'},
            {'name': 'Comma Decimal', 'phone': '922345678', 'salary': '12,000.50'},
            {'name': 'Comma Million', 'phone': '933345678', 'salary': '1,250,000.50'},
        ],
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['status'] == 'ok'
    assert data['imported'] == 3
    assert data['total_errors'] == 0
    assert data['total_basic_salary'] == '1274001.00'
    assert [emp.name for emp in _employees(app, company_user[0])] == [
        'Comma Whole',
        'Comma Decimal',
        'Comma Million',
    ]


@pytest.mark.parametrize('salary', ['1200,50', '12,00', '1,2,3', '12,abc'])
def test_malformed_comma_salaries_are_rejected_with_zero_saved(app, company_user, client, salary):
    login(client)
    resp = _import(client, [{'name': 'Bad Comma', 'phone': '911234567', 'salary': salary}])

    assert resp.status_code == 422
    data = resp.get_json()
    assert data['status'] == 'error'
    assert data['imported'] == 0
    assert data['total_errors'] == 1
    assert data['row_errors'][0]['row'] == 1
    assert data['row_errors'][0]['column'] == 'salary'
    assert f'"{salary}"' in data['row_errors'][0]['message']
    assert 'not a number' in data['row_errors'][0]['message'].lower()
    assert 'valid format' in data['row_errors'][0]['message'].lower()
    assert _employees(app, company_user[0]) == []


def test_malformed_comma_salary_blocks_whole_import_and_skip_never_saves_wrong_amount(
    app, company_user, client
):
    login(client)
    rows = [
        {'name': 'Valid Person', 'phone': '911234567', 'salary': '12,000'},
        {'name': 'Bad Comma', 'phone': '922345678', 'salary': '1200,50'},
    ]

    resp = _import(client, rows)
    assert resp.status_code == 422
    data = resp.get_json()
    assert data['imported'] == 0
    assert data['total_errors'] == 1
    assert data['row_errors'][0]['row'] == 2
    assert data['row_errors'][0]['column'] == 'salary'
    assert _employees(app, company_user[0]) == []

    skip_resp = _import(client, rows, skip=True)
    assert skip_resp.status_code == 200
    skip_data = skip_resp.get_json()
    assert skip_data['imported'] == 1
    assert skip_data['skipped'] == 1
    assert skip_data['total_errors'] == 1
    assert skip_data['total_basic_salary'] == '12000.00'
    employees = _employees(app, company_user[0])
    assert [emp.name for emp in employees] == ['Valid Person']
    assert str(employees[0].basic_salary) == '12000.00'


def test_quick_start_malformed_csv_fails_before_preview_and_saving_in_node():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for executable Quick Start parser tests')

    repo_root = Path(__file__).resolve().parents[1]
    js_test = repo_root / 'tests' / 'js' / 'quick_start_parser.test.mjs'
    result = subprocess.run(
        [node, '--test', str(js_test)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )

    assert result.returncode == 0, f'Node tests failed\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}'
    assert 'unclosed quote fails clearly before preview' in result.stdout
    assert 'mismatched CSV column counts fail clearly before preview' in result.stdout
    assert 'headerless unquoted comma salary stops immediately' in result.stdout
    assert 'headered unquoted comma salary and unmapped header columns stop before preview' in result.stdout


def test_quick_start_parser_keeps_bad_rows_and_supports_optional_columns():
    source = (
        Path(__file__).resolve().parents[1] / 'payroll_engine' / 'templates' / 'quick_start.html'
    ).read_text(encoding='utf-8')

    assert 'bank_or_telebirr' not in source
    assert "read('tin')" not in source
    assert 'parseDelimitedRows' in source
    assert 'detectHeaderColumns' in source
    assert 'employees ready to import.' not in source
    assert 'never call rows "ready to import"' in source.lower()
    assert 'parsedEmployees = dataRows.map' in source
