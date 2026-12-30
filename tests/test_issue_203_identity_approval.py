"""Issue #203 follow-up: identity precedence on preview, upload and approval.

All people, companies, credentials and amounts in this file are synthetic test data.
"""

import io
import os
import sys
import uuid
from datetime import date
from decimal import Decimal

import openpyxl
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import (
    Company,
    Employee,
    PayrollDraft,
    PayrollPreview,
    PayrollRun,
    Payslip,
    TaxRule,
    User,
    UserCompany,
)
from payroll_engine.services.payroll_workflow import parse_and_calculate_payroll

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
FROZEN_TODAY = date(2026, 12, 26)


class _Dec26Date(date):
    @classmethod
    def today(cls):
        return FROZEN_TODAY


@pytest.fixture
def frozen_dec_26(monkeypatch):
    for target in (
        'payroll_engine.payroll_bp.date',
        'payroll_engine.services.payroll_workflow.date',
        'payroll_engine.services.payroll_service.date',
        'payroll_engine.validation.date',
    ):
        monkeypatch.setattr(target, _Dec26Date)
    return FROZEN_TODAY


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr('payroll_engine.services.proactive.send_compliance_nudges', lambda *a, **k: [])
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
                version_name='issue-203-identity-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        yield application
        db.session.remove()
        db.drop_all()


def _seed_company(app):
    with app.app_context():
        company = Company(name='Issue 203 Identity Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(
            company_id=company.id,
            email=f'issue203-identity-{uuid.uuid4().hex[:8]}@example.invalid',
            role='owner',
        )
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


def _seed_employee(app, company_id, employee_id, name, *, basic='10000', allowances='1000'):
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id=employee_id,
            name=name,
            start_date=date(2026, 12, 1),
            basic_salary=Decimal(basic),
            allowances=Decimal(allowances),
            employee_type='monthly',
            tin='1234567890',
            bank_or_telebirr='cbe:1000123456789',
        )
        db.session.add(employee)
        db.session.commit()
        return employee.id


def _client(app, company_id, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return client


def _file_bytes(kind, headers, rows):
    if kind == 'xlsx':
        book = openpyxl.Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        return buffer.getvalue()
    import csv

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(rows)
    return output.getvalue().encode('utf-8')


def _write_file(tmp_path, kind, headers, rows, name='synthetic'):
    path = tmp_path / f'{name}.{kind}'
    path.write_bytes(_file_bytes(kind, headers, rows))
    return str(path)


def _row_for(headers, values):
    return [values[header] for header in headers]


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('canonical_first', [True, False])
def test_conflicting_employee_id_aliases_are_refused_in_preview_and_upload(app, tmp_path, kind, canonical_first):
    headers = (
        ['Staff ID', 'Emp ID', 'name', 'basic_salary', 'allowances']
        if canonical_first
        else ['Emp ID', 'Staff ID', 'name', 'basic_salary', 'allowances']
    )
    values = {
        'Staff ID': 'EMP-203-ONE',
        'Emp ID': 'EMP-203-TWO',
        'name': 'Synthetic Conflict Person',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _file_bytes(kind, headers, [_row_for(headers, values)])
    filename = f'synthetic.{kind}'

    preview = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = preview.get_json()
    assert preview.status_code == 400, body
    assert body['ok'] is False
    assert 'Staff ID' in body['error']
    assert 'Emp ID' in body['error']

    upload = client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), filename)},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert upload.status_code == 200
    page = upload.get_data(as_text=True)
    assert 'Staff ID' in page
    assert 'Emp ID' in page
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('preferred_first', [True, False])
def test_blank_employee_id_never_falls_back_to_bare_row_number_column(app, tmp_path, kind, preferred_first):
    headers = (
        ['Staff ID', 'ID', 'name', 'basic_salary', 'allowances']
        if preferred_first
        else ['ID', 'Staff ID', 'name', 'basic_salary', 'allowances']
    )
    rows = [
        _row_for(
            headers,
            {
                'ID': 1,
                'Staff ID': 'EMP-203-REAL',
                'name': 'Synthetic Real Person',
                'basic_salary': 10000,
                'allowances': 1000,
            },
        ),
        _row_for(
            headers,
            {
                'ID': 2,
                'Staff ID': '',
                'name': 'Synthetic Blank Id Person',
                'basic_salary': 9000,
                'allowances': 0,
            },
        ),
    ]
    path = _write_file(tmp_path, kind, headers, rows, name=f'blank-id-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert [row['id'] for row in data] == ['EMP-203-REAL']
    assert all(row['id'] not in {'1', '2'} for row in data)
    assert errors
    assert 'employee_id' in errors[0].lower()

    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _file_bytes(kind, headers, rows)
    filename = f'synthetic.{kind}'
    preview = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = preview.get_json()
    assert preview.status_code == 400, body
    assert body['ok'] is False
    assert 'employee_id' in body['error'].lower()
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_upload_and_approve_with_staff_id_and_existing_employees_creates_no_new_employees(
    app, frozen_dec_26, tmp_path, kind
):
    company_id, user_id = _seed_company(app)
    existing_a = _seed_employee(app, company_id, 'EMP203-01', 'Synthetic Existing One')
    existing_b = _seed_employee(app, company_id, 'EMP203-02', 'Synthetic Existing Two')
    client = _client(app, company_id, user_id)

    headers = ['ID', 'Staff ID', 'name', 'basic_salary', 'allowances', 'tin', 'bank_or_telebirr']
    rows = [
        _row_for(
            headers,
            {
                'ID': 1,
                'Staff ID': 'EMP203-01',
                'name': 'Synthetic Existing One',
                'basic_salary': 10000,
                'allowances': 1000,
                'tin': '1234567890',
                'bank_or_telebirr': 'cbe:1000123456789',
            },
        ),
        _row_for(
            headers,
            {
                'ID': 2,
                'Staff ID': 'EMP203-02',
                'name': 'Synthetic Existing Two',
                'basic_salary': 10000,
                'allowances': 1000,
                'tin': '1234567890',
                'bank_or_telebirr': 'cbe:1000123456789',
            },
        ),
    ]
    payload = _file_bytes(kind, headers, rows)
    filename = f'synthetic.{kind}'
    uploaded = client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), filename)},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert uploaded.status_code == 200
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).order_by(PayrollRun.id.desc()).first()
        assert run is not None
        assert run.status == 'review'
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run.id).one()
        assert [row['id'] for row in draft.employee_data] == ['EMP203-01', 'EMP203-02']
        run_id = run.id

    approved = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        follow_redirects=True,
    )
    assert approved.status_code == 200
    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'completed'
        employees = Employee.query.filter_by(company_id=company_id).all()
        assert len(employees) == 2
        assert {employee.id for employee in employees} == {existing_a, existing_b}
        assert {employee.employee_id for employee in employees} == {'EMP203-01', 'EMP203-02'}
        payslips = Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).all()
        assert len(payslips) == 2
        assert {payslip.employee_id for payslip in payslips} == {existing_a, existing_b}
