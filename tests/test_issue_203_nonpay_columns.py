"""Issue #203 follow-up: non-pay columns must not be refused as money.

All people, companies and amounts in this file are synthetic test data.
"""

import io
import os
import sys
import uuid
from datetime import date

import openpyxl
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import Company, PayrollDraft, PayrollPreview, PayrollRun, TaxRule, User, UserCompany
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


def _assert_accepted_everywhere(
    app,
    tmp_path,
    kind,
    headers,
    rows,
    expected_ids,
    expected_fields=None,
    expected_warning_names=(),
    require_not_read=False,
    forbid_bonus_warning=True,
):
    path = _write_file(tmp_path, kind, headers, rows, name=f'accept-{uuid.uuid4().hex[:8]}')
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert [row['id'] for row in data] == expected_ids
    if expected_fields:
        for field, expected_value in expected_fields.items():
            assert data[0][field] == expected_value
    joined = ' '.join(warnings)
    for name in expected_warning_names:
        assert name in joined, warnings
    if require_not_read:
        assert 'not read' in joined.lower(), warnings
    if forbid_bonus_warning:
        assert 'bonus' not in joined.lower(), warnings

    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _file_bytes(kind, headers, rows)
    filename = f'synthetic.{kind}'

    preview = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['ok'] is True
    assert body['preview_token']
    assert [emp['id'] for emp in body['employees']] == expected_ids
    preview_warnings = ' '.join(body['warnings'])
    for name in expected_warning_names:
        assert name in preview_warnings, body.get('warnings')
    if require_not_read:
        assert 'not read' in preview_warnings.lower(), body.get('warnings')
    if forbid_bonus_warning:
        assert 'bonus' not in preview_warnings.lower(), body.get('warnings')
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 1
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0

    upload = client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), filename)},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert upload.status_code == 200
    page = upload.get_data(as_text=True)
    for name in expected_warning_names:
        assert name in page
    if require_not_read:
        assert 'not read' in page.lower()
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 1
        draft = PayrollDraft.query.filter_by(company_id=company_id).one()
        assert [row['id'] for row in draft.employee_data] == expected_ids


NON_PAY_CSV_SPELLINGS = [
    'TIN',
    'TIN Number',
    'tin_number',
    'Phone',
    'phone_number',
    'Bank Account',
    'account_no',
    'Fayda FIN',
    'TIN number',
    'PHONE',
    'Phone Number',
    'Bank account',
    'Fayda_FIN',
    'FAYDA FIN',
    'mobile',
    'account',
    'bank_account_number',
    'tax_id',
    'tax_identification_number',
    'dept',
    'job_title',
]


@pytest.mark.parametrize('spelling', NON_PAY_CSV_SPELLINGS)
def test_csv_non_pay_header_spelling_with_digits_is_accepted_with_not_read_warning(app, tmp_path, spelling):
    headers = ['employee_id', 'name', 'basic_salary', 'allowances', spelling]
    rows = [['EMP-203-NONPAY', 'Synthetic Nonpay Person', 10000, 1000, '1234567890']]
    _assert_accepted_everywhere(
        app,
        tmp_path,
        'csv',
        headers,
        rows,
        ['EMP-203-NONPAY'],
        expected_warning_names=[spelling],
        require_not_read=True,
    )


NON_PAY_XLSX_SPELLINGS = [
    ('TIN', 'tin'),
    ('TIN Number', 'tin'),
    ('tin_number', 'tin'),
    ('Phone', 'phone'),
    ('phone_number', 'phone'),
    ('account_no', 'bank_account'),
    ('Fayda FIN', 'fayda_fin'),
    ('dept', 'department'),
    ('job_title', 'position'),
]


@pytest.mark.parametrize('spelling, field', NON_PAY_XLSX_SPELLINGS)
def test_xlsx_non_pay_header_spelling_with_digits_is_accepted(app, tmp_path, spelling, field):
    headers = ['employee_id', 'name', 'basic_salary', 'allowances', spelling]
    rows = [['EMP-203-NONPAY-X', 'Synthetic Nonpay Excel', 10000, 1000, '1234567890']]
    _assert_accepted_everywhere(
        app,
        tmp_path,
        'xlsx',
        headers,
        rows,
        ['EMP-203-NONPAY-X'],
        expected_fields={field: '1234567890'},
    )


