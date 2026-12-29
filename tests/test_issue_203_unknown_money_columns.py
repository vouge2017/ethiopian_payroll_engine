"""Issue #203: unknown money columns must not be silently dropped on upload.

All people, companies and amounts in this file are synthetic test data.
"""

import csv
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
from payroll_engine.models import Company, PayrollPreview, PayrollRun, TaxRule, User, UserCompany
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
                version_name='issue-203-synthetic-rule',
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
        company = Company(name='Issue 203 Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(
            company_id=company.id,
            email=f'issue203-owner-{uuid.uuid4().hex[:8]}@example.invalid',
            role='owner',
        )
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


def _flash_text(client):
    with client.session_transaction() as session:
        return ' | '.join(message for _, message in session.get('_flashes', []))


def _file_bytes(kind, headers, rows):
    if kind == 'xlsx':
        book = openpyxl.Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        return buffer.getvalue()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(rows)
    return output.getvalue().encode('utf-8')


def _write_file(tmp_path, kind, headers, rows, name='synthetic'):
    path = tmp_path / f'{name}.{kind}'
    path.write_bytes(_file_bytes(kind, headers, rows))
    return str(path)


def _bonus_upload(kind):
    headers = ['employee_id', 'name', 'basic_salary', 'allowances', 'Bonus', 'tin', 'bank_or_telebirr']
    rows = [['EMP-203', 'Synthetic Bonus Person', 10000, 1000, 3000, '1234567890', 'cbe:1000123456789']]
    return _file_bytes(kind, headers, rows), f'synthetic.{kind}'


def _unknown_accept_upload(kind):
    headers = ['employee_id', 'name', 'basic_salary', 'allowances', 'Notes', 'Bonus', 'Reference']
    rows = [
        ['EMP-203-A', 'Synthetic Text Person', 10000, 1000, 'Synthetic note', 0, 'REF-A'],
        ['EMP-203-B', 'Synthetic Blank Person', 8000, 500, '', '0.00', ''],
    ]
    return _file_bytes(kind, headers, rows), f'synthetic.{kind}'


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_parser_refuses_unknown_column_with_nonzero_number(tmp_path, app, kind):
    path = _write_file(
        tmp_path,
        kind,
        ['employee_id', 'name', 'basic_salary', 'allowances', 'Bonus', 'tin', 'bank_or_telebirr'],
        [['EMP-203', 'Synthetic Bonus Person', 10000, 1000, 3000, '1234567890', 'cbe:1000123456789']],
    )
    with pytest.raises(ValueError) as exc_info:
        parse_and_calculate_payroll(path)
    message = str(exc_info.value)
    assert 'Bonus' in message
    assert 'monthly worksheet' in message.lower()


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_parser_accepts_unknown_columns_with_only_text_blanks_or_zeros(tmp_path, app, kind):
    path = _write_file(
        tmp_path,
        kind,
        ['employee_id', 'name', 'basic_salary', 'allowances', 'Notes', 'Bonus', 'Reference'],
        [
            ['EMP-203-A', 'Synthetic Text Person', 10000, 1000, 'Synthetic note', 0, 'REF-A'],
            ['EMP-203-B', 'Synthetic Blank Person', 8000, 500, '', '0.00', ''],
        ],
    )
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-A', 'EMP-203-B']
    assert warnings
    joined = ' '.join(warnings)
    for name in ('Notes', 'Bonus', 'Reference'):
        assert name in joined


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_parser_does_not_treat_row_number_columns_as_money(tmp_path, app, kind):
    path = _write_file(
        tmp_path,
        kind,
        ['No', 'employee_id', 'name', 'basic_salary', 'allowances', 'S/N', '#'],
        [[1, 'EMP-203-RN', 'Synthetic Row Number Person', 10000, 1000, 2, 3]],
    )
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-RN']
    assert warnings == []


def test_csv_row_number_hash_column_before_required_headers(tmp_path, app):
    path = _write_file(
        tmp_path,
        'csv',
        ['#', 'employee_id', 'name', 'basic_salary', 'allowances'],
        [[1, 'EMP-203-HASH', 'Synthetic Hash Row Person', 10000, 1000]],
    )
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-HASH']
    assert warnings == []


def test_excel_aliases_still_work_without_warning(tmp_path, app):
    path = _write_file(
        tmp_path,
        'xlsx',
        [
            'emp_code',
            'full_name',
            'mobile',
            'monthly_salary',
            'total_allowance',
            'dept',
            'pos',
            'bank',
            'tin_number',
            'bank_or_telebirr',
            'fayda_fin',
            'start_date',
        ],
        [
            [
                'EMP-ALIAS',
                'Synthetic Alias Person',
                '0911000000',
                10000,
                1000,
                'Finance',
                'Accountant',
                'cbe:1000123456789',
                '1234567890',
                'telebirr:0911000000',
                'FIN-203',
                '2024-01-15',
            ]
        ],
    )
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert warnings == []
    assert len(data) == 1
    row = data[0]
    assert row['id'] == 'EMP-ALIAS'
    assert row['name'] == 'Synthetic Alias Person'
    assert row['phone'] == '0911000000'
    assert row['basic'] == 10000.0
    assert row['allowances'] == 1000.0
    assert row['department'] == 'Finance'
    assert row['position'] == 'Accountant'
    assert row['bank_account'] == 'cbe:1000123456789'
    assert row['tin'] == '1234567890'
    assert row['bank'] == 'telebirr:0911000000'
    assert row['fayda_fin'] == 'FIN-203'
    assert row['start_date'] == '2024-01-15'


def test_shipped_template_downloads_and_previews_unchanged(app):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    template = client.get('/payroll/template')
    assert template.status_code == 200
    payload = template.get_data()
    response = client.post(
        '/payroll/api/preview',
        data={'file': (io.BytesIO(payload), 'payroll_template.csv')},
    )
    body = response.get_json()
    assert response.status_code == 200, body
    assert body['ok'] is True
    assert body['warnings'] == []
    assert body['row_errors'] == []
    assert body['employee_count'] == 3


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_preview_refuses_unknown_money_column_without_token(app, kind):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload, filename = _bonus_upload(kind)
    response = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = response.get_json()
    assert response.status_code == 400, body
    assert body['ok'] is False
    assert 'Bonus' in body['error']
    assert 'monthly worksheet' in body['error'].lower()
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_non_js_upload_refuses_unknown_money_column_without_run(app, kind):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload, filename = _bonus_upload(kind)
    response = client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), filename)},
        content_type='multipart/form-data',
    )
    assert response.status_code == 302
    message = _flash_text(client)
    assert 'Bonus' in message
    assert 'monthly worksheet' in message.lower()
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_preview_warns_for_unknown_text_or_zero_columns(app, kind):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload, filename = _unknown_accept_upload(kind)
    response = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = response.get_json()
    assert response.status_code == 200, body
    assert body['ok'] is True
    warnings = ' '.join(body['warnings'])
    for name in ('Notes', 'Bonus', 'Reference'):
        assert name in warnings
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 1


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_non_js_upload_warns_for_unknown_text_or_zero_columns(app, kind):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload, filename = _unknown_accept_upload(kind)
    response = client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), filename)},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    for name in ('Notes', 'Bonus', 'Reference'):
        assert name in body
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 1


def test_decimal_money_unchanged_in_preview_for_unknown_zero_column(app):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload, filename = _unknown_accept_upload('csv')
    response = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = response.get_json()
    assert response.status_code == 200, body
    assert Decimal(str(body['employees'][0]['gross'])) == Decimal('11000')
