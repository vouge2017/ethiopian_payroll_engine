"""Issue #203 follow-up: identity columns choose the right winner.

All people, companies, credentials and amounts in this file are synthetic test data.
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
from payroll_engine.models import TaxRule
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
@pytest.mark.parametrize('preferred_first', [True, False])
@pytest.mark.parametrize('preferred_header', ['Staff ID', 'Emp ID', 'Emp Code'])
def test_specific_employee_id_alias_wins_over_bare_id(app, tmp_path, kind, preferred_first, preferred_header):
    if preferred_first:
        headers = [preferred_header, 'ID', 'name', 'basic_salary', 'allowances']
    else:
        headers = ['ID', preferred_header, 'name', 'basic_salary', 'allowances']
    rows = [
        _row_for(
            headers,
            {
                preferred_header: 'EMP-203-SPECIFIC',
                'ID': 1,
                'name': 'Synthetic Specific Person',
                'basic_salary': 10000,
                'allowances': 1000,
            },
        )
    ]
    path = _write_file(tmp_path, kind, headers, rows, name=f'id-wins-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-SPECIFIC']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('canonical_first', [True, False])
def test_exact_employee_id_wins_over_aliases_and_bare_id(app, tmp_path, kind, canonical_first):
    headers = (
        ['employee_id', 'Staff ID', 'ID', 'name', 'basic_salary', 'allowances']
        if canonical_first
        else ['Staff ID', 'ID', 'employee_id', 'name', 'basic_salary', 'allowances']
    )
    values = {
        'employee_id': 'EMP-203-EXACT',
        'Staff ID': 'EMP-203-STAFF',
        'ID': 7,
        'name': 'Synthetic Exact Person',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'id-exact-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-EXACT']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('first', ['Staff ID', 'Emp ID', 'Emp Code'])
@pytest.mark.parametrize('second', ['Staff ID', 'Emp ID', 'Emp Code'])
def test_agreeing_specific_employee_id_aliases_are_accepted(app, tmp_path, kind, first, second):
    if first == second:
        pytest.skip('covered by another pair')
    headers = [first, second, 'name', 'basic_salary', 'allowances']
    values = {
        first: 'EMP-203-AGREE',
        second: 'EMP-203-AGREE',
        'name': 'Synthetic Agreeing Person',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'id-agree-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-AGREE']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('first', ['Staff ID', 'Emp ID', 'Emp Code'])
@pytest.mark.parametrize('second', ['Staff ID', 'Emp ID', 'Emp Code'])
def test_disagreeing_specific_employee_id_aliases_without_employee_id_are_refused(app, tmp_path, kind, first, second):
    if first == second:
        pytest.skip('covered by another pair')
    headers = [first, second, 'name', 'basic_salary', 'allowances']
    values = {
        first: 'EMP-203-ONE',
        second: 'EMP-203-TWO',
        'name': 'Synthetic Disagreeing Person',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'id-conflict-{uuid.uuid4().hex[:8]}')
    with pytest.raises(ValueError) as exc_info:
        parse_and_calculate_payroll(path)
    message = str(exc_info.value)
    assert first in message
    assert second in message


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('canonical_first', [True, False])
def test_exact_employee_id_wins_even_when_specific_aliases_disagree(app, tmp_path, kind, canonical_first):
    headers = (
        ['employee_id', 'Staff ID', 'Emp ID', 'name', 'basic_salary', 'allowances']
        if canonical_first
        else ['Staff ID', 'Emp ID', 'employee_id', 'name', 'basic_salary', 'allowances']
    )
    values = {
        'employee_id': 'EMP-203-CANON',
        'Staff ID': 'EMP-203-STAFF',
        'Emp ID': 'EMP-203-EMP',
        'name': 'Synthetic Canonical Winner',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'id-canon-{uuid.uuid4().hex[:8]}')
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert [row['id'] for row in data] == ['EMP-203-CANON']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('preferred_first', [True, False])
@pytest.mark.parametrize('preferred_header', ['Full Name', 'Employee Name'])
def test_preferred_name_alias_wins_over_first_name(app, tmp_path, kind, preferred_first, preferred_header):
    if preferred_first:
        headers = [preferred_header, 'First Name', 'employee_id', 'basic_salary', 'allowances']
    else:
        headers = ['First Name', preferred_header, 'employee_id', 'basic_salary', 'allowances']
    values = {
        preferred_header: 'Synthetic Preferred Full Name',
        'First Name': 'Synthetic',
        'employee_id': 'EMP-203-NAME',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'name-wins-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert errors == []
    assert [row['name'] for row in data] == ['Synthetic Preferred Full Name']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('canonical_first', [True, False])
def test_exact_name_wins_over_name_aliases(app, tmp_path, kind, canonical_first):
    headers = (
        ['name', 'Full Name', 'Employee Name', 'First Name', 'employee_id', 'basic_salary', 'allowances']
        if canonical_first
        else ['First Name', 'Employee Name', 'Full Name', 'name', 'employee_id', 'basic_salary', 'allowances']
    )
    values = {
        'name': 'Synthetic Exact Name',
        'Full Name': 'Synthetic Full Name',
        'Employee Name': 'Synthetic Employee Name',
        'First Name': 'Synthetic First',
        'employee_id': 'EMP-203-NAME-EXACT',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'name-exact-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert errors == []
    assert [row['name'] for row in data] == ['Synthetic Exact Name']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('preferred_first', [True, False])
def test_full_name_wins_over_employee_name_independent_of_order(app, tmp_path, kind, preferred_first):
    headers = (
        ['Full Name', 'Employee Name', 'employee_id', 'basic_salary', 'allowances']
        if preferred_first
        else ['Employee Name', 'Full Name', 'employee_id', 'basic_salary', 'allowances']
    )
    values = {
        'Full Name': 'Synthetic Full Winner',
        'Employee Name': 'Synthetic Employee Name',
        'employee_id': 'EMP-203-NAME-TIE',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'name-tie-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert errors == []
    assert [row['name'] for row in data] == ['Synthetic Full Winner']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_first_name_is_used_only_when_nothing_else_exists(app, tmp_path, kind):
    headers = ['employee_id', 'First Name', 'basic_salary', 'allowances']
    values = {
        'employee_id': 'EMP-203-FIRST',
        'First Name': 'Synthetic First Only',
        'basic_salary': 10000,
        'allowances': 1000,
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'first-only-{uuid.uuid4().hex[:8]}')
    data, errors = parse_and_calculate_payroll(path)
    assert errors == []
    assert [row['name'] for row in data] == ['Synthetic First Only']


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('account_first', [True, False])
@pytest.mark.parametrize('account_header', ['bank_account_number', 'account_no', 'account'])
def test_account_number_and_bank_name_columns_are_both_not_read(app, tmp_path, kind, account_first, account_header):
    if account_first:
        headers = [account_header, 'Bank', 'employee_id', 'name', 'basic_salary', 'allowances']
    else:
        headers = ['Bank', account_header, 'employee_id', 'name', 'basic_salary', 'allowances']
    values = {
        'employee_id': 'EMP-203-BANK',
        'name': 'Synthetic Bank Person',
        'basic_salary': 10000,
        'allowances': 1000,
        account_header: 'cbe:1000123456789',
        'Bank': 'Commercial Bank of Ethiopia',
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'bank-wins-{uuid.uuid4().hex[:8]}')
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    # Issue #216: only bank_or_telebirr may supply a bank account. Every
    # bank_account alias is reported as not read and never populates a row.
    assert [row['bank_account'] for row in data] == ['']
    assert [row['bank'] for row in data] == ['']
    joined = ' '.join(warnings)
    assert 'not read' in joined.lower(), warnings
    assert 'Bank' in joined
    assert account_header in joined


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('canonical_first', [True, False])
def test_bank_account_canonical_and_alias_are_both_not_read(app, tmp_path, kind, canonical_first):
    pair = ['bank_account', 'account_no'] if canonical_first else ['account_no', 'bank_account']
    headers = [pair[0], pair[1], 'employee_id', 'name', 'basic_salary', 'allowances']
    values = {
        'employee_id': 'EMP-203-BANK-CANON',
        'name': 'Synthetic Bank Canon Person',
        'basic_salary': 10000,
        'allowances': 1000,
        'bank_account': 'cbe:1000111111111',
        'account_no': 'cbe:1000123456789',
    }
    path = _write_file(tmp_path, kind, headers, [_row_for(headers, values)], name=f'bank-canon-{uuid.uuid4().hex[:8]}')
    warnings = []
    data, errors = parse_and_calculate_payroll(path, warnings=warnings)
    assert errors == []
    assert [row['bank_account'] for row in data] == ['']
    assert [row['bank'] for row in data] == ['']
    joined = ' '.join(warnings)
    assert 'not read' in joined.lower(), warnings
    assert 'bank_account' in joined
    assert 'account_no' in joined