@pytest.mark.parametrize('spelling', ['Bank Account', 'bank_account'])
def test_xlsx_bank_account_header_is_not_read_and_warns(app, tmp_path, spelling):
    headers = ['employee_id', 'name', 'basic_salary', 'allowances', spelling]
    rows = [['EMP-203-NONPAY-X', 'Synthetic Nonpay Excel', 10000, 1000, '1234567890']]
    _assert_accepted_everywhere(
        app,
        tmp_path,
        'xlsx',
        headers,
        rows,
        ['EMP-203-NONPAY-X'],
        expected_fields={'bank_account': ''},
        expected_warning_names=[spelling],
        require_not_read=True,
    )


def _nonpay_duplicate_case(canonical, alias, canonical_value, alias_value, canonical_first):
    if canonical == 'employee_id':
        pair = [canonical, alias] if canonical_first else [alias, canonical]
        headers = [*pair, 'name', 'basic_salary', 'allowances']
        values = {
            canonical: canonical_value,
            alias: alias_value,
            'name': 'Synthetic Duplicate Nonpay',
            'basic_salary': 10000,
            'allowances': 1000,
        }
        return headers, [[values[h] for h in headers]], canonical_value

    pair = [canonical, alias] if canonical_first else [alias, canonical]
    headers = ['employee_id', 'name', 'basic_salary', 'allowances', *pair]
    values = {
        'employee_id': 'EMP-203-DUP-NONPAY',
        'name': 'Synthetic Duplicate Nonpay',
        'basic_salary': 10000,
        'allowances': 1000,
        canonical: canonical_value,
        alias: alias_value,
    }
    return headers, [[values[h] for h in headers]], 'EMP-203-DUP-NONPAY'


NON_PAY_DUPLICATE_CASES = [
    ('employee_id', 'ID', 'EMP-CANON', '9999999999', 'id', 'EMP-CANON'),
    ('phone', 'mobile', '0911000001', '0922000002', 'phone', '0911000001'),
    # bank_account is not read, so the readable account_no alias supplies the value.
    ('bank_account', 'account_no', 'cbe:1000123456789', '9999999999', 'bank_account', '9999999999'),
    ('tin', 'tax_id', '1111111111', '2222222222', 'tin', '1111111111'),
]


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('canonical_first', [True, False])
@pytest.mark.parametrize(
    'canonical, alias, canonical_value, alias_value, field, expected_value', NON_PAY_DUPLICATE_CASES
)
def test_duplicate_non_pay_columns_accept_canonical_and_warn(
    app, tmp_path, kind, canonical_first, canonical, alias, canonical_value, alias_value, field, expected_value
):
    headers, rows, expected_id = _nonpay_duplicate_case(canonical, alias, canonical_value, alias_value, canonical_first)
    if canonical == 'bank_account' and kind == 'csv':
        # CSV account aliases stay unread unless a Bank column is present.
        expected_value = ''
    _assert_accepted_everywhere(
        app,
        tmp_path,
        kind,
        headers,
        rows,
        [expected_id],
        expected_fields={field: expected_value},
        expected_warning_names=[canonical, alias],
        require_not_read=True,
    )


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_row_with_only_extra_cell_note_does_not_create_blank_employee(app, tmp_path, kind):
    headers = ['employee_id', 'name', 'basic_salary', 'allowances']
    rows = [
        ['EMP-203-REAL', 'Synthetic Real Person', 10000, 1000],
        ['', '', '', '', 'Synthetic trailing note'],
    ]
    path = _write_file(tmp_path, kind, headers, rows, name=f'note-row-{uuid.uuid4().hex[:8]}')
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-REAL']

    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _file_bytes(kind, headers, rows)
    filename = f'synthetic.{kind}'

    preview = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['ok'] is True
    assert [emp['id'] for emp in body['employees']] == ['EMP-203-REAL']
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 1
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0

    upload = client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), filename)},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert upload.status_code == 200
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 1
        draft = PayrollDraft.query.filter_by(company_id=company_id).one()
        assert [row['id'] for row in draft.employee_data] == ['EMP-203-REAL']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_file_with_only_extra_cell_note_creates_no_blank_employee_or_run(app, tmp_path, kind):
    headers = ['employee_id', 'name', 'basic_salary', 'allowances']
    rows = [['', '', '', '', 'Synthetic trailing note']]
    path = _write_file(tmp_path, kind, headers, rows, name=f'note-only-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert data == []
    assert errors == []

    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _file_bytes(kind, headers, rows)
    filename = f'synthetic.{kind}'

    preview = client.post('/payroll/api/preview', data={'file': (io.BytesIO(payload), filename)})
    body = preview.get_json()
    assert preview.status_code == 400, body
    assert body['ok'] is False
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0

    upload = client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), filename)},
        content_type='multipart/form-data',
    )
    assert upload.status_code == 302
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0
